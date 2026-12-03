#!/usr/bin/env python3
"""Load a Live Signals run into the platform, refresh it, or roll it back.

The second half of the monthly refresh. fetch_news.py writes one
google_news.csv per account; this script, per account:

  1. finds the account on the platform and its active google_news file(s);
  2. checks the new file is not empty or far smaller than the live one (a
     quota or configuration failure upstream must not wipe a year of news);
  3. backs up every live file itself (its bytes, downloaded from the platform,
     each kept once and never overwritten);
  4. records that the upload is about to happen, then uploads the new file
     REPLACING the live one(s) (file_id_to_replace) - a plain upload would add
     a second active file next to the old one - and checks one file is left;
  5. records in the account's state file which run is now live: the history
     next month's fetch builds on, and what a rollback goes back to;
then starts one dashboard refresh for every section that reads the news file
(Live Signals, the Objection Playbook, opportunity, executive and stakeholder
sections) and everything downstream of them. Uploading alone only marks those
sections stale.

    load_news.py accounts <run_dir>                 which platform account each slug maps to (reads only)
    load_news.py load     <run_dir> [--dry-run]     load; run again to resume after a crash
    load_news.py refresh  <run_dir>                 start (again) only the dashboard refresh
    load_news.py rollback <run_dir> [--accounts SLUG ...]   run again to finish an interrupted one

Every step can be interrupted and run again: an upload whose answer was lost
is recognised by its bytes, a backup is never replaced, an interrupted
rollback picks up where it stopped.

One account failing does not stop the others; the script exits 2 if any did
(or the refresh did), 1 if the load was refused as a whole, so the monthly job
can alert.

Credentials come from the environment only - a dedicated service user with
super-admin access, never a person's login, never an argument:

    HP_API_BASE            e.g. https://hp.abx.220.bridgeai.ai
    HP_SERVICE_EMAIL
    HP_SERVICE_PASSWORD
"""
from __future__ import annotations

import argparse
import csv
import hashlib
import json
import os
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

import requests

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[1]
DATASET = "google_news"
TIMEOUT = 120
REFRESH_OK = ("SUCCEEDED", "NOTHING_TO_DO")

# The dashboard sections that read the news file directly. Taken from the
# backend's own section graph when it is importable (the monthly job runs in
# the backend image); this list, read from that graph on 3 Dec 2026, is the
# fallback. Everything downstream of them is refreshed as well.
FALLBACK_NEWS_READERS = ["objection", "opp_core", "news", "stakeholder_talking_points", "exec_core", "tech_recs"]

# H7: an account whose new file has no rows, or fewer than this share of the
# live file's rows, is not loaded (unless --force) ...
MIN_ROW_SHARE = 0.5
# ... and when more than this share of the run's accounts trip that check,
# nothing more is loaded: that is an upstream failure (quota, keys), not news.
MAX_TRIPPED_SHARE = 0.2

# A backend restart (an autodeploy) takes a minute or two: sign-in and
# connection errors are retried for about this long before giving up.
RETRY_WAITS = (5, 10, 20, 40, 60, 60)

MANIFEST = "load_manifest.json"
DRY_MANIFEST = "load_manifest.dryrun.json"  # never mistaken for a real load
LOADED = ("loaded", "already loaded")


# This many accounts in a row that cannot reach the platform stop the load.
UNREACHABLE_LIMIT = 3


def is_unreachable(exc: Exception) -> bool:
    text = str(exc).lower()
    return isinstance(exc, ApiError) and any(w in text for w in (
        "could not be reached", "sign-in failed", "connection", "timed out", "timeout", "http 502", "http 503",
        "http 504"))


class ApiError(RuntimeError):
    """The platform could not be reached or refused us. An ordinary exception,
    so one account's failure is that account's, not the whole load's."""


def body(r: requests.Response):
    """The platform wraps every response as {"success": true, "data": ...}."""
    value = r.json()
    if isinstance(value, dict) and "data" in value and "success" in value:
        return value["data"]
    return value


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sleep(seconds: float) -> None:
    time.sleep(seconds)


class Api:
    """The platform API as the service user. Signs in again when the token
    lapses (tokens last minutes; a full load takes longer)."""

    def __init__(self, base: str, email: str, password: str):
        self.base, self.email, self.password = base.rstrip("/") + "/api/v1", email, password
        self.token, self.signed_in = "", 0.0

    def _login(self) -> None:
        last = ""
        for wait in (0, *RETRY_WAITS):
            if wait:
                sleep(wait)
            try:
                r = requests.post(self.base + "/auth/login", json={"email": self.email, "password": self.password},
                                  timeout=TIMEOUT)
            except requests.RequestException as exc:
                last = str(exc)
                continue
            if r.status_code in (429, 500, 502, 503, 504):
                last = "HTTP %s" % r.status_code
                continue
            if not r.ok:
                raise ApiError("service user sign-in refused: HTTP %s" % r.status_code)
            self.token, self.signed_in = body(r)["access_token"], time.time()
            return
        raise ApiError("service user sign-in failed: %s" % last)

    def logout(self) -> None:
        """End the session, so each run does not leave one open."""
        if self.token:
            try:
                requests.post(self.base + "/auth/logout", timeout=30,
                              headers={"Authorization": "Bearer " + self.token})
            except requests.RequestException:
                pass
            self.token = ""

    def call(self, method: str, path: str, retry: bool = True, **kw) -> requests.Response:
        """retry=False for a request that must not be sent twice blindly (an
        upload): the caller decides, after looking at what happened."""
        if not self.token or time.time() - self.signed_in > 600:
            self._login()
        r, relogged = None, False
        for wait in (0, *RETRY_WAITS):
            if wait:
                sleep(wait)
            try:
                r = requests.request(method, self.base + path, timeout=TIMEOUT,
                                     headers={"Authorization": "Bearer " + self.token}, **kw)
            except requests.RequestException as exc:
                if not retry:
                    raise ApiError("%s %s: %s" % (method, path, exc)) from exc
                continue
            if r.status_code == 401 and not relogged:
                self._login()
                relogged = True
                continue
            if retry and (r.status_code in (429, 502, 503, 504) or (method == "GET" and r.status_code == 500)):
                continue
            return r
        if r is None:
            raise ApiError("%s %s: the platform could not be reached" % (method, path))
        return r


def read_accounts_file(path: Path) -> dict[str, dict]:
    with path.open(encoding="utf-8-sig") as fh:
        return {r["account_slug"]: r for r in csv.DictReader(fh)}


def platform_accounts(api: Api) -> dict[str, str]:
    """Platform account name (upper case) -> id."""
    r = api.call("GET", "/accounts")
    if not r.ok:
        raise ApiError("account list: HTTP %s" % r.status_code)
    return {a["name"].strip().upper(): a["id"] for a in body(r)}


# Accounts renamed on the platform after upload (checked against the live
# account list, 1 Dec 2026: 219 of 220 match by name; this is the other one).
PLATFORM_NAME_OVERRIDES = {"PT_ASTRA_INTERNATIONAL_TBK": "ASTRA"}


def find_account_id(slug: str, meta: dict, by_name: dict[str, str], fallback: bool = False) -> tuple[str, str]:
    """(platform id, how it was matched). The platform names accounts as
    uploaded ("MAZDA MOTOR CORPORATION - JP"), which the account list carries
    as sales_territory_name. Company-level names can belong to a different
    platform account, so they are used only with fallback=True, and said so."""
    override = PLATFORM_NAME_OVERRIDES.get(slug)
    if override and override in by_name:
        return by_name[override], "override"
    name = (meta.get("sales_territory_name") or "").strip().upper()
    if name and name in by_name:
        return by_name[name], "territory"
    if fallback:
        for key in ("audit_master_company", "account_name"):
            name = (meta.get(key) or "").strip().upper()
            if name and name in by_name:
                return by_name[name], "fallback:" + key
    return "", ""


def match_accounts(slugs: list[str], accounts: dict[str, dict], by_name: dict[str, str],
                   fallback: bool) -> dict[str, tuple[str, str]]:
    """slug -> (id, how). Two slugs on one platform account would replace each
    other's news: both are refused."""
    found = {s: find_account_id(s, accounts.get(s, {}), by_name, fallback) for s in slugs}
    owners: dict[str, list[str]] = {}
    for s, (aid, _how) in found.items():
        if aid:
            owners.setdefault(aid, []).append(s)
    for aid, ss in owners.items():
        if len(ss) > 1:
            for s in ss:
                found[s] = ("", "duplicate: %s all map to %s" % (", ".join(ss), aid))
    return found


def active_news_files(api: Api, account_id: str) -> list[dict]:
    r = api.call("GET", "/accounts/%s/data" % account_id, params={"status_filter": "active"})
    if not r.ok:
        raise ApiError("file list: HTTP %s" % r.status_code)
    return [f for f in body(r) if f.get("dataset_key") == DATASET]


def landed(api: Api, account_id: str, digest: str) -> dict | None:
    """The active file with these exact bytes, if the platform has one."""
    return next((f for f in active_news_files(api, account_id) if f.get("content_sha256") == digest), None)


def upload(api: Api, account_id: str, data: bytes, replace_ids: list[str]) -> dict:
    """Upload bytes (not an open file: a retry of a read file sends nothing).
    An error that may come after the platform stored the file (a timeout, a
    502/504 while it restarts, or a 409 because the first attempt already
    replaced the old file) is resolved by looking: if a file with these exact
    bytes is now active, the upload landed."""
    digest, last = sha256(data), ""
    for attempt in range(3):
        if attempt:
            sleep(15 * attempt)
            done = landed(api, account_id, digest)
            if done:
                return done
        try:
            r = api.call("POST", "/accounts/%s/data" % account_id, retry=False,
                         data={"dataset_key": DATASET, "file_id_to_replace": ",".join(replace_ids),
                               "defer_extraction": "true"},
                         files={"file": ("google_news.csv", data, "text/csv")})
        except ApiError as exc:
            last = str(exc)
            continue
        if r.ok:
            return body(r)
        if r.status_code in (409, 429, 502, 503, 504):
            last = "HTTP %s %s" % (r.status_code, r.text[:200])
            continue
        raise ApiError("upload failed: HTTP %s %s" % (r.status_code, r.text[:200]))
    done = landed(api, account_id, digest)
    if done:
        return done
    raise ApiError("upload failed after 3 attempts: %s" % last)


def news_readers() -> list[str]:
    try:
        sys.path.insert(0, os.environ.get("LIVE_SIGNALS_BACKEND_SRC", str(REPO / "hp-backend" / "src")))
        from app.services.regen.graph import DEFAULT
        return list(DEFAULT.readers_of_dataset(DATASET))
    except Exception:  # noqa: BLE001 - outside the backend image: the list read from it
        return list(FALLBACK_NEWS_READERS)


def refresh(api: Api, account_ids: list[str], reason: str, dry_run: bool) -> dict:
    payload = {"accounts": account_ids, "nodes": news_readers(), "include_downstream": True, "reason": reason}
    r = api.call("POST", "/regeneration/preview" if dry_run else "/regeneration", json=payload)
    if not r.ok:
        raise ApiError("refresh failed: HTTP %s %s" % (r.status_code, r.text[:200]))
    return body(r)


def wait_for(api: Api, run_id: str, limit_min: int) -> dict:
    """Poll a regeneration run until it ends, for its status and model usage."""
    deadline = time.time() + limit_min * 60
    run = {}
    while time.time() < deadline:
        r = api.call("GET", "/regeneration/%s" % run_id)
        if r.ok:
            run = body(r)
            # runs.py: SUCCEEDED, COMPLETED_WITH_FAILURES, CANCELLED, NOTHING_TO_DO.
            if str(run.get("status", "")).upper() not in ("RUNNING", "PLANNED", ""):
                return run
        sleep(30)
    return {**run, "status": "TIMED_OUT (still running after %d min)" % limit_min}


def write_json(path: Path, data) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")
    tmp.replace(path)


def read_json(path: Path, default):
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else default


# --- per-account state ------------------------------------------------------
# <state_dir>/<slug>.json: which run's file is live on the platform for that
# account. fetch_news.py reads it for the rolling 12 months (so one failed
# month does not lose the history: the state still names the last good run),
# and a rollback restores the state it replaced.

def state_dir(args, run_dir: Path) -> Path:
    return Path(args.state_dir) if args.state_dir else run_dir.parent / "_state"


def read_state(sdir: Path, slug: str) -> dict:
    return read_json(sdir / (slug + ".json"), {})


def write_state(sdir: Path, slug: str, state: dict) -> None:
    write_json(sdir / (slug + ".json"), state)


def count_rows(path: Path) -> int:
    with path.open(encoding="utf-8-sig") as fh:
        return sum(1 for _ in csv.DictReader(fh))


def back_up(api: Api, run_dir: Path, slug: str, account_id: str, f: dict) -> str:
    """One live file's own bytes, saved once under its file id. An existing
    backup is never replaced (a rerun after a crash would otherwise save the
    NEW file as the backup); it is checked against the platform's hash."""
    path = run_dir / "_backups" / slug / (f["id"] + ".csv")
    want = f.get("content_sha256") or ""
    if path.exists():
        if want and sha256(path.read_bytes()) != want:
            raise ApiError("the saved backup of %s is not that file; not replacing it" % f["id"])
        return str(path.relative_to(run_dir))
    r = api.call("GET", "/accounts/%s/data/download/%s" % (account_id, DATASET), params={"file_id": f["id"]})
    if not r.ok:
        raise ApiError("could not back up live file %s (HTTP %s), so a rollback would not be possible; "
                       "not replacing it" % (f["id"], r.status_code))
    if want and sha256(r.content) != want:
        raise ApiError("the downloaded backup of %s is not that file; not replacing it" % f["id"])
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_bytes(r.content)
    tmp.replace(path)
    return str(path.relative_to(run_dir))


def cmd_accounts(args, api: Api) -> int:
    """Read only: how every slug of the run maps to a platform account."""
    run_dir = Path(args.run_dir)
    accounts = read_accounts_file(Path(args.accounts_file))
    slugs = args.accounts or sorted(accounts)
    found = match_accounts(slugs, accounts, platform_accounts(api), args.allow_name_fallback)
    bad = 0
    for s in slugs:
        aid, how = found[s]
        bad += not aid
        print("  %-45s %-26s %s" % (s, aid or "NOT MATCHED", how))
    print("%d of %d matched (run %s)" % (len(slugs) - bad, len(slugs), run_dir.name))
    return 2 if bad else 0


def cmd_load(args, api: Api) -> int:
    run_dir = Path(args.run_dir)
    sdir = state_dir(args, run_dir)
    report = {r["account_slug"]: r for r in read_json(run_dir / "run_report.json", [])}
    accounts = read_accounts_file(Path(args.accounts_file))
    slugs = args.accounts or sorted(report)
    found = match_accounts(slugs, accounts, platform_accounts(api), args.allow_name_fallback)
    manifest_name = DRY_MANIFEST if args.dry_run else MANIFEST
    # Resume: what an earlier, interrupted load of this run did stays known.
    previous = {m["account_slug"]: m for m in read_json(run_dir / manifest_name, [])} if not args.dry_run else {}
    manifest: dict[str, dict] = dict(previous)

    def save():
        if manifest:
            write_json(run_dir / manifest_name, list(manifest.values()))

    def fail(slug, entry, exc):
        # An upload that may have landed, or did, keeps that status: it is
        # what tells a rerun (and a rollback) that this run's file may be
        # live and where the true backup is. The error is kept beside it.
        if entry.get("result") in ("uploading", *LOADED):
            entry["error"] = str(exc)[:300]
        else:
            entry["result"] = "FAILED: %s" % exc
        failed.append(slug)
        manifest[slug] = entry
        save()
        print("  %-45s FAILED: %s" % (slug, exc), flush=True)

    # Pass 1, nothing changed yet: what each account would get.
    plan, failed, loaded_ids = [], [], []
    unreachable = 0
    for slug in slugs:
        done = previous.get(slug, {})
        entry = {**done, "account_slug": slug, "at": now_iso()}
        entry.pop("error", None)  # a fresh attempt: an old error must not outlive a good rerun
        try:
            if done.get("rollback") == "started":
                raise RuntimeError("a rollback of this run was interrupted: run the rollback again first")
            if done.get("rolled_back_at"):
                if not args.load_after_rollback:
                    raise RuntimeError("this run was rolled back; pass --load-after-rollback to load it again")
                for key in ("result", "new_file_id", "new_sha256", "backups", "previous_state", "replaced_file_ids",
                            "rolled_back_at", "rollback", "reload", "uploading_sha256"):
                    entry.pop(key, None)
                done = {}
            rep_ = report.get(slug) or {}
            new_file = run_dir / slug / "google_news.csv"
            if str(rep_.get("error_samples", "")).startswith("FAILED") or not new_file.exists():
                if done.get("result") in ("uploading", *LOADED):
                    raise RuntimeError("the fetch now reports a failure, but this run's file may be live: "
                                       "check by hand (roll back if needed)")
                raise RuntimeError("the fetch failed for this account; the old news stays in place")
            new_bytes = new_file.read_bytes()
            planned = sha256(new_bytes)
            # new_sha256 is what was LOADED, set only when a load finishes: a
            # failed reload must not look loaded next time (third review).
            if done.get("result") in LOADED and read_state(sdir, slug).get("run") == run_dir.name:
                if done.get("new_sha256") == planned:
                    entry["result"] = "already loaded"
                    manifest[slug] = entry
                    loaded_ids.append(done["account_id"])
                    continue
                entry["reload"] = True  # the file changed since it was loaded (a re-fetch)
            account_id, how = found.get(slug, ("", ""))
            if not account_id:
                raise RuntimeError("account not matched on the platform%s" % (" (%s)" % how if how else ""))
            entry.update(account_id=account_id, matched_by=how)
            if unreachable >= UNREACHABLE_LIMIT:
                raise RuntimeError("not attempted: the platform could not be reached for %d accounts in a row"
                                   % UNREACHABLE_LIMIT)
            try:
                current = active_news_files(api, account_id)
            except Exception as exc:
                unreachable = unreachable + 1 if is_unreachable(exc) else 0
                raise
            unreachable = 0
            if done.get("result") == "uploading":
                # Interrupted after "about to upload": did that upload land?
                mine = next((f for f in current if f.get("content_sha256") == done.get("uploading_sha256")), None)
                refetched = False
                if mine and done.get("uploading_sha256") != planned and [f["id"] for f in current] == [mine["id"]]:
                    # The upload landed, then the file was fetched again: load
                    # the new file over it (fourth review).
                    entry.update(new_file_id=mine["id"], reload=True)
                    entry.pop("uploading_sha256", None)
                    done = {**done, "result": "loaded", "new_file_id": mine["id"]}
                    mine, refetched = None, True
                if mine:
                    entry["new_file_id"] = mine["id"]
                    others = [f["id"] for f in current if f["id"] != mine["id"]]
                    if others:
                        # Someone else added a file meanwhile: ours is live,
                        # theirs is left alone and reported.
                        entry["other_live_files"] = others
                    finish_load(sdir, slug, entry, run_dir)
                    manifest[slug] = entry
                    save()
                    loaded_ids.append(account_id)
                    print("  %-45s loaded (interrupted upload had landed)" % slug, flush=True)
                    continue
                expected = [done["new_file_id"]] if done.get("reload") and done.get("new_file_id") \
                    else (done.get("replaced_file_ids") or [])
                if not refetched and current and sorted(f["id"] for f in current) != sorted(expected):
                    raise RuntimeError("the interrupted upload did not land and the live files were changed by "
                                       "someone else (live: %s); nothing of this run is live - check by hand"
                                       % ", ".join(f["id"] for f in current))
                # No live file at all: the backend stopped between retiring the
                # old file and storing the new one. The backup is safe; upload again.
            elif entry.get("reload") and sorted(f["id"] for f in current) != [done.get("new_file_id")]:
                raise RuntimeError("since this run loaded, the live files changed (live: %s); not replacing "
                                   "someone else's file - check by hand" % ", ".join(f["id"] for f in current))
            rows = count_rows(new_file)
            live_rows = sum(int(f.get("row_count") or 0) for f in current)
            entry.update(rows=rows, live_rows=live_rows, live_files=[{"id": f["id"], "sha256": f.get("content_sha256")}
                                                                    for f in current])
            if not entry.get("reload") and done.get("result") != "uploading":
                entry["replaced_file_ids"] = [f["id"] for f in current]
            entry["tripped"] = rows == 0 or (live_rows > 0 and rows < MIN_ROW_SHARE * live_rows)
            # The report says when --force let a small file through.
            entry["forced"] = bool(entry["tripped"] and args.force)
            plan.append((slug, new_bytes, current, entry))
        except Exception as exc:  # noqa: BLE001 - one account must not stop the rest
            fail(slug, entry, exc)

    tripped = [e for _, _, _, e in plan if e["tripped"]]
    refused = False
    # The share of the whole run's accounts, so a rerun that only has the few
    # held-back accounts left is not refused for being "all" of what is left.
    if len(tripped) > MAX_TRIPPED_SHARE * max(1, len(slugs)) and not args.force:
        refused = True
        for slug, _, _, entry in plan:
            fail(slug, entry, "load refused, %d of %d new files are empty or far smaller than the live ones"
                 % (len(tripped), len(slugs)))
        print("Load REFUSED: %d of %d accounts would lose most of their news. Nothing more was loaded. "
              "Check the fetch (quota, keys), or pass --force." % (len(tripped), len(slugs)))
        plan = []

    # The count from the planning pass carries on: an outage that began
    # there is not reset by the upload loop.
    for n, (slug, new_bytes, current, entry) in enumerate(plan):
        if unreachable >= UNREACHABLE_LIMIT:
            # A long outage: do not spend the whole night in retries, account
            # after account (third review). The rest is retried next run.
            for slug2, _, _, entry2 in plan[n:]:
                fail(slug2, entry2, "not attempted: the platform could not be reached for %d accounts in a row"
                     % UNREACHABLE_LIMIT)
            break
        try:
            if entry["tripped"] and not args.force:
                raise RuntimeError("new file has %d rows, the live one(s) %d; not replacing (--force to load anyway)"
                                   % (entry["rows"], entry["live_rows"]))
            account_id = entry["account_id"]
            if not entry.get("reload") and not entry.get("backups"):
                entry["backups"] = [back_up(api, run_dir, slug, account_id, f) for f in current] \
                    if not args.dry_run else []
                entry.setdefault("previous_state", read_state(sdir, slug))
            if args.dry_run:
                entry["result"] = "dry run: would replace %d file(s) (%d rows) with %d rows" % (
                    len(current), entry["live_rows"], entry["rows"])
                manifest[slug] = entry
                print("  %-45s %s" % (slug, entry["result"]), flush=True)
                continue
            # Recorded before the upload: a crash from here on is recognised on
            # the rerun (by the new file's hash) instead of mistaken for a fresh start.
            entry["result"] = "uploading"
            entry["uploading_sha256"] = sha256(new_bytes)
            manifest[slug] = entry
            save()
            new = upload(api, account_id, new_bytes, [f["id"] for f in current])
            entry["new_file_id"] = new.get("id")
            left = active_news_files(api, account_id)
            if [f["id"] for f in left] != [entry["new_file_id"]]:
                raise ApiError("after the upload %d google_news files are active (expected only the new one)"
                               % len(left))
            finish_load(sdir, slug, entry, run_dir)
            loaded_ids.append(account_id)
            manifest[slug] = entry
            save()
            unreachable = 0
            print("  %-45s %s" % (slug, entry["result"]), flush=True)
        except Exception as exc:  # noqa: BLE001 - one account must not stop the rest
            unreachable = unreachable + 1 if is_unreachable(exc) else 0
            fail(slug, entry, exc)
    save()

    ids = loaded_ids or ([e["account_id"] for _, _, _, e in plan] if args.dry_run else [])
    refresh_failed = False
    # Accounts already loaded are refreshed even when the rest was refused.
    if ids and not args.no_refresh:
        refresh_failed = not start_refresh(api, run_dir, sorted(set(ids)), args.dry_run, args.wait)
    print("Loaded %d, failed %d%s." % (len(loaded_ids), len(failed), ", refresh FAILED" if refresh_failed else ""))
    if refused:
        return 1
    return 2 if failed or refresh_failed else 0


def finish_load(sdir: Path, slug: str, entry: dict, run_dir: Path) -> None:
    write_state(sdir, slug, {"run": run_dir.name, "loaded_at": now_iso(), "account_id": entry["account_id"],
                             "file_id": entry["new_file_id"], "previous": entry.get("previous_state") or {}})
    entry["result"] = "loaded"
    entry["new_sha256"] = entry.get("uploading_sha256") or entry.get("new_sha256")
    entry.pop("error", None)
    entry.pop("rolled_back_at", None)
    entry.pop("rollback", None)


def start_refresh(api: Api, run_dir: Path, ids: list[str], dry_run: bool, wait: int,
                  name: str = "") -> bool:
    """True when the refresh was started (and, with wait, ended well)."""
    out = run_dir / (name or ("refresh_preview.json" if dry_run else "refresh_run.json"))
    try:
        run = refresh(api, ids, "Live Signals monthly refresh %s" % run_dir.name, dry_run)
        write_json(out, run)
        print("Refresh %s for %d account(s)." % ("previewed" if dry_run else "started", len(ids)))
        run_id = run.get("_id") or run.get("id")
        cannot = cannot_run(run)
        if cannot:
            print("Refresh: %d section(s) cannot run: %s" % (len(cannot), ", ".join(cannot[:10])))
        if wait and not dry_run and run_id:
            run = wait_for(api, run_id, wait)
            run["cannot_run_sections"] = cannot
            write_json(out, run)
            print("Refresh status: %s" % run.get("status"))
            return str(run.get("status", "")).upper() in REFRESH_OK and not cannot
        return not cannot
    except Exception as exc:  # noqa: BLE001
        write_json(out, {"status": "FAILED", "error": str(exc)[:300]})
        print("Refresh FAILED: %s" % exc)
        return False


def cannot_run(run: dict) -> list[str]:
    """Sections the refresh planned as unable to run (missing inputs): not a
    success, whatever the run's status says (third review)."""
    out = []
    for acc in run.get("planned") or []:
        for node in acc.get("cannot_run") or []:
            out.append("%s:%s" % (acc.get("account_name") or acc.get("account_id"), node))
    return out


def cmd_refresh(args, api: Api) -> int:
    """Only the dashboard refresh, for the accounts this run loaded."""
    run_dir = Path(args.run_dir)
    ids = [m["account_id"] for m in read_json(run_dir / MANIFEST, [])
           if m.get("result") in LOADED and not m.get("rolled_back_at")]
    if not ids:
        print("No loaded accounts in %s." % run_dir)
        return 1
    return 0 if start_refresh(api, run_dir, ids, False, args.wait) else 2


def cmd_rollback(args, api: Api) -> int:
    """Put back, per account, the file(s) this run replaced.

    Only while this run's file is the account's only live file (rolling back
    an older run after a newer one loaded would put two files live). The
    first backup replaces this run's file; any further backups (an account
    that had several) are added back beside it. An account that had no file
    before gets this run's file removed. Recorded step by step, so an
    interrupted rollback is finished by running it again."""
    run_dir = Path(args.run_dir)
    sdir = state_dir(args, run_dir)
    manifest = read_json(run_dir / MANIFEST, [])
    wanted = set(args.accounts or [])
    restored, failed = [], []
    unknown = sorted(wanted - {e["account_slug"] for e in manifest})
    if unknown:
        # A mistyped slug must not look like a rollback that worked.
        print("Not in this run: %s - nothing rolled back for them" % ", ".join(unknown), flush=True)
        failed += unknown
    for entry in manifest:
        slug = entry["account_slug"]
        if wanted and slug not in wanted:
            continue
        if entry.get("result") == "uploading":
            try:
                live = active_news_files(api, entry["account_id"])
            except Exception as exc:  # noqa: BLE001 - one account must not stop the rest
                failed.append(slug)
                print("  %-45s FAILED: %s" % (slug, exc), flush=True)
                continue
            landed = next((f for f in live if f.get("content_sha256") == entry.get("uploading_sha256")), None)
            if landed is None and entry.get("new_file_id") and entry["new_file_id"] in {f["id"] for f in live}:
                # A failed reload: its upload never landed, but this run's
                # earlier file is live - that is rolled back as usual, also when
                # a first attempt at it was interrupted (fourth review, must-fix 2).
                pass
            elif landed is None and entry.get("backups") and (not live or entry.get("rollback") == "started"):
                # No file live (lost half-way), or a restore of that case was
                # interrupted: the backups go back (the rest of them, if some are).
                entry["new_file_id"] = None
            elif landed is None:
                # The interrupted upload never landed and the old file is still
                # live: nothing to roll back (third review). Still marked rolled
                # back, so the next load does not upload it.
                print("  %-45s nothing of this run is live; nothing to roll back" % slug, flush=True)
                entry["rollback"] = "nothing_live"
                entry["rolled_back_at"] = now_iso()
                write_json(run_dir / MANIFEST, manifest)
                continue
            else:
                entry["new_file_id"] = landed["id"]
        elif entry.get("result") not in LOADED and not entry.get("rollback"):
            continue
        if entry.get("rolled_back_at"):
            print("  %-45s already rolled back %s" % (slug, entry["rolled_back_at"]))
            continue
        try:
            account_id = entry["account_id"]
            backups = [run_dir / b for b in entry.get("backups") or []]
            missing = [b for b in backups if not b.exists()]
            if missing:
                raise RuntimeError("backup file(s) missing: %s" % ", ".join(str(b) for b in missing))
            want = {sha256(b.read_bytes()): b for b in backups}
            live = active_news_files(api, account_id)
            live_shas = {f.get("content_sha256") for f in live}
            mine = entry.get("new_file_id")
            if args.dry_run:
                print("  %-45s dry run: would restore %d file(s)" % (slug, len(backups)))
                continue
            entry["rollback"] = "started"
            write_json(run_dir / MANIFEST, manifest)
            if mine in {f["id"] for f in live}:
                # This run's file is replaced by the backup; a file someone
                # else added meanwhile is left as it is.
                if backups:
                    first, *rest = list(want.values())
                    upload(api, account_id, first.read_bytes(), [mine])
                    for b in rest:
                        upload(api, account_id, b.read_bytes(), [])
                else:
                    r = api.call("DELETE", "/accounts/%s/data/%s" % (account_id, mine))
                    if not r.ok:
                        raise ApiError("could not remove this run's file: HTTP %s" % r.status_code)
            elif not live and backups:
                # No news file live at all (an upload lost half-way): put every backup back.
                for b in want.values():
                    upload(api, account_id, b.read_bytes(), [])
            elif live_shas and live_shas <= set(want) and mine not in {f["id"] for f in live}:
                # An interrupted rollback: the first backup is back; add the rest.
                for digest, b in want.items():
                    if digest not in live_shas:
                        upload(api, account_id, b.read_bytes(), [])
            elif not (not live and not backups):
                live_ids = ", ".join(f["id"] for f in live) or "none"
                raise RuntimeError("this run's file is no longer the only live google_news file (live: %s); "
                                   "roll back the newer run first" % live_ids)
            entry["rolled_back_at"] = now_iso()
            entry["rollback"] = "done"
            write_state(sdir, slug, entry.get("previous_state") or {})
            restored.append(account_id)
            print("  %-45s restored" % slug, flush=True)
        except Exception as exc:  # noqa: BLE001
            failed.append(slug)
            print("  %-45s FAILED: %s" % (slug, exc), flush=True)
        write_json(run_dir / MANIFEST, manifest)
    if restored and not args.no_refresh:
        if not start_refresh(api, run_dir, restored, False, args.wait, name="refresh_rollback.json"):
            failed.append("refresh")
    return 2 if failed else 0


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("command", choices=["accounts", "load", "refresh", "rollback"])
    ap.add_argument("run_dir", help="a fetch_news.py run folder")
    ap.add_argument("--accounts", nargs="+", help="only these account slugs")
    ap.add_argument("--accounts-file", default=os.environ.get(
        "LIVE_SIGNALS_ACCOUNTS_FILE", str(REPO / "220 account split csv" / "_ACCOUNTS.csv")))
    ap.add_argument("--state-dir", default=os.environ.get("LIVE_SIGNALS_STATE_DIR", ""),
                    help="per-account state files (default: <runs>/_state)")
    ap.add_argument("--dry-run", action="store_true", help="change nothing: report what would happen")
    ap.add_argument("--no-refresh", action="store_true", help="upload only, do not start the refresh")
    ap.add_argument("--wait", type=int, default=0, help="minutes to wait for the refresh to finish")
    ap.add_argument("--force", action="store_true", help="load files the empty/small-file check refused")
    ap.add_argument("--load-after-rollback", action="store_true",
                    help="load a run again after it was rolled back")
    ap.add_argument("--allow-name-fallback", action="store_true",
                    help="also match accounts by company name (logged per account)")
    args = ap.parse_args()

    base, email, password = (os.environ.get(k, "") for k in ("HP_API_BASE", "HP_SERVICE_EMAIL", "HP_SERVICE_PASSWORD"))
    if not (base and email and password):
        raise SystemExit("Set HP_API_BASE, HP_SERVICE_EMAIL and HP_SERVICE_PASSWORD in the environment.")
    api = Api(base, email, password)
    command = {"accounts": cmd_accounts, "load": cmd_load, "refresh": cmd_refresh, "rollback": cmd_rollback}
    try:
        code = command[args.command](args, api)
    except ApiError as exc:
        print("FAILED: %s" % exc)
        code = 1
    finally:
        api.logout()
    sys.exit(code)


if __name__ == "__main__":
    main()
