#!/usr/bin/env python3
"""Load a Live Signals run into the platform, or roll one back.

The second half of the monthly refresh. fetch_news.py writes one
google_news.csv per account; this script, per account:

  1. finds the account on the platform and its active google_news file(s);
  2. keeps a backup: the file that is about to be replaced is recorded in the
     run's load manifest, with a local copy to restore from (last month's run,
     or for the first run the earlier export in "220 account split csv");
  3. uploads the new file REPLACING the active one (file_id_to_replace) - a
     plain upload would add a second active file next to the old one;
  4. starts the dashboard refresh for Live Signals and everything downstream of
     it (scoring, "Implication for HP", executive sections). Uploading alone
     only marks those sections stale; nothing reruns until this is asked for.

One account failing does not stop the others; the script exits 2 if any did,
so the monthly job can alert.

Rollback re-uploads each account's backup in place of the file this run
loaded, then refreshes again:

    python scripts/live_signals/load_news.py load     live_signals_runs/run_X
    python scripts/live_signals/load_news.py load     live_signals_runs/run_X --dry-run
    python scripts/live_signals/load_news.py rollback live_signals_runs/run_X [--accounts SLUG ...]

Credentials come from the environment only - a dedicated service user with
super-admin access, never a person's login, never an argument:

    HP_API_BASE            e.g. https://hp.abx.220.bridgeai.ai
    HP_SERVICE_EMAIL
    HP_SERVICE_PASSWORD
"""
from __future__ import annotations

import argparse
import csv
import json
import os
import shutil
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


def body(r: requests.Response):
    """The platform wraps every response as {"success": true, "data": ...}."""
    value = r.json()
    if isinstance(value, dict) and "data" in value and "success" in value:
        return value["data"]
    return value


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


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

    def call(self, method: str, path: str, **kw) -> requests.Response:
        if not self.token or time.time() - self.signed_in > 600:
            self._login()
        for attempt in range(3):
            r = requests.request(method, self.base + path, timeout=TIMEOUT,
                                 headers={"Authorization": "Bearer " + self.token}, **kw)
            if r.status_code == 401 and attempt == 0:
                self._login()
                continue
            if r.status_code in (429, 502, 503, 504):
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


def find_account_id(slug: str, meta: dict, by_name: dict[str, str]) -> str:
    """The platform names accounts as uploaded ("MAZDA MOTOR CORPORATION - JP");
    the account list carries that as sales_territory_name."""
    override = PLATFORM_NAME_OVERRIDES.get(slug)
    if override and override in by_name:
        return by_name[override]
    for key in ("sales_territory_name", "audit_master_company", "account_name"):
        name = (meta.get(key) or "").strip().upper()
        if name and name in by_name:
            return by_name[name]
    return ""


def active_news_files(api: Api, account_id: str) -> list[dict]:
    r = api.call("GET", "/accounts/%s/data" % account_id, params={"status_filter": "active"})
    r.raise_for_status()
    return [f for f in body(r) if f.get("dataset_key") == DATASET]


def upload(api: Api, account_id: str, path: Path, replace_id: str) -> dict:
    with path.open("rb") as fh:
        r = api.call("POST", "/accounts/%s/data" % account_id,
                     data={"dataset_key": DATASET, "file_id_to_replace": replace_id or "",
                           "defer_extraction": "true"},
                     files={"file": ("google_news.csv", fh, "text/csv")})
    if not r.ok:
        raise RuntimeError("upload failed: HTTP %s %s" % (r.status_code, r.text[:200]))
    return body(r)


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
    return {**run, "status": "still running after %d min" % limit_min}


def backup_source(run_dir: Path, slug: str, previous_run: str) -> Path | None:
    """Where the file being replaced can be restored from."""
    candidates = []
    if previous_run:
        candidates.append(Path(previous_run) / slug / "google_news.csv")
    candidates.append(Path(os.environ.get("LIVE_SIGNALS_BASELINE_DIR",
                                          REPO / "220 account split csv")) / slug / "google_news.csv")
    return next((p for p in candidates if p.exists()), None)


def write_manifest(run_dir: Path, name: str, data) -> None:
    (run_dir / name).write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")


def cmd_load(args, api: Api) -> int:
    run_dir = Path(args.run_dir)
    report = {r["account_slug"]: r for r in json.loads((run_dir / "run_report.json").read_text(encoding="utf-8"))}
    accounts = read_accounts_file(Path(args.accounts_file))
    slugs = args.accounts or sorted(report)
    by_name = platform_accounts(api)
    backups_dir = run_dir / "_backups"
    manifest, loaded_ids, failed = [], [], []

    for slug in slugs:
        entry = {"account_slug": slug, "at": now_iso()}
        try:
            rep = report.get(slug) or {}
            new_file = run_dir / slug / "google_news.csv"
            if str(rep.get("error_samples", "")).startswith("FAILED") or not new_file.exists():
                raise RuntimeError("the fetch failed for this account; the old news stays in place")
            account_id = find_account_id(slug, accounts.get(slug, {}), by_name)
            if not account_id:
                raise RuntimeError("account not found on the platform")
            entry["account_id"] = account_id
            current = active_news_files(api, account_id)
            if len(current) > 1 and not args.allow_multiple:
                raise RuntimeError("%d active google_news files; check by hand or pass --allow-multiple"
                                   % len(current))
            replace_id = current[0]["id"] if current else ""
            entry["replaced_file_id"] = replace_id
            entry["other_active_file_ids"] = [f["id"] for f in current[1:]]
            backup = backups_dir / slug / "google_news.csv"
            backup.parent.mkdir(parents=True, exist_ok=True)
            src = backup_source(run_dir, slug, args.previous_run)
            if src:
                shutil.copy2(src, backup)
            elif replace_id:
                # No local copy (the first run on the server): take the live
                # file itself, so a rollback restores exactly what was there.
                r = api.call("GET", "/accounts/%s/data/download/%s" % (account_id, DATASET))
                if not r.ok:
                    raise RuntimeError("could not back up the current file (HTTP %s), so it would "
                                       "not be possible to roll back; not replacing it" % r.status_code)
                backup.write_bytes(r.content)
            if backup.exists():
                entry["backup"] = str(backup.relative_to(run_dir))
            if args.dry_run:
                entry["result"] = "dry run: would replace %s with %s rows" % (replace_id or "nothing",
                                                                             rep.get("rows_written"))
            else:
                new = upload(api, account_id, new_file, replace_id)
                entry["new_file_id"] = new.get("id")
                entry["result"] = "loaded"
                loaded_ids.append(account_id)
            print("  %-45s %s" % (slug, entry["result"]), flush=True)
        except Exception as exc:  # noqa: BLE001 - one account must not stop the rest
            entry["result"] = "FAILED: %s" % exc
            failed.append(slug)
            print("  %-45s FAILED: %s" % (slug, exc), flush=True)
        manifest.append(entry)
        write_manifest(run_dir, "load_manifest.json", manifest)

    ids = loaded_ids or ([m["account_id"] for m in manifest if m.get("account_id")] if args.dry_run else [])
    if ids and not args.no_refresh:
        try:
            run = refresh(api, ids, "Live Signals monthly refresh %s" % run_dir.name, args.dry_run)
            write_manifest(run_dir, "refresh_preview.json" if args.dry_run else "refresh_run.json", run)
            print("Refresh %s for %d account(s)." % ("previewed" if args.dry_run else "started", len(ids)))
            run_id = run.get("_id") or run.get("id")
            if args.wait and not args.dry_run and run_id:
                done = wait_for(api, run_id, args.wait)
                write_manifest(run_dir, "refresh_run.json", done)
                print("Refresh status: %s" % done.get("status"))
        except Exception as exc:  # noqa: BLE001
            failed.append("refresh")
            print("Refresh FAILED: %s" % exc)
    print("Loaded %d, failed %d." % (len(loaded_ids), len(failed)))
    return 2 if failed else 0


def cmd_rollback(args, api: Api) -> int:
    run_dir = Path(args.run_dir)
    manifest = json.loads((run_dir / "load_manifest.json").read_text(encoding="utf-8"))
    wanted = set(args.accounts or [])
    restored, failed = [], []
    for entry in manifest:
        slug = entry["account_slug"]
        if wanted and slug not in wanted:
            continue
        if entry.get("result") != "loaded":
            continue
        try:
            backup = run_dir / entry.get("backup", "")
            if not entry.get("backup") or not backup.exists():
                raise RuntimeError("no backup recorded for this account")
            if args.dry_run:
                print("  %-45s dry run: would restore %s" % (slug, backup))
                continue
            upload(api, entry["account_id"], backup, entry["new_file_id"])
            restored.append(entry["account_id"])
            print("  %-45s restored" % slug, flush=True)
        except Exception as exc:  # noqa: BLE001
            failed.append(slug)
            print("  %-45s FAILED: %s" % (slug, exc), flush=True)
    if restored and not args.no_refresh:
        refresh(api, restored, "Live Signals rollback of %s" % run_dir.name, False)
        print("Refresh started for %d restored account(s)." % len(restored))
    return 2 if failed else 0


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("command", choices=["load", "rollback"])
    ap.add_argument("run_dir", help="a fetch_news.py run folder")
    ap.add_argument("--accounts", nargs="+", help="only these account slugs")
    ap.add_argument("--accounts-file", default=os.environ.get(
        "LIVE_SIGNALS_ACCOUNTS_FILE", str(REPO / "220 account split csv" / "_ACCOUNTS.csv")))
    ap.add_argument("--previous-run", default="", help="last month's run folder (the backup source)")
    ap.add_argument("--dry-run", action="store_true", help="change nothing: report what would happen")
    ap.add_argument("--no-refresh", action="store_true", help="upload only, do not start the refresh")
    ap.add_argument("--wait", type=int, default=0, help="minutes to wait for the refresh to finish")
    ap.add_argument("--allow-multiple", action="store_true",
                    help="replace the newest when an account has several active google_news files")
    args = ap.parse_args()

    base, email, password = (os.environ.get(k, "") for k in ("HP_API_BASE", "HP_SERVICE_EMAIL", "HP_SERVICE_PASSWORD"))
    if not (base and email and password):
        raise SystemExit("Set HP_API_BASE, HP_SERVICE_EMAIL and HP_SERVICE_PASSWORD in the environment.")
    api = Api(base, email, password)
    sys.exit(cmd_load(args, api) if args.command == "load" else cmd_rollback(args, api))


if __name__ == "__main__":
    main()
