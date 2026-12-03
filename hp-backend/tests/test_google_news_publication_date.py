"""A google_news row carries its publication date apart from its event date.

The monthly refresh (scripts/live_signals/fetch_news.py) writes both, because
the client's process document requires them kept apart: a new article about an
old event is not a new event. Files from the earlier export have no
publication_date column and must keep working.

Run: python -m pytest tests/test_google_news_publication_date.py -v
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from app.services.extractors import recent_news_signals as rns


def _signal(**extra):
    row = {"event_headline": "Mazda opens a new plant in Thailand - Reuters",
           "event_url": "https://www.reuters.com/x", "event_date": "2026-03-02",
           "event_type": "other", **extra}
    return rns._normalize_signals([row], [])[0]


def test_publication_date_is_read_from_the_refresh_file():
    signal = _signal(publication_date="2026-03-05")
    assert signal["publication_date"] == "2026-03-05"
    assert signal["event_date"] == "2026-03-02"


def test_the_earlier_export_without_the_column_still_loads():
    assert _signal()["publication_date"] == ""


# The refresh maps the client's 31 topics to these event types with a fixed
# table; each must reach a category by decision, not by the default (F3).
def test_refresh_event_types_have_an_explicit_category():
    for event_type, category in {"expansion": "Strategic", "procurement": "Strategic",
                                 "vendor_change": "Technology", "regulatory": "Strategic",
                                 "esg": "Strategic"}.items():
        assert rns.GOOGLE_NEWS_TYPE_MAP[event_type] == category
        assert _signal(event_type=event_type)["category"] == category
