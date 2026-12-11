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


def test_a_seller_asks_across_their_accounts(db, api):
    a, b = _account(db, "Acme"), _account(db, "Beta")
    seller = add_user(db, "seller@example.com", account_ids=[a, b])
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
    seller = add_user(db, "seller@example.com", account_ids=[mine])
    r = api.post("/api/v1/portfolio-chat/ask", headers=auth(seller),
                 json={"question": "q", "account_ids": [mine, theirs]})
    assert r.status_code == 404 and api.calls == []


def test_off_unless_enabled_and_needs_sign_in(db, api, monkeypatch):
    a = _account(db, "Acme")
    seller = add_user(db, "seller@example.com", account_ids=[a])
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
    seller = add_user(db, "seller@example.com", account_ids=[a])
    for payload in ({"question": "q", "account_ids": []}, {"question": "", "account_ids": [a]}):
        assert api.post("/api/v1/portfolio-chat/ask", headers=auth(seller),
                        json=payload).status_code in (400, 422)
    assert api.calls == []


def test_a_failed_answer_is_the_try_again_reply_not_a_500(db, api, monkeypatch):
    a = _account(db, "Acme")
    seller = add_user(db, "seller@example.com", account_ids=[a])

    def boom(*_a, **_k):
        raise RuntimeError("vertex down")
    monkeypatch.setattr(rag_answer, "ask", boom)
    r = api.post("/api/v1/portfolio-chat/ask", headers=auth(seller),
                 json={"question": "q", "account_ids": [a]})
    assert r.status_code == 200 and body(r)["answer"] == rag_answer.FAILED_REPLY
