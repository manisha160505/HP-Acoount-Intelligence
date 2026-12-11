"""The dashboard export: who can export what, and what the file holds.

The widget read is stubbed: these tests are about the export, and the read is
the dashboard's own (tested with it).

Run: python -m pytest tests/test_export.py -v
"""

import io
import re
import zipfile
from urllib.parse import unquote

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

# A stakeholder page as the extractor stores it: every field the client agreed
# not to share is present, with values that are easy to spot in the file.
WEIGHTS = {"seniority": 0.25, "hp_relevance": 0.25, "influence": 0.2,
           "data_completeness": 0.15, "priority": 0.15}
CONTACT = {
    "full_name": "Jane Roe", "title": "CIO", "department": "master_it", "seniority": "cxo",
    "email": "jane@example.com", "email_status": "VERIFIED", "phone": "+65 0000 0000",
    "phone_line_type": "unknown", "linkedin_url": "https://linkedin.example/jane",
    "buying_committee_persona": "IT Leader", "source": "zoominfo_tool",
    "source_label": "Contact data tool", "contact_id": "c-0afb93810cde",
    "normalized_department": "Information Technology", "seniority_band": "C-Suite",
    "influence_type": "Decision Maker", "influence_source": "title_rule", "priority": "P1",
    "hp_relevance_score": 917, "hp_relevance_band": "high",
    "score_components": {"seniority": 911, "hp_relevance": 917, "influence": 913,
                         "data_completeness": 914, "priority": 915},
    "score_weights": WEIGHTS, "stakeholder_score": 919, "is_priority_contact": True,
}
STAKEHOLDER_WIDGETS = [
    _w("stakeholder_contacts_grid", {
        "total_contacts_count": 2, "department_distribution": {"Information Technology": 2},
        "contacts": [CONTACT, {**CONTACT, "full_name": "John Doe", "contact_id": "c-1afb93810cde",
                               "email": None}],
        "priority_contacts_count": 1, "relevance_breakdown": {"high": 2, "medium": 0, "low": 0},
        "score_weights": WEIGHTS, "priority_threshold": 958,
    }, "Prospect Contacts & Org Directory"),
    _w("stakeholder_influence_map", {
        "department_groups": [{"department": "Information Technology", "total_count": 2,
                               "hp_relevant_count": 2, "lower_relevance_count": 0,
                               "contact_ids": ["c-0afb93810cde"]}],
        "influence_breakdown": {"Decision Maker": 2}, "seniority_breakdown": {"C-Suite": 2},
        "buying_group_coverage": {"Decision Maker": 2}, "score_weights": WEIGHTS,
        "client_buying_committee": {"coverage_percent": 50.0,
                                    "filled": [{"contact_name": "Jane Roe", "source": "zoominfo_tool"}]},
    }, "Buying Center & Influence Grouping"),
    _w("stakeholder_talking_points", {"talking_points": {
        "c-0afb93810cde": {"contact_id": "c-0afb93810cde", "full_name": "Jane Roe",
                           "how_to_open": "Ask about the new hub", "hp_play_focus": "Devices",
                           "decision_power": "Signs off IT spend", "pain_points": ["Cost"]},
        # an id reused for another person after a reload: not John's
        "c-1afb93810cde": {"full_name": "Someone Else", "how_to_open": "Not for John"},
    }}, "Per-Contact Opening Angle"),
]
PLAYS = {"opportunity_plays": [{
    "title": "Refresh the fleet", "priority": "High", "category_label": "Devices",
    "checks": {"hp_fit": True}, "checks_met": 3, "trigger_recency": 0.87,
    "scale_fields_used": 4, "inference": "They are growing",
    "entry_path": {"target_contacts": ["Jane Roe"]}}],
    "service_plays": [{"title": "Managed print", "rule_label": "MPS 07",
                       "opportunity_type": "Print", "system_action": "Say only HP wording"}],
    "rulebook_version": "rb-9", "intent_timing_gate": {"applied": True, "allowed": ["x"]}}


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
        if feature_key == "stakeholder_map":
            return STAKEHOLDER_WIDGETS
        if feature_key == "solution_narrative_opportunity_map":
            return [_w("opportunity_narrative_plays", PLAYS, "HP Opportunity Plays & Impact")]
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
    assert list(sheets) == ["Contents", "Live Signals"]
    header, row = sheets["Live Signals"]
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
    rows = _sheets(r.content)["Live Signals"][1:]
    assert sorted(row[0] for row in rows) == ["Astra", "Jabil"]


def test_a_withheld_urgency_score_never_reaches_the_file(db, api):
    a, b = _account(db, "Scored Co"), _account(db, "Unscored Co")
    admin = add_user(db, "admin@example.com", role="admin")
    r = api.get(f"/api/v1/export?account_ids={a},{b}&features=executive_dashboard",
                headers=auth(admin))
    assert r.status_code == 200, r.text
    sheets = _sheets(r.content)
    urgency = sheets["Urgency Score Summary"]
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
    assert "README.txt" in names and "Live Signals.csv" in names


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
    out = {s: rows for _, s, rows in tables.widget_tables("Acme", widget)}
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


# ------------------------------------------------- what the client agreed to

CONTACT_HEADER = ["Account", "Full name", "Title", "Department", "Seniority", "Email",
                  "Email status", "Phone", "Phone line type", "LinkedIn", "How to open",
                  "HP play focus", "Decision power"]
NOT_SHARED = ("Priority", "Relevance", "Stakeholder score", "Score", "Weight", "Influence",
              "Source", "Threshold", "Is priority", "zoominfo", "Contact data tool",
              "917", "919", "958", "0.25", "P1")


def test_the_contacts_sheet_has_only_the_agreed_columns(db, api):
    mine = _account(db, "Acme Corp")
    seller = add_user(db, "seller@example.com", account_ids=[mine])
    r = api.get(f"/api/v1/export?account_ids={mine}&features=stakeholder_map",
                headers=auth(seller))
    assert r.status_code == 200, r.text
    sheets = _sheets(r.content)
    header, jane, john = sheets["Contacts"]
    assert header == CONTACT_HEADER
    assert jane == ["Acme Corp", "Jane Roe", "CIO", "Information Technology", "C-Suite",
                    "jane@example.com", "VERIFIED", "+65 0000 0000", None,   # "unknown": no tag
                    "https://linkedin.example/jane", "Ask about the new hub", "Devices",
                    "Signs off IT spend"]
    assert john[1] == "John Doe" and john[6] is None          # no email, no email tag
    assert john[10:] == [None, None, None]                    # someone else's talking point
    assert "Opening Angles" not in sheets                     # joined into Contacts
    text = str({name: rows for name, rows in sheets.items() if name != "Contents"}).lower()
    for word in NOT_SHARED:
        assert word.lower() not in text, word
    assert sheets["Contacts Summary"][0] == ["Account", "Total contacts count",
                                             "Department distribution > Information Technology"]
    assert sheets["Departments - Department groups"][0] == ["Account", "Department", "Total count"]


def test_the_contacts_csv_has_the_same_columns(db, api):
    mine = _account(db, "Acme Corp")
    seller = add_user(db, "seller@example.com", account_ids=[mine])
    r = api.get(f"/api/v1/export?account_ids={mine}&features=stakeholder_map&format=csv",
                headers=auth(seller))
    z = zipfile.ZipFile(io.BytesIO(r.content))
    first = z.read("Contacts.csv").decode("utf-8-sig").splitlines()[0]
    assert first.split(",") == CONTACT_HEADER
    for name in z.namelist():
        text = z.read(name).decode("utf-8-sig").lower()
        for word in ("stakeholder score", "priority threshold", "score weights", "zoominfo"):
            assert word not in text, (name, word)


def test_opportunity_plays_leave_out_internal_numbers(db, api):
    mine = _account(db, "Acme Corp")
    seller = add_user(db, "seller@example.com", account_ids=[mine])
    r = api.get(f"/api/v1/export?account_ids={mine}&features=solution_narrative_opportunity_map",
                headers=auth(seller))
    sheets = _sheets(r.content)
    plays = sheets["Opportunity plays"]   # "Opportunity Plays - Opportunity plays" is too long
    assert "Priority" in plays[0] and "High" in plays[1]      # the label the card shows
    text = str({k: v for k, v in sheets.items() if k != "Contents"})
    for word in ("Checks met", "Trigger recency", "Scale fields used", "Rule label", "MPS 07",
                 "Rulebook", "rb-9", "Intent timing gate", "Entry path", "System action", "HP wording"):
        assert word not in text, word


def test_sheet_names_are_short_and_contents_keeps_the_full_name(db, api):
    mine = _account(db, "Acme Corp")
    seller = add_user(db, "seller@example.com", account_ids=[mine])
    r = api.get(f"/api/v1/export?account_ids={mine}&features=stakeholder_map",
                headers=auth(seller))
    sheets = _sheets(r.content)
    assert all(len(name) <= 31 for name in sheets)
    sections = [row[2] for row in sheets["Contents"] if row and row[0] == "Contacts"]
    assert sections == ["Prospect Contacts & Org Directory - Contacts"]


@pytest.mark.parametrize("name", ["ACME – SG", "テスト株式会社"])
def test_an_account_name_outside_latin_1_downloads(db, api, name):
    mine = _account(db, name)
    seller = add_user(db, "seller@example.com", account_ids=[mine])
    r = api.get(f"/api/v1/export?account_ids={mine}&features=recent_news_signals",
                headers=auth(seller))
    assert r.status_code == 200, r.text
    disposition = r.headers["content-disposition"]
    disposition.encode("latin-1")                             # a header Starlette can send
    plain = re.search(r'filename="([^"]+)"', disposition).group(1)
    assert plain.isascii() and plain.endswith(".xlsx")
    encoded = re.search(r"filename\*=UTF-8''(\S+)", disposition).group(1)
    assert unquote(encoded).startswith(f"{name} - Live Signals - ")


def test_two_sections_with_one_short_name_stay_apart():
    from app.services.export import writer
    merged = writer.merge([("Signals", "Page", [{"a": 1}], "Widget A - Signals"),
                           ("Signals", "Page", [{"b": 2}], "Widget B - Signals"),
                           ("Signals", "Page", [{"a": 3}], "Widget A - Signals")])
    assert [(t, s, len(rows)) for t, _, rows, s in merged] == [
        ("Signals", "Widget A - Signals", 2), ("Signals", "Widget B - Signals", 1)]
    assert set(_sheets(writer.xlsx(merged, "T", []))) == {"Contents", "Signals", "Signals (2)"}


def test_the_ascii_file_name_keeps_what_it_can():
    header = export_api.content_disposition('ACME – Café "SG".xlsx')
    assert 'filename="ACME - Cafe _SG_.xlsx"' in header
