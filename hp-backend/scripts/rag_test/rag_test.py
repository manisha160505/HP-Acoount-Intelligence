"""Multi-account chat (RAG) test: fetch, chunk, index, ask.

  python scripts/rag_test/rag_test.py list                      # accounts the login can see
  python scripts/rag_test/rag_test.py fetch "ACME CORP" "CONTOSO" ...
  python scripts/rag_test/rag_test.py chunk                     # data/*.json -> chunks.jsonl
  python scripts/rag_test/rag_test.py create                    # create the collection (once)
  python scripts/rag_test/rag_test.py sync                      # collection = chunks.jsonl
  python scripts/rag_test/rag_test.py count
  python scripts/rag_test/rag_test.py ask "question" [account name part ...]
  python scripts/rag_test/rag_test.py keywords "question"       # what keyword search finds
  python scripts/rag_test/rag_test.py delete                    # delete the collection

`fetch` only GETs from the site API, the same widgets the dashboard shows.
Paths and settings: see rag_common.py and README.md.
"""

import collections
import json
import re
import sys
import time

import rag_common as rc


def cmd_list(_args):
    s = rc.session()
    for a in rc.unwrap(s.get(rc.api_base() + "/accounts/user-list", timeout=60)):
        print(a.get("id") or a.get("_id"), "|", a.get("name"), "| urgency", a.get("urgency_score"))


def cmd_fetch(names):
    if not names:
        sys.exit("Give one or more account names (or parts of names).")
    s = rc.session()
    accounts = rc.unwrap(s.get(rc.api_base() + "/accounts/user-list", timeout=60))
    print("accounts visible to this login:", len(accounts))
    out = rc.data_dir() / "data"
    for want in names:
        hits = [a for a in accounts if want.upper() in str(a.get("name", "")).upper()]
        if not hits:
            print("NOT FOUND:", want)
            continue
        a = hits[0]
        aid = a.get("id") or a.get("_id") or a.get("account_id")
        doc = {"account": a, "features": {}}
        for f in rc.FEATURES:
            r = s.get(f"{rc.api_base()}/accounts/{aid}/widgets/{f}", timeout=120)
            doc["features"][f] = rc.unwrap(r) if r.status_code == 200 else {"error": r.status_code}
        path = out / (re.sub(r"[^A-Za-z0-9]+", "_", a["name"]).strip("_") + ".json")
        path.write_text(json.dumps(doc, ensure_ascii=False, indent=1, default=str), encoding="utf-8")
        errors = [f for f, v in doc["features"].items() if isinstance(v, dict) and "error" in v]
        print(a["name"], aid, "saved", "| errors:", errors or "none")


def cmd_chunk(_args):
    from app.services.rag.chunks import account_chunks

    d = rc.data_dir()
    allc = []
    for f in sorted((d / "data").glob("*.json")):
        doc = json.loads(f.read_text(encoding="utf-8"))
        cs = account_chunks(doc["account"], doc["features"])
        if not cs:
            print(f'{doc["account"]["name"]}: no chunks (were all widget fetches errors?) - skipped')
            continue
        allc += cs
        sizes = sorted(len(c["text"]) for c in cs)
        print(f'{doc["account"]["name"]}: {len(cs)} chunks, {sum(sizes):,} chars, '
              f"median {sizes[len(sizes) // 2]}, max {sizes[-1]}")
    if not allc:
        sys.exit("no chunks made; chunks.jsonl left as it was")
    with (d / "chunks.jsonl").open("w", encoding="utf-8") as fh:
        for c in allc:
            fh.write(json.dumps(c, ensure_ascii=False) + "\n")
    print("total", len(allc), "->", d / "chunks.jsonl")


def cmd_create(_args):
    from app.services.rag import store

    print("created", store.create())


def cmd_sync(_args):
    from app.services.rag import store

    def progress(done, total, secs):
        print(f"{done}/{total} loaded, {secs:.0f}s", flush=True)
    print(store.sync(rc.read_chunks(), progress=progress))


def cmd_count(_args):
    from app.services.rag import store

    print(len(store.existing_ids()))


def cmd_delete(_args):
    from app.services.rag import store

    if input(f"Delete collection {store.config().name}? Type yes: ").strip() != "yes":
        return
    store.delete()
    print("deleted")


def _pick(parts):
    accounts = rc.accounts_in_chunks()
    if not parts:
        return list(accounts)
    ids = [a for a, n in accounts.items() if any(p.upper() in n.upper() for p in parts)]
    if not ids:
        sys.exit("No account matches " + ", ".join(parts))
    return ids


def cmd_ask(args):
    from app.services.rag import answer

    if not args:
        sys.exit('ask "question" [account name part ...]')
    r = answer.ask(args[0], _pick(args[1:]), facts_for=rc.facts_from_files)
    print("searched as:", r["rewritten"]["question"])
    print("keyword query:", r["keyword_query"])
    print()
    print(r["answer"])
    print("\n---")
    print("time ms: rewrite", r["rewrite_ms"], "search", r["search_ms"], "answer", r["answer_ms"],
          "total", r["total_ms"], "| tokens in/out", r["tokens_in"], r["tokens_out"])
    print("checks:", json.dumps(r["check"]["problems"], ensure_ascii=False, indent=1))


def cmd_keywords(args):
    """Compare the keyword search on the whole question with the OR query."""
    from app.services.rag import answer, store

    ids = _pick(args[1:])
    names = answer.account_names(ids)
    rw = answer.rewrite(args[0], [], names)
    kq = answer.keyword_query(rw["question"], rw["keywords"], names.values())
    ids = rw["account_ids"] or ids
    print("searched as:", rw["question"])
    print("accounts:", [names[a] for a in ids] if rw["account_ids"] else "all selected")
    for label, query in (("whole question", rw["question"]), ("OR query", kq)):
        t0 = time.time()
        rows = store.keyword_only(query, ids)
        print(f"\n{label} ({int((time.time() - t0) * 1000)} ms): {query}")
        for row in rows:
            print("  ", row["account_name"][:24], "|", row["section"][:40], "|", row["item"][:60])
        if not rows:
            print("   (nothing)")
    print("\nchunks per account:", collections.Counter(r["account_name"] for r in rows))


COMMANDS = {"list": cmd_list, "fetch": cmd_fetch, "chunk": cmd_chunk, "create": cmd_create,
            "sync": cmd_sync, "count": cmd_count, "delete": cmd_delete, "ask": cmd_ask,
            "keywords": cmd_keywords}

if __name__ == "__main__":
    if len(sys.argv) < 2 or sys.argv[1] not in COMMANDS:
        sys.exit(__doc__)
    COMMANDS[sys.argv[1]](sys.argv[2:])
