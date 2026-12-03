#!/usr/bin/env python3
"""Run report, failure alert and the client's monthly summary for a Live
Signals run.

    python scripts/live_signals/report.py live_signals_runs/run_X [--send]

Writes into the run folder:
    internal_report.txt   per account: rows, new, cost, capped, empty topics,
                          load result, errors - for the team
    client_summary.html   accounts refreshed, new signals added, notable
                          signals - for the client. No costs, errors or
                          internal details.

With --send, the internal report goes to LIVE_SIGNALS_REPORT_TO (comma
separated), marked FAILED in the subject when any account or the load failed.
Delivery is whichever is configured on the server, from the environment only:

    SMTP_HOST, SMTP_PORT (587), SMTP_USER, SMTP_PASSWORD, SMTP_FROM
    LIVE_SIGNALS_WEBHOOK_URL     a Slack / Teams incoming webhook

The client summary is not sent automatically: it is written for the team to
forward (decided 1 Dec 2026: the client gets a summary only).
"""
from __future__ import annotations

import argparse
import csv
import hashlib
import html
import json
import os
import smtplib
import sys
from email.message import EmailMessage
from pathlib import Path

import requests

# Event types worth calling out to the client first, most telling first.
NOTABLE_TYPES = ["m&a", "funding", "expansion", "procurement", "vendor_change", "leadership",
                 "product", "launch", "partnership", "hiring", "security", "earnings"]


def load_json(path: Path, default):
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else default


def read_rows(path: Path) -> list[dict]:
    if not path.exists():
        return []
    with path.open(encoding="utf-8-sig") as fh:
        return list(csv.DictReader(fh))


LOADED = ("loaded", "already loaded")


def manifest_of(run_dir: Path, dry_run: bool) -> list[dict]:
    name = "load_manifest.dryrun.json" if dry_run else "load_manifest.json"
    return load_json(run_dir / name, [])


def run_failed(report: list[dict], manifest: list[dict]) -> list[str]:
    failed = [r["account_slug"] for r in report if str(r.get("error_samples", "")).startswith("FAILED")]
    failed += [m["account_slug"] for m in manifest
               if str(m.get("result", "")).startswith("FAILED") or m.get("error")]
    return sorted(set(failed))


def fetch_incomplete(report: list[dict]) -> list[str]:
    """Accounts whose fetch found nothing new while searches failed or the
    cap was reached (fourth review, must-fix 1). Their file still loads -
    last month's rows carry over - so neither the fetch nor the load fails,
    and the month looked done. The rule is fetch_news.finished_report's."""
    out = []
    for r in report:
        trouble = int(r.get("errors") or 0) > 0 or int(r.get("searches_skipped_at_cap") or 0) > 0 \
            or r.get("capped") == "yes" or r.get("searching_stopped_early") == "yes"
        if int(r.get("kept_new") or 0) == 0 and trouble:
            out.append(r["account_slug"])
    return out


def load_problems(run_dir: Path, dry_run: bool, load_exit: int | None) -> list[str]:
    """H8: what says the load or the refresh did not work, beyond accounts."""
    problems = []
    if load_exit not in (None, 0, 2):
        problems.append("load exited %s" % load_exit)
    if not dry_run and load_exit is not None and not (run_dir / "load_manifest.json").exists():
        problems.append("no load manifest: nothing was loaded")
    if not dry_run and (run_dir / "load_manifest.json").exists():
        refresh = load_json(run_dir / "refresh_run.json", {})
        status = str(refresh.get("status") or "not started").upper()
        if status not in ("SUCCEEDED", "NOTHING_TO_DO"):
            problems.append("dashboard refresh %s" % status)
        cannot = refresh.get("cannot_run_sections") or []
        if cannot:
            problems.append("%d dashboard section(s) could not run: %s" % (len(cannot), ", ".join(cannot[:8])))
    return problems


def refresh_usage_line(refresh: dict, dry_run: bool) -> str:
    """What the dashboard refresh used (third review: its cost was not in
    the report). Model calls and tokens as the platform counts them; for a
    dry run, how many sections the refresh would run."""
    if dry_run:
        totals = refresh.get("totals") or {}
        runs = sum(len(a.get("run") or []) for a in refresh.get("planned") or []) or totals.get("run")
        return "Dashboard refresh (preview): %s section(s) would run" % (runs if runs is not None else "?")
    usage = refresh.get("usage") or {}
    if not usage:
        return "Dashboard refresh usage: not reported yet"
    return "Dashboard refresh usage: %s model calls, %s tokens" % (usage.get("model_calls", 0), usage.get("tokens", 0))


def internal_report(run_dir: Path, dry_run: bool = False, load_exit: int | None = None) -> tuple[str, bool]:
    report = load_json(run_dir / "run_report.json", [])
    manifest = {m["account_slug"]: m for m in manifest_of(run_dir, dry_run)}
    refresh = load_json(run_dir / ("refresh_preview.json" if dry_run else "refresh_run.json"), {})
    failed = run_failed(report, list(manifest.values()))
    incomplete = [s for s in fetch_incomplete(report) if s not in failed]
    problems = load_problems(run_dir, dry_run, load_exit)
    # To check by hand, not failures: a file someone else added stayed live
    # next to ours; the size check was overridden with --force.
    others = ["%s (%s)" % (m["account_slug"], ", ".join(m["other_live_files"]))
              for m in manifest.values() if m.get("other_live_files")]
    forced = [m["account_slug"] for m in manifest.values() if m.get("forced")]
    total = sum(float(r.get("total_usd") or 0) for r in report)
    lines = [
        "Live Signals monthly refresh - %s" % run_dir.name,
        "",
        "Searching stopped early (60%% of the cap): %d accounts; searches skipped at the cap: %d" % (
            sum(1 for r in report if r.get("searching_stopped_early") == "yes"),
            sum(int(r.get("searches_skipped_at_cap") or 0) for r in report)),
        "Accounts: %d   failed: %d   capped: %d   news rows: %d   measured cost: USD %.2f" % (
            len(report), len(failed), sum(1 for r in report if r.get("capped") == "yes"),
            sum(int(r.get("rows_written") or 0) for r in report), total),
        "Dashboard refresh: %s" % (refresh.get("status") or ("previewed" if dry_run and refresh else "not started")),
        refresh_usage_line(refresh, dry_run),
        "",
    ]
    if dry_run:
        lines += ["DRY RUN: nothing was uploaded or refreshed.", ""]
    if problems:
        lines += ["PROBLEMS: " + "; ".join(problems), ""]
    if failed:
        lines += ["FAILED: " + ", ".join(failed), ""]
    if incomplete:
        lines += ["INCOMPLETE FETCH (0 new, searches failed or capped; last month's rows were kept): "
                  + ", ".join(incomplete), ""]
    if others:
        lines += ["CHECK BY HAND - another google_news file is live next to this run's: " + "; ".join(others), ""]
    if forced:
        lines += ["SIZE CHECK OVERRIDDEN (--force) for: " + ", ".join(forced)
                  + " - remove --force from LIVE_SIGNALS_LOAD_ARGS once checked", ""]
    lines.append("%-45s %5s %5s %7s %6s  %-14s %-16s %s" % ("account", "rows", "new", "USD", "capped", "load",
                                                            "history from", "empty topic groups / errors"))
    for r in report:
        m = manifest.get(r["account_slug"], {})
        lines.append("%-45s %5s %5s %7s %6s  %-14s %-16s %s" % (
            r["account_slug"][:45], r.get("rows_written", "-"), r.get("kept_new", "-"),
            r.get("total_usd", "-"), r.get("capped", "-"), str(m.get("result", "not loaded"))[:14],
            str(r.get("history_from", "-"))[:16],
            (r.get("topic_groups_still_empty") or "") + ("  ERR: " + r["error_samples"][:160] if r.get("error_samples") else "")))
    return "\n".join(lines), bool(failed or problems or incomplete)


def _safe_url(url: str) -> str:
    """Only web links reach the client's page (no javascript: or data: URLs)."""
    url = (url or "").strip()
    return url if url.lower().startswith(("https://", "http://")) else ""


def client_summary(run_dir: Path, per_account: int = 3) -> str:
    report = load_json(run_dir / "run_report.json", [])
    # Only what actually reached the dashboard: no manifest, nothing loaded (H8).
    manifest = {m["account_slug"]: m for m in load_json(run_dir / "load_manifest.json", [])}
    blocks, refreshed, new_total = [], 0, 0
    for r in report:
        slug = r["account_slug"]
        entry = manifest.get(slug, {})
        if entry.get("result") not in LOADED or entry.get("rolled_back_at") or entry.get("error"):
            continue
        path = run_dir / slug / "google_news.csv"
        # Only the file that is live: a re-fetched file whose load failed is
        # not what the dashboard shows.
        if entry.get("new_sha256") and path.exists() \
                and hashlib.sha256(path.read_bytes()).hexdigest() != entry["new_sha256"]:
            continue
        rows = read_rows(path)
        if not rows:
            continue
        refreshed += 1
        new = [x for x in rows if x.get("found_by") != "previous_run" and _safe_url(x.get("event_url"))]
        new_total += len(new)
        rank = {t: i for i, t in enumerate(NOTABLE_TYPES)}
        # Most recent first among the confident ones (undated last); the type breaks ties.
        notable = sorted(new, key=lambda x: (x.get("relevance_confidence") != "High",
                                             not x.get("event_date"),
                                             "".join(chr(255 - ord(c)) for c in x.get("event_date", "")),
                                             rank.get(x.get("event_type"), 99)))[:per_account]
        if notable:
            items = "".join('<li>%s - <a href="%s">%s</a></li>' % (
                html.escape(x["event_date"]), html.escape(_safe_url(x["event_url"]), quote=True), html.escape(x["event_headline"]))
                for x in notable)
            blocks.append("<h3>%s</h3><p>%d new signal(s)</p><ul>%s</ul>" % (
                html.escape(r.get("account_name") or slug), len(new), items))
    return ("<html><body style=\"font-family:Arial,sans-serif\">"
            "<h2>HP 220 Live Signals - monthly update</h2>"
            "<p>Accounts refreshed: <b>%d</b><br>New signals added: <b>%d</b></p>"
            "<p>Notable signals by account:</p>%s</body></html>") % (refreshed, new_total, "".join(blocks))


# How send() starts when the report was meant to go out and did not.
SEND_FAILED = ("email failed", "webhook failed")
# The run is fine, its report did not go out: the job fails (the host sends
# its alert) but the month is closed. 2 = the run itself failed.
EXIT_NOT_SENT = 3


def send(subject: str, text: str) -> str:
    to = [a.strip() for a in os.environ.get("LIVE_SIGNALS_REPORT_TO", "").split(",") if a.strip()]
    host = os.environ.get("SMTP_HOST", "")
    if host and to:
        msg = EmailMessage()
        msg["Subject"], msg["From"], msg["To"] = subject, os.environ.get("SMTP_FROM") or os.environ.get("SMTP_USER", ""), ", ".join(to)
        msg.set_content(text)
        try:
            with smtplib.SMTP(host, int(os.environ.get("SMTP_PORT", "587")), timeout=60) as s:
                s.starttls()
                if os.environ.get("SMTP_USER"):
                    s.login(os.environ["SMTP_USER"], os.environ.get("SMTP_PASSWORD", ""))
                s.send_message(msg)
        except (OSError, ValueError, smtplib.SMTPException) as exc:
            return "email failed: %s" % type(exc).__name__
        return "emailed to %d recipient(s)" % len(to)
    hook = os.environ.get("LIVE_SIGNALS_WEBHOOK_URL", "")
    if hook:
        try:
            r = requests.post(hook, json={"text": "*%s*\n```%s```" % (subject, text[:3500])}, timeout=60)
        except requests.RequestException as exc:
            # The exception text carries the URL, which is a secret (fourth review).
            return "webhook failed: %s" % type(exc).__name__
        if not r.ok:
            return "webhook failed: HTTP %s" % r.status_code
        return "webhook HTTP %s" % r.status_code
    return "not sent: no SMTP_HOST/LIVE_SIGNALS_REPORT_TO or LIVE_SIGNALS_WEBHOOK_URL configured"


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("run_dir")
    ap.add_argument("--send", action="store_true", help="send the internal report / alert")
    ap.add_argument("--subject-note", default="", help="e.g. 'fetch failed' from the monthly job")
    ap.add_argument("--load-exit", type=int, default=None,
                    help="load_news.py's exit code, from the monthly job: anything but 0 is reported")
    ap.add_argument("--dry-run", action="store_true", help="the run was a dry run: say so, expect no load")
    args = ap.parse_args()
    run_dir = Path(args.run_dir)
    text, failed = internal_report(run_dir, args.dry_run, args.load_exit)
    failed = failed or bool(args.subject_note) or args.load_exit not in (None, 0)
    (run_dir / "internal_report.txt").write_text(text, encoding="utf-8")
    if not args.dry_run:
        (run_dir / "client_summary.html").write_text(client_summary(run_dir), encoding="utf-8")
    print(text)
    not_sent = False
    if args.send:
        subject = "%s%sHP220 Live Signals refresh %s%s" % (
            "DRY RUN - " if args.dry_run else "", "FAILED - " if failed else "", run_dir.name,
            (" - " + args.subject_note) if args.subject_note else "")
        sent = send(subject, text)
        print(sent)
        not_sent = sent.startswith(SEND_FAILED)
    sys.exit(2 if failed else EXIT_NOT_SENT if not_sent else 0)


if __name__ == "__main__":
    main()
