"""The chat index follows committed dashboards (services/rag/indexer.py).

Run: python -m pytest tests/test_rag_indexer.py -v
"""

from datetime import timedelta

import pytest
from bson import ObjectId

from app.services.rag import indexer, store
from regen_fakes import FakeDb


@pytest.fixture
def db(monkeypatch):
    monkeypatch.setenv("RAG_INDEX_ENABLED", "1")
    monkeypatch.setenv("RAG_GCP_PROJECT", "test-project")
    return FakeDb()


@pytest.fixture
def synced(monkeypatch):
    calls = []
    monkeypatch.setattr(indexer, "account_chunks", lambda _db, a: [{"chunk_id": "c" + a}])
    monkeypatch.setattr(store, "sync_account", lambda a, chunks: calls.append((a, chunks)) or {})
    return calls


def _age(db, account_id, seconds):
    db[indexer.QUEUE].update_one({"_id": account_id}, {"$set": {
        "dirty_at": indexer._now() - timedelta(seconds=seconds)}})


def test_marking_is_a_no_op_when_switched_off(db, monkeypatch):
    monkeypatch.delenv("RAG_INDEX_ENABLED")
    indexer.mark(db, "a1")
    assert db[indexer.QUEUE].find_one({"_id": "a1"}) is None


def test_an_account_is_indexed_once_it_has_been_quiet(db, synced):
    indexer.mark(db, "a1")
    indexer.mark(db, "a1")                   # a refresh commits many nodes
    assert indexer.run_pending(db) == 0      # still busy
    _age(db, "a1", indexer.QUIET_SECONDS + 1)
    assert indexer.run_pending(db) == 1
    assert synced == [("a1", [{"chunk_id": "ca1"}])]
    row = db[indexer.QUEUE].find_one({"_id": "a1"})
    assert row["dirty_at"] is None and row["indexed_at"]
    assert indexer.run_pending(db) == 0      # nothing left to do


def test_a_change_during_indexing_keeps_the_account_queued(db, monkeypatch):
    indexer.mark(db, "a1")
    _age(db, "a1", indexer.QUIET_SECONDS + 1)

    def sync(a, _chunks):
        indexer.mark(db, a)                  # committed again mid-index
        return {}
    monkeypatch.setattr(indexer, "account_chunks", lambda _db, _a: [])
    monkeypatch.setattr(store, "sync_account", sync)
    assert indexer.run_pending(db) == 1
    left = db[indexer.QUEUE].find_one({"_id": "a1"})
    assert left["dirty_at"] is not None and left.get("claimed_at") is None


def test_a_failure_is_retried_later_not_dropped(db, monkeypatch):
    indexer.mark(db, "a1")
    _age(db, "a1", indexer.QUIET_SECONDS + 1)
    monkeypatch.setattr(indexer, "account_chunks", lambda _db, _a: [])

    def boom(*_a):
        raise RuntimeError("vertex down")
    monkeypatch.setattr(store, "sync_account", boom)
    assert indexer.run_pending(db) == 0
    job = db[indexer.QUEUE].find_one({"_id": "a1"})
    assert job["attempts"] == 1 and "vertex down" in job["last_error"]
    assert indexer.run_pending(db) == 0      # waits for retry_at


def test_a_closed_or_unknown_account_has_no_chunks(db):
    closed = db["accounts"].insert_one({"name": "Closed Co", "status": "inactive"}).inserted_id
    assert indexer.account_chunks(db, str(closed)) == []
    assert indexer.account_chunks(db, str(ObjectId())) == []
    assert indexer.account_chunks(db, "not-an-id") == []


def test_an_active_account_is_chunked_from_the_dashboard_read(db, monkeypatch):
    from app.api.v1 import widgets
    acc = str(db["accounts"].insert_one({"name": "ACME - SG", "status": "active"}).inserted_id)
    seen = []

    def read(account_id, feature_key, user):
        seen.append(feature_key)
        assert user["role"] == "system"
        return [{"widget_key": "w", "widget_name": "W", "status": "available",
                 "data": {"headline": f"{feature_key} note"}}]
    monkeypatch.setattr(widgets, "get_account_feature_widgets", read)
    out = indexer.account_chunks(db, acc)
    assert seen == list(indexer.FEATURES)
    assert out and all(c["account_id"] == acc for c in out)


def test_sync_account_refuses_another_accounts_chunks():
    with pytest.raises(ValueError):
        store.sync_account("a1", [{"chunk_id": "x", "account_id": "a2"}])
    with pytest.raises(ValueError):
        store.sync_account("", [])
