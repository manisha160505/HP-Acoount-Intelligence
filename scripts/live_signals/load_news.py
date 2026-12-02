#!/usr/bin/env python3
"""Load a Live Signals run into the platform, refresh it, or roll it back.

The second half of the monthly refresh. fetch_news.py writes one
google_news.csv per account; this script, per account:

  1. finds the account on the platform and its active google_news file;
  2. checks the new file is not empty or far smaller than the live one (a
     quota or configuration failure upstream must not wipe a year of news);
  3. backs up the live file itself (its bytes, downloaded from the platform);
  4. uploads the new file REPLACING the live one (file_id_to_replace) - a plain
     upload would add a second active file next to the old one;
  5. records in the account's state file which run is now live: the history
     next month's fetch builds on, and what a rollback goes back to;
then starts one dashboard refresh for Live Signals and everything downstream
of it. Uploading alone only marks those sections stale.

    load_news.py accounts <run_dir>                 which platform account each slug maps to (reads only)
    load_news.py load     <run_dir> [--dry-run]     load; run again to resume after a crash
    load_news.py refresh  <run_dir>                 start (again) only the dashboard refresh
    load_news.py rollback <run_dir> [--accounts SLUG ...]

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
REFRESH_FEATURES = ["recent_news_signals"]
TIMEOUT = 120
REFRESH_OK = ("SUCCEEDED", "NOTHING_TO_DO")

# H7: an account whose new file has no rows, or fewer than this share of the
# live file's rows, is not loaded (unless --force) ...
MIN_ROW_SHARE = 0.5
# ... and when more than this share of the accounts trip that check, nothing is
# loaded at all: that is an upstream failure (quota, keys), not news.
MAX_TRIPPED_SHARE = 0.2

MANIFEST = "load_manifest.json"
DRY_MANIFEST = "load_manifest.dryrun.json"  # never mistaken for a real load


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


class Api:
    """The platform API as the service user. Signs in again when the token
    lapses (tokens last minutes; a full load takes longer)."""

    def __init__(self, base: str, email: str, password: str):
        self.base, self.email, self.password = base.rstrip("/") + "/api/v1", email, password
        self.token, self.signed_in = "", 0.0

    def _login(self) -> None:
        r = requests.post(self.base + "/auth/login", json={"email": self.email, "password": self.password},
                          timeout=TIMEOUT)
        if not r.ok:
            raise SystemExit("Service user sign-in failed: HTTP %s" % r.status_code)
        self.token, self.signed_in = body(r)["access_token"], time.time()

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
        r = None
        for attempt in range(3):
            r = requests.request(method, self.base + path, timeout=TIMEOUT,
                                 headers={"Authorization": "Bearer " + self.token}, **kw)
            if r.status_code == 401 and attempt == 0:
                self._login()
                continue
            if retry and r.status_code in (429, 502, 503, 504):
                time.sleep(10 * (attempt + 1))
                continue
            return r
        return r


def read_accounts_file(path: Path) -> dict[str, dict]:
    with path.open(encoding="utf-8-sig") as fh:
        return {r["account_slug"]: r for r in csv.DictReader(fh)}


def platform_accounts(api: Api) -> dict[str, str]:
    """Platform account name (upper case) -> id."""
    r = api.call("GET", "/accounts")
    r.raise_for_status()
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
    r.raise_for_status()
    return [f for f in body(r) if f.get("dataset_key") == DATASET]


def upload(api: Api, account_id: str, data: bytes, replace_id: str) -> dict:
    """Upload bytes (not an open file: a retry of a read file sends nothing).
    An error that may come after the platform stored the file (a timeout, a
    502/504 while it restarts) is resolved by looking: if a file with these
    exact bytes is now active, the upload landed."""
    digest, last = sha256(data), ""
    for attempt in range(3):
        if attempt:
            time.sleep(15 * attempt)
            landed = next((f for f in active_news_files(api, account_id) if f.get("content_sha256") == digest), None)
            if landed:
                return landed
        try:
            r = api.call("POST", "/accounts/%s/data" % account_id, retry=False,
                         data={"dataset_key": DATASET, "file_id_to_replace": replace_id or "",
                               "defer_extraction": "true"},
                         files={"file": ("google_news.csv", data, "text/csv")})
        except requests.RequestException as exc:
            last = str(exc)
            continue
        if r.ok:
            return body(r)
        if r.status_code in (429, 502, 503, 504):
            last = "HTTP %s" % r.status_code
            continue
        raise RuntimeError("upload failed: HTTP %s %s" % (r.status_code, r.text[:200]))
    landed = next((f for f in active_news_files(api, account_id) if f.get("content_sha256") == digest), None)
    if landed:
        return landed
    raise RuntimeError("upload failed after 3 attempts: %s" % last)


def refresh(api: Api, account_ids: list[str], reason: str, dry_run: bool) -> dict:
    payload = {"accounts": account_ids, "features": REFRESH_FEATURES, "include_downstream": True,
               "reason": reason}
    r = api.call("POST", "/regeneration/preview" if dry_run else "/regeneration", json=payload)
    if not r.ok:
        raise RuntimeError("refresh failed: HTTP %s %s" % (r.status_code, r.text[:200]))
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
        time.sleep(30)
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
    # Resume: what an earlier, interrupted load of this run already did stays.
    previous = {m["account_slug"]: m for m in read_json(run_dir / manifest_name, [])} if not args.dry_run else {}
    manifest: dict[str, dict] = dict(previous)

    def save():
        write_json(run_dir / manifest_name, list(manifest.values()))

    # Pass 1, nothing changed yet: what each account would get.
    plan, failed = [], []
    for slug in slugs:
        entry = {"account_slug": slug, "at": now_iso()}
        done = previous.get(slug, {})
        if done.get("result") in ("loaded", "already loaded") and read_state(sdir, slug).get("run") == run_dir.name:
            entry.update({k: done[k] for k in ("account_id", "new_file_id", "replaced_file_id", "backup",
                                               "previous_state") if k in done}, result="already loaded")
            manifest[slug] = entry
            continue
        try:
            rep = report.get(slug) or {}
            new_file = run_dir / slug / "google_news.csv"
            if str(rep.get("error_samples", "")).startswith("FAILED") or not new_file.exists():
                raise RuntimeError("the fetch failed for this account; the old news stays in place")
            account_id, how = found.get(slug, ("", ""))
            if not account_id:
                raise RuntimeError("account not matched on the platform%s" % (" (%s)" % how if how else ""))
            entry.update(account_id=account_id, matched_by=how)
            current = active_news_files(api, account_id)
            if len(current) > 1 and not args.allow_multiple:
                raise RuntimeError("%d active google_news files; check by hand or pass --allow-multiple"
                                   % len(current))
            rows = count_rows(new_file)
            live_rows = int(current[0].get("row_count") or 0) if current else 0
            entry.update(rows=rows, live_rows=live_rows, replaced_file_id=current[0]["id"] if current else "",
                         replaced_sha256=current[0].get("content_sha256", "") if current else "")
            entry["tripped"] = rows == 0 or (live_rows > 0 and rows < MIN_ROW_SHARE * live_rows)
            plan.append((slug, new_file, entry))
        except Exception as exc:  # noqa: BLE001 - one account must not stop the rest
            entry["result"] = "FAILED: %s" % exc
            failed.append(slug)
            manifest[slug] = entry
            print("  %-45s FAILED: %s" % (slug, exc), flush=True)

    tripped = [e for _, _, e in plan if e["tripped"]]
    if plan and len(tripped) > MAX_TRIPPED_SHARE * len(plan) and not args.force:
        for slug, _, entry in plan:
            entry["result"] = "FAILED: load refused, %d of %d new files are empty or far smaller than the live ones" \
                              % (len(tripped), len(plan))
            manifest[slug] = entry
        save()
        print("Load REFUSED: %d of %d accounts would lose most of their news. Nothing was changed. "
              "Check the fetch (quota, keys), or pass --force." % (len(tripped), len(plan)))
        return 1

    loaded_ids = [m["account_id"] for m in manifest.values() if m.get("result") == "already loaded"]
    for slug, new_file, entry in plan:
        try:
            if entry["tripped"] and not args.force:
                raise RuntimeError("new file has %d rows, the live one %d; not replacing it (--force to load anyway)"
                                   % (entry["rows"], entry["live_rows"]))
            account_id, replace_id = entry["account_id"], entry["replaced_file_id"]
            backup = run_dir / "_backups" / slug / "google_news.csv"
            if replace_id:
                # The backup is the live file's own bytes, so a rollback restores
                # exactly what was there, whatever its history.
                r = api.call("GET", "/accounts/%s/data/download/%s" % (account_id, DATASET))
                if not r.ok:
                    raise RuntimeError("could not back up the live file (HTTP %s), so a rollback would not be "
                                       "possible; not replacing it" % r.status_code)
                if entry["replaced_sha256"] and sha256(r.content) != entry["replaced_sha256"]:
                    raise RuntimeError("the downloaded backup is not the live file; not replacing it")
                if not args.dry_run:
                    backup.parent.mkdir(parents=True, exist_ok=True)
                    backup.write_bytes(r.content)
                entry["backup"] = str(backup.relative_to(run_dir))
            if args.dry_run:
                entry["result"] = "dry run: would replace %s (%d rows) with %d rows" % (
                    replace_id or "nothing", entry["live_rows"], entry["rows"])
            else:
                new = upload(api, account_id, new_file.read_bytes(), replace_id)
                entry["new_file_id"] = new.get("id")
                entry["previous_state"] = read_state(sdir, slug)
                write_state(sdir, slug, {"run": run_dir.name, "loaded_at": now_iso(), "account_id": account_id,
                                         "file_id": new.get("id"), "previous": entry["previous_state"]})
                entry["result"] = "loaded"
                loaded_ids.append(account_id)
            print("  %-45s %s" % (slug, entry["result"]), flush=True)
        except Exception as exc:  # noqa: BLE001 - one account must not stop the rest
            entry["result"] = "FAILED: %s" % exc
            failed.append(slug)
            print("  %-45s FAILED: %s" % (slug, exc), flush=True)
        manifest[slug] = entry
        save()
    save()

    ids = loaded_ids or ([e["account_id"] for _, _, e in plan] if args.dry_run else [])
    refresh_failed = False
    if ids and not args.no_refresh:
        refresh_failed = not start_refresh(api, run_dir, ids, args.dry_run, args.wait)
    print("Loaded %d, failed %d%s." % (len(loaded_ids), len(failed), ", refresh FAILED" if refresh_failed else ""))
    return 2 if failed or refresh_failed else 0


def start_refresh(api: Api, run_dir: Path, ids: list[str], dry_run: bool, wait: int) -> bool:
    """True when the refresh was started (and, with wait, ended well)."""
    out = run_dir / ("refresh_preview.json" if dry_run else "refresh_run.json")
    try:
        run = refresh(api, ids, "Live Signals monthly refresh %s" % run_dir.name, dry_run)
        write_json(out, run)
        print("Refresh %s for %d account(s)." % ("previewed" if dry_run else "started", len(ids)))
        run_id = run.get("_id") or run.get("id")
        if wait and not dry_run and run_id:
            run = wait_for(api, run_id, wait)
            write_json(out, run)
            print("Refresh status: %s" % run.get("status"))
            return str(run.get("status", "")).upper() in REFRESH_OK
        return True
    except Exception as exc:  # noqa: BLE001
        write_json(out, {"status": "FAILED", "error": str(exc)[:300]})
        print("Refresh FAILED: %s" % exc)
        return False


def cmd_refresh(args, api: Api) -> int:
    """Only the dashboard refresh, for the accounts this run loaded."""
    run_dir = Path(args.run_dir)
    ids = [m["account_id"] for m in read_json(run_dir / MANIFEST, [])
           if m.get("result") in ("loaded", "already loaded") and not m.get("rolled_back_at")]
    if not ids:
        print("No loaded accounts in %s." % run_dir)
        return 1
    return 0 if start_refresh(api, run_dir, ids, False, args.wait) else 2


def cmd_rollback(args, api: Api) -> int:
    run_dir = Path(args.run_dir)
    sdir = state_dir(args, run_dir)
    manifest = read_json(run_dir / MANIFEST, [])
    wanted = set(args.accounts or [])
    restored, failed = [], []
    for entry in manifest:
        slug = entry["account_slug"]
        if (wanted and slug not in wanted) or entry.get("result") not in ("loaded", "already loaded"):
            continue
        if entry.get("rolled_back_at"):
            print("  %-45s already rolled back %s" % (slug, entry["rolled_back_at"]))
            continue
        try:
            # Only while this run's file is still the live one: rolling back an
            # older run after a newer one loaded would put two files live.
            active = active_news_files(api, entry["account_id"])
            if [f["id"] for f in active] != [entry.get("new_file_id")]:
                live = ", ".join(f["id"] for f in active) or "none"
                raise RuntimeError("this run's file is no longer the only live google_news file (live: %s); "
                                   "roll back the newer run first" % live)
            backup = run_dir / entry.get("backup", "")
            if not entry.get("backup") or not backup.exists():
                raise RuntimeError("no backup recorded for this account (it had no live file before)")
            if args.dry_run:
                print("  %-45s dry run: would restore %s" % (slug, backup))
                continue
            upload(api, entry["account_id"], backup.read_bytes(), entry["new_file_id"])
            entry["rolled_back_at"] = now_iso()
            write_state(sdir, slug, entry.get("previous_state") or {})
            restored.append(entry["account_id"])
            print("  %-45s restored" % slug, flush=True)
        except Exception as exc:  # noqa: BLE001
            failed.append(slug)
            print("  %-45s FAILED: %s" % (slug, exc), flush=True)
        write_json(run_dir / MANIFEST, manifest)
    if restored and not args.no_refresh:
        try:
            refresh(api, restored, "Live Signals rollback of %s" % run_dir.name, False)
            print("Refresh started for %d restored account(s)." % len(restored))
        except Exception as exc:  # noqa: BLE001
            failed.append("refresh")
            print("Refresh FAILED: %s" % exc)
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
    ap.add_argument("--allow-multiple", action="store_true",
                    help="replace the newest when an account has several active google_news files")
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
    finally:
        api.logout()
    sys.exit(code)


if __name__ == "__main__":
    main()
