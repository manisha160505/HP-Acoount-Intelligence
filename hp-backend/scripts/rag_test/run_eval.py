"""Run a question set through the multi-account chat and score it.

  python scripts/rag_test/run_eval.py my_set.json [question ids ...]

The set file is read from RAG_TEST_DIR (format: questions.example.json).
Results go to <set name>_results.json in the same folder. Per question:

  accounts         keys of "accounts", or ["ALL"] for every account in the set
  q                the question;  history  earlier turns (optional)
  expect_all       strings that must all appear ("a|b" = either)
  expect_none      strings that must not appear (another account leaking in)
  expect_focus     account keys the rewrite must narrow the search to
  expect_not_found the answer must say the data does not hold it
  expect_canned    "greeting" or "assistant": a fixed reply, no search
  (none of these)  a deep question: read by hand; the run records time and checks

BASELINE=1 also asks today's single-account Strategy Chat (single-account
questions only) for comparison.
"""

import json
import os
import sys
import time
from concurrent.futures import ThreadPoolExecutor

import rag_common as rc

from app.services.rag import answer

NOT_FOUND = ("not found in the data", "isn't covered", "is not covered", "does not contain",
             "doesn't contain", "no information", "not available in", "does not include",
             "does not specify", "not specified", "does not state", "doesn't state",
             "does not mention", "not among the selected", "not mentioned",
             "not found in the provided")


def score(q, text, rag, acc):
    t = text.lower()
    if q.get("expect_canned"):
        cat = rag["rewritten"]["category"] if rag else None
        return {"pass": cat == q["expect_canned"] and not (rag or {}).get("evidence"),
                "hits": {"category": cat}}
    hits = {p: any(alt.lower() in t for alt in p.split("|")) for p in q.get("expect_all", [])}
    ok = all(hits.values()) if hits else True
    if q.get("expect_focus") and rag is not None:
        hits["focus"] = sorted(rag["rewritten"].get("account_ids") or []) == sorted(
            acc[a] for a in q["expect_focus"])
        ok = ok and hits["focus"]
    if q.get("expect_none"):
        hits["leak"] = [w for w in q["expect_none"] if w.lower() in t]
        ok = ok and not hits["leak"]
    if q.get("expect_not_found"):
        hits["not_found"] = any(p in t for p in NOT_FOUND)
        ok = ok and hits["not_found"]
    graded = any(k in q for k in ("expect_all", "expect_none", "expect_focus", "expect_not_found"))
    return {"pass": ok if graded else None, "hits": hits}


def baseline(s, aid, question):
    t0 = time.time()
    r = s.post(f"{rc.api_base()}/accounts/{aid}/widgets/strategy_chat/ask",
               json={"messages": [{"role": "user", "content": question}], "mode": "advisor"},
               timeout=300)
    data = rc.unwrap(r) if r.status_code == 200 else {}
    text = data.get("answer") if isinstance(data, dict) else None
    gen = (data.get("generation") or {}) if isinstance(data, dict) else {}
    return {"status": r.status_code, "ms": int((time.time() - t0) * 1000),
            "text": text if isinstance(text, str) else json.dumps(data, ensure_ascii=False)[:4000],
            "available": data.get("available") if isinstance(data, dict) else None,
            "tokens": gen.get("tokens") or {}, "attempts": len(gen.get("attempts") or []),
            "segments_dropped": gen.get("segments_dropped", 0)}


def main():
    if len(sys.argv) < 2:
        sys.exit(__doc__)
    d = rc.data_dir()
    set_path = d / sys.argv[1]
    qset = json.loads(set_path.read_text(encoding="utf-8"))
    acc = qset["accounts"]
    qs = [q for q in qset["questions"] if len(sys.argv) < 3 or q["id"] in sys.argv[2:]]
    use_baseline = os.environ.get("BASELINE") == "1"
    s = rc.session(prefer_admin=os.environ.get("BASELINE_ADMIN") == "1") if use_baseline else None
    answer.account_names(list(acc.values()))     # warm the connections once

    def run(q):
        ids = list(acc.values()) if q["accounts"] == ["ALL"] else [acc[k] for k in q["accounts"]]
        t0 = time.time()
        try:
            rag = answer.ask(q["q"], ids, history=q.get("history"), facts_for=rc.facts_from_files)
        except Exception as exc:
            ms = int((time.time() - t0) * 1000)
            print(f'{q["id"]:5} {q.get("type", ""):14} ERROR {type(exc).__name__} after {ms} ms',
                  flush=True)
            return {"id": q["id"], "type": q.get("type", ""), "q": q["q"],
                    "rag": {"text": "", "error": f"{type(exc).__name__}: {str(exc)[:300]}",
                            "ms": {"total_ms": ms}, "tokens": [0, 0], "check": [],
                            "keyword_query": "", "rewritten": {}, "evidence": [],
                            "score": {"pass": False, "hits": {"error": True}}}}
        rec = {"id": q["id"], "type": q.get("type", ""), "q": q["q"],
               "rag": {"text": rag["answer"], "rewritten": rag["rewritten"],
                       "keyword_query": rag["keyword_query"],
                       "ms": {k: rag[k] for k in ("rewrite_ms", "search_ms", "answer_ms",
                                                  "total_ms")},
                       "tokens": [rag["tokens_in"], rag["tokens_out"]],
                       "check": rag["check"]["problems"], "repair": rag.get("repair"),
                       "evidence": [f'{e["account_name"][:14]} | {e["section"][:45]} | '
                                    f'{e["item"][:60]}' for e in rag["evidence"]],
                       "score": score(q, rag["answer"], rag, acc)}}
        if use_baseline and len(ids) == 1 and not q.get("history"):
            b = baseline(s, ids[0], q["q"])
            b["score"] = score(q, b["text"], None, acc)
            rec["baseline"] = b
        r = rec["rag"]
        print(f'{q["id"]:5} {q.get("type", ""):14} pass={r["score"]["pass"]!s:5} '
              f'{r["ms"]["total_ms"]:6} ms  tokens {r["tokens"][0]:6}/{r["tokens"][1]:5}  '
              f'checks {len(r["check"]):2}', flush=True)
        return rec

    with ThreadPoolExecutor(int(os.environ.get("RAG_EVAL_THREADS", "4"))) as pool:
        out = list(pool.map(run, qs))
    res = d / set_path.name.replace("_set", "").replace(".json", "_results.json")
    res.write_text(json.dumps(out, ensure_ascii=False, indent=1, default=str), encoding="utf-8")
    graded = [r for r in out if r["rag"]["score"]["pass"] is not None]
    times = sorted(r["rag"]["ms"]["total_ms"] for r in out if r["rag"]["tokens"][0])
    errors = [r["id"] for r in out if r["rag"].get("error")]
    if errors:
        print("errors:", errors)
    print(f'\npassed {sum(r["rag"]["score"]["pass"] for r in graded)}/{len(graded)} graded '
          f'| {len(out) - len(graded)} to read by hand '
          f'| median {times[len(times) // 2] if times else 0} ms | -> {res}')


if __name__ == "__main__":
    main()
