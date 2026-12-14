"""The multi-account chat endpoint (api/v1/portfolio_chat.py).

Run: python -m pytest tests/test_portfolio_chat.py -v
"""

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.errors import register_error_handlers
from app.services.rag import answer as rag_answer
from auth_harness import add_user, auth, body

pytest_plugins = ["auth_harness"]


@pytest.fixture
def api(db, monkeypatch):
    monkeypatch.setenv("RAG_CHAT_ENABLED", "1")
    monkeypatch.setenv("RAG_GCP_PROJECT", "test-project")
    calls = []

    def fake_ask(question, ids, history=None, **_k):
        calls.append((question, list(ids), history))
        return {"answer": "x\n\n---\nSources\n1. A", "answer_text": "Acme leads [1].",
                "sources": [{"n": 1, "account": "Acme", "account_id": ids[0],
                             "section": "Overview", "item": "x", "feature_key": ""}],
                "evidence": [{}], "focus": ids, "rewritten": {"category": "question"},
                "repair": {"retried": True, "dropped": [("k", "s")], "refused": False},
                "total_ms": 1200}

    monkeypatch.setattr(rag_answer, "ask", fake_ask)
    app = FastAPI()
    register_error_handlers(app)
    from app.api.v1.router import api_v1_router
    app.include_router(api_v1_router)
    client = TestClient(app)
    client.calls = calls
    return client


def _account(db, name):
    return str(db["accounts"].insert_one({"name": name, "status": "active"}).inserted_id)


def _pilot(db, email, **extra):
    """A user with the view switched on (scripts/portfolio_pilot.py)."""
    return add_user(db, email, portfolio_view=True, **extra)


def test_a_seller_asks_across_their_accounts(db, api):
    a, b = _account(db, "Acme"), _account(db, "Beta")
    seller = _pilot(db, "seller@example.com", account_ids=[a, b])
    r = api.post("/api/v1/portfolio-chat/ask", headers=auth(seller), json={
        "question": "Which is most urgent?", "account_ids": [a, b],
        "history": [{"role": "user", "content": "hi"}]})
    assert r.status_code == 200, r.text
    out = body(r)
    assert out["answer"] == "Acme leads [1]." and out["sources"][0]["n"] == 1
    assert out["repair"] == {"retried": True, "dropped": 1, "refused": False}
    assert "evidence" not in out
    assert api.calls == [("Which is most urgent?", [a, b], [{"role": "user", "content": "hi"}])]


def test_one_account_that_is_not_theirs_fails_the_question(db, api):
    mine, theirs = _account(db, "Mine"), _account(db, "Theirs")
    seller = _pilot(db, "seller@example.com", account_ids=[mine])
    r = api.post("/api/v1/portfolio-chat/ask", headers=auth(seller),
                 json={"question": "q", "account_ids": [mine, theirs]})
    assert r.status_code == 404 and api.calls == []


def test_off_unless_enabled_and_needs_sign_in(db, api, monkeypatch):
    a = _account(db, "Acme")
    seller = _pilot(db, "seller@example.com", account_ids=[a])
    assert api.post("/api/v1/portfolio-chat/ask",
                    json={"question": "q", "account_ids": [a]}).status_code == 401
    assert body(api.get("/api/v1/portfolio-chat/status", headers=auth(seller)))["enabled"]
    monkeypatch.delenv("RAG_CHAT_ENABLED")
    assert not body(api.get("/api/v1/portfolio-chat/status", headers=auth(seller)))["enabled"]
    r = api.post("/api/v1/portfolio-chat/ask", headers=auth(seller),
                 json={"question": "q", "account_ids": [a]})
    assert r.status_code == 404 and api.calls == []


def test_an_empty_selection_or_question_is_rejected(db, api):
    a = _account(db, "Acme")
    seller = _pilot(db, "seller@example.com", account_ids=[a])
    for payload in ({"question": "q", "account_ids": []}, {"question": "", "account_ids": [a]}):
        assert api.post("/api/v1/portfolio-chat/ask", headers=auth(seller),
                        json=payload).status_code in (400, 422)
    assert api.calls == []


def test_a_failed_answer_is_the_try_again_reply_not_a_500(db, api, monkeypatch):
    a = _account(db, "Acme")
    seller = _pilot(db, "seller@example.com", account_ids=[a])

    def boom(*_a, **_k):
        raise RuntimeError("vertex down")
    monkeypatch.setattr(rag_answer, "ask", boom)
    r = api.post("/api/v1/portfolio-chat/ask", headers=auth(seller),
                 json={"question": "q", "account_ids": [a]})
    assert r.status_code == 200 and body(r)["answer"] == rag_answer.FAILED_REPLY


def test_users_without_the_switch_see_nothing(db, api):
    a = _account(db, "Acme")
    other = add_user(db, "other@example.com", account_ids=[a])
    assert not body(api.get("/api/v1/portfolio-chat/status", headers=auth(other)))["enabled"]
    for r in (api.get("/api/v1/portfolio-chat/summary", headers=auth(other)),
              api.post("/api/v1/portfolio-chat/ask", headers=auth(other),
                       json={"question": "q", "account_ids": [a]})):
        assert r.status_code == 404
    assert api.calls == []


def _w(data):
    return {"status": "available", "data": data}


def test_my_accounts_rows_come_from_the_committed_widgets(db, api, monkeypatch):
    from app.services.rag import summary
    a, b, hidden = _account(db, "ACME CORP - SG"), _account(db, "BETA LTD - JP"), _account(db, "Gone")
    db["accounts"].update_one({"name": "Gone"}, {"$set": {"status": "inactive"}})
    seller = _pilot(db, "seller@example.com", account_ids=[a, b, hidden])
    store = {
        "exec_urgency_score": {a: _w({"score": 70, "max_score": 100}),
                               b: _w({"score": None, "max_score": 100})},
        "opportunity_narrative_plays": {a: _w({"opportunity_plays": [
            {"category_label": "PRINT", "title": "Print Modernisation", "priority": "Critical",
             "hp_products": ["HP Enterprise Print / MPS"],
             "account_evidence": [{"quote": "Acme opens 4 offices", "statement": "s", "kind": "trigger"}]},
            {"category_label": "PC", "title": "PC Refresh", "priority": "High", "hp_products": []},
            {"category_label": "POLY", "title": "Third play", "priority": "Medium"}]})},
        "news_signals_feed": {a: _w({"signals": [
            {"headline": "Old", "event_date": "2026-01-02"},
            {"headline": "New", "event_date": "2026-11-30"}]})},
    }
    monkeypatch.setattr(summary.widget_store, "committed_many",
                        lambda _db, ids, key: {i: store.get(key, {}).get(i) for i in ids})
    rows = body(api.get("/api/v1/portfolio-chat/summary", headers=auth(seller)))["accounts"]
    assert [r["name"] for r in rows] == ["ACME CORP - SG", "BETA LTD - JP"]   # inactive left out
    acme, beta = rows
    assert acme["country"] == "Singapore" and acme["urgency_score"] == 70
    assert [p["title"] for p in acme["plays"]] == ["Print Modernisation", "PC Refresh"]
    assert acme["plays"][0]["category"] == "Print"
    assert acme["plays"][0]["evidence"]["kind"] == "Trigger"
    assert acme["latest_signal"] == {"headline": "New", "date": "2026-11-30"}
    assert beta["urgency_score"] is None and beta["plays"] == [] and beta["latest_signal"] is None


def test_evidence_carries_the_news_link_the_dashboard_shows(db, api, monkeypatch):
    """A news quote gets its News & Signals item's link (resolved first, matched
    on the headline, original headline or evidence sentence); a dead link is
    dropped; a play prefers evidence that has a link; every piece names the
    dashboard page of its dataset, unless that page is hidden."""
    from app.services.hp import link_health
    from app.services.rag import summary
    a, b = _account(db, "ACME CORP - SG"), _account(db, "BETA LTD - JP")
    seller = _pilot(db, "seller2@example.com", account_ids=[a, b])
    tech = {"quote": "Windows 10", "statement": "s", "dataset": "technographics",
            "field": "Full Tech Stack", "kind": "context"}
    store = {
        "opportunity_narrative_plays": {
            a: _w({"opportunity_plays": [
                {"title": "Tech first, news second", "account_evidence": [
                    tech,
                    {"quote": "Acme  opens 4 offices", "statement": "s", "kind": "trigger",
                     "dataset": "google_news / news_events", "field": "event_headline"}]},
                {"title": "Dead link", "account_evidence": [
                    {"quote": "Acme raises funds", "kind": "trigger",
                     "dataset": "google_news / news_events", "field": "event_headline"}]}]}),
            b: _w({"opportunity_plays": [{"title": "Tech only", "account_evidence": [tech]}]})},
        "news_signals_feed": {a: _w({"signals": [
            {"headline": "Rewritten", "raw_headline": "Acme opens 4 offices",
             "source_url": "https://news.google.com/x", "source_publisher": "Straits Times",
             "resolved_source_url": "https://straitstimes.com/acme"},
            {"headline": "Acme raises funds", "source_url": "https://dead.example/a"}]})},
    }
    monkeypatch.setattr(summary.widget_store, "committed_many",
                        lambda _db, ids, key: {i: store.get(key, {}).get(i) for i in ids})
    db[link_health.COLLECTION].insert_one({"_id": "https://dead.example/a", "verdict": link_health.DEAD})
    monkeypatch.setattr(summary.account_overrides, "is_hidden",
                        lambda name, key: name == "BETA LTD - JP" and key == "tech_landscape")

    acme, beta = body(api.get("/api/v1/portfolio-chat/summary", headers=auth(seller)))["accounts"]
    linked, dead = (p["evidence"] for p in acme["plays"])
    assert linked["quote"] == "Acme  opens 4 offices"            # preferred over the tech quote
    assert linked["source_url"] == "https://straitstimes.com/acme"
    assert linked["source_label"] == "Straits Times" and linked["page"] == "recent_news_signals"
    assert dead["source_url"] == "" and dead["page"] == "recent_news_signals"
    only = beta["plays"][0]["evidence"]
    assert only["quote"] == "Windows 10" and only["source_url"] == "" and only["page"] == ""


def test_a_trimmed_news_quote_still_finds_its_item():
    from app.services.rag import summary
    links = summary._news_links({"signals": [
        {"headline": "ANZ proposes closing its Dunedin contact centre | RNZ",
         "source_url": "https://rnz.co.nz/a"},
        {"headline": "Post hiring 3,500 workers for Christmas", "source_url": "https://x.test/b"},
        {"headline": "No link here"}]})
    assert summary._find(links, "ANZ proposes closing its Dunedin contact centre")[0] == "https://rnz.co.nz/a"
    assert summary._find(links, "Post hiring 3,500 workers")[0] == "https://x.test/b"
    assert summary._find(links, "Post hiring 3") is None          # too short to be sure
    assert summary._find(links, "No link here") is None
    assert summary._find(links, "") is None


def _summary_for(db, api, monkeypatch, plays, signals, email, hidden=()):
    """My Accounts for one account with these plays and News & Signals items."""
    from app.services.rag import summary
    a = _account(db, "ACME CORP - SG")
    seller = _pilot(db, email, account_ids=[a])
    store = {"opportunity_narrative_plays": {a: _w({"opportunity_plays": plays})},
             "news_signals_feed": {a: _w({"signals": signals})}}
    monkeypatch.setattr(summary.widget_store, "committed_many",
                        lambda _db, ids, key: {i: store.get(key, {}).get(i) for i in ids})
    monkeypatch.setattr(summary.account_overrides, "is_hidden", lambda _name, key: key in hidden)
    return body(api.get("/api/v1/portfolio-chat/summary", headers=auth(seller)))["accounts"][0]


def _news_ev(quote):
    return {"quote": quote, "kind": "trigger", "dataset": "google_news / news_events",
            "field": "event_headline"}


def test_a_link_link_checks_found_broken_is_not_shown(db, api, monkeypatch):
    """The dashboard strips `link_checks` broken links; the whole source chain
    goes, so the redirect behind a broken resolved link is not offered either."""
    from app.services import links
    db[links.COLLECTION].insert_one({"_id": "https://site.test/gone", "ok": False})
    row = _summary_for(db, api, monkeypatch, [
        {"title": "P", "account_evidence": [_news_ev("Acme opens four new offices")]}], [
        {"headline": "Acme opens four new offices", "resolved_source_url": "https://site.test/gone",
         "source_url": "https://news.google.com/redirect"}], "lc@example.com")
    ev = row["plays"][0]["evidence"]
    assert ev["source_url"] == "" and ev["page"] == "recent_news_signals"


def test_a_failed_link_check_lookup_keeps_the_page_working(db, api, monkeypatch):
    from app.services.rag import summary

    def boom(*_a, **_k):
        raise RuntimeError("down")
    monkeypatch.setattr(summary.link_checks, "broken_urls", boom)
    row = _summary_for(db, api, monkeypatch, [
        {"title": "P", "account_evidence": [_news_ev("Acme opens four new offices")]}], [
        {"headline": "Acme opens four new offices", "source_url": "https://site.test/a"}],
        "lcfail@example.com")
    assert row["plays"][0]["evidence"]["source_url"] == "https://site.test/a"


def test_a_headline_match_wins_over_another_items_sentence():
    from app.services.rag import summary
    links = summary._news_links({"signals": [
        {"headline": "Unrelated", "evidence_sentence": "Acme expansion in Southeast Asia announced",
         "source_url": "https://site.test/one"},
        {"headline": "Acme expansion in Southeast Asia", "source_url": "https://site.test/two"}]})
    assert summary._find(links, "Acme expansion in Southeast Asia")[0] == "https://site.test/two"


def test_a_quote_matching_items_with_different_links_gets_no_link():
    from app.services.rag import summary
    links = summary._news_links({"signals": [
        {"headline": "Bank A expansion in Southeast Asia", "source_url": "https://site.test/a"},
        {"headline": "Bank B expansion in Southeast Asia", "source_url": "https://site.test/b"},
        {"headline": "Same story twice", "source_url": "https://site.test/same"},
        {"headline": "Same story twice | Wire", "source_url": "https://site.test/same"}]})
    assert summary._find(links, "expansion in Southeast Asia") is None
    assert summary._find(links, "Same story twice")[0] == "https://site.test/same"


def test_a_dead_first_copy_does_not_hide_a_live_second_copy():
    from app.services.rag import summary
    links = summary._news_links({"signals": [
        {"headline": "Acme opens four new offices", "source_url": "https://site.test/dead"},
        {"headline": "Acme opens four new offices", "source_url": "https://site.test/live"}]},
        dead={"https://site.test/dead"})
    assert summary._find(links, "Acme opens four new offices")[0] == "https://site.test/live"


def test_links_follow_the_dashboard_chain_and_only_http_gets_through():
    from app.services.rag import summary
    assert summary._link({"resolved_url": "https://r.test/", "source_url": "https://s.test/"}) == "https://r.test/"
    assert summary._link({"url": "https://u.test/"}) == "https://u.test/"
    assert summary._link({"resolved_source_url": "javascript:alert(1)", "source_url": "https://s.test/"}) == ""
    assert summary._link({"source_url": "  "}) == ""
    links = summary._news_links({"signals": [{"headline": "Acme opens four new offices",
                                              "source_url": "javascript:alert(1)"}]})
    assert summary._find(links, "Acme opens four new offices") is None


def test_a_hidden_news_page_gives_no_page_link_and_no_article_link(db, api, monkeypatch):
    row = _summary_for(db, api, monkeypatch, [
        {"title": "P", "account_evidence": [_news_ev("Acme opens four new offices")]}], [
        {"headline": "Acme opens four new offices", "source_url": "https://site.test/a"}],
        "hidden@example.com", hidden=("recent_news_signals",))
    ev = row["plays"][0]["evidence"]
    assert ev["source_url"] == "" and ev["page"] == ""


def test_each_dataset_links_to_the_page_that_shows_it():
    from app.services.rag import summary
    page = {ds: summary._page({"dataset": ds}) for ds in (
        "technographics", "firmographics", "hp_category_intent", "intent_score",
        "google_news / news_events", "something_else")}
    assert page == {"technographics": "tech_landscape", "firmographics": "executive_dashboard",
                    "hp_category_intent": "intent_demand_signals",
                    "intent_score": "intent_demand_signals",
                    "google_news / news_events": "recent_news_signals", "something_else": ""}
