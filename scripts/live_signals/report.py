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


def run_failed(report: list[dict], manifest: list[dict]) -> list[str]:
    failed = [r["account_slug"] for r in report if str(r.get("error_samples", "")).startswith("FAILED")]
    failed += [m["account_slug"] for m in manifest if str(m.get("result", "")).startswith("FAILED")]
    return sorted(set(failed))


def internal_report(run_dir: Path) -> tuple[str, bool]:
    report = load_json(run_dir / "run_report.json", [])
    manifest = {m["account_slug"]: m for m in load_json(run_dir / "load_manifest.json", [])}
    refresh = load_json(run_dir / "refresh_run.json", {})
    failed = run_failed(report, list(manifest.values()))
    total = sum(float(r.get("total_usd") or 0) for r in report)
    lines = [
        "Live Signals monthly refresh - %s" % run_dir.name,
        "",
        "Accounts: %d   failed: %d   capped: %d   news rows: %d   measured cost: USD %.2f" % (
            len(report), len(failed), sum(1 for r in report if r.get("capped") == "yes"),
            sum(int(r.get("rows_written") or 0) for r in report), total),
        "Dashboard refresh: %s" % (refresh.get("status") or "not started"),
        "",
    ]
    if failed:
        lines += ["FAILED: " + ", ".join(failed), ""]
    lines.append("%-45s %5s %5s %7s %6s  %-14s %s" % ("account", "rows", "new", "USD", "capped", "load", "empty topic groups / errors"))
    for r in report:
        m = manifest.get(r["account_slug"], {})
        lines.append("%-45s %5s %5s %7s %6s  %-14s %s" % (
            r["account_slug"][:45], r.get("rows_written", "-"), r.get("kept_new", "-"),
            r.get("total_usd", "-"), r.get("capped", "-"), str(m.get("result", "not loaded"))[:14],
            (r.get("topic_groups_still_empty") or "") + ("  ERR: " + r["error_samples"][:160] if r.get("error_samples") else "")))
    return "\n".join(lines), bool(failed)


def client_summary(run_dir: Path, per_account: int = 3) -> str:
    report = load_json(run_dir / "run_report.json", [])
    manifest = {m["account_slug"]: m for m in load_json(run_dir / "load_manifest.json", [])}
    blocks, refreshed, new_total = [], 0, 0
    for r in report:
        slug = r["account_slug"]
        if manifest and manifest.get(slug, {}).get("result") != "loaded":
            continue  # only what actually reached the dashboard
        rows = read_rows(run_dir / slug / "google_news.csv")
        if not rows:
            continue
        refreshed += 1
        new = [x for x in rows if x.get("found_by") != "previous_run"]
        new_total += len(new)
        rank = {t: i for i, t in enumerate(NOTABLE_TYPES)}
        # Most recent first among the confident ones; the type breaks ties.
        notable = sorted(new, key=lambda x: (x.get("relevance_confidence") != "High",
                                             "".join(chr(255 - ord(c)) for c in x.get("event_date", "")),
                                             rank.get(x.get("event_type"), 99)))[:per_account]
        if notable:
            items = "".join('<li>%s - <a href="%s">%s</a></li>' % (
                html.escape(x["event_date"]), html.escape(x["event_url"]), html.escape(x["event_headline"]))
                for x in notable)
            blocks.append("<h3>%s</h3><p>%d new signal(s)</p><ul>%s</ul>" % (
                html.escape(r.get("account_name") or slug), len(new), items))
    return ("<html><body style=\"font-family:Arial,sans-serif\">"
            "<h2>HP 220 Live Signals - monthly update</h2>"
            "<p>Accounts refreshed: <b>%d</b><br>New signals added: <b>%d</b></p>"
            "<p>Notable signals by account:</p>%s</body></html>") % (refreshed, new_total, "".join(blocks))


def send(subject: str, text: str) -> str:
    to = [a.strip() for a in os.environ.get("LIVE_SIGNALS_REPORT_TO", "").split(",") if a.strip()]
    host = os.environ.get("SMTP_HOST", "")
    if host and to:
        msg = EmailMessage()
        msg["Subject"], msg["From"], msg["To"] = subject, os.environ.get("SMTP_FROM") or os.environ.get("SMTP_USER", ""), ", ".join(to)
        msg.set_content(text)
        with smtplib.SMTP(host, int(os.environ.get("SMTP_PORT", "587")), timeout=60) as s:
            s.starttls()
            if os.environ.get("SMTP_USER"):
                s.login(os.environ["SMTP_USER"], os.environ.get("SMTP_PASSWORD", ""))
            s.send_message(msg)
        return "emailed to %d recipient(s)" % len(to)
    hook = os.environ.get("LIVE_SIGNALS_WEBHOOK_URL", "")
    if hook:
        r = requests.post(hook, json={"text": "*%s*\n```%s```" % (subject, text[:3500])}, timeout=60)
        return "webhook HTTP %s" % r.status_code
    return "not sent: no SMTP_HOST/LIVE_SIGNALS_REPORT_TO or LIVE_SIGNALS_WEBHOOK_URL configured"


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("run_dir")
    ap.add_argument("--send", action="store_true", help="send the internal report / alert")
    ap.add_argument("--subject-note", default="", help="e.g. 'fetch failed' from the monthly job")
    args = ap.parse_args()
    run_dir = Path(args.run_dir)
    text, failed = internal_report(run_dir)
    failed = failed or bool(args.subject_note)
    (run_dir / "internal_report.txt").write_text(text, encoding="utf-8")
    (run_dir / "client_summary.html").write_text(client_summary(run_dir), encoding="utf-8")
    print(text)
    if args.send:
        subject = "%sHP220 Live Signals refresh %s%s" % ("FAILED - " if failed else "", run_dir.name,
                                                        (" - " + args.subject_note) if args.subject_note else "")
        print(send(subject, text))
    sys.exit(2 if failed else 0)


if __name__ == "__main__":
    main()
