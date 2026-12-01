"""The monthly Live Signals refresh (scripts/live_signals): the rules from the
1 Dec 2026 review that do not need a network call.

Run: python -m pytest tests/test_live_signals_refresh.py -v
"""

import importlib.util
import os
import sys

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

from app.services.extractors.recent_news_signals import GOOGLE_NEWS_TYPE_MAP  # noqa: E402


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
    rows = [{"url": "https://a.com/x?utm_source=feed", "headline": "ANZ opens a branch", "supporting_urls": ""},
            {"url": "http://www.a.com/x/", "headline": "Different words", "supporting_urls": ""},
            {"url": "https://b.com/y", "headline": "anz opens a branch", "supporting_urls": "https://c.com/z"}]
    out = fetch.final_dedupe(rows)
    assert len(out) == 1
    assert set(out[0]["supporting_urls"].split(" | ")) == {"https://b.com/y", "https://c.com/z"}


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
    assert load.find_account_id("PT_ASTRA_INTERNATIONAL_TBK", {}, by_name) == "id-astra"
    assert load.find_account_id("MAZDA_MOTOR_CORPORATION",
                                {"sales_territory_name": "MAZDA MOTOR CORPORATION - JP"}, by_name) == "id-mazda"
    assert load.find_account_id("UNKNOWN", {"account_name": "NOPE"}, by_name) == ""
