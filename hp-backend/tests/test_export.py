"""The dashboard export: who can export what, and what the file holds.

The widget read is stubbed: these tests are about the export, and the read is
the dashboard's own (tested with it).

Run: python -m pytest tests/test_export.py -v
"""

import io
import zipfile

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from openpyxl import load_workbook

from app.api.v1 import export as export_api
from app.errors import register_error_handlers
from app.services.export import tables
from auth_harness import add_user, auth

pytest_plugins = ["auth_harness"]


def _w(key, data, name=None, status="available"):
    return {"widget_key": key, "widget_name": name or key, "status": status, "data": data}


SCORED = {"score": 66, "publishable": True, "available": True, "coverage_percent": 90,
          "drivers": [{"label": "Growth", "value": 40, "fingerprint": "abc123"}]}
UNSCORED = {"score": None, "withheld_score": 44, "exact_score": 44.0,
            "weighted_contributions": {"growth": 10}, "publishable": False,
            "available": False, "coverage_percent": 52.5,
            "drivers": [{"label": "Growth", "value": 40}]}


@pytest.fixture
def api(db, monkeypatch):
    calls = []

    def fake_read(account_id, feature_key, _user):
        calls.append((account_id, feature_key))
        name = db["accounts"].find_one({"name": {"$exists": True}, "_id": __import__(
            "bson").ObjectId(account_id)})["name"]
        if feature_key == "executive_dashboard":
            urgency = UNSCORED if name == "Unscored Co" else SCORED
            return [_w("exec_urgency_score", urgency, "Urgency & Opportunity Score")]
        if feature_key == "recent_news_signals":
            return [_w("news_signals_feed", {"signals": [
                {"headline": f"{name} opens a hub", "source_url": "https://example.com/a",
                 "raw_headline": "x", "evidence_ids": ["e1"]}]}, "Live Event Signals Feed")]
        return [_w("empty_one", {}, status="empty")]

    monkeypatch.setattr(export_api, "get_account_feature_widgets", fake_read)
    app = FastAPI()
    register_error_handlers(app)
    from app.api.v1.router import api_v1_router
    app.include_router(api_v1_router)
    client = TestClient(app)
    client.calls = calls
    return client


def _account(db, name, status="active"):
    return str(db["accounts"].insert_one({"name": name, "status": status}).inserted_id)


def _sheets(content) -> dict:
    wb = load_workbook(io.BytesIO(content))
    return {ws.title: [[c.value for c in row] for row in ws.iter_rows()] for ws in wb}


def test_a_seller_exports_one_page_of_their_account(db, api):
    mine = _account(db, "Acme Corp")
    seller = add_user(db, "seller@example.com", account_ids=[mine])
    r = api.get(f"/api/v1/export?account_ids={mine}&features=recent_news_signals",
                headers=auth(seller))
    assert r.status_code == 200, r.text
    assert "Acme Corp - Live Signals - " in r.headers["content-disposition"]
    sheets = _sheets(r.content)
    assert list(sheets) == ["Contents", "Live Event Signals Feed"]
    header, row = sheets["Live Event Signals Feed"]
    assert header == ["Account", "Headline", "Source url"]   # raw and id fields left out
    assert row == ["Acme Corp", "Acme Corp opens a hub", "https://example.com/a"]
    assert api.calls == [(mine, "recent_news_signals")]


def test_a_seller_cannot_export_an_account_that_is_not_theirs(db, api):
    mine, theirs = _account(db, "Mine"), _account(db, "Theirs")
    seller = add_user(db, "seller@example.com", account_ids=[mine])
    r = api.get(f"/api/v1/export?account_ids={mine},{theirs}", headers=auth(seller))
    assert r.status_code == 404 and r.json()["error"]["code"] == "ACCOUNT_NOT_FOUND"
    assert api.calls == []                    # nothing read when one account fails


def test_all_my_accounts_means_only_the_assigned_active_ones(db, api):
    a, b = _account(db, "Astra"), _account(db, "Jabil")
    _account(db, "Someone Else")
    hidden = _account(db, "Hidden Co", status="hidden")
    seller = add_user(db, "seller@example.com", account_ids=[b, a, hidden])
    r = api.get("/api/v1/export?features=recent_news_signals", headers=auth(seller))
    assert r.status_code == 200, r.text
    assert {acc for acc, _ in api.calls} == {a, b}
    rows = _sheets(r.content)["Live Event Signals Feed"][1:]
    assert sorted(row[0] for row in rows) == ["Astra", "Jabil"]


def test_a_withheld_urgency_score_never_reaches_the_file(db, api):
    a, b = _account(db, "Scored Co"), _account(db, "Unscored Co")
    admin = add_user(db, "admin@example.com", role="admin")
    r = api.get(f"/api/v1/export?account_ids={a},{b}&features=executive_dashboard",
                headers=auth(admin))
    assert r.status_code == 200, r.text
    sheets = _sheets(r.content)
    urgency = sheets["Urgency & Opportunity Score"]
    by_account = {row[0]: dict(zip(urgency[0], row, strict=True)) for row in urgency[1:]}
    assert by_account["Unscored Co"]["Urgency score"] == tables.NOT_SCORED
    assert by_account["Scored Co"]["Score"] == 66
    everything = str(sheets)
    assert "44" not in everything and "Withheld" not in everything
    assert "abc123" not in everything                        # a fingerprint


def test_csv_is_a_zip_with_one_file_per_section(db, api):
    mine = _account(db, "Acme Corp")
    seller = add_user(db, "seller@example.com", account_ids=[mine])
    r = api.get(f"/api/v1/export?account_ids={mine}&format=csv", headers=auth(seller))
    assert r.status_code == 200 and r.headers["content-type"] == "application/zip"
    names = zipfile.ZipFile(io.BytesIO(r.content)).namelist()
    assert "README.txt" in names and "Live Event Signals Feed.csv" in names


def test_pages_that_are_not_exportable_are_refused(db, api):
    mine = _account(db, "Acme Corp")
    seller = add_user(db, "seller@example.com", account_ids=[mine])
    r = api.get(f"/api/v1/export?account_ids={mine}&features=strategy_chat",
                headers=auth(seller))
    assert r.status_code == 400


# ----------------------------------------------------------------- the tables

def test_nested_records_and_big_groups_become_tables():
    widget = _w("w", {
        "summary": "One line",
        "detail": {"region": "APAC", "count": 3},
        "rows": [{"name": "A", "contact": {"title": "CIO"}}],
        "sources": {f"tool {i}": "technographics" for i in range(20)},
        "by_contact": {"c-0afb93810cde": {"title": "x"}, "c-1afb93810cde": {"title": "y"},
                  "c-2afb93810cde": {"title": "z"}, "c-3afb93810cde": {"title": "w"}},
        "gate_rejections": [{"why": "noise"}],
    }, "Widget")
    out = dict(tables.widget_tables("Acme", widget))
    assert out["Widget"] == [{"Account": "Acme", "Summary": "One line",
                              "Detail > Region": "APAC", "Detail > Count": 3}]
    assert out["Widget - Rows"] == [{"Account": "Acme", "Name": "A", "Contact > Title": "CIO"}]
    assert len(out["Widget - Sources"]) == 20
    assert out["Widget - By contact"][0] == {"Account": "Acme", "Title": "x"}   # no id column
    assert not any("Gate" in t for t in out)


def test_cells_are_readable():
    assert tables._cell(True) == "Yes"
    assert tables._cell(["a", "b"]) == "a; b"
    assert tables._cell([{"name": "A", "id": 1}, {"name": "B"}]) == "Name: A | Name: B"
    assert tables._cell("x" * 40_000) == "x" * tables.MAX_CELL
    assert tables.label("hp_products") == "HP products"


def test_all_pages_for_many_accounts_is_refused_with_a_way_out(db, api, monkeypatch):
    monkeypatch.setattr(export_api, "MAX_ACCOUNTS_ALL_PAGES", 2)
    ids = [_account(db, f"Co {i}") for i in range(3)]
    admin = add_user(db, "admin@example.com", role="admin")
    r = api.get(f"/api/v1/export?account_ids={','.join(ids)}", headers=auth(admin))
    assert r.status_code == 400 and "one page for all your accounts" in r.json()["error"]["message"]
    one_page = api.get(f"/api/v1/export?account_ids={','.join(ids)}&features=recent_news_signals",
                       headers=auth(admin))
    assert one_page.status_code == 200
