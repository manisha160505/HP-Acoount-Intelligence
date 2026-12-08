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


def _report_facts(run_dir: Path, dry_run: bool, load_exit: int | None) -> dict:
    """Everything the internal report says, once, for the text and the HTML
    versions of it."""
    report = load_json(run_dir / "run_report.json", [])
    manifest = {m["account_slug"]: m for m in manifest_of(run_dir, dry_run)}
    refresh = load_json(run_dir / ("refresh_preview.json" if dry_run else "refresh_run.json"), {})
    failed = run_failed(report, list(manifest.values()))
    # To check by hand, not failures: a file someone else added stayed live
    # next to ours; the size check was overridden with --force.
    return {
        "run": run_dir.name, "dry_run": dry_run, "report": report, "manifest": manifest,
        "failed": failed,
        "incomplete": [s for s in fetch_incomplete(report) if s not in failed],
        "problems": load_problems(run_dir, dry_run, load_exit),
        "others": ["%s (%s)" % (m["account_slug"], ", ".join(m["other_live_files"]))
                   for m in manifest.values() if m.get("other_live_files")],
        "forced": [m["account_slug"] for m in manifest.values() if m.get("forced")],
        "total": sum(float(r.get("total_usd") or 0) for r in report),
        "stopped_early": sum(1 for r in report if r.get("searching_stopped_early") == "yes"),
        "skipped_at_cap": sum(int(r.get("searches_skipped_at_cap") or 0) for r in report),
        "capped": sum(1 for r in report if r.get("capped") == "yes"),
        "rows": sum(int(r.get("rows_written") or 0) for r in report),
        "new": sum(int(r.get("kept_new") or 0) for r in report),
        "refresh_status": refresh.get("status") or ("previewed" if dry_run and refresh else "not started"),
        "refresh_usage": refresh_usage_line(refresh, dry_run),
    }


def _alerts(f: dict) -> list[tuple[str, str]]:
    """(heading, detail) for everything that needs a look, most serious first."""
    out = []
    if f["problems"]:
        out.append(("PROBLEMS", "; ".join(f["problems"])))
    if f["failed"]:
        out.append(("FAILED", ", ".join(f["failed"])))
    if f["incomplete"]:
        out.append(("INCOMPLETE FETCH (0 new, searches failed or capped; last month's rows were kept)",
                    ", ".join(f["incomplete"])))
    if f["others"]:
        out.append(("CHECK BY HAND - another google_news file is live next to this run's", "; ".join(f["others"])))
    if f["forced"]:
        out.append(("SIZE CHECK OVERRIDDEN (--force) for",
                    ", ".join(f["forced"]) + " - remove --force from LIVE_SIGNALS_LOAD_ARGS once checked"))
    return out


def internal_report(run_dir: Path, dry_run: bool = False, load_exit: int | None = None) -> tuple[str, bool]:
    f = _report_facts(run_dir, dry_run, load_exit)
    lines = [
        "Live Signals monthly refresh - %s" % f["run"],
        "",
        "Searching stopped early (60%% of the cap): %d accounts; searches skipped at the cap: %d" % (
            f["stopped_early"], f["skipped_at_cap"]),
        "Accounts: %d   failed: %d   capped: %d   news rows: %d   measured cost: USD %.2f" % (
            len(f["report"]), len(f["failed"]), f["capped"], f["rows"], f["total"]),
        "Dashboard refresh: %s" % f["refresh_status"],
        f["refresh_usage"],
        "",
    ]
    if dry_run:
        lines += ["DRY RUN: nothing was uploaded or refreshed.", ""]
    for head, detail in _alerts(f):
        lines += ["%s: %s" % (head, detail), ""]
    lines.append("%-45s %5s %5s %7s %6s  %-14s %-16s %s" % ("account", "rows", "new", "USD", "capped", "load",
                                                            "history from", "empty topic groups / errors"))
    for r in f["report"]:
        m = f["manifest"].get(r["account_slug"], {})
        lines.append("%-45s %5s %5s %7s %6s  %-14s %-16s %s" % (
            r["account_slug"][:45], r.get("rows_written", "-"), r.get("kept_new", "-"),
            r.get("total_usd", "-"), r.get("capped", "-"), str(m.get("result", "not loaded"))[:14],
            str(r.get("history_from", "-"))[:16],
            (r.get("topic_groups_still_empty") or "") + ("  ERR: " + r["error_samples"][:160] if r.get("error_samples") else "")))
    return "\n".join(lines), bool(f["failed"] or f["problems"] or f["incomplete"])


def _topics(value: str) -> str:
    """"corporate_finance, hp_print_collab" -> "Corporate finance, HP print & collaboration"."""
    names = {"hp_print_collab": "HP print & collaboration", "m_and_a": "M&A"}
    out = []
    for t in (value or "").split(","):
        t = t.strip()
        if t:
            out.append(names.get(t) or (t.replace("_", " ").capitalize().replace("Hp ", "HP ")))
    return ", ".join(out) or "-"


def _usd(value) -> str:
    try:
        return "%.2f" % float(value)
    except (TypeError, ValueError):
        return "-"


# One style block instead of a style on every cell: 220 rows of inline styles
# went past the ~100 KB at which Gmail clips a message (review).
_CSS = ("body{font-family:Arial,Helvetica,sans-serif;font-size:14px;color:#111827}"
        "h2{margin:0 0 4px}h3{margin:20px 0 6px}"
        ".m{color:#6b7280}.b{padding:10px 14px;border-radius:6px;color:#fff;font-weight:bold}"
        "table{border-collapse:collapse}td,th{padding:5px 9px;border-bottom:1px solid #e5e7eb;"
        "text-align:left;vertical-align:top}th{background:#f3f4f6}.a{font-size:13px}"
        ".n{text-align:right}.x{color:#b91c1c;font-weight:bold}.f{color:#6b7280;font-size:12px}")


def internal_report_html(run_dir: Path, dry_run: bool = False, load_exit: int | None = None,
                         failed: bool | None = None, note: str = "") -> str:
    """The same report as an HTML email: a status line, the totals, what needs
    a look, and one table row per account. Mail apps show plain text in a
    proportional font, so the text version's columns do not line up there.
    `failed` and `note` are the run's final verdict and the monthly job's
    subject note (a broken fetch has no manifest or load exit to go on)."""
    f = _report_facts(run_dir, dry_run, load_exit)
    e = html.escape
    alerts = _alerts(f)
    if note:
        alerts.insert(0, ("RUN", note))
    bad = bool(f["failed"] or f["problems"] or f["incomplete"] or note or failed
               or load_exit not in (None, 0))
    all_loaded = bool(f["report"]) and all(
        str(f["manifest"].get(r["account_slug"], {}).get("result")) in LOADED for r in f["report"])
    if bad:
        colour, status = "#b91c1c", ("Dry run: " if dry_run else "") + "needs attention, see below"
    elif dry_run:
        colour, status = "#1d4ed8", "Dry run: nothing was uploaded or refreshed"
    elif not all_loaded:
        colour, status = "#b91c1c", "Not every account was loaded: see the Load column"
    elif alerts:
        colour, status = "#b45309", "Finished, with items to check by hand"
    else:
        colour, status = "#15803d", "All good: every account fetched and loaded"
    summary = [
        ("Accounts", "%d" % len(f["report"])),
        ("Failed", "%d" % len(f["failed"])),
        ("Reached the cost cap", "%d" % f["capped"]),
        ("News rows in the file (12 months)", "%d" % f["rows"]),
        ("New items found this run", "%d" % f["new"]),
        ("Measured cost", "USD %.2f" % f["total"]),
        ("Dashboard refresh", f["refresh_status"]),
        ("Dashboard refresh usage", f["refresh_usage"].split(": ", 1)[-1]),
        ("Searching stopped early (60% of cap)", "%d account(s)" % f["stopped_early"]),
        ("Searches skipped at the cap", "%d" % f["skipped_at_cap"]),
    ]
    rows_html = "".join('<tr><td class="m">%s</td><td><b>%s</b></td></tr>' % (e(k), e(v)) for k, v in summary)
    alerts_html = ""
    if alerts:
        alerts_html = ("<h3>Needs a look</h3><ul>%s</ul>"
                       % "".join("<li><b>%s</b>: %s</li>" % (e(h), e(d)) for h, d in alerts))
    head = ["Account", "Rows", "New", "Cost (USD)", "Capped", "Load", "History from",
            "Topics with no news (12 months)", "Errors"]
    th = "".join("<th%s>%s</th>" % (' class="n"' if i in (1, 2, 3) else "", h) for i, h in enumerate(head))
    body = []
    for r in f["report"]:
        m = f["manifest"].get(r["account_slug"], {})
        load = str(m.get("result", "not loaded"))
        cells = [r.get("account_name") or r["account_slug"], r.get("rows_written", "-"), r.get("kept_new", "-"),
                 _usd(r.get("total_usd")), r.get("capped", "-"), load, r.get("history_from", "-"),
                 _topics(r.get("topic_groups_still_empty") or ""), (r.get("error_samples") or "")[:160] or "-"]
        tds = []
        for i, v in enumerate(cells):
            cls = ' class="n"' if i in (1, 2, 3) else (' class="x"' if i == 5 and load not in LOADED else "")
            tds.append("<td%s>%s</td>" % (cls, e(str(v))))
        body.append("<tr>%s</tr>" % "".join(tds))
    return (
        "<html><head><style>%s</style></head><body>"
        "<h2>HP 220 Live Signals - monthly refresh</h2>"
        '<div class="m" style="margin-bottom:12px">Run %s</div>'
        '<div class="b" style="background:%s">%s</div>'
        "<h3>Summary</h3><table>%s</table>%s"
        '<h3>Accounts</h3><table class="a"><tr>%s</tr>%s</table>'
        '<p class="f">Cost uses list prices. "Topics with no news" are topic groups with no news in the '
        "account's 12-month file, even after this run's fallback search.</p>"
        "</body></html>") % (_CSS, e(f["run"]), colour, e(status), rows_html, alerts_html, th, "".join(body))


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


def send(subject: str, text: str, html_body: str = "") -> str:
    to = [a.strip() for a in os.environ.get("LIVE_SIGNALS_REPORT_TO", "").split(",") if a.strip()]
    host = os.environ.get("SMTP_HOST", "")
    if host and to:
        msg = EmailMessage()
        msg["Subject"], msg["From"], msg["To"] = subject, os.environ.get("SMTP_FROM") or os.environ.get("SMTP_USER", ""), ", ".join(to)
        msg.set_content(text)
        if html_body:
            # Shown by mail apps that read HTML; the text stays for the rest.
            msg.add_alternative(html_body, subtype="html")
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
    # The HTML is a nicer view of the same report: if it cannot be built, the
    # text still goes out on its own (review).
    try:
        page = internal_report_html(run_dir, args.dry_run, args.load_exit, failed, args.subject_note)
        (run_dir / "internal_report.html").write_text(page, encoding="utf-8")
    except Exception as exc:  # noqa: BLE001 - never lose the report over its HTML
        print("HTML report not built (%s); sending text only" % type(exc).__name__, file=sys.stderr)
        page = ""
    if not args.dry_run:
        (run_dir / "client_summary.html").write_text(client_summary(run_dir), encoding="utf-8")
    print(text)
    not_sent = False
    if args.send:
        subject = "%s%sHP220 Live Signals refresh %s%s" % (
            "DRY RUN - " if args.dry_run else "", "FAILED - " if failed else "", run_dir.name,
            (" - " + args.subject_note) if args.subject_note else "")
        sent = send(subject, text, page)
        print(sent)
        not_sent = sent.startswith(SEND_FAILED)
    sys.exit(2 if failed else EXIT_NOT_SENT if not_sent else 0)


if __name__ == "__main__":
    main()
