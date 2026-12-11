"""Keep the chat's search index in step with the published dashboards.

When the regeneration engine commits a node for an account, the account is
marked in `rag_index_queue` (one small write; `mark`). A background thread
(`start`) picks up accounts that have been quiet for QUIET_SECONDS - a refresh
commits many nodes, and the account is indexed once after the last - and
rebuilds that account's chunks from the same read the dashboard serves
(`get_account_feature_widgets`: hidden pages empty, masked fields removed, an
unpublished urgency score withheld). Only that account's chunks are touched:
the stale and changed ones are removed, only the new ones are embedded.

An account that is gone or not active has all its chunks removed, so a seller
can never be shown a closed account.

Off unless RAG_INDEX_ENABLED=1 (and the collection is configured, see
store.py). Like the regen worker, a laptop pointed at a shared database must
not write to the shared index.
"""

import hashlib
import logging
import os
import threading
from datetime import UTC, datetime, timedelta

from bson import ObjectId
from pymongo import ReturnDocument

log = logging.getLogger(__name__)

QUEUE = "rag_index_queue"
QUIET_SECONDS = int(os.getenv("RAG_INDEX_QUIET_SECONDS", "120"))
POLL_SECONDS = 30
MAX_ATTEMPTS = 5
# The pages the chat reads: the seller-facing dashboard pages.
FEATURES = ("executive_dashboard", "recent_news_signals", "intent_demand_signals",
            "solution_narrative_opportunity_map", "stakeholder_map", "tech_landscape",
            "objection_playbook")
# The read is made on the system's behalf, not a user's: the widget read takes
# the user only for the route's access dependency.
_SYSTEM = {"_id": "rag-indexer", "role": "system", "email": "rag-indexer"}

_stop = threading.Event()
_thread: threading.Thread | None = None


def enabled() -> bool:
    return (os.getenv("RAG_INDEX_ENABLED", "").strip() == "1"
            and bool(os.getenv("RAG_GCP_PROJECT", "").strip()))


def _now():
    return datetime.now(UTC)


def mark(db, account_id: str) -> None:
    """Note that an account's dashboards changed. Never raises into the caller:
    a regeneration must not fail because the chat index could not be told."""
    if not enabled():
        return
    try:
        db[QUEUE].update_one({"_id": str(account_id)},
                             {"$set": {"dirty_at": _now(), "attempts": 0, "last_error": None,
                                       "retry_at": None}},
                             upsert=True)
    except Exception:
        log.exception("rag index: could not mark account %s", account_id)


META = "rag_index_meta"


def overrides_changed(db) -> int:
    """Hidden pages and masked fields (config/account_overrides.yaml) apply
    when a widget is read, with no regeneration, so no commit marks the
    accounts. On start, when the file differs from the one last indexed,
    every active account is marked: re-indexing only re-embeds the chunks
    that changed. Returns how many accounts were marked."""
    from app.config import account_overrides

    try:
        with open(account_overrides.CONFIG_PATH, "rb") as fh:
            digest = hashlib.sha256(fh.read()).hexdigest()
    except OSError:
        digest = ""
    seen = db[META].find_one({"_id": "account_overrides"}) or {}
    if seen.get("sha256") == digest:
        return 0
    ids = [str(a["_id"]) for a in db["accounts"].find({"status": "active"}, {"_id": 1})]
    if seen:   # the first start only records the file; the backfill indexes everything
        for a in ids:
            mark(db, a)
        log.info("rag index: account_overrides.yaml changed - %d account(s) marked", len(ids))
    db[META].update_one({"_id": "account_overrides"}, {"$set": {"sha256": digest}}, upsert=True)
    return len(ids) if seen else 0


def account_chunks(db, account_id: str) -> list:
    """The account's chunks as the dashboard shows it today; [] when the
    account is gone or not active."""
    from app.api.v1.widgets import get_account_feature_widgets
    from app.services.rag import chunks

    if not ObjectId.is_valid(account_id):
        return []
    account = db["accounts"].find_one({"_id": ObjectId(account_id)}, {"name": 1, "status": 1})
    if not account or account.get("status") != "active":
        return []
    features = {f: get_account_feature_widgets(account_id, f, _SYSTEM) for f in FEATURES}
    return chunks.account_chunks({"id": account_id, "name": account["name"]}, features)


def reindex(db, account_id: str) -> dict:
    from app.services.rag import store

    found = account_chunks(db, account_id)
    result = store.sync_account(account_id, found)
    log.info("rag index: account %s - %d chunk(s): %s", account_id, len(found), result)
    return result


def run_pending(db, limit: int = 20) -> int:
    """Index the accounts that have been quiet long enough. Returns how many
    were indexed. Safe to run from two processes: each account is claimed."""
    done = 0
    cutoff = _now() - timedelta(seconds=QUIET_SECONDS)
    for _ in range(limit):
        if _stop.is_set():
            break
        job = db[QUEUE].find_one_and_update(
            {"dirty_at": {"$lte": cutoff}, "attempts": {"$lt": MAX_ATTEMPTS},
             "$or": [{"retry_at": None}, {"retry_at": {"$lte": _now()}}],
             "claimed_at": None},
            {"$set": {"claimed_at": _now()}}, return_document=ReturnDocument.AFTER)
        if job is None:
            break
        try:
            result = reindex(db, job["_id"])
        except Exception as exc:
            attempts = int(job.get("attempts") or 0) + 1
            log.exception("rag index: account %s failed (attempt %d)", job["_id"], attempts)
            if attempts >= MAX_ATTEMPTS:
                # Not picked up again until the account changes: its old chunks
                # stay searchable. `rag_index.py status` lists these.
                log.error("rag index: account %s given up after %d attempts - run "
                          "`scripts/rag_index.py backfill --account %s --apply`",
                          job["_id"], attempts, job["_id"])
            db[QUEUE].update_one({"_id": job["_id"]}, {"$set": {
                "claimed_at": None, "attempts": attempts,
                "last_error": f"{type(exc).__name__}: {str(exc)[:300]}",
                "retry_at": _now() + timedelta(minutes=5 * attempts)}})
            continue
        # Done - unless the account changed again while it was indexed, in
        # which case it stays queued for the next pass. The row stays (one per
        # account) as the record of when it was last indexed.
        finished = db[QUEUE].update_one(
            {"_id": job["_id"], "dirty_at": job["dirty_at"]},
            {"$set": {"dirty_at": None, "claimed_at": None, "retry_at": None,
                      "indexed_at": _now(), "last_result": result}})
        if not finished.modified_count:
            db[QUEUE].update_one({"_id": job["_id"]}, {"$set": {"claimed_at": None}})
        done += 1
    return done


def _loop():
    from app.database.mongodb import get_db

    log.info("rag index: started (quiet %ds)", QUIET_SECONDS)
    db = get_db()
    # A claim left by a process that stopped mid-index is released on start.
    db[QUEUE].update_many({"claimed_at": {"$ne": None}}, {"$set": {"claimed_at": None}})
    try:
        overrides_changed(db)
    except Exception:
        log.exception("rag index: could not check account_overrides.yaml")
    while not _stop.is_set():
        try:
            run_pending(db)
        except Exception:
            log.exception("rag index: loop error")
        _stop.wait(POLL_SECONDS)
    log.info("rag index: stopped")


def start() -> None:
    global _thread
    if not enabled() or (_thread and _thread.is_alive()):
        return
    _stop.clear()
    _thread = threading.Thread(target=_loop, name="rag-indexer", daemon=True)
    _thread.start()


def stop(timeout: float = 5.0) -> None:
    _stop.set()
    if _thread:
        _thread.join(timeout)
