"""Load or check the chat's search index (services/rag) for the app's accounts.

The index normally follows the dashboards on its own (rag/indexer.py, on with
RAG_INDEX_ENABLED=1). This is for the first load, and for checking it. It
reads the app's database (MONGODB_URI) and writes to the collection named by
RAG_GCP_PROJECT / RAG_LOCATION / RAG_COLLECTION. Every write is a dry run
unless --apply is given.

    python scripts/rag_index.py create --apply      # make the collection (once)
    python scripts/rag_index.py backfill            # count chunks, estimate cost
    python scripts/rag_index.py backfill --apply    # index every active account
    python scripts/rag_index.py backfill --account <id> --apply
    python scripts/rag_index.py prune --apply       # drop chunks of closed accounts
    python scripts/rag_index.py status              # the queue and the index

Cost: embedding is about USD 0.10 per 1,000 new or changed chunks; unchanged
chunks are not embedded again.
"""

import argparse
import logging
import os
import sys
import time

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from app.database.mongodb import get_db
from app.services.rag import indexer, store

USD_PER_1000_CHUNKS = 0.10


def _active(db, only) -> list:
    query = {"status": "active"}
    docs = db["accounts"].find(query, {"name": 1}).sort("name", 1)
    ids = [str(d["_id"]) for d in docs]
    return [a for a in ids if a in only] if only else ids


def backfill(db, only, apply: bool) -> None:
    ids = _active(db, only)
    total = new = 0
    t0 = time.time()
    for n, a in enumerate(ids, 1):
        found = indexer.account_chunks(db, a)
        total += len(found)
        if apply:
            r = store.sync_account(a, found)
            new += r["added"]
            print(f"{n}/{len(ids)} {a}: {len(found)} chunks, {r}", flush=True)
        else:
            print(f"{n}/{len(ids)} {a}: {len(found)} chunks", flush=True)
    if apply:
        print(f"\nindexed {len(ids)} account(s): {total} chunks, {new} embedded "
              f"(about USD {new / 1000 * USD_PER_1000_CHUNKS:.2f}) in {time.time() - t0:.0f}s")
    else:
        print(f"\n{len(ids)} account(s), {total} chunks. Loading them all into an empty "
              f"collection costs about USD {total / 1000 * USD_PER_1000_CHUNKS:.2f}. "
              f"Dry run: add --apply to write.")


def prune(db, apply: bool) -> None:
    active = set(_active(db, None))
    held = store.indexed_accounts()
    gone = {a: n for a, n in held.items() if a not in active}
    print(f"index holds {len(held)} account(s); {len(gone)} not active "
          f"({sum(gone.values())} chunks)")
    for a, count in gone.items():
        if apply:
            print(a, store.sync_account(a, []), flush=True)
        else:
            print(f"  would remove {a}: {count} chunks")


def status(db) -> None:
    q = db[indexer.QUEUE]
    print("collection:", store.config().name)
    print("waiting:", q.count_documents({"dirty_at": {"$ne": None}}),
          "| failing:", q.count_documents({"last_error": {"$ne": None}}),
          "| given up (needs a backfill):", q.count_documents({"attempts": {"$gte": indexer.MAX_ATTEMPTS}}),
          "| indexed at least once:", q.count_documents({"indexed_at": {"$ne": None}}))
    for row in q.find({"last_error": {"$ne": None}}).limit(20):
        print(f"  {row['_id']}: attempts {row.get('attempts')} - {row['last_error'][:120]}")


def main():
    logging.basicConfig(level=logging.WARNING)
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("command", choices=["create", "backfill", "prune", "status"])
    p.add_argument("--apply", action="store_true", help="write; without it, a dry run")
    p.add_argument("--account", action="append", default=[], help="only this account id")
    args = p.parse_args()
    if args.command == "create":
        if not args.apply:
            sys.exit(f"would create {store.config().name}; add --apply")
        print(store.create())
        return
    db = get_db()
    if args.command == "backfill":
        backfill(db, set(args.account), args.apply)
    elif args.command == "prune":
        prune(db, args.apply)
    else:
        status(db)


if __name__ == "__main__":
    main()
