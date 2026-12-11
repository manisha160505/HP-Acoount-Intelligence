"""Shared settings for the multi-account chat test scripts.

Everything the scripts read or write about accounts lives in RAG_TEST_DIR,
outside the repo (it is client data):
  data/*.json            fetched dashboards, one file per account
  chunks.jsonl           the chunks loaded into the collection
  *_set.json             question sets (see questions.example.json)
  *_results.json         test results
  chat_log.jsonl         questions asked on the chat page

Settings are read from the environment, then from hp-backend/.env for names
not set there (values are never printed).
"""

import os
import re
import sys
from pathlib import Path

BACKEND = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(BACKEND / "src"))

API_DEFAULT = "https://hp.abx.220.bridgeai.ai/api/v1"
FEATURES = ["executive_dashboard", "recent_news_signals", "intent_demand_signals",
            "solution_narrative_opportunity_map", "stakeholder_map", "tech_landscape",
            "objection_playbook"]


def _load_env_file() -> None:
    path = BACKEND / ".env"
    if not path.exists():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        m = re.match(r"\s*([A-Z][A-Z0-9_]*)\s*=\s*(.*)", line)
        if m and m[1] not in os.environ:
            os.environ[m[1]] = m[2].strip().strip("\"'")


_load_env_file()


def data_dir() -> Path:
    d = Path(os.environ.get("RAG_TEST_DIR") or Path.home() / "hp-rag-test").expanduser()
    repo = BACKEND.parent.resolve()
    if d.resolve() == repo or repo in d.resolve().parents:
        sys.exit(f"RAG_TEST_DIR ({d}) is inside the repo; it holds client data. Pick a folder outside it.")
    (d / "data").mkdir(parents=True, exist_ok=True)
    return d


def api_base() -> str:
    return os.environ.get("RAG_SITE_API", API_DEFAULT).rstrip("/")


def login_pair(prefer_admin: bool = True):
    """(email, password) for the site: HP_ADMIN_* if set, else HP_SITE_*."""
    order = ("HP_ADMIN", "HP_SITE") if prefer_admin else ("HP_SITE", "HP_ADMIN")
    for p in order:
        email, pw = os.environ.get(p + "_EMAIL"), os.environ.get(p + "_PASSWORD")
        if email and pw:
            return email, pw
    sys.exit("Set HP_ADMIN_EMAIL/HP_ADMIN_PASSWORD or HP_SITE_EMAIL/HP_SITE_PASSWORD "
             "(environment or hp-backend/.env).")


def session(prefer_admin: bool = True):
    """A logged-in requests session for the site API."""
    import requests

    email, pw = login_pair(prefer_admin)
    s = requests.Session()
    r = s.post(api_base() + "/auth/login", json={"email": email, "password": pw}, timeout=30)
    if r.status_code != 200:
        sys.exit(f"login failed: HTTP {r.status_code}")
    s.headers["Authorization"] = "Bearer " + unwrap(r)["access_token"]
    return s


def unwrap(r):
    """The API wraps bodies as {success, data, error, meta}."""
    body = r.json()
    return body.get("data") if isinstance(body, dict) and "success" in body else body


def read_chunks() -> list:
    import json

    path = data_dir() / "chunks.jsonl"
    if not path.exists():
        sys.exit(f"{path} not found: run `rag_test.py chunk` first.")
    with path.open(encoding="utf-8") as f:
        return [json.loads(line) for line in f]


def accounts_in_chunks() -> dict:
    """account_id -> name for every account in chunks.jsonl."""
    return dict(sorted(((c["account_id"], c["account_name"]) for c in read_chunks()
                        if c.get("widget_key") == "account_overview"), key=lambda kv: kv[1]))


_FACTS: dict = {}


def facts_from_files(account_ids) -> dict:
    """account_id -> facts (services/rag/facts.py), from the fetched dashboard
    files: the test kit's stand-in for the app's widget store."""
    import json

    from app.services.rag import facts

    if not _FACTS:
        for f in sorted((data_dir() / "data").glob("*.json")):
            doc = json.loads(f.read_text(encoding="utf-8"))
            acc = doc["account"]
            _FACTS[str(acc.get("id") or acc.get("_id"))] = facts.from_features(
                acc["name"], doc["features"])
    return {a: _FACTS[a] for a in account_ids if a in _FACTS}
