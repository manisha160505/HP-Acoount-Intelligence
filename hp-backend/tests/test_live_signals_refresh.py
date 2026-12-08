"""The monthly Live Signals refresh (scripts/live_signals): the rules from the
1 Dec 2026 review that do not need a network call.

Run: python -m pytest tests/test_live_signals_refresh.py -v
"""

import importlib.util
import json
import os
import sys

import pytest

HERE = os.path.dirname(__file__)
SCRIPTS = os.path.join(HERE, "..", "..", "scripts", "live_signals")
sys.path.insert(0, os.path.join(HERE, "..", "src"))
sys.path.insert(0, SCRIPTS)


def _load(name):
    spec = importlib.util.spec_from_file_location(name, os.path.join(SCRIPTS, name + ".py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


fetch = _load("fetch_news")
load = _load("load_news")

from app.services.extractors.recent_news_signals import GOOGLE_NEWS_TYPE_MAP


def test_every_topic_has_a_type_the_dashboard_maps_on_purpose():
    # F3: no topic may reach the dashboard as "other" (shown as Strategic by default).
    assert set(fetch.TOPIC_EVENT_TYPE) == set(fetch.PERIPHERAL_AREAS)
    assert "other" not in fetch.TOPIC_EVENT_TYPE.values()
    assert all(t in GOOGLE_NEWS_TYPE_MAP for t in fetch.TOPIC_EVENT_TYPE.values())


def test_dates_are_utc_calendar_dates():
    # F7: the same moment gives the same date whatever zone the source used.
    assert fetch.iso_date("Sun, 30 Nov 2026 23:30:00 -0500") == "2026-12-01"
    assert fetch.iso_date("2026-11-30T23:30:00+09:00") == "2026-11-30"
    assert fetch.iso_date("Mon, 01 Dec 2026 02:00:00 GMT") == "2026-12-01"
    assert fetch.iso_date("") == ""


def test_search_metadata_dated_today_is_not_trusted_alone():
    # F1: a crawl date is not a news date; Google News dates come from the publisher.
    assert fetch.metadata_date_suspect({"found_by": "exa", "published": "2026-12-01"}, "2026-12-01")
    assert fetch.metadata_date_suspect({"found_by": "exa", "published": ""}, "2026-12-01")
    assert not fetch.metadata_date_suspect({"found_by": "exa", "published": "2026-10-01"}, "2026-12-01")
    assert not fetch.metadata_date_suspect({"found_by": "google_news_rss", "published": "2026-12-01"}, "2026-12-01")


def test_final_dedupe_keeps_one_row_per_link_and_headline():
    # F2: the same link (any scheme, www, tracking or trailing slash) or the same
    # headline is one row; the other links are kept as supporting links.
    rows = [{"url": "https://a.com/x?utm_source=feed", "headline": "ANZ opens a branch", "supporting_urls": "",
             "event_date": "2026-11-02"},
            {"url": "http://www.a.com/x/", "headline": "Different words", "supporting_urls": "",
             "event_date": "2026-11-02"},
            {"url": "https://b.com/y", "headline": "anz opens a branch", "supporting_urls": "https://c.com/z",
             "event_date": "2026-11-03"}]
    out = fetch.final_dedupe(rows)
    assert len(out) == 1
    assert set(out[0]["supporting_urls"].split(" | ")) == {"https://b.com/y", "https://c.com/z"}


def test_the_same_headline_months_apart_is_two_events():
    # PR review: "Mazda reports quarterly results" for Q1 and for Q2.
    rows = [{"url": "https://a.com/q1", "headline": "Mazda reports quarterly results", "event_date": "2026-05-10"},
            {"url": "https://a.com/q2", "headline": "Mazda reports quarterly results", "event_date": "2026-08-07"}]
    assert len(fetch.final_dedupe(rows)) == 2


def test_articles_told_apart_by_query_are_not_merged():
    assert fetch.norm_url("https://thelec.net/news/articleView.html?idxno=1") != \
        fetch.norm_url("https://thelec.net/news/articleView.html?idxno=2")


def test_evidence_must_be_in_the_article():
    # F6: whitespace and typographic quotes may differ; the words may not.
    text = "Sydney – ANZ today announced it will open a new branch in Bendigo.\nMore."
    assert fetch.is_verbatim("ANZ today announced it will open a new branch in Bendigo.", text)
    assert not fetch.is_verbatim("ANZ will open a branch in Bendigo.", text)
    assert not fetch.is_verbatim("", text)


def test_only_page_not_found_counts_as_a_broken_link(monkeypatch):
    # F5: 405, 5xx and timeouts say nothing about the article; the row stays.
    for status, expected in ((200, "ok"), (404, "broken"), (410, "broken"), (500, "unverified"),
                             (503, "unverified"), (403, "unverified"), ("ReadTimeout", "unverified")):
        monkeypatch.setattr(fetch, "follow_redirect", lambda url, s=status: (url, s))
        assert fetch.check_link("https://example.com/a").startswith(expected), status
    assert fetch.check_link("https://news.google.com/rss/articles/x").startswith("google news link")


def test_a_file_name_is_not_a_headline():
    assert fetch.looks_like_filename("00_0779795703807.htm")
    assert not fetch.looks_like_filename("Mazda opens a plant")


def test_cost_cap_stops_further_searching():
    # F11: at the cap no more search calls are made for that account.
    meter = fetch.Meter()
    meter.cap_usd = 2.0
    assert not meter.over_cap()
    meter.add(exa_usd=2.01)
    assert meter.over_cap() and meter.capped


def test_renamed_platform_account_is_still_found():
    by_name = {"ASTRA": "id-astra", "MAZDA MOTOR CORPORATION - JP": "id-mazda"}
    assert load.find_account_id("PT_ASTRA_INTERNATIONAL_TBK", {}, by_name) == ("id-astra", "override")
    assert load.find_account_id("MAZDA_MOTOR_CORPORATION",
                                {"sales_territory_name": "MAZDA MOTOR CORPORATION - JP"}, by_name) == ("id-mazda", "territory")
    assert load.find_account_id("UNKNOWN", {"account_name": "NOPE"}, by_name) == ("", "")


def test_company_names_match_only_when_asked_and_say_so():
    # PR review: a company-level name can belong to another platform account.
    by_name = {"MAZDA MOTOR CORPORATION - JP": "id-mazda"}
    meta = {"sales_territory_name": "MAZDA JP", "account_name": "MAZDA MOTOR CORPORATION - JP"}
    assert load.find_account_id("M", meta, by_name) == ("", "")
    assert load.find_account_id("M", meta, by_name, fallback=True) == ("id-mazda", "fallback:account_name")


def test_two_slugs_on_one_platform_account_are_both_refused():
    by_name = {"ANZ": "id-1"}
    accounts = {"A": {"sales_territory_name": "ANZ"}, "B": {"sales_territory_name": "ANZ"},
                "C": {"sales_territory_name": "NONE"}}
    found = load.match_accounts(["A", "B", "C"], accounts, by_name, fallback=False)
    assert found["A"][0] == found["B"][0] == "" and "duplicate" in found["A"][1]


def test_an_answer_about_another_article_is_not_used():
    # N1: an answer numbered for one article but written about another (it
    # repeats the other's URL) is discarded and the item is asked again.
    batch = [{"url": "https://a.com/loop"}, {"url": "https://b.com/dunedin"}]
    res = {"items": [{"n": 0, "url": "https://b.com/dunedin", "headline": "wrong"},
                     {"n": 1, "url": "http://www.b.com/dunedin/", "headline": "right"}]}
    assert list(fetch._echoed(res, batch)) == [1]
    # Alone in a call there is nothing to mix up.
    assert list(fetch._echoed({"items": [{"n": 0}]}, batch[:1])) == [0]


def test_the_links_own_date_is_read_from_its_path():
    # N4: the sample's article from March 2025 given an August 2026 event date.
    assert fetch.url_date("https://www.ricos.co.jp/en/updates/mazda-ai-cae-accelerate20250318/") == ("2025-03-18", "day")
    assert fetch.url_date("https://www.anz.com.au/newsroom/new-zealand/2026/04/anz-loop/") == ("2026-04-01", "month")
    assert fetch.url_date("https://www.rnz.co.nz/news/business/1259929/anz-proposes") == ("", "")
    assert fetch.month_end("2026-02-01") == "2026-02-28"


def test_one_row_never_spans_events_weeks_apart(monkeypatch):
    # N2: a CEO named in June and a CRO named in November stay two rows,
    # whatever the model groups.
    items = [{"url": "https://a.com/ceo", "headline": "Kelleher named CEO", "event_date": "2026-06-11",
              "topic": "executive_leadership_change"},
             {"url": "https://a.com/cro", "headline": "New chief risk officer", "event_date": "2026-11-20",
              "topic": "executive_leadership_change"},
             {"url": "https://b.com/ceo", "headline": "ANZ NZ picks Kelleher", "event_date": "2026-06-12",
              "topic": "executive_leadership_change"}]
    monkeypatch.setattr(fetch, "_same_event_groups", lambda _gem, _items, ids: [list(ids)])

    class SaysYes:
        meter = fetch.Meter()

        def json(self, system, user):
            pairs = json.loads(user[user.index("["):])
            return {"pairs": [{"id": p["id"], "same_event": True} for p in pairs]}
    out = fetch.merge_events(SaysYes(), items)
    assert sorted(o["url"] for o in out) == ["https://a.com/ceo", "https://a.com/cro"]
    assert next(o for o in out if o["url"] == "https://a.com/ceo")["supporting_urls"] == "https://b.com/ceo"


def test_subsidiary_news_found_on_the_parent_reaches_the_subsidiary():
    # H5 / N3 / N7: the NZ chief risk officer found on ANZ Group is NZ's own
    # news - off the parent, onto the subsidiary - and one article reads the
    # same on every account.
    parent_acc = {"display_name": "ANZ Group", "account_slug": "P", "parent_child_role": "Parent",
                  "group_members": [("ANZ New Zealand", "Child", "NZ")]}
    child_acc = {"display_name": "ANZ New Zealand", "account_slug": "C", "parent_child_role": "Child",
                 "group_members": [("ANZ Group", "Parent", "AU")]}
    cro = {"url": "https://a.com/cro", "about_account": "ANZ New Zealand", "belongs_to": "subsidiary",
           "event_date": "2026-11-20", "topic": "executive_leadership_change", "headline": "CRO"}
    shared = {"url": "https://a.com/x", "about_account": "", "event_date": "2026-11-10",
              "topic": "technology_adoption_investment", "headline": "X"}
    group_news = {"url": "https://a.com/g", "about_account": "ANZ Group", "belongs_to": "parent_group_wide",
                  "event_date": "2026-10-01", "topic": "funding_financing", "headline": "G"}
    dropped = []
    p_kept, p_handoff = fetch.split_other_accounts(parent_acc, [cro, shared], dropped)
    assert p_kept == [shared] and p_handoff == [cro] and dropped == []
    # The subsidiary's own check kept the group news: it stays (its parent is
    # not "another account" for this rule).
    c_kept, c_handoff = fetch.split_other_accounts(
        child_acc, [group_news, {**shared, "event_date": "2026-09-30", "topic": "financial_performance"}], [])
    assert len(c_kept) == 2 and c_handoff == []
    parent = {"acc": parent_acc, "kept": p_kept, "handoff": p_handoff, "shared_in": 0}
    child = {"acc": child_acc, "kept": c_kept, "handoff": c_handoff, "shared_in": 0}
    parent["dropped"], child["dropped"] = [], []
    fetch.share_in_unit([parent, child])
    for st in (parent, child):
        fetch.settle_handoff(st)
    assert child["shared_in"] == 1
    assert parent["dropped"][0]["reason"].startswith("moved_to_other_account")
    assert next(k for k in child["kept"] if k["url"] == "https://a.com/cro")["belongs_to"] == "account"
    assert not any(k["url"] == "https://a.com/cro" for k in parent["kept"])
    same = next(k for k in child["kept"] if k["url"] == "https://a.com/x")
    assert (same["event_date"], same["topic"]) == ("2026-11-10", "technology_adoption_investment")


def test_parents_and_subsidiaries_run_together():
    accs = [{"account_slug": "C", "parent_child_group": "G", "parent_child_role": "Child"},
            {"account_slug": "S", "parent_child_group": "", "parent_child_role": ""},
            {"account_slug": "P", "parent_child_group": "G", "parent_child_role": "Parent"},
            {"account_slug": "K", "parent_child_group": "K", "parent_child_role": "Same Group - Independent Entity"}]
    units = [[a["account_slug"] for a in u] for u in fetch.units_of(accs)]
    assert units[0] == ["P", "C"] and sorted(units[1:]) == [["K"], ["S"]]


def test_social_posts_and_publisher_names():
    # N11
    assert fetch.is_social("https://www.linkedin.com/posts/anz_abc")
    assert not fetch.is_social("https://www.anz.com.au/newsroom/x")
    assert fetch.strip_publisher("Ben Kelleher named as ANZ NZ's new CEO - BusinessDesk") == \
        "Ben Kelleher named as ANZ NZ's new CEO"
    assert fetch.TOPIC_EVENT_TYPE["capex_growth_investment"] == "expansion"  # N8



# --- fourth review: a month whose searches all failed is not a success --------------

def test_a_month_where_every_search_failed_is_reported_as_failed(tmp_path):
    import report as rpt
    run = tmp_path / "run_202612"
    run.mkdir()
    reports = [{"account_slug": "ACC_%03d" % i, "rows_written": 30, "kept_new": 0, "errors": 5,
                "error_samples": "exa: HTTP 500", "total_usd": 0.1} for i in range(220)]
    (run / "run_report.json").write_text(json.dumps(reports))
    manifest = [{"account_slug": r["account_slug"], "result": "loaded"} for r in reports]
    manifest[0]["other_live_files"] = ["f9"]
    manifest[1]["forced"] = True
    (run / "load_manifest.json").write_text(json.dumps(manifest))
    (run / "refresh_run.json").write_text(json.dumps({"status": "SUCCEEDED"}))
    text, failed = rpt.internal_report(run, False, 0)
    assert failed and "INCOMPLETE FETCH" in text and "ACC_219" in text
    assert "CHECK BY HAND" in text and "ACC_000 (f9)" in text and "SIZE CHECK OVERRIDDEN" in text
    # one account with new rows and no trouble is not flagged
    assert rpt.fetch_incomplete([{"account_slug": "X", "kept_new": 4, "errors": 0}]) == []


def test_a_webhook_error_does_not_print_the_url(monkeypatch):
    import report as rpt
    import requests

    def boom(url, **_kw):
        raise requests.ConnectionError("cannot reach %s" % url)
    monkeypatch.setattr(rpt.requests, "post", boom)
    monkeypatch.delenv("SMTP_HOST", raising=False)
    monkeypatch.setenv("LIVE_SIGNALS_WEBHOOK_URL", "https://hooks.example.com/SECRET-TOKEN")
    out = rpt.send("s", "t")
    assert "SECRET" not in out and out == "webhook failed: ConnectionError"


def test_a_resume_reuses_a_fetch_that_kept_rows_despite_an_error(tmp_path, monkeypatch):
    # Its rows are paid for and it counts as finished; only a fetch that kept
    # nothing is fetched again (scenario test: ..._kept_none_is_retried).
    import argparse
    monkeypatch.setattr(fetch, "Gemini", lambda _meter: object())   # no API key in CI
    acc = {"account_slug": "A", "search_name": "A"}
    (tmp_path / "A").mkdir()
    (tmp_path / "A" / fetch.FETCHED).write_text(json.dumps({"kept": [{"url": "u"}], "errors": ["exa: HTTP 500"]}))
    assert fetch.load_fetched(acc, argparse.Namespace(cap_usd=2.0), tmp_path) is not None


def test_a_report_that_could_not_be_sent_fails_the_job_but_not_the_run(tmp_path, monkeypatch):
    import smtplib

    import report as rpt

    class Bad:
        ok, status_code = False, 404
    monkeypatch.delenv("SMTP_HOST", raising=False)
    monkeypatch.setenv("LIVE_SIGNALS_WEBHOOK_URL", "https://hooks.example.com/SECRET-TOKEN")
    monkeypatch.setattr(rpt.requests, "post", lambda *_a, **_kw: Bad())
    assert rpt.send("s", "t") == "webhook failed: HTTP 404"
    monkeypatch.setattr(rpt, "internal_report", lambda *_a: ("text", False))
    monkeypatch.setattr(rpt, "client_summary", lambda *_a: "")
    monkeypatch.setattr(sys, "argv", ["report.py", str(tmp_path), "--send", "--load-exit", "0"])
    with pytest.raises(SystemExit) as e:
        rpt.main()
    assert e.value.code == rpt.EXIT_NOT_SENT
    monkeypatch.setattr(sys, "argv", ["report.py", str(tmp_path), "--send", "--load-exit", "2"])
    with pytest.raises(SystemExit) as e:
        rpt.main()
    assert e.value.code == 2

    def refuse(*_a, **_kw):
        raise smtplib.SMTPAuthenticationError(535, b"secret")
    monkeypatch.setenv("SMTP_HOST", "smtp.example.com")
    monkeypatch.setenv("LIVE_SIGNALS_REPORT_TO", "a@example.com")
    monkeypatch.setattr(rpt.smtplib, "SMTP", refuse)
    assert rpt.send("s", "t") == "email failed: SMTPAuthenticationError"


# --- report email in HTML (8 Dec 2026: the text table did not line up in Gmail) ------

def _html_run(tmp_path, report, manifest, refresh):
    run = tmp_path / "run_202612"
    run.mkdir()
    (run / "run_report.json").write_text(json.dumps(report))
    (run / "load_manifest.json").write_text(json.dumps(manifest))
    (run / "refresh_run.json").write_text(json.dumps(refresh))
    return run


def test_the_html_report_has_a_status_line_totals_and_one_row_per_account(tmp_path):
    import report as rpt
    run = _html_run(tmp_path, [{"account_slug": "DEPT_SA", "account_name": "Department for Education SA",
                                "rows_written": 18, "kept_new": 19, "total_usd": 0.3016, "capped": "no",
                                "history_from": "none (first run)",
                                "topic_groups_still_empty": "corporate_finance, hp_print_collab"}],
                    [{"account_slug": "DEPT_SA", "result": "loaded"}],
                    {"status": "SUCCEEDED", "usage": {"model_calls": 26, "tokens": 65737}})
    page = rpt.internal_report_html(run, False, 0)
    assert "All good" in page and "Department for Education SA" in page
    assert "USD 0.30" in page and "26 model calls, 65737 tokens" in page
    assert "Corporate finance, HP print &amp; collaboration" in page
    assert "Needs a look" not in page
    # the text version is unchanged
    text, failed = rpt.internal_report(run, False, 0)
    assert not failed and text.startswith("Live Signals monthly refresh - run_202612")


def test_the_html_report_flags_failures_and_escapes_what_it_shows(tmp_path):
    import report as rpt
    run = _html_run(tmp_path, [{"account_slug": "A", "account_name": "<b>A & Co</b>", "rows_written": 0,
                                "kept_new": 0, "errors": 3, "error_samples": "exa: <HTTP 500>", "total_usd": 0.1}],
                    [{"account_slug": "A", "result": "failed", "error": "upload"}], {"status": "FAILED"})
    page = rpt.internal_report_html(run, False, 1)
    assert "needs attention" in page and "Needs a look" in page and "FAILED" in page
    assert "<b>A & Co</b>" not in page and "&lt;b&gt;A &amp; Co&lt;/b&gt;" in page
    assert "&lt;HTTP 500&gt;" in page
    assert "Dry run" in rpt.internal_report_html(run, True, 0)


def test_the_report_email_carries_text_and_html(monkeypatch):
    import report as rpt
    sent = {}

    class FakeSMTP:
        def __init__(self, *_a, **_kw):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *_a):
            return False

        def starttls(self):
            pass

        def login(self, *_a):
            pass

        def send_message(self, msg):
            sent["msg"] = msg
    monkeypatch.setenv("SMTP_HOST", "smtp.example.com")
    monkeypatch.setenv("LIVE_SIGNALS_REPORT_TO", "a@example.com")
    monkeypatch.delenv("SMTP_USER", raising=False)
    monkeypatch.setattr(rpt.smtplib, "SMTP", FakeSMTP)
    assert rpt.send("s", "plain text", "<html><body>table</body></html>") == "emailed to 1 recipient(s)"
    msg = sent["msg"]
    assert msg.is_multipart()
    assert msg.get_body(("plain",)).get_content().strip() == "plain text"
    assert "table" in msg.get_body(("html",)).get_content()
    # without HTML it stays a plain text email
    assert rpt.send("s", "only text") == "emailed to 1 recipient(s)" and not sent["msg"].is_multipart()


def test_the_html_banner_follows_the_run_verdict_not_only_the_files(tmp_path):
    # Review: "fetch broke" has no manifest and no load exit; the banner said All good.
    import report as rpt
    run = _html_run(tmp_path, [{"account_slug": "A", "rows_written": 5, "kept_new": 2, "total_usd": 0.2}],
                    [], {})
    broke = rpt.internal_report_html(run, False, None, True, "fetch broke (exit 1), nothing loaded")
    assert "All good" not in broke and "needs attention" in broke and "fetch broke (exit 1)" in broke
    # nothing loaded and no verdict given: not green either
    assert "All good" not in rpt.internal_report_html(run, False, None)
    # an empty report is never green
    (tmp_path / "e").mkdir()
    empty = _html_run(tmp_path / "e", [], [], {})
    assert "All good" not in rpt.internal_report_html(empty, False, 0)
    # a dry run that failed says so
    assert "Dry run: needs attention" in rpt.internal_report_html(run, True, None, True)


def test_the_html_report_for_220_accounts_stays_under_gmail_clipping(tmp_path):
    import report as rpt
    reports = [{"account_slug": "ACCOUNT_%03d_WITH_A_LONG_COMPANY_NAME_LIMITED" % i,
                "account_name": "Account %03d With A Long Company Name Limited" % i,
                "rows_written": 40, "kept_new": 6, "total_usd": 0.61, "capped": "no",
                "history_from": "run_202611", "topic_groups_still_empty": "corporate_finance, leadership, hp_print_collab",
                "error_samples": "exa: HTTP 500 " * 20 if i % 20 == 0 else ""} for i in range(220)]
    run = _html_run(tmp_path, reports, [{"account_slug": r["account_slug"], "result": "loaded"} for r in reports],
                    {"status": "SUCCEEDED"})
    assert len(rpt.internal_report_html(run, False, 0).encode()) < 90_000


def test_a_broken_html_report_still_sends_the_text(tmp_path, monkeypatch):
    import report as rpt
    got = {}
    monkeypatch.setattr(rpt, "internal_report", lambda *_a: ("text", False))
    monkeypatch.setattr(rpt, "client_summary", lambda *_a: "")

    def boom(*_a, **_kw):
        raise KeyError("x")
    monkeypatch.setattr(rpt, "internal_report_html", boom)
    monkeypatch.setattr(rpt, "send", lambda _subject, text, page="": got.update(text=text, page=page) or "emailed to 1 recipient(s)")
    monkeypatch.setattr(sys, "argv", ["report.py", str(tmp_path), "--send", "--load-exit", "0"])
    with pytest.raises(SystemExit) as e:
        rpt.main()
    assert e.value.code == 0 and got == {"text": "text", "page": ""}
