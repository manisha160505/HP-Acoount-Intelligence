# Multi-account chat (RAG) - test kit

A test of the multi-account Strategy Chat before it is built into the app: the
accounts' dashboards are cut into chunks, indexed in Vertex AI Vector Search
2.0, and questions are answered from the chunks that a hybrid search returns.
No endpoint or UI in the app yet; this folder runs it on a laptop.

## Status: not ready to merge yet

The code works and is tested (10 accounts), but it is not part of the app yet.
The number of accounts is not the reason: more accounts are a `fetch`, `chunk`,
`sync` with no code change. What is missing:

1. **Connected to the app, switched off.** `POST /api/v1/portfolio-chat/ask` and the
   "Ask across accounts" page (`/portfolio-chat`, a button on the Accounts page) run only
   when `RAG_CHAT_ENABLED=1` and the collection settings are set; otherwise the button is
   hidden and the endpoint answers 404.
2. **Account access.** The endpoint checks every requested id with the dashboard's own
   rule (`access.allowed_account_ids`) and refuses the request if any is not the user's.
   The test page in this folder still lets you pick any account.
3. **Automatic index updates.** Built (`rag/indexer.py`): each regeneration commit marks
   the account; once it has been quiet for 2 minutes its chunks are rebuilt from the same
   read the dashboard serves and only that account's changed chunks are replaced. A closed
   account's chunks are removed. On with `RAG_INDEX_ENABLED=1`. Still to do: create the
   production collection and load it (`scripts/rag_index.py create` / `backfill`, about
   USD 6-7 for every account), which needs a go-ahead.
4. **New packages.** `google-cloud-vectorsearch` and `google-genai` are added to
   `requirements.txt`, so the server would install them on its next deploy.

Plan: review and approve this, then on the same branch add the endpoint (with
the account access check) and the UI, and merge it as one working feature.

The service code is in `src/app/services/rag/`:

| File | What it does |
|---|---|
| `chunks.py` | Cuts one account's widgets into chunks: one per person, news signal, play, objection card, block of intent topics, or widget overview. Adds one **Account Overview** chunk per account (rankings, urgency, plays in dashboard order). Withholds an urgency score the dashboard does not publish. |
| `store.py` | The Vertex collection: create, sync, delete; search = meaning search + keyword search, merged (RRF) and re-ranked (Vertex ranker), filtered to the selected accounts. |
| `facts.py` | Per account: published urgency score (`urgency_of`), #1 play, its products and the category intent, read from the stored widgets (the test kit reads the fetched files). |
| `access.py` | The accounts a question may search: the user's own, checked on the server. |
| `answer.py` | The pipeline: rewrite (follow-ups, greetings, off-topic, account groups, search terms) -> search -> evidence -> Gemini answer with [E#] citations -> guards and checks -> Sources list. |

How a question is answered:

1. **Rewrite** (Gemini, JSON): the type of message (greeting, about-the-assistant, off-topic,
   unclear, question), a standalone question for follow-ups, which accounts it is about
   (names, countries, industries), and keyword search terms. Greetings, off-topic messages
   and junk get a fixed reply: no search, no cost.
2. **Search**: hybrid search over the selected accounts. "Who" questions also search the
   stakeholder maps; "all / every / across my accounts" questions also run a small search per
   account, so every account is represented.
3. **Evidence**: the Account Overview of each selected account, plus two blocks computed in
   code: a **Portfolio summary** (built from `facts.py`, not from chunk text) (urgency ranking, average, #1 plays counted by product,
   category intent rankings; unscored accounts listed apart) and an **HP competitors** note
   when a selected account competes with HP.
4. **Answer** (Gemini, temperature 0, at most 4,096 output tokens) with today's date, then:
   citations split and capped at 3, tables de-padded, a guard that removes any sentence giving
   an unscored account an urgency score (with a note why), and the checker: a cited figure not
   in the cited evidence, a wrong account, a priority or rank mismatch, or an uncited sentence
   naming something that is in no evidence (uncited conclusions are allowed).
5. **Repair**: if the checker fails, one retry with the failing sentences named; sentences
   still failing are dropped (with empty headings); if nothing factual is left, the answer is
   refused. The result's `repair` records it. In tests about 6% of answers retried. If Gemini
   fails, the seller gets a "try a narrower question" message, not an error.
6. **Logging**: each question logs its category, the rewritten question and the accounts the
   rewrite narrowed it to.

## Setup

1. Python packages: `pip install -r requirements.txt` (adds `google-cloud-vectorsearch`, `google-genai`).
2. Google sign-in with access to the project:
   `gcloud auth application-default login`
3. Settings, in the environment or `hp-backend/.env` (gitignored):

| Name | Value |
|---|---|
| `RAG_GCP_PROJECT` | Google Cloud project of the collection |
| `RAG_LOCATION` | `asia-southeast1` (default; Vector Search 2.0 is not offered in Mumbai) |
| `RAG_COLLECTION` | collection id, default `rag-test` (the existing test collection is `rag-test-2acc`) |
| `RAG_TEST_DIR` | a folder OUTSIDE the repo for client data, default `~/hp-rag-test` |
| `HP_ADMIN_EMAIL` / `HP_ADMIN_PASSWORD` | a site login that can see the accounts (or `HP_SITE_EMAIL` / `HP_SITE_PASSWORD`) |
| `RAG_SITE_API` | optional, default the live site API |
| `RAG_GEMINI_LOCATION` | optional, default `RAG_LOCATION` |
| `RAG_ANSWER_MODEL` | optional, default `gemini-2.5-flash`. A Pro model runs with its default thinking (it cannot turn thinking off); 2.5 Pro and Gemini 3 were not enabled for the test project in any Asian region |
| `RAG_THINKING_BUDGET` | optional, default `0`; thinking tokens for the answer step (1,024 did not help in testing) |
| `RAG_EVAL_THREADS` | optional, default `4`; questions run in parallel by `run_eval.py` (use 2 on a laptop short of memory) |

The project needs the APIs `vectorsearch.googleapis.com`, `discoveryengine.googleapis.com`
(the ranker) and `aiplatform.googleapis.com` (embeddings, Gemini).

## Run

From `hp-backend/`:

```
python scripts/rag_test/rag_test.py list                          # accounts the login can see
python scripts/rag_test/rag_test.py fetch "ACME CORP" "CONTOSO"     # read-only GETs, saved to RAG_TEST_DIR/data
python scripts/rag_test/rag_test.py chunk                         # -> RAG_TEST_DIR/chunks.jsonl
python scripts/rag_test/rag_test.py create                        # once per collection
python scripts/rag_test/rag_test.py sync                          # adds new/changed chunks, removes stale
python scripts/rag_test/chat_server.py                            # http://127.0.0.1:8765
```

To use the existing test collection, set `RAG_COLLECTION=rag-test-2acc`, fetch
and chunk the same accounts, and run `sync` (it only sends what differs).

Other commands:

```
python scripts/rag_test/rag_test.py ask "Which of my accounts is most urgent?" [name part ...]
python scripts/rag_test/rag_test.py keywords "Which accounts use Dell EMC?"   # what keyword search finds
python scripts/rag_test/run_eval.py my_set.json [ids ...]                       # a question set
BASELINE=1 python scripts/rag_test/run_eval.py my_set.json                      # + today's chat (bash; PowerShell: $env:BASELINE=1 first)
python scripts/rag_test/rag_test.py delete                                      # delete the collection
```

Question sets: copy `questions.example.json` to `RAG_TEST_DIR`, fill in real
accounts and checked answers. Keep real sets, fetched data, chunks and results
out of the repo: they are client data.

## Notes from testing (10 accounts, 2,889 chunks)

- **Keyword search needs every word of its query to match.** A whole question
  finds nothing, so the rewrite step also returns search terms (names,
  vendors, products, acronyms and their other forms) and they are joined with
  OR. Before this, 36 of 44 test questions got nothing from the keyword half.
- The first question after a start takes 15-25 s (connections, sign-in);
  then about 3 s, 5-10 s for long plans.
- About 20k input tokens per question, against about 113k for one account in
  today's single-account chat.
- Cost (list prices): about USD 0.01 per question; indexing about USD 0.10 per
  1,000 chunks; the ranker is free up to 80,000 calls a month.
- Rules the model did not keep reliably are done in code: the ranking, average and counts
  (portfolio summary), the competitor flag, and the unscored-score guard. For an unscored
  account the urgency formula and driver weights are also left out of the chunks: with them,
  the model worked the withheld score out again.
- Question types tested: facts, rankings and maths, cross-account, follow-ups, keywords,
  people, deep strategy, sales tasks (battle cards, email cadences, 30-60-90 plans, meeting
  prep), languages (Thai, Korean, Hinglish), and guardrails (prompt injection, leaking the
  prompt or hidden data, other accounts, false premises, made-up facts, off-topic, junk).
