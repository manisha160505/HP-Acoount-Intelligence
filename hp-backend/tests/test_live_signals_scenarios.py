"""The monthly Live Signals refresh (scripts/live_signals), whole scenarios with
a stubbed Gemini and a fake platform API - the cases the PR review of
2 Dec 2026 asked for: verdict misnumbering, headline/evidence mismatch,
placeholder and period-end dates, the subsidiary rule, a transitive merge
chain, a missing history file, the empty-file guard, upload retry, rollback
twice, and the report's failure rules.

Run: python -m pytest tests/test_live_signals_scenarios.py -v
"""

import argparse
import csv
import hashlib
import importlib.util
import json
import os
import sys
from types import SimpleNamespace

import pytest

HERE = os.path.dirname(__file__)
SCRIPTS = os.path.join(HERE, "..", "..", "scripts", "live_signals")
sys.path.insert(0, os.path.join(HERE, "..", "src"))
sys.path.insert(0, SCRIPTS)


def _load(name):
    spec = importlib.util.spec_from_file_location(name, os.path.join(SCRIPTS, name + ".py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


fetch = _load("fetch_news")
load = _load("load_news")
report = _load("report")

ACC = {"display_name": "ANZ New Zealand", "domain": "anz.co.nz", "country": "NZ", "account_slug": "C",
       "parent_child_role": "Child", "group_members": [("ANZ Group", "Parent", "AU")]}
CUTOFF = "2025-12-02"


def _payload(user: str) -> list[dict]:
    """The items a prompt carried (they are sent as JSON after a label)."""
    return json.loads(user[user.index("["):])


class FakeGemini:
    """Answers like Gemini would, from a table keyed by URL. With misnumber=True
    every answer in a batch of several is written about the next item - the
    v2 sample's failure - while a one-item call is answered correctly."""

    def __init__(self, verdicts=None, checks=None, misnumber=False):
        self.verdicts, self.checks, self.misnumber, self.calls = verdicts or {}, checks or {}, misnumber, 0

    def json(self, system, user):
        self.calls += 1
        items = _payload(user)
        out = []
        for i, it in enumerate(items):
            src = items[(i + 1) % len(items)] if self.misnumber and len(items) > 1 else it
            if system.startswith(fetch.CHECK_SYSTEM[:40]):
                out.append({"n": i, "url": src["url"], **self.checks.get(src["url"], {"same_story": True,
                                                                                         "date_ok": True})})
            else:
                text = src.get("article_text", "")
                out.append({"n": i, "url": src["url"], "keep": True, "belongs_to": "account", "about_account": "",
                            "topic": "product_service_launch", "date_basis": "article_text",
                            "date_precision": "day", "headline": "MODEL: " + src["headline"],
                            "evidence": text.split(". ")[0] + ".", "summary": "s", "confidence": "High",
                            **self.verdicts.get(src["url"], {})})
        return {"items": out}


def cand(url, title, text, published, found_by="exa"):
    return {"url": url, "title": title, "text": text, "published": published, "publisher": "",
            "found_by": found_by, "group_hint": ""}


LOOP = cand("https://a.com/loop", "ANZ Loop puts cash back into wallets of customers",
            "ANZ Loop now gives customers cash back automatically on eligible purchases. Published 30 April 2026.",
            "2026-04-30")
DUNEDIN = cand("https://b.com/dunedin", "ANZ proposes closing its Dunedin contact centre",
               "ANZ is considering closing its Dunedin contact centre and moving the jobs. Published 12 May 2026.",
               "2026-05-12")


# --- H1: verdicts that land on the wrong article -----------------------------

def test_misnumbered_answers_never_mix_two_stories():
    gem = FakeGemini(verdicts={LOOP["url"]: {"event_date": "2026-04-30"},
                               DUNEDIN["url"]: {"event_date": "2026-05-12"}}, misnumber=True)
    dropped = []
    kept = {k["url"]: k for k in fetch.validate(gem, ACC, [LOOP, DUNEDIN], CUTOFF, dropped)}
    assert set(kept) == {LOOP["url"], DUNEDIN["url"]}
    for c in (LOOP, DUNEDIN):
        row = kept[c["url"]]
        assert row["headline"] == c["title"]                   # the article's own headline
        assert fetch.is_verbatim(row["evidence"], c["text"])   # evidence from the same article
    assert kept[DUNEDIN["url"]]["event_date"] == "2026-05-12"


def test_a_row_whose_link_is_another_story_is_dropped():
    rows = [{**LOOP, "headline": LOOP["title"], "event_date": "2026-04-30", "evidence": "x"},
            {**DUNEDIN, "headline": "ANZ NZ half-year results", "event_date": "2026-05-12", "evidence": "y"}]
    gem = FakeGemini(checks={DUNEDIN["url"]: {"same_story": False, "date_ok": True, "reason": "about Dunedin"}},
                     misnumber=True)
    dropped = []
    out = fetch.headline_check(gem, ACC, rows, dropped)
    assert [r["url"] for r in out] == [LOOP["url"]]
    assert dropped[0]["reason"].startswith("headline_mismatch")


# --- H4: placeholder, period-end, future and old dates ------------------------

def _one(c, verdict):
    dropped = []
    kept = fetch.validate(FakeGemini(verdicts={c["url"]: verdict}), ACC, [c], CUTOFF, dropped)
    return (kept[0] if kept else None), dropped


def test_a_grounded_first_of_month_date_is_not_used():
    grounded = {**cand("https://news.example.com/story", "ANZ NZ opens an AI hub in Auckland",
                       "ANZ NZ opened an AI hub in Auckland for its engineers in 2026. More text here.", "2026-09-01",
                       found_by="google_search_gemini")}
    row, dropped = _one(grounded, {"event_date": "2026-09-01"})
    assert row is None and dropped[0]["reason"].startswith(("placeholder_date", "date_unconfirmed"))
    # When the link itself carries the day, that day is used and the row says so.
    dated = {**grounded, "url": "https://news.example.com/2026/09/14/story"}
    row, _ = _one(dated, {"event_date": "2026-09-01"})
    assert row["event_date"] == "2026-09-14" and row["date_note"]


def test_a_period_end_is_never_the_event_date():
    results = cand("https://a.com/results", "ANZ NZ 2026 half-year results",
                   "ANZ NZ today reported its result for the half-year to 31 March. Published in May 2026.", "2026-05-07")
    row, _ = _one(results, {"event_date": "2026-03-31", "date_precision": "period",
                            "date_stated": "half-year to 31 March"})
    assert row["event_date"] == "2026-05-07" and "half-year" in row["date_note"]
    # Given as a day but not stated in the evidence: the publication day instead.
    row, _ = _one(results, {"event_date": "2026-03-31"})
    assert row["event_date"] == "2026-05-07"
    # Stated in the evidence: kept.
    stated = {**results, "text": "On 31 March 2026 ANZ NZ completed the sale of its unit. More text here."}
    row, _ = _one(stated, {"event_date": "2026-03-31"})
    assert row["event_date"] == "2026-03-31"


def test_future_and_old_dates_are_dropped():
    row, dropped = _one(LOOP, {"event_date": "2099-01-05"})
    assert row is None and dropped[0]["reason"].startswith(("future_date", "date_conflict"))
    old = cand("https://www.ricos.co.jp/en/updates/mazda-ai-cae-accelerate20250318/", "Mazda accelerates CAE with AI",
               "Mazda uses AI to accelerate CAE simulations across its design teams. More text here, 2026.", "2026-08-07")
    row, dropped = _one(old, {"event_date": "2026-08-07"})
    assert row is None and dropped[0]["reason"].startswith("old_article")


# --- H2 / H3: the article lookup and grounded sources -------------------------

def test_a_formulaic_headline_does_not_take_another_article():
    c = {"title": "Mazda names new CFO - Nikkei Asia", "publisher_site": "asia.nikkei.com"}
    assert not fetch.same_article(c, {"title": "Mazda names new CTO", "url": "https://asia.nikkei.com/a"})
    assert not fetch.same_article(c, {"title": "Mazda names new CFO", "url": "https://other.com/a"})
    assert fetch.same_article(c, {"title": "Mazda names new CFO", "url": "https://asia.nikkei.com/b"})


def test_grounded_items_get_their_own_source_or_none():
    chunks = [{"title": "reuters.com", "uri": "u1"}, {"title": "reuters.com", "uri": "u2"}]
    supports = [{"segment": {"text": '"headline": "ANZ opens hub"'}, "groundingChunkIndices": [0]},
                {"segment": {"text": '"headline": "ANZ hires CIO"'}, "groundingChunkIndices": [0, 1]}]
    used = set()
    assert fetch.grounded_link({"headline": "ANZ opens hub", "outlet": "Reuters"}, chunks, supports, used) == "u1"
    assert fetch.grounded_link({"headline": "ANZ hires CIO", "outlet": "Reuters"}, chunks, supports, used) == "u2"
    assert fetch.grounded_link({"headline": "ANZ opens hub", "outlet": ""}, chunks, supports, set()) == ""


# --- merge -------------------------------------------------------------------

def test_a_transitive_chain_is_confirmed_before_merging(monkeypatch):
    items = [{"url": "https://a.com/%d" % i, "headline": h, "event_date": d, "topic": "executive_leadership_change"}
             for i, (h, d) in enumerate([("Kelleher named CEO", "2026-06-01"), ("ANZ NZ picks Kelleher", "2026-06-02"),
                                         ("ANZ NZ names new CRO", "2026-06-04")])]
    calls = []

    def groups(_gem, _items, ids):
        calls.append(list(ids))
        # Batch calls see A~B and B~C; the confirming call sees all three.
        return [[ids[0], ids[1]]] if len(calls) > 2 else [[ids[0], ids[1]], [ids[1], ids[2]]]
    monkeypatch.setattr(fetch, "_same_event_groups", groups)
    out = fetch.merge_events(PairsByName("Kelleher"), items)
    assert sorted(o["url"] for o in out) == ["https://a.com/0", "https://a.com/2"]


class PairsByName:
    """Answers the pair questions: the same event only when both headlines
    carry the given name (every join is a confirmed pair, merge v2)."""

    def __init__(self, name):
        self.name, self.meter = name, fetch.Meter()

    def json(self, system, user):
        items = json.loads(user[user.index("["):])
        if "Pairs:" in user:
            return {"pairs": [{"id": p["id"], "same_event": self.name in p["a"]["headline"]
                               and self.name in p["b"]["headline"]} for p in items]}
        return {"groups": []}


# --- H6: history -------------------------------------------------------------

def _news_csv(path, rows):
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", newline="", encoding="utf-8") as fh:
        w = csv.DictWriter(fh, fieldnames=["event_headline", "event_url", "event_date"])
        w.writeheader()
        for i in range(rows):
            w.writerow({"event_headline": "h%d" % i, "event_url": "https://x.com/%d" % i, "event_date": "2026-11-01"})
    return path


def test_history_comes_from_the_last_loaded_run_not_the_last_folder(tmp_path):
    runs = tmp_path / "runs"
    (runs / "_state").mkdir(parents=True)
    good = _news_csv(runs / "run_202610" / "S" / "google_news.csv", 3)
    (runs / "run_202611").mkdir()   # the account failed in November: no file
    (runs / "_state" / "S.json").write_text(json.dumps({"run": "run_202610"}))
    args = argparse.Namespace(state_dir=str(runs / "_state"), previous_run=str(runs / "run_202611"))
    assert fetch.history_file(args, "S") == (good, "run_202610")
    # A state naming a run whose file is gone stops the account (its live news stays).
    (runs / "_state" / "S.json").write_text(json.dumps({"run": "run_202609"}))
    with pytest.raises(RuntimeError):
        fetch.history_file(args, "S")
    # No state yet: the fallback, else none.
    assert fetch.history_file(args, "T")[1] == "none (first run)"


# --- the loader against a fake platform --------------------------------------

class Resp:
    def __init__(self, status, data=None, content=b""):
        self.status_code, self._data, self.content = status, data, content
        self.ok = status < 400
        self.text = json.dumps(data) if data is not None else ""

    def json(self):
        return {"success": True, "data": self._data}

    def raise_for_status(self):
        if not self.ok:
            raise RuntimeError("HTTP %s" % self.status_code)


class FakePlatform:
    def __init__(self, accounts):
        self.accounts = accounts          # id -> name
        self.files, self.uploads = [], 0
        self.fail_after_commit = 0
        self.refresh_status = "SUCCEEDED"

    def add(self, account_id, content):
        f = {"id": "f%d" % (len(self.files) + 1), "account_id": account_id, "dataset_key": "google_news",
             "status": "active", "content": content, "content_sha256": hashlib.sha256(content).hexdigest(),
             "row_count": max(0, content.count(b"\n") - 1)}
        self.files.append(f)
        return f

    def active(self, account_id):
        return [f for f in self.files if f["account_id"] == account_id and f["status"] == "active"]

    def call(self, method, path, retry=True, **kw):
        parts = path.strip("/").split("/")
        if path == "/accounts":
            return Resp(200, [{"id": i, "name": n} for i, n in self.accounts.items()])
        if parts[0] == "accounts" and method == "GET" and len(parts) == 3:
            return Resp(200, [{k: v for k, v in f.items() if k != "content"} for f in self.active(parts[1])])
        if parts[0] == "accounts" and method == "GET" and parts[3] == "download":
            act = self.active(parts[1])
            return Resp(200, content=act[0]["content"]) if act else Resp(404)
        if parts[0] == "accounts" and method == "POST":
            self.uploads += 1
            replace = kw["data"].get("file_id_to_replace")
            old = None
            if replace:
                old = next((f for f in self.active(parts[1]) if f["id"] == replace), None)
                if old is None:
                    return Resp(409, {"detail": "not active"})
            new = self.add(parts[1], kw["files"]["file"][1])
            if old:
                old["status"] = "replaced"
            if self.fail_after_commit:
                self.fail_after_commit -= 1
                return Resp(502)
            return Resp(201, {k: v for k, v in new.items() if k != "content"})
        if path == "/regeneration":
            return Resp(201, {"_id": "r1", "status": "PLANNED"})
        if path == "/regeneration/preview":
            return Resp(200, {"plan": []})
        if path == "/regeneration/r1":
            return Resp(200, {"status": self.refresh_status})
        raise AssertionError("unexpected call %s %s" % (method, path))


def _setup(tmp_path, rows_by_slug, run="run_202612"):
    runs = tmp_path / "runs"
    run_dir = runs / run
    run_dir.mkdir(parents=True, exist_ok=True)
    reps = []
    for slug, rows in rows_by_slug.items():
        _news_csv(run_dir / slug / "google_news.csv", rows)
        reps.append({"account_slug": slug, "rows_written": rows})
    (run_dir / "run_report.json").write_text(json.dumps(reps))
    accounts = tmp_path / "accounts.csv"
    with accounts.open("w", newline="", encoding="utf-8") as fh:
        w = csv.DictWriter(fh, fieldnames=["account_slug", "sales_territory_name"])
        w.writeheader()
        for slug in rows_by_slug:
            w.writerow({"account_slug": slug, "sales_territory_name": slug + " - X"})
    return run_dir


def _args(run_dir, tmp_path, **kw):
    base = {"run_dir": str(run_dir), "state_dir": "", "accounts": None,
            "accounts_file": str(tmp_path / "accounts.csv"), "allow_name_fallback": False, "dry_run": False,
            "force": False, "allow_multiple": False, "no_refresh": False, "wait": 0}
    return argparse.Namespace(**{**base, **kw})


@pytest.fixture
def platform(monkeypatch, tmp_path):
    monkeypatch.setattr(load.time, "sleep", lambda _s: None)
    p = FakePlatform({"id-%s" % s: "%s - X" % s for s in "ABCDE"})
    live = _news_csv(tmp_path / "live.csv", 40).read_bytes()  # each account's live file: 40 rows
    for s in "ABCDE":
        p.add("id-" + s, live)
    return p


def test_an_empty_file_does_not_replace_live_news(tmp_path, platform):
    run_dir = _setup(tmp_path, {"A": 0, "B": 30, "C": 30, "D": 30, "E": 30})
    assert load.cmd_load(_args(run_dir, tmp_path), platform) == 2
    manifest = {m["account_slug"]: m for m in json.loads((run_dir / "load_manifest.json").read_text())}
    assert manifest["A"]["result"].startswith("FAILED") and manifest["B"]["result"] == "loaded"
    assert platform.active("id-A")[0]["row_count"] == 40


def test_when_many_files_shrink_nothing_is_loaded(tmp_path, platform):
    run_dir = _setup(tmp_path, {"A": 0, "B": 3, "C": 30, "D": 30, "E": 30})
    assert load.cmd_load(_args(run_dir, tmp_path), platform) == 1
    assert platform.uploads == 0


def test_an_upload_that_landed_despite_a_502_is_not_sent_twice(tmp_path, platform):
    run_dir = _setup(tmp_path, {"A": 30})
    platform.fail_after_commit = 1
    assert load.cmd_load(_args(run_dir, tmp_path, accounts=["A"]), platform) == 0
    assert platform.uploads == 1 and len(platform.active("id-A")) == 1
    assert platform.active("id-A")[0]["row_count"] == 30


def test_rollback_restores_once_and_refuses_after_a_newer_run(tmp_path, platform):
    original = platform.active("id-A")[0]["content"]
    run1 = _setup(tmp_path, {"A": 30}, run="run_202611")
    assert load.cmd_load(_args(run1, tmp_path), platform) == 0
    state = tmp_path / "runs" / "_state" / "A.json"
    assert json.loads(state.read_text())["run"] == "run_202611"
    assert load.cmd_rollback(_args(run1, tmp_path), platform) == 0
    assert platform.active("id-A")[0]["content"] == original and json.loads(state.read_text()) == {}
    # Twice: nothing happens, still one live file.
    assert load.cmd_rollback(_args(run1, tmp_path), platform) == 0
    assert len(platform.active("id-A")) == 1 and platform.active("id-A")[0]["content"] == original
    # Load again, then a newer run: the older one can no longer be rolled back.
    run2 = _setup(tmp_path, {"A": 31}, run="run_202612")
    (run1 / "load_manifest.json").unlink()
    assert load.cmd_load(_args(run1, tmp_path), platform) == 0
    assert load.cmd_load(_args(run2, tmp_path), platform) == 0
    assert load.cmd_rollback(_args(run1, tmp_path), platform) == 2
    assert platform.active("id-A")[0]["row_count"] == 31


def test_a_dry_run_changes_nothing_and_is_not_a_previous_run(tmp_path, platform):
    run_dir = _setup(tmp_path, {"A": 30})
    assert load.cmd_load(_args(run_dir, tmp_path, dry_run=True), platform) == 0
    assert platform.uploads == 0 and not (run_dir / "load_manifest.json").exists()
    assert (run_dir / "load_manifest.dryrun.json").exists()
    assert not (tmp_path / "runs" / "_state" / "A.json").exists()


def test_a_resumed_load_skips_what_was_loaded(tmp_path, platform):
    run_dir = _setup(tmp_path, {"A": 30, "B": 30})
    assert load.cmd_load(_args(run_dir, tmp_path), platform) == 0
    assert load.cmd_load(_args(run_dir, tmp_path), platform) == 0
    assert platform.uploads == 2
    results = {m["result"] for m in json.loads((run_dir / "load_manifest.json").read_text())}
    assert results == {"already loaded"}


def test_a_failed_refresh_fails_the_load(tmp_path, platform):
    run_dir = _setup(tmp_path, {"A": 30})
    platform.refresh_status = "COMPLETED_WITH_FAILURES"
    assert load.cmd_load(_args(run_dir, tmp_path, wait=1), platform) == 2


# --- H8: the report ----------------------------------------------------------

def test_no_manifest_after_a_load_is_a_failure(tmp_path):
    run_dir = _setup(tmp_path, {"A": 30})
    text, failed = report.internal_report(run_dir, load_exit=1)
    assert failed and "no load manifest" in text


def test_the_client_summary_counts_only_loaded_accounts_and_web_links(tmp_path):
    run_dir = tmp_path / "run"
    for slug, url in (("A", "javascript:alert(1)"), ("B", "https://ok.com/x")):
        path = run_dir / slug / "google_news.csv"
        path.parent.mkdir(parents=True)
        with path.open("w", newline="", encoding="utf-8") as fh:
            w = csv.DictWriter(fh, fieldnames=["event_headline", "event_url", "event_date", "found_by"])
            w.writeheader()
            w.writerow({"event_headline": "h", "event_url": url, "event_date": "2026-11-01", "found_by": "exa"})
    (run_dir / "run_report.json").write_text(json.dumps([{"account_slug": "A"}, {"account_slug": "B"},
                                                         {"account_slug": "C"}]))
    # No manifest: nothing reached the dashboard.
    assert "Accounts refreshed: <b>0</b>" in report.client_summary(run_dir)
    (run_dir / "load_manifest.json").write_text(json.dumps([{"account_slug": "A", "result": "loaded"},
                                                            {"account_slug": "B", "result": "loaded"},
                                                            {"account_slug": "C", "result": "FAILED: x"}]))
    page = report.client_summary(run_dir)
    assert "javascript:" not in page and "https://ok.com/x" in page


def test_a_refresh_that_did_not_succeed_is_reported(tmp_path):
    run_dir = _setup(tmp_path, {"A": 30})
    (run_dir / "load_manifest.json").write_text(json.dumps([{"account_slug": "A", "result": "loaded"}]))
    (run_dir / "refresh_run.json").write_text(json.dumps({"status": "CANCELLED"}))
    text, failed = report.internal_report(run_dir, load_exit=0)
    assert failed and "CANCELLED" in text
    text, failed = report.internal_report(run_dir, dry_run=True, load_exit=0)
    assert "DRY RUN" in text


def test_news_published_on_the_first_with_its_own_date_is_kept():
    feed = cand("https://news.example.com/item", "ANZ NZ opens a new branch in Hamilton",
                "ANZ NZ opened a new branch in Hamilton for business customers. More text here.", "2026-10-01",
                found_by="google_news_rss")
    row, _ = _one(feed, {"event_date": "2026-10-01"})
    assert row is not None and row["event_date"] == "2026-10-01" and not row["date_note"]


def test_the_page_check_compares_dates_itself_and_confirms_a_mismatch():
    rows = [{**LOOP, "headline": LOOP["title"], "event_date": "2026-04-29", "evidence": "x"},
            {**DUNEDIN, "headline": DUNEDIN["title"], "event_date": "2026-09-12", "evidence": "y"}]
    gem = FakeGemini(checks={LOOP["url"]: {"same_story": True, "article_event_date": "2026-04-30"},
                             DUNEDIN["url"]: {"same_story": True, "article_event_date": "2026-05-12"}})
    dropped = []
    out = fetch.headline_check(gem, ACC, rows, dropped)
    assert [r["url"] for r in out] == [LOOP["url"]]          # a day apart: the report of the event
    assert dropped[0]["reason"].startswith("date_mismatch")  # four months apart: another time

    class OnceWrong(FakeGemini):
        def json(self, system, user):
            res = super().json(system, user)
            if self.calls == 1:   # the first answer says "another story", the second does not
                for v in res["items"]:
                    v["same_story"] = False
            return res
    out = fetch.headline_check(OnceWrong(), ACC, rows[:1], [])
    assert len(out) == 1


def test_group_news_stays_on_a_subsidiary_only_when_it_names_it():
    # H5 / N3, from the v3 run: ANZ Group's Australian stories were on ANZ NZ.
    acc = {"display_name": "ANZ HOLDINGS (NEW ZEALAND) LIMITED", "country": "NZ", "parent_child_role": "Child",
           "group_members": [("AUSTRALIA AND NEW ZEALAND BANKING GROUP LTD", "Parent", "AU")]}
    def row(text):
        # The article's own reading (evidence) decides, not the whole page.
        return {"belongs_to": "parent_group_wide", "headline": "h", "evidence": text, "text": ""}
    suncorp = row("ANZ has confirmed that 197 Suncorp Bank roles are being impacted. Australia and New Zealand "
                  "Banking Group Limited said the integration continues.")
    nz = row("The new platform will roll out across Australia and New Zealand from March.")
    # Tagged as the account's own, but a group contract that never names NZ.
    knowiq = {"belongs_to": "account", "headline": "ANZ Signs 2-year KnowledgeIQ Contract Extension", "text": "",
              "evidence": "Knosys is pleased to announce that ANZ has signed a two year contract extension.",
              "url": "https://www.knoiq.co/x"}
    nz_site = {"belongs_to": "account", "headline": "ANZ proposes closing its Dunedin contact centre", "text": "",
               "evidence": "ANZ is considering closing its Dunedin contact centre in New Zealand.",
               "url": "https://www.rnz.co.nz/news/1"}
    dropped = []
    out = fetch.keep_group_news_that_covers(acc, [suncorp, nz, knowiq, nz_site], dropped)
    assert out == [nz, nz_site]
    assert {d["reason"] for d in dropped} == {"group_news_not_covering_this_account"} and len(dropped) == 2


# --- second PR review (3 Dec 2026) -------------------------------------------

def test_an_impossible_date_is_no_date_and_fails_nothing():
    # #9: "2026-09-31" used to reach the merge and fail the whole account.
    assert fetch.iso_date("2026-09-31") == ""
    assert fetch.iso_date("2026-02-28") == "2026-02-28"
    row, dropped = _one(LOOP, {"event_date": "2026-09-31"})
    assert row is not None or dropped  # handled, no exception


def test_a_year_the_article_does_not_state_is_not_supplied():
    # #15: v3 row 31, a 2016 story ("Tuesday, May 17") shown as 17 May 2026.
    old = cand("https://theedgemalaysia.com/article/anz-cut-about-200-jobs", "ANZ to cut about 200 jobs in Australia",
               "Tuesday, May 17: ANZ will cut about 200 jobs in Australia as loan growth slows, an email showed.",
               "2026-11-30")
    row, dropped = _one(old, {"event_date": "2026-05-17"})
    assert row is None and dropped[0]["reason"].startswith(("year_not_stated", "weekday_mismatch"))
    # The year in the text, but the weekday printed with the date does not fit it.
    dated = {**old, "text": "Tuesday, May 17, 2026: ANZ will cut about 200 jobs in Australia, an email showed."}
    row, dropped = _one(dated, {"event_date": "2026-05-17"})
    assert row is None and dropped[0]["reason"].startswith("weekday_mismatch")


def test_a_stated_month_outside_the_window_is_old_news():
    # #10: v3 row 292, a June 2025 event shown at its May 2026 report.
    kepco = cand("https://media.kepco.co.jp/project/17840975", "Kansai Electric introduces ChatGPT Enterprise",
                 "2026年5月29日 関西電力は2025年6月にChatGPT Enterpriseを全社導入しました。社内の利用が広がっています。",
                 "2026-05-29")
    row, dropped = _one(kepco, {"event_date": "2026-05-29", "date_precision": "month", "date_stated": "2025年6月",
                                "stated_month": "2025-06"})
    assert row is None and dropped[0]["reason"].startswith("old_event")


def test_cuts_closures_and_cancellations_are_not_growth():
    # #16: job cuts typed "hiring", cancelled wind projects "expansion".
    assert fetch.direction_of("growth", "Kansai Electric Power abandons Hokkaido wind power plan") == "reduction"
    assert fetch.direction_of("neutral", "400 ANZ roles to be impacted; jobs cut") == "reduction"
    assert fetch.direction_of("growth", "Murata plans about ¥1tn for capacitors") == "growth"
    row = fetch.to_row({"display_name": "K", "domain": "k.jp"},
                       {"topic": "capex_growth_investment", "headline": "h", "url": "u", "event_date": "2026-11-26",
                        "direction": "reduction"})
    assert row["event_type"] == "restructuring"


def test_cfo_and_cto_are_two_articles():
    # #13: the near-duplicate step removed "names new CTO" as "names new CFO".
    dropped = []
    out = fetch.dedupe_candidates([
        {"url": "https://a.com/cfo", "title": "Mazda Motor names new CFO", "found_by": "exa"},
        {"url": "https://news.google.com/x", "title": "Mazda Motor names new CTO", "found_by": "google_news_rss"},
        {"url": "https://news.google.com/y", "title": "Mazda Motor names new CFO - Nikkei", "found_by": "google_news_rss"},
    ], dropped)
    assert [c["url"] for c in out] == ["https://a.com/cfo", "https://news.google.com/x"]
    assert {d["reason"].split(" (")[0] for d in dropped} == {"duplicate"}


def test_the_cost_cap_stops_every_paid_call(tmp_path):
    # #14: searching stops early, checking at the cap; a resumed account
    # starts from what it already spent.
    meter = fetch.Meter()
    meter.cap_usd = 2.0
    meter.persist(tmp_path / "spend.json")
    meter.add(exa_usd=1.25)
    assert meter.over_cap() and not meter.at_hard_cap()
    meter.add(exa_usd=0.80)
    assert meter.at_hard_cap()

    class Gem(fetch.Gemini):
        def __init__(self, meter):
            self.meter = meter
    assert Gem(meter).json("s", "u") is None
    again = fetch.Meter()
    again.persist(tmp_path / "spend.json")
    assert again.total_usd() >= 2.0


def test_links_to_internal_addresses_are_not_opened():
    assert not fetch.public_host("http://127.0.0.1/admin")
    assert not fetch.public_host("http://169.254.169.254/latest/meta-data")
    assert not fetch.public_host("http://10.0.0.5/")
    assert not fetch.public_host("file:///etc/passwd")
    assert fetch.safe_get("http://127.0.0.1/x", {})[1] == "BlockedHost"


def test_the_subsidiary_rule_beyond_anz():
    # #11: same-country groups (Astra / FIF) and short names (ASB).
    fif = {"account_slug": "FEDERAL_INTERNATIONAL_FINANCE_PT",
           "display_name": "FEDERAL INTERNATIONAL FINANCE, PT", "country": "ID", "parent_child_role": "Child",
           "group_members": [("PT ASTRA INTERNATIONAL TBK", "Parent", "ID")]}
    astra_story = {"belongs_to": "parent_group_wide", "headline": "Astra opens a nickel smelter in Indonesia",
                   "evidence": "", "text": "Astra International opened a smelter in Indonesia.", "url": "https://x.co.id/a"}
    fif_story = {"belongs_to": "account", "headline": "FIFGROUP disburses more motorcycle loans",
                 "evidence": "", "text": "FIFGROUP disbursed more loans in Indonesia.", "url": "https://y.com/b"}
    out = fetch.keep_group_news_that_covers(fif, [astra_story, fif_story], [], {"english": "FIFGROUP", "local": []})
    assert out == [fif_story]
    asb = {"display_name": "ASB BANK LIMITED", "country": "NZ", "parent_child_role": "Child",
           "group_members": [("COMMONWEALTH BANK OF AUSTRALIA", "Parent", "AU")]}
    story = {"belongs_to": "account", "headline": "ASB names new CIO", "evidence": "", "text": "ASB named a new CIO.",
             "url": "https://z.com/c"}
    assert fetch.keep_group_news_that_covers(asb, [story], [], {"english": "ASB", "local": []}) == [story]


def test_news_for_a_subsidiary_not_in_the_run_stays_on_the_parent():
    # #12: handed over only when the subsidiary takes it.
    parent = {"acc": {"display_name": "ANZ Group", "account_slug": "P"}, "kept": [], "dropped": [], "shared_in": 0,
              "handoff": [{"url": "https://a.com/cro", "about_account": "ANZ New Zealand", "headline": "CRO"}]}
    fetch.share_in_unit([parent])
    fetch.settle_handoff(parent)
    assert [k["url"] for k in parent["kept"]] == ["https://a.com/cro"] and parent["handoff_undelivered"] == 1


def test_resume_refetches_only_what_did_not_finish(tmp_path):
    # #8: an account with 0 rows because a service was down, or a half-written
    # report, is not "finished".
    good, empty, broken = tmp_path / "g.json", tmp_path / "e.json", tmp_path / "b.json"
    good.write_text(json.dumps({"rows_written": 12, "errors": 0}))
    empty.write_text(json.dumps({"rows_written": 0, "errors": 3}))
    broken.write_text('{"rows_written": 1')
    assert fetch.finished_report(good) is not None
    assert fetch.finished_report(empty) is None and fetch.finished_report(broken) is None


def test_weak_evidence_does_not_count():
    assert not fetch.states_something("ANZ NZ appoints new CRO", "ANZ NZ appoints new CRO")
    assert not fetch.states_something("President: Norio Nakajima", "Murata results")
    assert fetch.states_something("ANZ Bank New Zealand today announced the appointment of a new chief risk officer.",
                                  "ANZ NZ appoints new CRO")


def test_a_crawl_date_does_not_come_back_through_a_month_only_answer(monkeypatch):
    # Independent review: a month-only answer took the (suspect) crawl date
    # as its publication day and showed a December 2025 event as today's news.
    today = fetch.now().date().isoformat()
    ev = "Acme said in December 2025 that it would open a new regional headquarters with five hundred staff"
    c = {"url": "https://example.com/news/acme-hq", "title": "Acme opens regional headquarters in Sydney",
         "published": today, "found_by": "exa", "publisher": "", "text": ev + " in Sydney. Copyright 2026.",
         "group_hint": ""}
    monkeypatch.setattr(fetch, "_judge", lambda *_a: {0: {
        "keep": True, "event_date": "", "date_precision": "month", "stated_month": "2025-12",
        "date_stated": "December 2025", "date_basis": "article_text", "topic": "office_workplace_expansion",
        "evidence": ev + " in Sydney.", "summary": "s", "headline": "h"}})
    dropped = []
    assert fetch.validate(FakeGemini(), ACC, [c], "2025-12-03", dropped) == []
    assert dropped


def test_shared_address_space_is_not_public():
    assert not fetch.public_host("http://100.100.100.200/latest/meta-data")


def test_news_handed_to_a_subsidiary_that_finished_earlier_is_not_duplicated(tmp_path):
    # Resume: the subsidiary finished before the crash and already has the row.
    child_dir = tmp_path / "C"
    child_dir.mkdir()
    (child_dir / "report.json").write_text("{}")
    (child_dir / "google_news.csv").write_text("event_url,event_headline\nhttps://a.com/cro,CRO\n", encoding="utf-8")
    parent = {"acc": {"display_name": "ANZ Group", "account_slug": "P", "group_slugs": {"ANZ New Zealand": "C"}},
              "kept": [], "dropped": [], "shared_in": 0,
              "handoff": [{"url": "https://a.com/cro", "about_account": "ANZ New Zealand", "headline": "CRO"}]}
    fetch.settle_handoff(parent, already_has=lambda slug, url: fetch.finished_has(tmp_path, slug, url))
    assert parent["kept"] == [] and parent["dropped"][0]["reason"] == "moved_to_other_account (C)"


def test_an_account_is_written_after_the_accounts_it_hands_rows_to():
    # P hands to C1, C1 hands to C2: written C2, C1, P.
    def st(slug, to=()):
        return {"acc": {"account_slug": slug}, "kept": [], "handoff": [{"_delivered_to": t, "url": "u" + t} for t in to]}
    p, c1, c2 = st("P", ["C1"]), st("C1", ["C2"]), st("C2")
    assert [s["acc"]["account_slug"] for s in fetch.handoff_order([p, c1, c2])] == ["C2", "C1", "P"]
    # Two handing to each other: the first written keeps its rows (not lost).
    a, b = st("A", ["B"]), st("B", ["A"])
    b["kept"] = [{"url": "uB", "shared_from": "A"}]
    order = fetch.handoff_order([a, b])
    assert [s["acc"]["account_slug"] for s in order] == ["A", "B"]
    assert a["handoff"][0]["_delivered_to"] == "" and b["kept"] == []


def test_the_report_counts_an_error_kept_beside_a_loaded_status(tmp_path):
    run_dir = _setup(tmp_path, {"A": 30})
    (run_dir / "load_manifest.json").write_text(json.dumps([
        {"account_slug": "A", "result": "loaded", "error": "load refused", "new_sha256": "x"}]))
    (run_dir / "refresh_run.json").write_text(json.dumps({"status": "SUCCEEDED"}))
    text, failed = report.internal_report(run_dir, load_exit=1)
    assert failed and "FAILED: A" in text
    assert "Accounts refreshed: <b>0</b>" in report.client_summary(run_dir)


# --- third, whole-pipeline review (3 Dec 2026) ---------------------------------

def test_model_yes_no_given_as_text():
    assert fetch.as_bool("false") is False and fetch.as_bool("True") is True and fetch.as_bool(None) is None
    row, dropped = _one(LOOP, {"event_date": "2026-04-30", "keep": "false", "reason": "not_relevant"})
    assert row is None and dropped[0]["reason"] == "not_relevant"


def test_parallel_raw_records_never_fail_an_account(tmp_path, monkeypatch):
    # Every non-Latin headline's slug is "item": six threads wrote one file.
    import threading as th

    class R:
        status_code, ok, content = 200, True, b"{}"

        @staticmethod
        def json():
            return {"results": []}
    monkeypatch.setattr(fetch.requests, "post", lambda *_a, **_kw: R())
    meter = fetch.Meter()
    exa = fetch.Exa("k", meter, tmp_path)
    errors = []

    def go(i):
        try:
            for _ in range(20):
                exa.search("resolve0_item", "マツダ %d" % i, since="2026-01-01")
        except Exception as exc:
            errors.append(exc)
    ts = [th.Thread(target=go, args=(i,)) for i in range(6)]
    for t in ts:
        t.start()
    for t in ts:
        t.join()
    assert errors == []
    assert len({p.name for p in tmp_path.glob("exa_resolve0_item_*.json")}) == 6


def test_a_sister_companys_row_does_not_come_back_as_the_subsidiarys():
    alpha = {"display_name": "ALPHA MOTORS", "account_slug": "A", "country": "JP", "parent_child_role": "Child",
             "group_members": [("BETA FINANCE", "Child", "JP"), ("GAMMA HOLDINGS", "Parent", "US")],
             "group_slugs": {}}
    state = {"acc": alpha, "kept": [], "dropped": [], "names": {"english": "Alpha", "local": []},
             "handoff": [{"url": "https://x.com/b", "about_account": "BETA FINANCE", "headline": "Beta Finance names new CFO",
                          "evidence": "", "text": "Beta Finance named a new CFO."}]}
    fetch.settle_handoff(state)
    assert state["kept"] == [] and state["dropped"][0]["reason"] == "group_news_not_covering_this_account"


def test_at_the_cap_an_unread_page_keeps_its_checked_row(monkeypatch):
    # Third review: the page check is the last, cheap check of rows already
    # paid for; the cap no longer drops them.
    monkeypatch.setattr(fetch.requests, "post", lambda *_a, **_kw: (_ for _ in ()).throw(fetch.requests.ConnectionError()))
    meter = fetch.Meter()
    meter.cap_usd = 1.0
    meter.add(exa_usd=1.5)
    exa = fetch.Exa("k", meter, None)
    dropped = []
    out = fetch.page_check(exa, [{"url": "https://a.com/x", "headline": "h", "evidence": "e"}], dropped)
    assert len(out) == 1 and out[0]["page_check"] == "page not readable" and dropped == []


def test_a_year_elsewhere_on_the_page_does_not_count_when_the_article_states_none():
    c = {"url": "https://a.com/story", "found_by": "exa", "published": ""}
    text = "ANZ will cut 200 jobs, an email showed on Tuesday, May 17. Copyright 2026 Example News."
    assert not fetch.year_supported("2026-05-17", text, c, {"year_stated": False})
    assert fetch.year_supported("2026-05-17", text, c, {"year_stated": True})


# --- v4 batch 1 reading (3 Dec 2026) -------------------------------------------

def test_an_agency_dateline_beats_the_sites_own_date():
    # v4 row: the 2016 "ANZ to cut about 200 jobs" story, page header
    # "Monday 30 Nov 2026", article "SYDNEY (May 17): ...".
    text = ("ANZ to cut about 200 jobs in Australia as loan growth slows  Monday 30 Nov 2026  SYDNEY (May 17): "
            "Australia & New Zealand Banking Group Ltd (ANZ) is getting rid of about 200 jobs in its Australian unit "
            "as lending growth slows in a subdued economy, a spokesman said in 2026 terms.")
    story = cand("https://theedgemalaysia.com/article/anz-cut-about-200-jobs", "ANZ to cut about 200 jobs in Australia",
                 text, "2026-10-30")
    for answer in ("2026-10-30", "2026-05-17"):
        row, dropped = _one(story, {"event_date": answer})
        assert row is None and dropped[0]["reason"].startswith("dateline_conflict"), answer
    assert fetch.dateline_conflict("2026-03-02", "March 3 (Reuters) - Mazda said") == ""
    assert fetch.dateline_conflict("2026-09-01", "The results for the period (Mar 31) were strong") == ""


def test_one_press_release_on_two_sites_is_one_row():
    # v4 row: the same "BaseMe" release, dated 28 Apr on one site, 1 Jun on another.
    ev = "「あたりまえ」を守り、創るをパーパスに掲げる関西電力株式会社が「BaseMe」の導入を開始"
    items = [{"url": "https://baseme.co.jp/news/x", "headline": "BaseMe", "evidence": ev, "event_date": "2026-06-01",
              "topic": "technology_adoption_investment"},
             {"url": "https://prtimes.jp/x", "headline": "BaseMe AI career agent", "evidence": ev,
              "event_date": "2026-04-28", "topic": "hiring_workforce_expansion"}]
    out = fetch.collapse_certain(items)
    assert len(out) == 1 and out[0]["event_date"] == "2026-04-28" and out[0]["supporting_urls"] == "https://baseme.co.jp/news/x"


def test_one_amount_in_three_wordings_is_one_event():
    # v4 rows: Murata's plan as "¥1tn", "1 trillion yen" and "1兆円", one day.
    items = [{"url": "https://a.com/1", "headline": "Murata plans about ¥1tn for capacitors", "evidence": "x" * 40,
              "event_date": "2026-11-30"},
             {"url": "https://b.com/2", "headline": "Approx. 1 trillion yen investment in MLCCs", "evidence": "y" * 40,
              "event_date": "2026-11-30"},
             {"url": "https://c.com/3", "headline": "Murata expects 50% of capacitor sales for data centers",
              "evidence": "村田製作所は30日、成長投資に1兆円を振り向けると発表した。" + "z" * 20, "event_date": "2026-12-01"},
             {"url": "https://d.com/4", "headline": "Kansai to invest 1 trillion yen in growth", "evidence": "w" * 40,
              "event_date": "2026-04-30"}]
    out = fetch.merge_events(MergeGem(), items, ACC_ANY, [])
    assert sorted(len(o["supporting_urls"].split(" | ")) if o["supporting_urls"] else 0 for o in out) == [0, 2]


def test_a_page_title_that_is_only_the_company_name_is_not_the_headline():
    assert fetch.names_only("The Kansai Electric Power Company, Incorporated", "KANSAI ELECTRIC POWER COMPANY")
    assert not fetch.names_only("Kansai Electric expands Himeji gas capacity", "KANSAI ELECTRIC POWER COMPANY")


def test_search_dates_of_the_last_three_days_are_not_trusted_alone():
    run = "2026-12-02"
    assert fetch.metadata_date_suspect({"found_by": "exa", "published": "2026-11-30"}, run)
    assert not fetch.metadata_date_suspect({"found_by": "exa", "published": "2026-11-28"}, run)


def test_a_title_that_does_not_name_the_company_is_not_the_headline():
    acc = {"display_name": "ANZ HOLDINGS (NEW ZEALAND) LIMITED", "aliases": ["ANZ"]}
    assert not fetch.names_company("GoodReturns | NZ’s financial adviser news-item centre", acc)
    assert fetch.names_company("ANZ NZ appoints new Chief Risk Officer", acc)


def test_one_persons_departure_reported_twice_is_one_row():
    items = [{"url": "https://a.com/1", "headline": "ANZ boss Antonia Watson to step down at the end of 2026",
              "evidence": "a" * 40, "event_date": "2026-06-11", "topic": "executive_leadership_change"},
             {"url": "https://b.com/2", "headline": "Antonia Watson Exits As ANZ Doubles Down On Appeal",
              "evidence": "b" * 40, "event_date": "2026-06-12", "topic": "executive_leadership_change"},
             {"url": "https://c.com/3", "headline": "Antonia Watson to lead NZBA", "evidence": "c" * 40,
              "event_date": "2026-04-02", "topic": "executive_leadership_change"}]
    assert len(fetch.merge_events(MergeGem(), items, ACC_ANY, [])) == 2


def test_an_opinion_piece_is_dropped_only_when_confirmed():
    rows = [{**LOOP, "headline": "ANZ CEO says the pension age should rise", "event_date": "2026-04-30", "evidence": "x"}]
    gem = FakeGemini(checks={LOOP["url"]: {"same_story": True, "news_event": False, "reason": "opinion"}})
    dropped = []
    assert fetch.headline_check(gem, ACC, rows, dropped) == [] and dropped[0]["reason"].startswith("not_news")


# --- v4 final reading (3 Dec 2026) ---------------------------------------------

def test_cuts_are_closures_and_job_losses_not_cost_savings():
    cuts = ["400 ANZ roles to be impacted on company restructure, will be shifted offshore",
            "Hundreds of jobs set to be affected at ANZ NZ",
            "Kansai Electric Power's Himeji No. 1 Thermal Power Plant to be decommissioned in February 2028",
            "CIMB Niaga Efisiensi Jumlah Kantor Cabang, Pertahankan Sekitar 300 Kantor Cabang",
            "Kansai Electric Power abandons wind power generation plan in two Hokkaido towns"]
    not_cuts = ["Mazda turns net profit of 29.6 billion yen, boosted by reduced tariff impact",
                "Murata develops AI system for R&D, reducing report creation time from 8 hours to 10 minutes",
                "Kansai Electric Power acquires 40% stake in 390 MW Polish offshore wind project",
                "Murata Launches World's Smallest Coaxial Connectors, Cutting PCB Mounting Area"]
    assert all(fetch.is_cut(h) for h in cuts)
    assert not any(fetch.is_cut(h) for h in not_cuts)
    row = fetch.to_row({"display_name": "M", "domain": "m.jp"},
                       {"topic": "financial_performance", "headline": "Mazda July sales fall 7%", "url": "u",
                        "event_date": "2026-08-28", "direction": "reduction"})
    assert row["event_type"] == "earnings"


def test_not_until_and_sponsorships_are_not_events():
    for h in ("Next-gen Mazda CX-30 not due until fiscal year 2030",
              "Mazda's Major Midsize CX SUV Overhaul Reportedly Delayed Until 2028",
              "Murata Manufacturing sponsors Japan Pavilion at Expo 2027 Belgrade"):
        assert fetch.no_event_reason(h), h
    # Third review: real news that the old rule dropped.
    for h in ("Mazda opens new parts export base", "Mazda CFO resigns, no successor named",
              "Kansai plant opening delayed until 2028"):
        assert not fetch.no_event_reason(h), h

def test_a_sections_page_title_is_not_a_headline():
    assert fetch.names_only("Mazda USA Newsroom - Vehicles", "MAZDA MOTOR CORPORATION")
    assert not fetch.names_only("Mazda opens new logistics hub in Hiroshima Port", "MAZDA MOTOR CORPORATION")


def test_two_outlets_on_one_breach_are_one_row():
    items = [{"url": "https://a.com/1", "headline": "Mazda discloses security breach exposing employee and partner data",
              "evidence": "a" * 40, "event_date": "2026-03-23", "topic": "cybersecurity_security_investment"},
             {"url": "https://b.com/2", "headline": "Mazda Data Breach Exposes Employee and Partner Records",
              "evidence": "b" * 40, "event_date": "2026-03-19", "topic": "cybersecurity_security_investment"},
             {"url": "https://c.com/3", "headline": "Murata Introduces New Series of Isolated DC-DC Converters",
              "evidence": "c" * 40, "event_date": "2026-11-16", "topic": "product_service_launch"},
             {"url": "https://d.com/4", "headline": "Murata Introduces SCI36LT Intelligent IMU",
              "evidence": "d" * 40, "event_date": "2026-11-13", "topic": "product_service_launch"}]
    assert len(fetch.merge_events(MergeGem(), items, ACC_ANY, [])) == 3


# --- third review (4 Dec 2026): High 1, different events merged -----------------

class MergeGem:
    """Groups everything it is shown (the worst case for wrong merges) and
    confirms every pair it is asked about."""

    def __init__(self):
        self.meter = fetch.Meter()

    def json(self, system, user):
        items = json.loads(user[user.index("["):])
        if system.startswith(fetch.CONFIRM_PAIRS_SYSTEM[:40]):
            return {"pairs": [{"id": it["id"], "same_event": True} for it in items]}
        return {"groups": [[it["id"] for it in items]]}


def _ev(url, headline, day, topic, evidence=None):
    return {"url": url, "headline": headline, "event_date": day, "topic": topic,
            "evidence": evidence or headline + " according to the company statement released today.",
            "summary": headline, "link_status": "ok"}


ACC_MAZDA = {"display_name": "MAZDA MOTOR CORPORATION", "aliases": ["Mazda"]}
ACC_ANY = {"display_name": "", "aliases": []}


def test_cfo_and_cto_appointments_stay_two_rows_through_the_whole_merge():
    items = [_ev("https://a.com/cfo", "Mazda Motor names new CFO", "2026-06-01", "executive_leadership_change"),
             _ev("https://b.com/cto", "Mazda Motor names new CTO", "2026-06-01", "executive_leadership_change")]
    log = []
    out = fetch.merge_events(MergeGem(), items, ACC_MAZDA, log)
    assert sorted(o["url"] for o in out) == ["https://a.com/cfo", "https://b.com/cto"]


def test_two_branch_openings_in_different_towns_stay_two_rows():
    items = [_ev("https://a.com/h", "ANZ opens new branch in Hamilton", "2026-06-01", "geographic_business_expansion"),
             _ev("https://b.com/d", "ANZ opens new branch in Dunedin", "2026-06-02", "geographic_business_expansion")]
    assert len(fetch.merge_events(MergeGem(), items, {"display_name": "ANZ", "aliases": ["ANZ"]}, [])) == 2


def test_the_same_amount_for_a_profit_and_a_plan_is_two_events():
    items = [_ev("https://a.com/p", "ANZ reports $2bn half-year profit", "2026-05-01", "financial_performance"),
             _ev("https://b.com/i", "ANZ plans $2bn investment in branches", "2026-05-10", "capex_growth_investment")]
    assert len(fetch.merge_events(MergeGem(), items, {"display_name": "ANZ", "aliases": ["ANZ"]}, [])) == 2


def test_one_plan_in_three_wordings_is_merged_and_logged():
    items = [_ev("https://a.com/1", "Murata plans about ¥1tn for capacitors", "2026-11-30", "capex_growth_investment"),
             _ev("https://b.com/2", "Approx. 1 trillion yen investment in MLCCs by Murata", "2026-11-30",
                 "capex_growth_investment"),
             _ev("https://c.com/3", "Murata to invest 1兆円 in MLCC production", "2026-12-01", "capex_growth_investment")]
    log = []
    out = fetch.merge_events(MergeGem(), items, {"display_name": "MURATA MANUFACTURING", "aliases": ["Murata"]}, log)
    assert len(out) == 1 and len(log) == 2
    assert all(entry["reason"].startswith("merged_into") for entry in log)


# --- third review: High 2, failed or capped accounts are not finished --------------

def test_an_account_with_only_old_rows_and_errors_is_not_finished(tmp_path):
    def rep(**kw):
        path = tmp_path / ("r%d.json" % len(list(tmp_path.iterdir())))
        path.write_text(json.dumps(kw))
        return fetch.finished_report(path)
    assert rep(rows_written=30, kept_new=0, errors=5) is None          # month 2, outage
    assert rep(rows_written=0, kept_new=0, errors=0, capped="yes") is None
    assert rep(rows_written=30, kept_new=0, errors=0, searches_skipped_at_cap=12) is None
    assert rep(rows_written=40, kept_new=10, errors=0) is not None
    assert rep(rows_written=30, kept_new=0, errors=0) is not None      # a quiet month, nothing wrong


def test_a_resumed_account_reuses_what_it_already_paid_for(tmp_path, monkeypatch):
    monkeypatch.setattr(fetch, "Gemini", lambda _meter: object())
    acc = {"account_slug": "A", "display_name": "ANZ", "search_name": "ANZ"}
    meter = fetch.Meter()
    meter.persist(tmp_path / "A" / "spend.json")
    meter.add(exa_usd=0.8)
    state = {"acc": acc, "meter": meter, "since": "2025-12-01", "dropped": [], "names": {"english": "ANZ", "local": []},
             "kept": [{"url": "https://a.com/x", "headline": "h"}], "found_counts": {}, "after_dedupe": 1,
             "after_triage": 1, "fallback_found": 0, "handoff": []}
    fetch.save_fetched(tmp_path, state)
    args = argparse.Namespace(cap_usd=2.0)
    again = fetch.load_fetched(acc, args, tmp_path)
    assert again["kept"] == state["kept"] and again["meter"].total_usd() >= 0.8
    # A saved fetch that found nothing because of errors is fetched again.
    meter.errors.append("exa: HTTP 500")
    fetch.save_fetched(tmp_path, {**state, "kept": []})
    assert fetch.load_fetched(acc, args, tmp_path) is None


def test_at_the_cap_checked_rows_keep_their_page_check(monkeypatch):
    class R:
        status_code, ok, content = 200, True, b"{}"

        @staticmethod
        def json():
            return {"results": [{"url": "https://a.com/x", "text": "Intro. " + "ANZ opened a branch in Hamilton today, the bank said. " * 10}],
                    "statuses": [{"id": "https://a.com/x", "status": "success"}]}
    monkeypatch.setattr(fetch.requests, "post", lambda *_a, **_kw: R())
    meter = fetch.Meter()
    meter.cap_usd = 1.0
    meter.add(exa_usd=1.5)
    exa = fetch.Exa("k", meter, None)
    row = {"url": "https://a.com/x", "headline": "h", "evidence": "ANZ opened a branch in Hamilton today, the bank said."}
    assert fetch.page_check(exa, [row], []) == [row] and row["page_check"] == "evidence on page"


def test_a_cookie_wall_is_an_unread_page_not_a_missing_sentence(monkeypatch):
    class R:
        status_code, ok, content = 200, True, b"{}"

        @staticmethod
        def json():
            return {"results": [{"url": "https://a.com/x", "text": "We use cookies. Accept all cookies to continue. " * 5}]}
    monkeypatch.setattr(fetch.requests, "post", lambda *_a, **_kw: R())
    exa = fetch.Exa("k", fetch.Meter(), None)
    row = {"url": "https://a.com/x", "headline": "h", "evidence": "ANZ opened a branch in Hamilton today."}
    assert fetch.page_check(exa, [row], []) == [row] and row["page_check"] == "page not readable"


def test_rows_the_model_never_answered_for_are_dropped_only_at_the_cap():
    class Silent:
        def __init__(self, capped):
            self.meter = fetch.Meter()
            self.meter.cap_usd = 1.0
            if capped:
                self.meter.add(exa_usd=2.0)

        def json(self, system, user):
            return None

        def grounded(self, prompt, check=False):
            return "", [], []
    rows = [{**LOOP, "headline": LOOP["title"], "event_date": "2026-04-30", "evidence": "x"}]
    assert len(fetch.headline_check(Silent(False), ACC, [dict(rows[0])], [])) == 1
    dropped = []
    assert fetch.headline_check(Silent(True), ACC, [dict(rows[0])], dropped) == []
    assert dropped[0]["reason"].startswith("skipped_cap")


# --- third review: High 3, cuts stay cuts ------------------------------------------

def test_a_closure_is_still_a_cut_next_month():
    acc = {"display_name": "MAZDA", "domain": "mazda.com"}
    month1 = fetch.to_row(acc, {"topic": "facility_manufacturing_expansion", "headline": "Mazda to close Hiroshima factory",
                                "url": "https://a.com/x", "event_date": "2026-10-01", "direction": "reduction",
                                "summary": "s", "date_note": "the article gives only month"})
    assert month1["event_type"] == "restructuring"
    month2 = fetch.to_row(acc, fetch.from_previous(month1))
    assert month2["event_type"] == "restructuring"
    assert month2["event_summary"].count("[Date:") == 1      # the note is not added twice
    # A file written before the direction column existed keeps its cut too.
    old = {k: v for k, v in month1.items() if k != "direction"}
    assert fetch.to_row(acc, fetch.from_previous(old))["event_type"] == "restructuring"


def test_cut_words_are_right_both_ways():
    cuts = ["Mazda exits Russia", "Kansai halts production at Ohi", "Jabil pulls out of Myanmar",
            "Mazda to close Hiroshima factory"]
    not_cuts = ["ANZ closes A$4.9bn Suncorp Bank acquisition", "Mazda launches noise-cancelling headsets",
                "Mazda reduces CO2 emissions at Hiroshima plant", "Murata shuts down systems after cyberattack"]
    assert all(fetch.is_cut(h) for h in cuts)
    assert not any(fetch.is_cut(h) for h in not_cuts)


def test_only_growth_types_become_restructuring():
    # v4 row 115: new Dell storage "reducing capacity cost" stays a product.
    assert fetch.signal_type("technology_adoption_investment", "reduction") == "product"
    assert fetch.signal_type("hiring_workforce_expansion", "reduction") == "restructuring"
    assert fetch.signal_type("capex_growth_investment", "reduction") == "restructuring"
    assert fetch.signal_type("financial_performance", "reduction") == "earnings"
    # The model's own "reduction" counts, with the words.
    assert fetch.direction_of("reduction", "Mazda reviews its Thai operations") == "reduction"


def test_a_cut_adds_no_urgency_growth_points():
    from datetime import date as _date

    from app.services.dashboard import urgency as u
    on = _date(2026, 12, 1)
    # No cut word in either google_news row: only the type or the direction says it.
    news = [{"_from_google_news": True, "event_headline": "Mazda reviews Hiroshima factory expansion",
             "event_type": "restructuring", "event_date": "2026-11-01"},
            {"_from_google_news": True, "event_headline": "Mazda reviews Hofu plant expansion", "event_type": "expansion",
             "direction": "reduction", "event_date": "2026-11-01"},
            {"event_headline": "Kansai abandons wind expansion plan", "event_type": "expansion", "event_date": "2026-11-02"},
            {"event_headline": "400 jobs cut at ANZ headquarters", "event_type": "", "event_date": "2026-11-03"},
            {"_from_google_news": True, "event_headline": "Murata opens new factory in Fukui", "event_type": "expansion",
             "event_date": "2026-11-04"}]
    driver = u.growth_expansion([], [], news, on)
    assert driver["terms"][2]["points"] == u.POINTS_PER_GROWTH_EVENT  # only the Fukui factory


# --- third review: High 4, parent news on a subsidiary ------------------------------

def _child(slug, name, country, parent, parent_country):
    return {"account_slug": slug, "display_name": name, "country": country, "parent_child_role": "Child",
            "group_members": [(parent, "Parent", parent_country)]}


def _row(headline, text, url="https://news.example.com/x"):
    return {"belongs_to": "account", "headline": headline, "evidence": "", "text": text, "url": url}


def test_the_parents_short_name_alone_is_not_the_subsidiary():
    iag = _child("IAG_NZ_HOLDINGS_LIMITED", "IAG (NZ) HOLDINGS LIMITED", "NZ", "INSURANCE AUSTRALIA GROUP LIMITED", "AU")
    uob = _child("UNITED_OVERSEAS_BANK_MALAYSIA_BHD", "UNITED OVERSEAS BANK (MALAYSIA) BHD", "MY",
                 "UNITED OVERSEAS BANK LIMITED (UOB)", "SG")
    fif = _child("FEDERAL_INTERNATIONAL_FINANCE_PT", "FEDERAL INTERNATIONAL FINANCE, PT", "ID", "PT ASTRA INTERNATIONAL TBK", "ID")
    names = {"english": "IAG", "local": []}
    # Parent news, with the parent's short name only: dropped.
    assert fetch.keep_group_news_that_covers(iag, [_row("IAG lifts half-year profit", "IAG said profit rose.")], [], names) == []
    assert fetch.keep_group_news_that_covers(uob, [_row("UOB launches new card", "UOB launched a card in Singapore.")], [],
                                             {"english": "UOB", "local": []}) == []
    assert fetch.keep_group_news_that_covers(fif, [_row("Astra wins federal tender", "Astra won a federal tender.")], [],
                                             {"english": "FIF", "local": []}) == []
    # A New Zealand site's story counts as New Zealand news (local press
    # rarely names the country) - the known trade-off, kept on purpose.
    nz_site = _row("ANZ opens branch in Hamilton", "ANZ opened a branch in Hamilton.", url="https://www.stuff.co.nz/b/1")
    assert len(fetch.keep_group_news_that_covers(iag, [nz_site], [], names)) == 1
    # The subsidiary's own names: kept.
    own = [_row("AMI Insurance raises premiums", "AMI Insurance raised premiums."),
           _row("IAG NZ appoints new CEO", "IAG New Zealand named a new chief executive.")]
    assert len(fetch.keep_group_news_that_covers(iag, own, [], names)) == 2
    assert len(fetch.keep_group_news_that_covers(uob, [_row("UOB Malaysia opens branch", "UOB Malaysia opened a branch.")],
                                                 [], {"english": "UOB", "local": []})) == 1
    assert len(fetch.keep_group_news_that_covers(fif, [_row("FIFGROUP disburses loans", "FIFGROUP disbursed loans.")],
                                                 [], {"english": "FIF", "local": []})) == 1



# --- third review: fetch Mediums ----------------------------------------------------

def test_datelines_in_both_orders_and_not_in_running_text():
    assert fetch.dateline_conflict("2026-11-30", "SYDNEY (17 May) - ANZ will cut jobs") == "SYDNEY (17 May) -"
    assert fetch.dateline_conflict("2026-11-30", "17 May (Reuters) - ANZ will cut jobs") == "17 May (Reuters)"
    assert fetch.dateline_conflict("2026-11-30", "Shareholders at the AGM (Dec 18) approved the plan") == ""


def test_the_google_news_date_survives_when_exa_keeps_the_article():
    exa = {"url": "https://a.com/x", "title": "Mazda opens new parts export base in Hiroshima", "found_by": "exa",
           "published": "2026-12-01"}
    rss = {"url": "https://news.google.com/x", "title": "Mazda opens new parts export base in Hiroshima - Nikkei",
           "found_by": "google_news_rss", "published": "2026-11-06"}
    out = fetch.dedupe_candidates([exa, rss], [])
    assert len(out) == 1 and out[0]["feed_date"] == "2026-11-06"
    assert not fetch.metadata_date_suspect(out[0], "2026-12-02")


def test_a_reporting_period_end_does_not_make_results_old():
    results = cand("https://a.com/results", "ANZ NZ reports half-year results",
                   "ANZ NZ today reported its result for the half-year to 31 March 2025 and more. Published 2026.",
                   "2026-05-07")
    row, dropped = _one(results, {"event_date": "2026-05-07", "date_precision": "period",
                                  "date_stated": "half-year to 31 March 2025", "stated_month": "2025-03"})
    assert row is not None and row["event_date"] == "2026-05-07", dropped


def test_a_model_written_headline_is_not_evidence():
    from app.services.extractors.datasets import source_fields_only
    from app.services.extractors.grounding import build_corpus
    row = {"event_headline": "Kansai Electric opens AI lab", "headline_source": "model",
           "news_announcements": "関西電力はAIラボを開設した。", "event_summary": "Kansai opened an AI lab worth 5 billion yen.",
           "signal_categories": "ai_genai_ml_initiatives"}
    kept = source_fields_only("google_news", row)
    assert "event_headline" not in kept and "event_summary" not in kept and "signal_categories" not in kept
    corpus = build_corpus({"google_news": [row]})
    # The model's summary (with its "5 billion" figure) and the model-written
    # headline are not in the grounding corpus; the article's sentence is.
    assert "5" not in corpus.numbers
    assert not any("AI lab" in c for c in corpus.cells)
    assert any("AIラボ" in c for c in corpus.cells)


# --- independent review of the third-round fixes -----------------------------------

def _it(url, headline, date, topic, evidence=None):
    return {"url": url, "headline": headline, "evidence": evidence or (url[-1] * 40), "event_date": date,
            "topic": topic, "summary": ""}


def test_a_shared_boilerplate_sentence_does_not_merge_two_appointments():
    boiler = "Mazda Motor Corporation today announced the following executive personnel changes."
    items = [_it("https://a.com/1", "Mazda names new CFO", "2026-03-02", "executive_leadership_change", boiler),
             _it("https://b.com/2", "Mazda names new CTO", "2026-10-01", "executive_leadership_change", boiler)]
    assert len(fetch.collapse_certain(items)) == 2
    assert len(fetch.merge_events(MergeGem(), items, ACC_MAZDA, [])) == 2


def test_a_profit_and_a_plan_with_one_figure_on_one_day_are_two_events():
    items = [_it("https://a.com/p", "ANZ reports $2bn half-year profit", "2026-05-01", "financial_performance"),
             _it("https://b.com/i", "ANZ plans $2bn investment in branches", "2026-05-01", "capex_growth_investment")]
    assert len(fetch.merge_events(MergeGem(), items, ACC_ANY, [])) == 2


def test_clear_duplicates_are_not_kept_apart():
    pairs = [("Mazda Names New CFO", "Mazda Motor appoints Jeff Guyton as CFO"),
             ("Mazda to Invest $1.5bn in New EV Plant", "Mazda plans $1.5bn investment in Hiroshima EV plant"),
             ("ANZ to close branch in Hamilton East", "ANZ to close branch in Hamilton"),
             ("ANZ books A$2.1bn charge", "ANZ books A$2.07 billion charge"),
             ("Kansai Electric KEPCO restarts reactor", "Kansai Electric restarts reactor after NRA approval")]
    for ha, hb in pairs:
        a = _it("https://a.com/1", ha, "2026-05-01", "executive_leadership_change")
        b = _it("https://b.com/2", hb, "2026-05-01", "executive_leadership_change")
        assert fetch.distinct(a, b, ACC_ANY) == "", (ha, hb)


def test_near_identical_headlines_merge_without_the_model():
    class NoModel:
        meter = fetch.Meter()

        def json(self, *_a, **_kw):
            return None                      # at the cost cap the model is not asked
    items = [_it("https://a.com/1", "Mazda discloses security breach exposing employee data", "2026-03-19",
                 "cybersecurity_security_investment"),
             _it("https://b.com/2", "Mazda discloses security breach exposing employee data.", "2026-03-20",
                 "cybersecurity_security_investment")]
    log = []
    assert len(fetch.merge_events(NoModel(), items, ACC_MAZDA, log)) == 1
    assert log and log[0]["stage"] == "merge"


def test_a_failed_recheck_keeps_the_confirmed_cluster():
    class PairsOnly(MergeGem):
        def json(self, system, user):
            if "Pairs:" in user:
                return super().json(system, user)
            return None                      # every grouping call fails
    items = [_it("https://%s.com/x" % c, "Mazda discloses security breach exposing employee data", d,
                 "cybersecurity_security_investment") for c, d in (("a", "2026-03-19"), ("b", "2026-03-19"),
                                                                    ("c", "2026-03-20"))]
    assert len(fetch.merge_events(PairsOnly(), items, ACC_MAZDA, [])) == 1


def test_only_growth_topics_are_retyped_and_the_direction_marks_the_rest():
    # The reviewer's rule: a cut overrides growth topics only. On other topics
    # the type stays and the direction column says "reduction".
    assert fetch.signal_type("facility_manufacturing_expansion", "reduction", "Murata to close Okayama facility") \
        == "restructuring"
    assert fetch.signal_type("technology_adoption_investment", "reduction", "Mazda shuts Hofu data centre") == "product"
    assert fetch.signal_type("executive_leadership_change", "reduction", "Watson exits ANZ NZ") != "restructuring"
    assert fetch.direction_of("", "Mazda shuts Hofu data centre") == "reduction"

def test_cut_words_found_in_the_review():
    for h in ("ANZ cuts 3,500 jobs to reduce costs", "Mazda cuts 500 jobs for the first time",
              "ANZ reduces workforce by 10% to cut costs", "ANZ to close 20 branches around the country",
              "Dealer group closes 5 dealerships", "Jabil shuts down Penang plant, says it will move work"):
        assert fetch.is_cut(h), h
    for h in ("Mazda reduces CO2 emissions at Hiroshima plant", "ANZ closes A$4.9bn Suncorp Bank acquisition",
              "Mazda shuts down IT systems after cyberattack"):
        assert not fetch.is_cut(h), h


def test_power_generation_and_business_model_news_is_not_dropped():
    for h in ("Kansai Electric power generation project delayed until 2028",
              "Business model overhaul: data centre build delayed to 2027"):
        assert not fetch.no_event_reason(h), h


# --- second independent review ----------------------------------------------------

def test_cut_words_second_review():
    cuts = ["Murata cuts output of MLCCs", "Mazda cuts US output", "Mazda suspends US exports",
            "Mazda ends production of Mazda6", "Mazda discontinues MX-30", "ANZ sells its Asian retail business",
            "ANZ to close 30 branches after Suncorp merger", "Mazda closing its Thai plant after takeover talks fail",
            "ANZ shuts IT operations centre in Bangalore", "Mazda shuts its IT hub in Tokyo",
            "ANZ cuts 3,500 jobs to reduce costs", "ANZ to close 20 branches around the country"]
    not_cuts = ["Mazda reduces CO2 emissions at Hofu plant", "Murata cuts water use at Izumo factory",
                "ANZ cuts emissions across its offices", "Mazda cuts the ribbon on new plant",
                "ANZ cuts ribbon on new branch", "CIMB closes RM1bn sukuk issuance", "ANZ closes A$1.5bn bond offering",
                "Mazda launches CX-80 to close out lineup", "ANZ to cancel fees for small business",
                "Mazda cancels recall", "Kansai Electric withdraws rate hike request",
                "Mazda shuts down IT systems after cyberattack"]
    assert [h for h in cuts if not fetch.is_cut(h)] == []
    assert [h for h in not_cuts if fetch.is_cut(h)] == []


def test_us_dollars_are_not_singapore_dollars():
    assert fetch.currencies_of("CIMB raises US$500m") == {"USD"}
    assert fetch.currencies_of("ANZ raises S$1.5bn") == {"SGD"}
    assert fetch.currencies_of("ANZ books A$2bn") == {"AUD"}
    a = _it("https://a.com/1", "ANZ raises US$1.5bn in bond sale", "2026-05-01", "funding_financing")
    b = _it("https://b.com/2", "ANZ raises S$2.5bn in bond sale", "2026-05-01", "funding_financing")
    assert fetch.currencies_of(a["headline"]) != fetch.currencies_of(b["headline"])


def test_indonesian_amounts():
    assert fetch.big_amounts("laba Rp 1,2 triliun") == {1_200_000_000_000}
    assert fetch.big_amounts("Rp 500 miliar") == {500_000_000_000}


def test_the_no_model_path_never_joins_an_opening_and_a_closure_or_two_people():
    class Says_no(MergeGem):
        def json(self, system, user):
            if "Pairs:" in user:
                items = json.loads(user[user.index("["):])
                return {"pairs": [{"id": p["id"], "same_event": False} for p in items]}
            return {"groups": []}

    class NoModel:
        meter = fetch.Meter()

        def json(self, *_a, **_kw):
            return None
    for gem in (Says_no(), NoModel()):
        for ha, hb in (("ANZ opens its new flagship branch in Hamilton East today",
                        "ANZ closes its new flagship branch in Hamilton East today"),
                       ("Mazda Motor Corporation Names John Smith As New Chief Financial Officer",
                        "Mazda Motor Corporation Names Joan Smith As New Chief Financial Officer")):
            assert fetch.similar(ha, hb) >= 0.95, (ha, fetch.similar(ha, hb))
            items = [_it("https://a.com/1", ha, "2026-05-01", "executive_leadership_change"),
                     _it("https://b.com/2", hb, "2026-05-01", "executive_leadership_change")]
            assert len(fetch.merge_events(gem, items, ACC_ANY, [])) == 2, (type(gem).__name__, ha)


def test_car_plant_and_results_delays_are_news():
    for h in ("Mazda car plant construction delayed to 2028", "CIMB release of results delayed to Friday"):
        assert not fetch.no_event_reason(h), h



# --- final review before v5 -------------------------------------------------------

def test_cut_words_final_review():
    cuts = ["ANZ to cut up to 3,500 jobs", "ANZ to cut as many as 3,500 jobs", "Mazda to cut a quarter of its US workforce",
            "ANZ to cut 10% of its workforce", "ANZ job cuts to hit 400 staff", "Mazda production cut at Hofu",
            "Murata to close Okayama facility", "Kansai Electric closes Nanko power facility",
            "ANZ closes home loan centre in Auckland",
            "ANZ potentially cutting over 100 New Zealand IT jobs",
            "FSU says job cuts breach spirit of ANZ-Suncorp sale conditions",
            "Mazda exits Russia", "Mazda exits the Russian market", "ANZ closes down its Fiji unit"]
    not_cuts = ["Watson exits ANZ NZ", "Kansai Electric stops operations at Takahama 3 for inspection",
                "ANZ closes in on Suncorp deal", "ANZ closes the gap on CBA", "ANZ shuts down scam accounts",
                "Murata scraps plan to cut jobs", "Mazda abandons plan to close Hofu plant",
                "Mazda reduces CO2 emissions at Hofu plant", "Mazda cuts the ribbon on new plant"]
    assert [h for h in cuts if not fetch.is_cut(h)] == []
    assert [h for h in not_cuts if fetch.is_cut(h)] == []


def test_not_news_final_review():
    for h in ("Mazda new plant launch postponed to 2027", "Mazda CFO resigns with no successor for the role named yet",
              "ANZ CEO successor announcement delayed until March"):
        assert not fetch.no_event_reason(h), h
    assert fetch.no_event_reason("Mazda CX-5 successor model delayed until 2028")


def test_amount_and_currency_details():
    assert fetch.big_amounts("Rp2.500 miliar") == fetch.big_amounts("Rp2,5 triliun")
    assert fetch.currencies_of("Mazda expands in Europe") == set()
    assert fetch.currencies_of("a myriad of options") == set()



def test_urgency_rules_each_on_their_own():
    from app.services.dashboard import urgency
    # A row the refresh marked as a cut (direction), with no cut word at all.
    assert not urgency._excluded_growth("mazda reviews hofu expansion")
    # Whole words: "shuttle" is not "shut"; closing a deal completes it.
    assert not urgency._excluded_growth("mazda invests in shuttle bus service expansion")
    assert not urgency._excluded_growth("anz set to close a$4.9bn suncorp acquisition")
    assert not urgency._excluded_growth("anz completes suncorp acquisition after regulators withdraw objection")
    assert urgency._excluded_growth("kansai electric closes nanko power facility")
    assert urgency._excluded_growth("murata to close yasu facility expansion")


def test_real_v4_headlines_read_right():
    assert not fetch.is_cut("Mazda overhauls storage infrastructure with Dell PowerScale, reducing capacity cost by 90%")
    assert not fetch.is_cut("Kansai Electric moves for Ireland's offshore wind darling in 'pivotal moment'")
    assert not fetch.is_cut("Close Watch On Aeon Credit After Digital Bank Losses Widens")
    assert not fetch.is_cut("ANZ CEO scraps bonus as shareholder backlash triggers second 'strike' on pay report")
    assert fetch.is_cut("400 ANZ roles to be impacted on company restructure, will be shifted offshore")
    assert fetch.is_cut("ANZ considering consolidating software testing, potentially cutting over 100 New Zealand IT jobs")


# --- merge v2, tested on real v5 stories (replay, 3 Dec 2026) -----------------------

def _story(url, headline, date, topic, direction="neutral", evidence="", summary=""):
    return {"url": url, "headline": headline, "title": headline, "event_date": date, "topic": topic,
            "direction": direction, "evidence": evidence or headline, "summary": summary}


class TruthGem:
    """Answers pair questions from a fixed list of same-event pairs (by
    headline words), the way the real model did on the v5 stories."""

    def __init__(self, same):
        self.same, self.meter, self.asked = same, fetch.Meter(), []

    def json(self, system, user):
        items = json.loads(user[user.index("["):])
        if "Pairs:" not in user:
            return {"groups": []}
        out = []
        for p in items:
            a, b = p["a"]["headline"], p["b"]["headline"]
            self.asked.append((a, b))
            out.append({"id": p["id"], "same_event": any((x in a and y in b) or (x in b and y in a)
                                                         for x, y in self.same)})
        return {"pairs": out}


def test_five_reports_of_one_mazda_result_are_one_row():
    heads = ["Mazda Reports Operating Profit of JPY 59.1 Billion for September Interim Period",
             "Mazda Motor Corporation FY2027 Q2 Financial Summary | Net Sales ¥2.688 trillion",
             "マツダ、中間決算「過去最高の売上高で黒字転換」を発表",
             "Mazda Motor: Record H1 sales and a ¥150 billion FY operating income target",
             "Mazda Motor: H1 sales rose 20.1% as operations swung to profit"]
    items = [_story("https://m.com/%d" % n, h, "2026-11-0%d" % (8 + n % 2), "financial_performance")
             for n, h in enumerate(heads)]
    # Every pair of the five is the same result; the stub answers from the
    # exact headline pairs, and says no to anything else.
    gem = TruthGem([(h, k) for h in heads for k in heads if h != k])
    other = _story("https://m.com/x", "Mazda supports recruitment for parts companies", "2026-11-09",
                   "hiring_workforce_expansion")
    out = fetch.merge_events(gem, [*items, other], ACC_MAZDA, [])
    assert len(out) == 2
    one = next(o for o in out if o["url"] != "https://m.com/x")
    assert len(one["supporting_urls"].split(" | ")) == 4


def test_results_reports_are_never_split_by_roles_people_or_figures():
    cfo = _story("https://a.com/1", "ANZ Chief Financial Officer Farhan Faruqui Remarks, Investor Briefing, ANZ 2026 Full Year",
                 "2026-11-09", "financial_performance")
    ceo = _story("https://b.com/2", "ANZ Profit Beats Forecast; CEO's Revamp Gains Traction", "2026-11-08",
                 "financial_performance")
    cash = _story("https://c.com/3", "ANZ announces Statutory Profit of $3,650 million and Cash Profit of $3,780 million",
                  "2026-05-01", "financial_performance")
    talk = _story("https://d.com/4", "HY26 Results: In conversation with Nuno Matos", "2026-05-01", "financial_performance")
    assert fetch.distinct(cfo, ceo, ACC_ANY) == "" and fetch.distinct(cash, talk, ACC_ANY) == ""
    # outside results the roles check still holds: a CFO and a CTO named
    a = _story("https://e.com/5", "Mazda names new CFO", "2026-05-01", "executive_leadership_change")
    b = _story("https://f.com/6", "Mazda names new CTO", "2026-05-01", "executive_leadership_change")
    assert fetch.distinct(a, b, ACC_MAZDA).startswith("roles")


def test_a_place_the_other_report_mentions_is_not_a_different_place():
    a = _story("https://a.com/1", "Mazda opens first Indonesian vehicle assembly plant in Bogor", "2026-07-28",
               "facility_manufacturing_expansion", "growth", "The plant in Bogor, West Java, opened today.")
    b = _story("https://b.com/2", "Mazda invests Rp400B in automotive factory in West Java", "2026-07-28",
               "facility_manufacturing_expansion", "growth")
    assert fetch.distinct(a, b, ACC_MAZDA) == ""
    c = _story("https://c.com/3", "ANZ to close branch in Dunedin", "2026-05-01", "retail_expansion")
    d = _story("https://d.com/4", "ANZ to close branch in Hamilton", "2026-05-01", "retail_expansion")
    assert fetch.distinct(c, d, ACC_ANY).startswith("places")


def test_one_job_under_two_names_is_one_role():
    a = _story("https://a.com/1", "ANZ creates chief AI role for new tech-forward era", "2026-04-24",
               "executive_leadership_change")
    b = _story("https://b.com/2", "ANZ hires first chief data and AI officer", "2026-04-29", "executive_leadership_change")
    assert fetch.distinct(a, b, ACC_ANY) == ""


def test_a_cut_and_a_growth_story_never_merge():
    cut = _story("https://a.com/1", "Kansai Electric abandons wind plan in Hokkaido, joins offshore wind in Poland",
                 "2026-11-26", "m_a_joint_ventures", "reduction")
    grow = _story("https://b.com/2", "Kansai Electric enters Poland with 40% stake in 390-MW wind project",
                  "2026-11-26", "m_a_joint_ventures", "growth")
    gem = TruthGem([("Kansai", "Kansai")])                # the model says yes
    assert len(fetch.merge_events(gem, [cut, grow], ACC_ANY, [])) == 2


def test_later_reports_of_one_deal_are_put_to_the_model():
    items = [_story("https://a.com/1", "Murata Signs a Strategic Partnership with Accenture", "2026-10-28",
                    "strategic_technology_partnerships", "growth"),
             _story("https://b.com/2", "Murata and Accenture Collaborate to Reinvent Manufacturing", "2026-12-01",
                    "strategic_technology_partnerships", "growth"),
             _story("https://c.com/3", "Kansai Electric Power and E-Flow plan multi-use operation", "2026-11-09",
                    "strategic_technology_partnerships", "growth"),
             _story("https://d.com/4", "Kansai Electric Power and E-Flow to implement multi-use operation", "2026-10-23",
                    "strategic_technology_partnerships", "growth"),
             _story("https://e.com/5", "Murata to expand MLCC capacity", "2026-10-30", "facility_manufacturing_expansion",
                    "growth", "Murata will invest about 1 trillion yen."),
             _story("https://f.com/6", "Murata plans about ¥1tn for capacitors", "2026-11-30", "capex_growth_investment",
                    "growth", "Murata plans ¥1tn.")]
    pairs = {(i, j): days for i, j, days in fetch.candidate_pairs(items, ACC_ANY)}
    assert pairs.get((0, 1)) == fetch.NAMED_DAYS and pairs.get((2, 3)) == fetch.NAMED_DAYS
    assert pairs.get((4, 5)) == fetch.NAMED_DAYS
    gem = TruthGem([("Accenture", "Accenture"), ("E-Flow", "E-Flow"), ("MLCC", "¥1tn")])
    assert len(fetch.merge_events(gem, items, ACC_ANY, [])) == 3


def test_a_chain_the_model_rejects_is_split():
    # A~B and B~C were confirmed; asked about A~C the model says no.
    items = [_story("https://a.com/1", "Murata alliance with Melt Interface", "2026-09-28",
                    "strategic_technology_partnerships"),
             _story("https://b.com/2", "Murata signs two alliances: Melt and Ericsson", "2026-09-28",
                    "strategic_technology_partnerships"),
             _story("https://c.com/3", "Ericsson partners with Murata for 6G", "2026-09-28",
                    "strategic_technology_partnerships")]
    gem = TruthGem([("Melt Interface", "two alliances"), ("two alliances", "Ericsson partners")])
    out = fetch.merge_events(gem, items, ACC_ANY, [])
    assert len(out) == 2


def test_a_page_title_headline_is_replaced_and_line_breaks_removed():
    assert fetch.names_only("Customer stories - Mazda Motor Europe", "MAZDA MOTOR CORPORATION")
    assert fetch.names_only("Mazda USA Newsroom - Vehicles | Mazda USA News", "MAZDA MOTOR CORPORATION")
    assert not fetch.names_only("Mazda Motor : Personnel Changes", "MAZDA MOTOR CORPORATION")
    assert fetch.first_sentence("Mazda's CX-90 adds a two-row variant. More text.") == "Mazda's CX-90 adds a two-row variant"


def test_a_page_sidebar_naming_new_zealand_does_not_put_group_news_on_anz_nz():
    acc = {"account_slug": "ANZ_HOLDINGS_NEW_ZEALAND_LIMITED", "display_name": "ANZ HOLDINGS (NEW ZEALAND) LIMITED",
           "country": "NZ", "parent_child_role": "Child",
           "group_members": [("AUSTRALIA AND NEW ZEALAND BANKING GROUP LTD", "Parent", "AU")]}
    group = {"url": "https://www.morningstar.com.au/x", "headline": "ANZ Group's first-half profit jumped 14%",
             "evidence": "ANZ Group's first-half fiscal 2026 profit jumped 14% to $3.8 billion.", "summary": "",
             "text": "Menu: Australia | New Zealand | ... ANZ Group's first-half profit jumped 14%"}
    own = {"url": "https://www.morningstar.com.au/y", "headline": "ANZ NZ profit slips",
           "evidence": "ANZ New Zealand's annual profit fell.", "summary": "", "text": ""}
    dropped = []
    out = fetch.keep_group_news_that_covers(acc, [group, own], dropped)
    assert [o["headline"] for o in out] == ["ANZ NZ profit slips"] and dropped[0]["stage"] == "routing"



# --- merge v3: the independent review of merge v2 ------------------------------------

def test_a_failed_recheck_never_makes_one_row_of_a_long_chain():
    # Stories chained by a shared word; the model confirms the neighbours, then
    # every later call fails. Each story stays with those it was confirmed
    # against - never one row of all of them.
    items = [_story("https://n.com/%d" % k, "CIMB Niaga Syariah news number %d" % k, "2026-10-%02d" % (1 + k),
                    "geographic_business_expansion") for k in range(12)]

    class NeighboursThenFails:
        meter = fetch.Meter()
        calls = 0

        def json(self, system, user):
            NeighboursThenFails.calls += 1
            if "Pairs:" not in user:
                return {"groups": [list(range(12))]} if NeighboursThenFails.calls < 4 else None
            pairs = json.loads(user[user.index("["):])
            if NeighboursThenFails.calls > 4:
                return None
            return {"pairs": [{"id": q["id"], "same_event": True} for q in pairs]}
    out = fetch.merge_events(NeighboursThenFails(), items, ACC_ANY, [])
    assert len(out) > 1


def test_title_case_words_are_not_names_but_partners_are():
    # Title-case Indonesian headlines: "Dukung", "Transaksi" are ordinary words,
    # lower-case in the story's own sentences.
    items = [_story("https://a.com/1", "CIMB Niaga Dukung Transaksi Digital Korporasi", "2026-08-11",
                    "geographic_business_expansion", evidence="Bank ini mendukung transaksi digital korporasi."),
             _story("https://b.com/2", "CIMB Niaga Perkuat Transaksi Korporasi Lewat Layanan Digital", "2026-07-06",
                    "geographic_business_expansion", evidence="Layanan untuk transaksi korporasi diperkuat."),
             _story("https://c.com/3", "Murata Signs a Strategic Partnership with Accenture", "2026-10-28",
                    "strategic_technology_partnerships", summary="Murata signed a partnership with Accenture."),
             _story("https://d.com/4", "Murata and Accenture Collaborate to Reinvent Manufacturing", "2026-12-01",
                    "strategic_technology_partnerships", summary="The deal with Accenture runs three years.")]
    rare = fetch._rare_words(items, ACC_ANY)
    assert not rare[0][1] & {"dukung", "transaksi", "korporasi", "digital"}
    assert not rare[1][1] & {"transaksi", "korporasi", "layanan", "digital"}
    assert "accenture" in rare[2][1] & rare[3][1]


def test_a_label_alone_does_not_split_a_story():
    page = _story("https://mazdausa.com/x", "2027 Mazda CX-90 adds two-row variant, replacing the CX-70", "2026-10-27",
                  "product_service_launch", "growth")
    edmunds = _story("https://edmunds.com/y", "2027 Mazda CX-90 Adds 2-Row Variant, CX-70 Is Dead", "2026-10-27",
                     "product_service_launch", "reduction")
    assert fetch.distinct(page, edmunds, ACC_MAZDA) == ""


def test_short_windows_join_first():
    # A~B named (3 days), B~C proposed (5 days): both join, whatever the order.
    items = [_story("https://a.com/1", "Murata and Accenture deal", "2026-10-01", "strategic_technology_partnerships",
                    summary="A deal with Accenture."),
             _story("https://b.com/2", "Murata Accenture deal detail", "2026-10-04", "strategic_technology_partnerships",
                    summary="More on Accenture."),
             _story("https://c.com/3", "Murata Accenture deal analysis", "2026-10-09", "strategic_technology_partnerships",
                    summary="Analysis of Accenture.")]
    gem = TruthGem([("Accenture", "Accenture")])
    assert len(fetch.merge_events(gem, items, ACC_ANY, [])) == 1


def test_japanese_headlines_are_kept_and_sentences_survive_abbreviations():
    assert fetch.is_latin("関西電力、美浜原発3号機の営業運転を再開") is False
    assert fetch.first_sentence("The U.S. unit of Mazda Motor Corp. said sales rose. More.") == \
        "The U.S. unit of Mazda Motor Corp. said sales rose"


# --- v6 reading (3 Dec 2026) -------------------------------------------------------

def test_a_plant_name_is_not_a_person():
    a = _story("https://a.com/1", "Kansai Electric Power's Mihama Unit 3 receives approval for long-term plan",
               "2026-11-10", "regulatory_compliance")
    b = _story("https://b.com/2", "Kansai Electric Power's Mihama Nuclear Power Plant Unit 3 approved beyond 50 years",
               "2026-11-10", "regulatory_compliance")
    assert fetch.distinct(a, b, ACC_ANY) == ""


def test_a_unit_cost_is_a_cost_not_a_cut():
    assert not fetch.is_cut('Dell provides "Dell PowerScale" for Mazda, reducing storage capacity unit cost by 1/10')
    assert fetch.is_cut("Mazda cuts production capacity at Hofu")


def test_a_site_path_is_not_part_of_the_headline():
    import re
    pat = r"^(?:(?:news|press|newsroom|topics|information|お知らせ|ニュース)\s*[>›»|]\s*)+"
    from pathlib import Path
    assert "navigation path" in Path(fetch.__file__).read_text(encoding="utf-8")
    assert re.sub(pat, "", "News > Regarding the demonstration with AVILEN", flags=re.IGNORECASE) == \
        "Regarding the demonstration with AVILEN"



# --- fourth review ------------------------------------------------------------------

def test_close_to_training_and_debt_restructuring_are_not_cuts():
    for h in ("Murata to invest close to 100bn yen in new plant", "Penang site is close to full capacity, to be expanded",
              "400 employees will go through AI training", "Mazda completes debt restructuring and expands plant"):
        assert not fetch.is_cut(h), h
    for h in ("Plant to close to consolidate production in Japan", "ANZ to close to 1,000 ATMs",
              "Bank to close to 30 per cent of branches", "Westpac to close to 20 regional branches",
              "300 jobs to go to Manila", "500 roles will go to India", "Bank to close to 40 branches",
              "Mazda restructures workforce amid debt concerns",
              "400 ANZ roles to be impacted on company restructure, will be shifted offshore",
              "ANZ restructures tech division, putting more than 100 New Zealand jobs at risk",
              "Mazda to close Hofu plant", "200 jobs will go at the Hamilton site"):
        assert fetch.is_cut(h), h


def test_the_and_spelling_of_the_parent_name_is_caught_too():
    acc = {"account_slug": "ANZ_HOLDINGS_NEW_ZEALAND_LIMITED", "display_name": "ANZ HOLDINGS (NEW ZEALAND) LIMITED",
           "country": "NZ", "parent_child_role": "Child",
           "group_members": [("AUSTRALIA AND NEW ZEALAND BANKING GROUP LTD", "Parent", "AU")]}
    rows = [{"url": "https://x.com/%d" % n, "headline": "h", "evidence": "%s Banking Group reported results." % name,
             "summary": "", "text": ""} for n, name in enumerate(("Australia and New Zealand", "Australia & New Zealand"))]
    dropped = []
    assert fetch.keep_group_news_that_covers(acc, rows, dropped) == [] and len(dropped) == 2


def test_a_merge_keeps_a_cut():
    ev = "Mazda will close its Hofu engine line next year, the company said."
    items = [{"url": "https://a.com/1", "headline": "Mazda reorganises Hofu", "evidence": ev, "event_date": "2026-05-01",
              "topic": "facility_manufacturing_expansion", "direction": "neutral"},
             {"url": "https://b.com/2", "headline": "Mazda to close Hofu engine line", "evidence": ev,
              "event_date": "2026-05-01", "topic": "facility_manufacturing_expansion", "direction": "reduction"}]
    out = fetch.collapse_certain(items)
    assert len(out) == 1 and out[0]["direction"] == "reduction"
    assert fetch.signal_type(out[0]["topic"], out[0]["direction"], out[0]["headline"]) == "restructuring"


def test_two_group_accounts_with_one_name_get_unique_labels(tmp_path):
    p = tmp_path / "accounts.csv"
    p.write_text("account_slug,account_name,sales_territory_name,country,domain,parent_child_group,parent_child_role\n"
                 "WESTPAC_AU,WESTPAC BANKING CORPORATION,WESTPAC BANKING CORPORATION - AU,AU,westpac.com.au,Westpac Group,Parent\n"
                 "WESTPAC_NZ,WESTPAC BANKING CORPORATION,WESTPAC BANKING CORPORATION - NZ,NZ,westpac.co.nz,Westpac Group,Child\n",
                 encoding="utf-8")
    au, nz = fetch.read_accounts(p)
    assert au["group_label"].endswith("- AU") and nz["group_label"].endswith("- NZ")
    assert nz["group_members"] == [("WESTPAC BANKING CORPORATION - AU", "Parent", "AU")]
    assert au["group_members"] == [("WESTPAC BANKING CORPORATION - NZ", "Child", "NZ")]
    # The parent hands NZ's own news to NZ by its label (the direction the
    # pipeline uses); a story the parent files under its own name stays put.
    states = [{"acc": au, "kept": [], "shared_in": 0,
               "handoff": [{"url": "https://w.com/nz", "about_account": "WESTPAC BANKING CORPORATION - NZ"},
                           {"url": "https://w.com/au", "about_account": "WESTPAC BANKING CORPORATION - AU"}]},
              {"acc": nz, "kept": [], "handoff": [], "shared_in": 0}]
    fetch.share_in_unit(states)
    assert [k["url"] for k in states[1]["kept"]] == ["https://w.com/nz"] and states[0]["kept"] == []



def test_a_merge_does_not_take_a_cut_from_a_label_alone():
    ev = "Mazda will expand its Hofu plant next year, the company said."
    items = [{"url": "https://a.com/1", "headline": "Mazda to expand Hofu plant", "evidence": ev,
              "event_date": "2026-05-01", "topic": "facility_manufacturing_expansion", "direction": "growth"},
             {"url": "https://b.com/2", "headline": "Mazda Hofu plant news", "evidence": ev, "event_date": "2026-05-01",
              "topic": "facility_manufacturing_expansion", "direction": "reduction"}]
    assert fetch.collapse_certain(items)[0]["direction"] == "growth"


def test_a_fetch_that_kept_rows_is_reused_and_finished_one_that_kept_none_is_retried(tmp_path):
    import argparse
    acc = {"account_slug": "A", "search_name": "A"}
    (tmp_path / "A").mkdir()
    saved = tmp_path / "A" / fetch.FETCHED
    saved.write_text(json.dumps({"kept": [], "errors": ["exa: HTTP 500"]}))
    assert fetch.load_fetched(acc, argparse.Namespace(cap_usd=2.0), tmp_path) is None
    rep = tmp_path / "A" / "report.json"
    rep.write_text(json.dumps({"kept_new": 73, "errors": 1, "error_samples": "gemini: unreadable JSON"}))
    assert fetch.finished_report(rep) is not None
    rep.write_text(json.dumps({"kept_new": 0, "errors": 5, "error_samples": "exa: HTTP 500"}))
    assert fetch.finished_report(rep) is None


# --- follow-up PR (the fourth review's "can wait" items) ----------------------------

def test_identical_sentences_check_people_with_the_company_name_left_out():
    # Without the account, "Kansai Electric" and "Kanden Power" were read as two
    # people and kept one release (the same sentence) as two rows.
    acc = {"display_name": "KANSAI ELECTRIC POWER COMPANY", "aliases": ["Kansai Electric", "Kanden Power"]}
    ev = "The company announced the appointment of a new chief financial officer effective June."
    items = [{"url": "https://a.com/1", "headline": "Kansai Electric names new CFO", "evidence": ev,
              "event_date": "2026-05-01", "topic": "executive_leadership_change"},
             {"url": "https://b.com/2", "headline": "Kanden Power appoints new CFO", "evidence": ev,
              "event_date": "2026-05-02", "topic": "executive_leadership_change"}]
    assert len(fetch.collapse_certain([dict(i) for i in items], None, None)) == 2   # the old behaviour
    assert len(fetch.collapse_certain([dict(i) for i in items], None, acc)) == 1

def test_one_persons_appointment_weeks_apart_is_put_to_the_model():
    items = [_story("https://a.com/1", "CIMB Appoints Mak Joon Nien as Singapore CEO", "2026-05-07",
                    "executive_leadership_change", evidence="CIMB appointed Mak Joon Nien as CEO of CIMB Singapore."),
             _story("https://b.com/2", "Azizan is new VentureTECH CEO, Mak to oversee CIMB growth markets", "2026-05-20",
                    "executive_leadership_change",
                    evidence="CIMB Group has appointed Mak Joon Nien as CEO of growth markets and CEO of CIMB Singapore.")]
    pairs = {(i, j): d for i, j, d in fetch.candidate_pairs(items, ACC_ANY)}
    assert pairs.get((0, 1)) == fetch.NAMED_DAYS
    gem = TruthGem([("Mak Joon Nien", "Mak to oversee")])
    assert len(fetch.merge_events(gem, items, ACC_ANY, [])) == 1


def test_a_failed_exa_contents_call_is_an_error_not_an_empty_page(monkeypatch):
    class Resp:
        ok, status_code, content, text = False, 402, b"{}", "credits exhausted"

        def json(self):
            return {"error": "credits exhausted"}
    monkeypatch.setattr(fetch.requests, "post", lambda *_a, **_kw: Resp())
    exa = fetch.Exa.__new__(fetch.Exa)
    exa.key, exa.meter = "k", fetch.Meter()
    assert exa.contents(["https://a.com/x"]) == {}
    assert any("HTTP 402" in e for e in exa.meter.errors)
    rows = fetch.page_check(exa, [{"url": "https://a.com/x", "headline": "h", "evidence": "e"}], [])
    assert rows[0]["page_check"] == "page not readable"


def test_maps_do_not_use_a_model_written_headline_as_evidence():
    from app.services.extractors.datasets import without_model_headline
    row = {"event_headline": "Kansai opens AI lab", "headline_source": "model",
           "news_announcements": "関西電力はAIラボを開設した。", "event_url": "https://k.jp/1"}
    assert without_model_headline(row)["event_headline"] == ""
    assert without_model_headline({**row, "headline_source": "article"})["event_headline"] == "Kansai opens AI lab"
    from app.services.extractors import recent_news_signals as news_feed
    sig = news_feed._normalize_signals([without_model_headline(row)], [])
    assert sig and sig[0]["headline"].startswith("関西電力")


def test_urgency_keeps_scrap_recycling_and_closing_a_funding_round():
    from app.services.dashboard import urgency
    assert not urgency._excluded_growth("murata opens scrap recycling plant")
    assert not urgency._excluded_growth("cimb closes funding round for expansion")
    assert urgency._excluded_growth("mazda scraps plan for new plant")
    assert urgency._excluded_growth("kansai electric closes nanko power facility")



def test_an_appointment_and_a_departure_of_one_person_are_not_paired_weeks_apart():
    items = [_story("https://a.com/1", "Bank appoints Jane Tan as CFO", "2026-03-01", "executive_leadership_change",
                    evidence="The bank appointed Jane Tan as chief financial officer."),
             _story("https://b.com/2", "CFO Jane Tan resigns", "2026-04-20", "executive_leadership_change",
                    evidence="Jane Tan resigned as chief financial officer."),
             _story("https://c.com/3", "Lender picks retail chief", "2026-03-01", "executive_leadership_change",
                    evidence="CEO Peter Lim said the bank named a new consumer head."),
             _story("https://d.com/4", "Wholesale arm gets new boss", "2026-04-15", "executive_leadership_change",
                    evidence="CEO Peter Lim said the wholesale unit has a new chief.")]
    pairs = {(i, j): d for i, j, d in fetch.candidate_pairs(items, ACC_ANY)}
    assert (0, 1) not in pairs                     # appointment and resignation
    assert (2, 3) not in pairs                     # the CEO is only quoted: no headline names a person


def test_one_persons_appointment_reported_days_apart_is_still_paired():
    base = _story("https://a.com/1", "Bank appoints Jane Tan as CFO", "2026-03-01", "executive_leadership_change",
                  evidence="The bank appointed Jane Tan as chief financial officer.")
    for h in ("Jane Tan leaves Citi for bank CFO post", "Jane Tan returns from maternity leave to take CFO role",
              "Jane Tan to succeed retiring CFO John Lee"):
        other = _story("https://b.com/2", h, "2026-03-06", "executive_leadership_change",
                       evidence="Jane Tan will join the bank as CFO.")
        assert [p[:2] for p in fetch.candidate_pairs([base, other], ACC_ANY)] == [(0, 1)], h


def test_the_maps_read_news_through_without_model_headline():
    import inspect

    from app.services.extractors import (
        solution_narrative_opportunity_map as opp,
        stakeholder_map as stk,
    )
    assert "without_model_headline(r) for r in gnews_records" in inspect.getsource(opp)
    assert "_normalize_signals(gnews_text" in inspect.getsource(opp)
    assert "without_model_headline(r) for r in" in inspect.getsource(stk)


def test_urgency_closures_near_loans_and_scrapped_plans_stay_cuts():
    from app.services.dashboard import urgency
    for b in ("anz closes home loan processing centre in melbourne", "murata closes factory after ipo of unit",
              "kansai electric to scrap plan for new coal plant", "company closes plant after financing falls through",
              "startup closes after failing to secure funding", "bank closes regional offices amid funding squeeze"):
        assert urgency._excluded_growth(b), b
    for b in ("scrap-metal recycler opens plant", "murata opens scrap tyre recycling plant"):
        assert not urgency._excluded_growth(b), b


def test_urgency_scrapping_a_plant_is_a_cut_whatever_the_plant():
    from app.services.dashboard import urgency
    for b in ("mazda to scrap car plant expansion", "kansai to scrap carbon capture plant expansion",
              "firm to scrap steel plant investment", "startup closes factory expansion after funding round collapses",
              "anz closes expansion office after funding round", "murata closes factory after $5m financing",
              "closes plant following acquisition", "mazda closes factory, acquisition of rival to follow", "after the merger, company closed three sites",
              "bank closes branches. the acquisition adds capacity", "acquisition closed; firm closes factory"):
        assert urgency._excluded_growth(b), b
    for b in ("opens scrap recycling plant", "opens scrap-metal plant", "opens scrap aluminium plant",
              "set to close a$4.9bn suncorp acquisition", "acquisition of unit expected to close in june",
              "ntt closes u.s. data center acquisition", "closes acme corp. acquisition",
              "suncorp acquisition scheduled to close in july", "merger with x closes", "acquisition by kkr to close in june",
              "purchase of 30% stake in data centre closes", "acquisition to close later this year",
              "acquisition officially closes", "toyota turns to scrap steel for new plant", "scrap trader expands plant",
              "merger closed, expansion to follow", "closes series b round for expansion",
              "closes $200m financing for new factory", "closes funding round for expansion"):
        assert not urgency._excluded_growth(b), b


def test_close_to_is_a_cut_only_as_a_verb_to_come():
    for h in ("Toyota hires close to 500 employees", "Mazda opens new plant close to Penang airport",
              "Penang plant close to 90% capacity"):
        assert not fetch.is_cut(h), h
    for h in ("Bank will close to 40 branches", "Two Mazda plants close to cut costs", "Office to permanently close to visitors", "Bank to close to 40 branches", "200 jobs to go ahead of merger"):
        assert fetch.is_cut(h), h
    assert not fetch.is_cut("400 jobs to go ahead as planned")


def test_a_merge_keeps_a_labelled_cut_over_a_neutral_report():
    def it(direction, url):
        return {"url": url, "headline": "Mazda will end CX-5 assembly at Hofu", "event_date": "2026-05-01",
                "evidence": "Mazda will end CX-5 assembly at Hofu next year.", "direction": direction,
                "topic": "facility_manufacturing_expansion"}
    for pair in (("neutral", "reduction"), ("reduction", "neutral")):
        items = [it(pair[0], "https://a.com/1"), it(pair[1], "https://b.com/2")]
        assert fetch.collapse_certain(items)[0]["direction"] == "reduction"
    for labels in (("growth", "reduction"), ("reduction", "growth"), ("neutral", "reduction", "growth")):
        items = [it(d, "https://a.com/%d" % n) for n, d in enumerate(labels)]
        # a label alone does not undo growth, whatever the order
        assert fetch._merged_direction(items) == "growth", labels
    # last month's label does not outlive this run's neutral reading; a row
    # from before the column (blank) is not taken for neutral
    old = {**it("reduction", "https://a.com/1"), "found_by": "previous_run"}
    for pair in ([old, it("neutral", "https://b.com/2")], [it("neutral", "https://b.com/2"), old]):
        assert fetch._merged_direction(pair) == "neutral"
    assert fetch._merged_direction([it("", "https://b.com/2"), it("reduction", "https://a.com/1")]) == ""
    # one link, two events: the first row's own reading stays
    two = [it("growth", "https://a.com/1"), {**it("reduction", "https://a.com/1"), "headline": "Kansai withdraws from wind"}]
    assert fetch.final_dedupe(two)[0]["direction"] == "growth"


def test_departures_and_arrivals_weeks_apart():
    for h in ("CFO Jane Tan leaves bank", "Jane Tan stepped down", "Jane Tan exits as CFO", "Jane Tan removed as CFO",
              "Jane Tan announces retirement", "Jane Tan departs", "Jane Tan will leave bank", "Jane Tan stands down"):
        assert fetch.is_departure(h), h
    for h in ("IT Department head Jane Tan appointed", "Jane Tan to lead coal-fired unit",
              "Jane Tan to succeed retiring CFO John Lee", "Jane Tan named head of retirement solutions",
              "Jane Tan named CFO following retirement of John Lee", "Jane Tan to fill role left vacant"):
        assert not fetch.is_departure(h), h
    items = [_story("https://a.com/1", "Jane Tan appointed CFO", "2026-05-01", "executive_leadership_change"),
             _story("https://b.com/2", "CFO Jane Tan leaves bank", "2026-06-20", "executive_leadership_change")]
    assert fetch.candidate_pairs(items, ACC_ANY) == []


def test_a_shared_headline_keeps_the_note_of_who_wrote_it():
    def state(slug, source):
        return {"acc": {"account_slug": slug, "display_name": slug}, "handoff": [], "dropped": [], "kept": [
            {"url": "https://n.com/a", "headline": "H " + slug, "headline_source": source, "topic": "x", "evidence": "e",
             "event_date": "2026-05-01", "publication_date": "2026-05-01", "summary": "s", "date_note": ""}]}
    states = [state("ANZ", "model"), state("SUNCORP", "article")]
    fetch.share_in_unit(states)
    got = {(s["kept"][0]["headline"], s["kept"][0]["headline_source"]) for s in states}
    assert len(got) == 1 and got <= {("H ANZ", "model"), ("H SUNCORP", "article")}


def test_a_merged_link_counts_as_in_the_senders_file(tmp_path):
    d = tmp_path / "P"
    d.mkdir()
    (d / "report.json").write_text("{}")
    (d / "google_news.csv").write_text("event_url,supporting_urls\nhttps://n.com/a,https://n.com/b | https://n.com/c\n")
    for k in "abc":
        assert fetch.finished_has(tmp_path, "P", "https://n.com/" + k)
    assert not fetch.finished_has(tmp_path, "P", "https://n.com/d")
    (d / "google_news.csv").write_text("event_url,supporting_urls\nhttps://n.com/a,\n")
    assert not fetch.finished_has(tmp_path, "P", "")


def test_an_exa_error_page_that_is_not_json_reports_its_status(monkeypatch):
    class Resp:
        ok, status_code, content, text = False, 502, b"<html>", "<html>Bad gateway"

        def json(self):
            raise ValueError("not JSON")
    monkeypatch.setattr(fetch.requests, "post", lambda *_a, **_kw: Resp())
    exa = fetch.Exa.__new__(fetch.Exa)
    exa.key, exa.meter = "k", fetch.Meter()
    assert exa.contents(["https://a.com/x"]) == {} and any("HTTP 502" in e for e in exa.meter.errors)


# --- cost cut (4 Dec 2026) ----------------------------------------------------------

def test_the_google_news_window_follows_the_search_window():
    year = (fetch.now() - fetch.timedelta(days=365)).date().isoformat()
    recent = (fetch.now() - fetch.timedelta(days=45)).date().isoformat()
    assert fetch.rss_window(year) == "1y" and fetch.rss_window(recent) == "45d"


def test_an_article_is_looked_up_once(offline):
    calls = []

    class OneExa:
        def search(self, name, query, **_kw):
            calls.append(name)
            return []
    c = {"url": "https://news.google.com/rss/articles/x", "title": "Mazda opens plant - Nikkei",
         "publisher": "Nikkei", "text": "", "found_by": "google_news_rss", "published": "2026-11-01"}
    fetch.resolve(c, OneExa(), "2025-12-01")
    assert len(calls) == 1


def test_look_ups_stop_at_the_limit_local_language_first_to_go(monkeypatch):
    looked = []
    monkeypatch.setattr(fetch, "validate", lambda _gem, _acc, cands, _since, _dropped, **_kw: list(cands))
    monkeypatch.setattr(fetch, "resolve", lambda c, _exa, _since: (looked.append(c["title"]), c)[1])

    class LimitedExa:
        resolves_left = 2
        meter = fetch.Meter()
    cands = [{"url": "https://news.google.com/%d" % n, "title": t, "text": "", "found_by": f, "publisher": "",
              "published": "2026-11-01"}
             for n, (t, f) in enumerate([("Mazda ryokan tie-up in Kyoto", "google_news_rss_local"),
                                         ("Mazda opens new plant in Hiroshima", "google_news_rss"),
                                         ("CX-80 sales double in Europe", "google_news_rss")])]
    dropped = []
    fetch.check_and_validate(None, LimitedExa(), {}, cands, "2025-12-01", dropped)
    assert looked == ["Mazda opens new plant in Hiroshima", "CX-80 sales double in Europe"]
    assert [d["title"] for d in dropped if d["reason"].startswith("skipped_limit")] == ["Mazda ryokan tie-up in Kyoto"]


def test_triage_runs_on_flash_lite_and_falls_back_if_it_fails():
    models = []

    class Gem:
        meter = fetch.Meter()

        def triage_model(self):
            return "google/gemini-2.5-flash-lite"

        def json(self, system, user, model=""):
            models.append(model)
            return None if model else {"keep": [0], "reject": {}}
    kept = fetch.triage(Gem(), {"display_name": "X", "domain": "x.com", "country": "AU"},
                        [{"title": "t", "publisher": "p", "text": "s"}], [])
    assert models == ["google/gemini-2.5-flash-lite", ""] and len(kept) == 1


def test_flash_lite_is_priced_as_flash_lite():
    m = fetch.Meter()
    m.add(lite_in=1_000_000, lite_out=1_000_000)
    assert abs(m.gemini_usd() - (fetch.LITE_IN_PER_M + fetch.LITE_OUT_PER_M)) < 1e-9



def test_one_story_is_looked_up_once_and_its_other_links_are_kept():
    a = {"url": "https://news.google.com/1", "title": "Mazda posts record first-half sales - Nikkei", "published": "2026-11-08"}
    b = {"url": "https://news.google.com/2", "title": "Mazda posts record first half sales - Reuters", "published": "2026-11-09"}
    c = {"url": "https://news.google.com/3", "title": "Mazda opens parts hub in Hiroshima", "published": "2026-11-09"}
    leaders, riders = fetch.same_story_groups([a, b, c])
    assert leaders == [a, c] and riders[id(a)] == [b]


def test_the_pre_check_asks_flash_lite_for_a_short_answer():
    models, systems = [], []

    class Gem:
        meter = fetch.Meter()

        def triage_model(self):
            return "google/gemini-2.5-flash-lite"

        def json(self, system, user, model=""):
            models.append(model)
            systems.append(system)
            items = json.loads(user[user.index("["):])
            return {"items": [{"n": i["n"], "url": i["url"], "keep": True} for i in items]}
    cands = [{"url": "https://news.google.com/x", "title": "Mazda opens plant", "publisher": "p", "published": "",
              "text": ""}]
    kept = fetch.validate(Gem(), {"display_name": "MAZDA", "domain": "mazda.com", "country": "JP"}, cands,
                          "2025-12-01", [], precheck=True)
    assert kept == cands and models == ["google/gemini-2.5-flash-lite"]
    assert "ANSWER FORMAT IN PRE-CHECK MODE" in systems[0]


# --- direct read of the Google News link (cost review) -------------------------------

@pytest.fixture
def offline(monkeypatch):
    """Following a Google News link stays on the link (no network in tests)."""
    monkeypatch.setattr(fetch, "follow_redirect", lambda url: (url, 200))


class _ReadExa:
    def __init__(self, page):
        self.page, self.searched = page, []
        self.meter = fetch.Meter()

    def read(self, _url):
        return self.page

    def search(self, name, query, **_kw):
        self.searched.append(name)
        return []


GN = {"url": "https://news.google.com/rss/articles/abc", "title": "Mazda opens parts export base in Hiroshima - Nikkei",
      "publisher": "Nikkei", "publisher_site": "nikkei.com", "text": "", "found_by": "google_news_rss",
      "published": "2026-11-06"}


def test_a_google_news_article_is_read_directly_without_a_search(offline):
    page = {"title": "Mazda opens parts export base in Hiroshima", "text": "Mazda opened a new parts export base " * 20}
    exa = _ReadExa(page)
    out = fetch.resolve(dict(GN), exa, "2025-12-01")
    assert exa.searched == [] and out["read_direct"] and out["url"] == GN["url"]
    assert not fetch.needs_text(out) and out["publisher"] == "nikkei.com" and out["published"] == "2026-11-06"


def test_a_failed_direct_read_falls_back_to_the_search(offline):
    for page in ({}, {"title": "Nikkei home", "text": "Top stories today " * 30},
                 {"title": "Mazda opens parts export base in Hiroshima", "text": "short"}):
        exa = _ReadExa(page)
        out = fetch.resolve(dict(GN), exa, "2025-12-01")
        assert exa.searched and not out.get("read_direct"), page.get("title")


def test_a_direct_read_needs_the_page_title_to_match_like_a_search_hit():
    jp = {**GN, "title": "マツダ、広島に部品輸出拠点を新設 - 日本経済新聞"}
    body = "マツダ、広島に部品輸出拠点を新設。マツダは6日、" + "本文" * 200
    assert fetch.read_is_the_article(jp, {"title": "マツダ、広島に部品輸出拠点を新設", "text": body})
    assert not fetch.read_is_the_article(jp, {"title": "", "text": body})     # no title: the search follows
    # Second review, reproduced: all of these were taken at 0.6.
    page = "Text of the article. " * 30
    assert not fetch.read_is_the_article({**GN, "title": "HP names new CFO for Asia - Reuters"},
                                         {"title": "HP names new CTO for Asia", "text": page})
    assert not fetch.read_is_the_article({**GN, "title": "Samsung opens new plant in Vietnam - Reuters"},
                                         {"title": "Samsung opens new plant in Texas", "text": page})
    section = "Business news. Samsung opens new plant in Vietnam. Other headline. " * 10
    assert not fetch.read_is_the_article({**GN, "title": "Samsung opens new plant in Vietnam - Reuters"},
                                         {"title": "Business - Reuters", "text": section})


def test_a_direct_read_row_from_a_subsidiary_site_counts_as_that_country():
    acc = {"account_slug": "ANZ_HOLDINGS_NEW_ZEALAND_LIMITED", "display_name": "ANZ HOLDINGS (NEW ZEALAND) LIMITED",
           "country": "NZ", "parent_child_role": "Child",
           "group_members": [("AUSTRALIA AND NEW ZEALAND BANKING GROUP LTD", "Parent", "AU")]}
    row = {"url": "https://news.google.com/rss/articles/x", "publisher_site": "rnz.co.nz", "headline": "ANZ closes branch",
           "evidence": "ANZ will close the branch.", "summary": ""}
    assert fetch.keep_group_news_that_covers(acc, [row], []) == [row]


def test_a_direct_read_row_names_the_outlet_not_google_news():
    c = {**GN, "text": "Mazda opened a new parts export base in Hiroshima today. " * 10, "read_direct": True}
    row, dropped = _one(c, {"event_date": "2026-11-06", "evidence": "Mazda opened a new parts export base in Hiroshima today."})
    assert row is not None, dropped
    assert row["publisher"] == "nikkei.com"


# --- short answers: a row id instead of the link (cost review) -----------------------

def test_rows_carry_a_short_id_and_answers_are_matched_by_it():
    a, b = {"url": "https://news.google.com/rss/articles/aaa"}, {"url": "https://news.google.com/rss/articles/bbb"}
    sent = json.loads(fetch.items_json([{"n": 0, **a, "headline": "x"}, {"n": 1, **b, "headline": "y"}]))
    assert sent[0]["id"] == fetch.row_id(a["url"]) and len(sent[0]["id"]) == 11 and sent[0]["id"] != sent[1]["id"]
    ok = {"items": [{"n": 0, "id": sent[0]["id"], "keep": True}, {"n": 1, "id": sent[1]["id"], "keep": False}]}
    assert set(fetch._echoed(ok, [a, b])) == {0, 1}
    swapped = {"items": [{"n": 0, "id": sent[1]["id"], "keep": True}, {"n": 1, "id": sent[0]["id"], "keep": True}]}
    assert fetch._echoed(swapped, [a, b]) == {}          # numbered for one row, written about another
    by_link = {"items": [{"n": 0, "url": a["url"], "keep": True}]}
    assert set(fetch._echoed(by_link, [a, b])) == {0}    # an answer that repeats the link still counts


def test_answers_ask_for_the_row_id_not_the_link():
    for prompt in (fetch.VALIDATE_SYSTEM, fetch.PRECHECK_NOTE, fetch.CHECK_SYSTEM, fetch.OLD_SCREEN_SYSTEM,
                   fetch.EVIDENCE_SYSTEM):
        assert '"id"' in prompt and "URL exactly as given" not in prompt


# --- review of #119: the search window -------------------------------------------------

def _history(tmp_path, rows, report=None, fetched=None):
    run = tmp_path / "run_prev"
    (run / "ACC").mkdir(parents=True)
    cols = ["event_url", "event_headline", "event_date", "signal_categories", "supporting_urls"]
    with (run / "ACC" / "google_news.csv").open("w", encoding="utf-8", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=cols)
        w.writeheader()
        w.writerows(rows)
    if report is not None:
        (run / "ACC" / "report.json").write_text(json.dumps(report), encoding="utf-8")
    if fetched is not None:
        (run / "ACC" / fetch.FETCHED).write_text(json.dumps(fetched), encoding="utf-8")
    return SimpleNamespace(state_dir="", previous_run=str(run), full_year=False)


def _days_ago(n):
    return (fetch.now() - fetch.timedelta(days=n)).date().isoformat()


SINCE = _days_ago(fetch.WINDOW_DAYS)
VALID = {"event_url": "https://a.com/1", "event_headline": "ANZ opens AI hub", "event_date": _days_ago(40),
         "signal_categories": "ai_genai_ml_initiatives", "supporting_urls": "https://b.com/2"}


def test_a_history_without_validated_rows_searches_the_whole_year_and_skips_nothing(tmp_path):
    export = {**VALID, "signal_categories": "Strategic"}          # the one-off export: no topic of ours
    args = _history(tmp_path, [export], report={"run_date": _days_ago(30)})
    urls, titles, start, why = fetch.search_window(args, "ACC", SINCE)
    assert start == SINCE and not urls and not titles and "no validated rows" in why


def test_after_a_missed_month_the_search_reaches_back_to_the_last_run(tmp_path):
    args = _history(tmp_path, [VALID], report={"run_date": _days_ago(75), "capped": "no", "errors": 0,
                                               "dropped_by_reason": "{}"})
    urls, titles, start, _why = fetch.search_window(args, "ACC", SINCE)
    assert start == _days_ago(75 + fetch.HISTORY_MARGIN_DAYS)
    assert fetch.norm_url("https://b.com/2") in urls
    assert (fetch.norm_title("ANZ opens AI hub"), _days_ago(40)) in titles


def test_the_run_date_of_an_older_history_comes_from_its_saved_fetch(tmp_path):
    args = _history(tmp_path, [VALID], fetched={"since": _days_ago(fetch.WINDOW_DAYS + 33)})
    _u, _t, start, _why = fetch.search_window(args, "ACC", SINCE)
    assert start == _days_ago(33 + fetch.HISTORY_MARGIN_DAYS)


def test_an_unknown_date_or_an_unfinished_last_run_searches_the_whole_year(tmp_path):
    args = _history(tmp_path, [VALID])
    assert fetch.search_window(args, "ACC", SINCE)[2] == SINCE                   # no date
    for report in ({"run_date": _days_ago(30), "capped": "yes"},
                   {"run_date": _days_ago(30), "errors": 2},
                   # the keys as finish_account writes them: "stage:reason"
                   {"run_date": _days_ago(30),
                    "dropped_by_reason": json.dumps({"resolve:skipped_limit (article not looked up)": 3})},
                   {"run_date": _days_ago(30),
                    "dropped_by_reason": json.dumps({"validate:not_checked (model error after retr": 1})}):
        args = _history(tmp_path / str(len(str(report))), [VALID], report=report)
        _u, _t, start, why = fetch.search_window(args, "ACC", SINCE)
        # No start recorded for that run: searched again from the 12-month start.
        assert start == SINCE and why.startswith(("whole year", fetch.RETRY_NOTE)), report


# --- review of #119: copies of a story are backups until one passes -----------------------

def _gn(n, title, site):
    return {"url": "https://news.google.com/rss/articles/%s" % n, "title": "%s - %s" % (title, site),
            "publisher": site, "publisher_site": site, "text": "", "found_by": "google_news_rss",
            "published": "2026-11-20"}


class _PagesExa:
    def __init__(self, pages):
        self.pages, self.reads, self.meter, self.resolves_left = pages, [], fetch.Meter(), None

    def read(self, url):
        self.reads.append(url)
        return self.pages.get(url, {})

    def search(self, *_a, **_kw):
        return []


HUB = "ANZ opens new AI hub in Auckland"
HUB_TEXT = "ANZ opened a new AI hub in Auckland on 20 November 2026. " + "It will employ engineers. " * 20


def _copies():
    a, b = _gn("a", HUB, "nzherald.co.nz"), _gn("b", HUB, "stuff.co.nz")
    page = {"title": HUB, "text": HUB_TEXT}
    return a, b, page


class _FullCheckGemini(FakeGemini):
    """Its verdicts apply to the full validation only; the pre-check keeps all."""

    def json(self, system, user):
        if fetch.PRECHECK_NOTE[:40] in system:
            return FakeGemini.json(FakeGemini(), system, user)
        return super().json(system, user)


def _run(cands, exa, verdicts):
    dropped = []
    gem = _FullCheckGemini(verdicts={c["url"]: {"event_date": "2026-11-20", **verdicts.get(c["url"], {})} for c in cands})
    return fetch.check_and_validate(gem, exa, ACC, cands, CUTOFF, dropped), dropped


def test_when_the_main_copy_cannot_be_read_the_next_copy_is_used(offline):
    a, b, page = _copies()
    exa = _PagesExa({b["url"]: page})                      # the first outlet's page cannot be read
    kept, dropped = _run([a, b], exa, {})
    assert [k["url"] for k in kept] == [b["url"]] and exa.reads == [a["url"], b["url"]]
    assert a["url"] not in (kept[0].get("supporting_urls") or "")      # never an unchecked link
    assert {d["reason"].split(" (")[0] for d in dropped if d["url"] == a["url"]} == {"no_article_text"}


def test_when_the_main_copy_fails_on_its_own_text_the_next_copy_is_checked(offline):
    a, b, page = _copies()
    exa = _PagesExa({a["url"]: page, b["url"]: page})
    kept, _dropped = _run([a, b], exa, {a["url"]: {"keep": False, "reason": "unsupported"}})
    assert [k["url"] for k in kept] == [b["url"]]


def test_a_story_rejected_for_itself_is_not_looked_up_again(offline):
    a, b, page = _copies()
    exa = _PagesExa({a["url"]: page, b["url"]: page})
    kept, dropped = _run([a, b], exa, {a["url"]: {"keep": False, "reason": "not_relevant"}})
    assert kept == [] and exa.reads == [a["url"]]
    assert any(d["url"] == b["url"] and "rejected: not_relevant" in d["reason"] for d in dropped)


def test_when_the_main_copy_passes_the_others_are_logged_not_added_as_support(offline):
    a, b, page = _copies()
    exa = _PagesExa({a["url"]: page, b["url"]: page})
    kept, dropped = _run([a, b], exa, {})
    assert [k["url"] for k in kept] == [a["url"]] and exa.reads == [a["url"]]
    assert b["url"] not in (kept[0].get("supporting_urls") or "")      # second review: it was not checked
    assert any(d["url"] == b["url"] and d["reason"].startswith("same_story_as") for d in dropped)


def test_a_cfo_and_a_cro_appointment_are_not_one_story():
    leaders, riders = fetch.same_story_groups([_gn("a", "ANZ appoints Jane Lee as CFO", "x.com"),
                                               _gn("b", "ANZ appoints Jane Lee as CRO", "y.com")])
    assert len(leaders) == 2 and not riders


def test_a_limit_of_zero_left_means_no_more_look_ups(offline):
    a, b, page = _copies()
    other = _gn("c", "ANZ closes Wellington branch", "rnz.co.nz")
    exa = _PagesExa({a["url"]: page, b["url"]: page})
    exa.resolves_left = 0
    kept, dropped = _run([a, b, other], exa, {})
    assert kept == [] and exa.reads == []
    assert sum(1 for d in dropped if d["reason"].startswith("skipped_limit")) == 3


# --- review of #119: the row id through the full validation --------------------------------

class _IdGemini(FakeGemini):
    """Answers with the row id, not the link; misnumbered in batches of several."""

    def json(self, system, user):
        res = super().json(system, user)
        items = _payload(user)
        for i, v in enumerate(res["items"]):
            src = items[(i + 1) % len(items)] if self.misnumber and len(items) > 1 else items[i]
            v.pop("url", None)
            v["id"] = src["id"]
        return res


def test_validation_matches_answers_by_row_id_and_retries_swapped_ones():
    cands = [cand("https://a.com/%d" % i, "ANZ NZ news number %d" % i,
                  "ANZ NZ announced item %d in Auckland on 20 November 2026. More text follows here." % i,
                  "2026-11-20")
             for i in range(3)]
    verdicts = {c["url"]: {"event_date": "2026-11-20"} for c in cands}
    for misnumber in (False, True):
        dropped = []
        kept = fetch.validate(_IdGemini(verdicts=verdicts, misnumber=misnumber), ACC, [dict(c) for c in cands],
                              CUTOFF, dropped)
        assert sorted(k["url"] for k in kept) == sorted(c["url"] for c in cands), (misnumber, dropped)
        for k in kept:
            assert k["headline"].endswith(k["url"][-1]) or k["url"][-1] in k["headline"]


# --- review of #119: Exa reads that fail, and the page check of a directly read row ---------

class _Reply:
    def __init__(self, status=200, body=None, raw=b"x"):
        self.status_code, self.ok, self._body, self.content, self.text = status, status < 400, body, raw, ""

    def json(self):
        if isinstance(self._body, Exception):
            raise self._body
        return self._body


def test_a_direct_read_survives_errors_odd_replies_and_the_cap(tmp_path, monkeypatch):
    for reply in (_Reply(500, {}), _Reply(200, ValueError("not json")), _Reply(200, ["a list"]),
                  _Reply(200, {"results": ["not a dict"]})):
        monkeypatch.setattr(fetch.requests, "post", lambda *_a, _r=reply, **_kw: _r)
        exa = fetch.Exa("k", fetch.Meter(), tmp_path)
        assert exa.read("https://news.google.com/rss/articles/x") == {}
    exa = fetch.Exa("k", fetch.Meter(), tmp_path)
    exa.meter.cap_usd, exa.meter.carried_usd = 1.0, 1.0
    monkeypatch.setattr(fetch.requests, "post", lambda *_a, **_kw: pytest.fail("no call past the cap"))
    assert exa.read("https://news.google.com/rss/articles/x") == {} and exa.meter.skipped_cap == 1


def test_the_page_check_of_a_directly_read_row_matches_the_address_asked_for(tmp_path, monkeypatch):
    gn = "https://news.google.com/rss/articles/abc"
    body = {"results": [{"id": gn, "url": "https://www.nikkei.com/article/1", "text": HUB_TEXT}],
            "statuses": [{"id": gn, "status": "success"}], "costDollars": {"total": 0.001}}
    monkeypatch.setattr(fetch.requests, "post", lambda *_a, **_kw: _Reply(200, body))
    exa = fetch.Exa("k", fetch.Meter(), tmp_path)
    row = {"url": gn, "headline": HUB, "evidence": "ANZ opened a new AI hub in Auckland on 20 November 2026.",
           "read_direct": True}
    assert fetch.page_check(exa, [row], [])[0]["page_check"] == "evidence on page"


def test_the_first_filter_and_pre_check_use_the_usual_model_by_default(monkeypatch):
    # Review of #119: Flash-Lite rejected real news there; it is only used if set.
    if os.environ.get("LIVE_SIGNALS_TRIAGE_MODEL"):
        pytest.skip("LIVE_SIGNALS_TRIAGE_MODEL is set in this environment")
    assert fetch.TRIAGE_MODEL == ""
    gem = fetch.Gemini.__new__(fetch.Gemini)
    gem.settings = SimpleNamespace(_google_model=lambda name: "google/" + name)
    assert gem.triage_model() == ""
    monkeypatch.setattr(fetch, "TRIAGE_MODEL", "gemini-2.5-flash-lite")
    assert gem.triage_model() == "google/gemini-2.5-flash-lite"


def _final(exa, rows, dropped, gem=None):
    return fetch.final_checks(gem or FakeGemini(), exa, ACC, rows, dropped, link_check=False)


def test_when_a_kept_copy_fails_the_page_check_the_next_copy_is_tried(offline):
    a, b, page = _copies()
    exa = _PagesExa({a["url"]: page, b["url"]: page})
    kept, dropped = _run([a, b], exa, {})
    assert [k["url"] for k in kept] == [a["url"]] and kept[0]["_backups"] == [b]
    # The first outlet's page no longer carries the evidence; the second's does.
    exa.contents = lambda urls: {fetch.norm_url(u): HUB_TEXT if u == b["url"] else "Other news today. " * 30
                                 for u in urls}
    after = _final(exa, kept, dropped)
    assert after == []
    failed = fetch.failed_on_copy(kept, after, dropped)
    gem = _FullCheckGemini(verdicts={b["url"]: {"event_date": "2026-11-20"}})
    again = _final(exa, fetch.retry_backups(gem, exa, ACC, failed, CUTOFF, dropped), dropped, gem)
    assert [k["url"] for k in again] == [b["url"]] and again[0]["page_check"] == "evidence on page"
    assert not any(d["url"] == b["url"] and d["reason"].startswith("same_story_as") for d in dropped)


def test_when_a_kept_copy_fails_the_headline_check_the_next_copy_is_tried(offline):
    a, b, page = _copies()
    exa = _PagesExa({a["url"]: page, b["url"]: page})
    exa.contents = lambda urls: {fetch.norm_url(u): HUB_TEXT for u in urls}
    kept, dropped = _run([a, b], exa, {})
    # the article behind the first copy turns out to be another story, twice
    after = _final(exa, kept, dropped, FakeGemini(checks={a["url"]: {"same_story": False, "reason": "other"}}))
    failed = fetch.failed_on_copy(kept, after, dropped)
    assert [k["url"] for k in failed] == [a["url"]]


def test_a_story_rejected_for_itself_after_validation_is_not_retried(offline):
    a, b, page = _copies()
    exa = _PagesExa({a["url"]: page, b["url"]: page})
    exa.contents = lambda urls: {fetch.norm_url(u): HUB_TEXT for u in urls}
    kept, dropped = _run([a, b], exa, {})
    after = _final(exa, kept, dropped, FakeGemini(checks={a["url"]: {"same_story": True, "news_event": False,
                                                                       "reason": "opinion"}}))
    assert after == [] and fetch.failed_on_copy(kept, after, dropped) == []


def test_a_known_headline_is_skipped_only_near_its_own_date():
    known = {(fetch.norm_title("ANZ cuts home loan rates"), "2026-08-01")}
    near = {"title": "ANZ cuts home loan rates", "published": "2026-08-10"}
    later = {"title": "ANZ cuts home loan rates", "published": "2026-11-20"}
    assert fetch.known_headline(near, known) and not fetch.known_headline(later, known)


def test_saved_fetches_never_carry_backup_copies(tmp_path):
    row = {"url": "https://a.com/1", "_backups": [{"url": "https://b.com/2"}]}
    state = {"acc": {"account_slug": "X"}, "meter": fetch.Meter(), "dropped": [dict(row)], "kept": [dict(row)],
             "handoff": []}
    (tmp_path / "X").mkdir()
    fetch.save_fetched(tmp_path, state)
    assert "_backups" not in (tmp_path / "X" / fetch.FETCHED).read_text(encoding="utf-8")


def test_the_pre_check_rejects_only_clear_cases():
    # Batch test, 7 Dec 2026: the full rules on a headline alone rejected real
    # stories (CIMB Niaga's delisting news) as not_relevant.
    note = fetch.PRECHECK_NOTE
    assert "Reject ONLY when the headline and snippet make it clear" in note
    assert "KEEP it, even if it may fail the full rules later" in note
    for reason in ("wrong_company", "parent_not_subsidiary", "old_event", "not_relevant"):
        assert reason in note
    assert '"id": "<the item\'s id exactly as given>"' in note and "ANSWER FORMAT IN PRE-CHECK MODE" in note


# --- second review of #119 ---------------------------------------------------------------

def test_different_stories_with_alike_headlines_are_not_one_story():
    leaders, riders = fetch.same_story_groups([_gn("a", "Samsung opens new plant in Vietnam", "x.com"),
                                               _gn("b", "Samsung opens new plant in Texas", "y.com")])
    assert len(leaders) == 2 and not riders


def test_row_ids_stay_unique_within_a_request_even_if_two_links_clash(monkeypatch):
    monkeypatch.setattr(fetch, "row_id", lambda _url: "rsame")
    ids = fetch.row_ids(["https://a.com/1", "https://b.com/2", "https://a.com/1"])
    assert ids[0] != ids[1] and ids[0] == ids[2]
    answer = {"items": [{"n": 0, "id": ids[0]}, {"n": 1, "id": ids[1]}]}
    assert set(fetch._echoed(answer, [{"url": "https://a.com/1"}, {"url": "https://b.com/2"}])) == {0, 1}


def test_carried_rows_count_as_coverage_for_the_fallback(tmp_path):
    args = _history(tmp_path, [VALID, {**VALID, "event_url": "https://a.com/3", "signal_categories": "Strategic"}],
                    report={"run_date": _days_ago(30)})
    assert fetch.carried_topic_groups(args, "ACC", SINCE) == {fetch.TOPIC_TO_GROUP["ai_genai_ml_initiatives"]}
    assert fetch.carried_topic_groups(SimpleNamespace(state_dir="", previous_run=""), "ACC", SINCE) == set()


def test_a_known_headline_is_skipped_up_to_30_days_from_its_date():
    known = {(fetch.norm_title("ANZ cuts home loan rates"), "2026-08-01")}
    assert fetch.known_headline({"title": "ANZ cuts home loan rates", "published": "2026-08-31"}, known)
    assert not fetch.known_headline({"title": "ANZ cuts home loan rates", "published": "2026-09-01"}, known)
    assert fetch.known_headline({"title": "ANZ cuts home loan rates", "published": ""}, known)


def test_a_history_run_older_than_the_year_searches_from_the_year_start(tmp_path):
    args = _history(tmp_path, [VALID], report={"run_date": _days_ago(fetch.WINDOW_DAYS + 40)})
    assert fetch.search_window(args, "ACC", SINCE)[2] == SINCE


def test_a_row_dated_on_the_cutoff_day_is_carried(tmp_path):
    args = _history(tmp_path, [{**VALID, "event_date": SINCE}, {**VALID, "event_url": "https://a.com/9",
                                                                 "event_date": _days_ago(fetch.WINDOW_DAYS + 1)}],
                    report={"run_date": _days_ago(30)})
    history, _ = fetch.history_file(args, "ACC")
    assert [r["event_url"] for r in fetch.read_previous(history, SINCE)] == ["https://a.com/1"]



# --- independent review of #119 (round 3) --------------------------------------------------

def test_an_unfinished_last_run_is_searched_again_from_its_own_start_once(tmp_path):
    report = {"run_date": _days_ago(30), "capped": "no", "searches_skipped_at_cap": 4,
              "search_from": _days_ago(70), "search_window": "since the last run (...)"}
    args = _history(tmp_path, [VALID], report=report)
    _u, _t, start, why = fetch.search_window(args, "ACC", SINCE)
    assert start == _days_ago(70) and why.startswith(fetch.RETRY_NOTE)
    # That month was itself the second try: the next one is a normal month.
    again = _history(tmp_path / "next", [VALID], report={**report, "search_window": why})
    _u, _t, start, why = fetch.search_window(again, "ACC", SINCE)
    assert start == _days_ago(30 + fetch.HISTORY_MARGIN_DAYS) and why.startswith("since the last run")


def test_an_older_run_without_a_report_is_judged_by_its_saved_fetch(tmp_path):
    args = _history(tmp_path, [VALID], fetched={"since": _days_ago(fetch.WINDOW_DAYS + 30), "skipped_cap": 3})
    assert fetch.history_unfinished(fetch.history_file(args, "ACC")[0]) == "the last run reached its cost cap"


def test_page_titles_lose_up_to_two_outlet_or_section_suffixes():
    assert fetch.title_variants("マツダ、新拠点を新設：日本経済新聞")[-1] == "マツダ、新拠点を新設"
    assert fetch.title_variants("Bank names CEO | Business | The Guardian")[-1] == "Bank names CEO"
    jp = {**GN, "title": "マツダ、広島に部品輸出拠点を新設 - 日本経済新聞"}
    assert fetch.read_is_the_article(jp, {"title": "マツダ、広島に部品輸出拠点を新設：日本経済新聞",
                                          "text": "本文" * 200})


def test_a_model_error_does_not_pay_for_the_next_copy(offline):
    a, b, page = _copies()
    exa = _PagesExa({a["url"]: page, b["url"]: page})
    kept, _dropped = _run([a, b], exa, {a["url"]: {"keep": False, "reason": "not_checked (model error)"}})
    assert kept == [] and exa.reads == [a["url"]]


# --- review of #119 (round 4): fallback window, copy cap, retried backups --------------------

def _fetch_with_fallback(tmp_path, monkeypatch, rows, items=None):
    """fetch_account on a history of `rows`; returns the fallback calls (start, groups) and what was checked."""
    args = _history(tmp_path, rows, report={"run_date": _days_ago(30)})
    args.__dict__.update(cap_usd=100, resolve_limit=0, max_results=5, skip_fallback=False, skip_link_check=True)
    seen = {"calls": []}

    class _Meter(fetch.Meter):
        def persist(self, *_a, **_kw):
            return None

    monkeypatch.setattr(fetch, "Meter", _Meter)
    monkeypatch.setattr(fetch, "Exa", lambda *_a, **_kw: SimpleNamespace(meter=fetch.Meter(), resolves_left=None))
    monkeypatch.setattr(fetch, "Gemini", lambda *_a, **_kw: SimpleNamespace())
    monkeypatch.setattr(fetch, "local_names", lambda *_a: {"english": "ANZ", "local": []})
    monkeypatch.setattr(fetch, "collect", lambda *_a, **_kw: [])
    monkeypatch.setattr(fetch, "triage", lambda _g, _a, cands, _d: cands)

    def fake_fallback(_g, _e, _a, _n, groups, start, _m):
        seen["calls"].append((start, list(groups)))
        if items is not None:
            return [dict(c) for c in items]
        return [{"url": "https://a.com/3", "title": "New thing", "published": _days_ago(100)},
                {"url": "https://c.com/%d" % len(seen["calls"]), "title": "ANZ new thing %d" % len(seen["calls"]),
                 "published": _days_ago(100)}]

    def fake_check(_g, _e, _a, cands, _s, _d, **_kw):
        seen.setdefault("checked", []).extend(c["url"] for c in cands)
        seen.setdefault("checked_titles", []).extend(c["title"] for c in cands)
        return []

    monkeypatch.setattr(fetch, "fallback", fake_fallback)
    monkeypatch.setattr(fetch, "check_and_validate", fake_check)
    monkeypatch.setattr(fetch, "final_checks", lambda _g, _e, _a, kept, _d, **_kw: kept)
    monkeypatch.setattr(fetch, "split_other_accounts", lambda _a, kept, _d: (kept, []))
    monkeypatch.setattr(fetch, "keep_group_news_that_covers", lambda _a, kept, _d, _n: kept)
    monkeypatch.setattr(fetch, "save_fetched", lambda *_a, **_kw: None)
    state = fetch.fetch_account({**ACC, "account_slug": "ACC"}, args, tmp_path / "out", "key")
    return seen, state


def test_a_newly_empty_group_is_searched_from_the_year_start_and_the_rest_from_the_short_window(tmp_path, monkeypatch):
    expired = {**VALID, "event_url": "https://a.com/9", "event_headline": "ANZ new branch",
               "event_date": _days_ago(fetch.WINDOW_DAYS + 5), "signal_categories": "retail_expansion"}
    recent = {**VALID, "event_url": "https://a.com/3"}          # carried: the AI group is covered
    seen, state = _fetch_with_fallback(tmp_path, monkeypatch, [expired, recent])
    g = fetch.TOPIC_TO_GROUP
    assert state["search_since"] > SINCE
    assert seen["calls"] == [(SINCE, [g["retail_expansion"]]),
                             (state["search_since"], [x for x in fetch.TOPIC_GROUPS
                                                      if x not in (g["retail_expansion"], g["ai_genai_ml_initiatives"])])]
    assert seen["checked"] == ["https://c.com/1", "https://c.com/2"]      # a.com/3 is in the history: not paid for again


def test_a_never_covered_empty_group_keeps_the_short_window(tmp_path, monkeypatch):
    seen, state = _fetch_with_fallback(tmp_path, monkeypatch, [{**VALID, "event_url": "https://a.com/3"}])
    covered = fetch.TOPIC_TO_GROUP["ai_genai_ml_initiatives"]
    assert seen["calls"] == [(state["search_since"], [g for g in fetch.TOPIC_GROUPS if g != covered])]
    assert state["search_since"] > SINCE


def _many(n):
    return [_gn(str(i), HUB, "outlet%d.com" % i) for i in range(n)]


def _run_many(monkeypatch, n, verdict):
    cands = _many(n)
    monkeypatch.setattr(fetch, "same_story_groups", lambda pend: ([pend[0]], {id(pend[0]): pend[1:]}))
    exa = _PagesExa({c["url"]: {"title": HUB, "text": HUB_TEXT} for c in cands})
    kept, dropped = _run(cands, exa, {c["url"]: verdict for c in cands})
    return kept, dropped, exa


def test_a_story_with_many_copies_is_tried_on_at_most_three(offline, monkeypatch):
    kept, dropped, exa = _run_many(monkeypatch, 20, {"keep": False, "reason": "unsupported"})
    assert kept == [] and len(exa.reads) == fetch.MAX_COPIES_PER_STORY == 3
    assert sum(1 for d in dropped if d["reason"].startswith("same_story_as")) == 17
    assert any("copy limit reached" in d["reason"] for d in dropped)


@pytest.mark.parametrize("reason", ["old_article", "no_date", "rejected", "", "Not Relevant (x)",
                                    "not-relevant", " NOT_RELEVANT "])
def test_these_rejections_stop_the_story_at_the_first_copy(offline, monkeypatch, reason):
    kept, _dropped, exa = _run_many(monkeypatch, 5, {"keep": False, "reason": reason})
    assert kept == [] and len(exa.reads) == 1


def test_reason_code_is_normalised():
    assert fetch.reason_code("Not Relevant (x)") == "not_relevant"
    assert fetch.reason_code(" Wrong-Company ") == "wrong_company"
    assert fetch.reason_code("") == ""


def test_retried_backups_stay_one_story_and_skip_the_pre_check(offline, monkeypatch):
    a, b, page = _copies()
    c = _gn("c", HUB, "rnz.co.nz")
    exa = _PagesExa({x["url"]: page for x in (b, c)})
    calls = []
    monkeypatch.setattr(fetch, "same_story_groups", lambda *_a: calls.append("group") or ([], {}))
    gem = _FullCheckGemini(verdicts={x["url"]: {"event_date": "2026-11-20"} for x in (b, c)})
    seen = []
    real = gem.json
    gem.json = lambda system, user: seen.append(fetch.PRECHECK_NOTE[:40] in system) or real(system, user)
    got = fetch.retry_backups(gem, exa, ACC, [{"url": a["url"], "_backups": [b, c]}], CUTOFF, [])
    assert [k["url"] for k in got] == [b["url"]] and not calls and not any(seen)
    assert exa.reads == [b["url"]]          # one story: the second copy is a backup, not a second row


def test_a_month_only_copy_without_a_publication_day_tries_the_next_copy(offline):
    a, b, page = _copies()
    a["published"] = ""          # this copy gives no day at all, the other outlet's does
    exa = _PagesExa({a["url"]: page, b["url"]: page})
    month = {"date_precision": "month", "stated_month": "2026-11", "date_stated": "November 2026",
             "publication_date": ""}
    _kept, dropped = _run([a, b], exa, {a["url"]: month})
    assert exa.reads == [a["url"], b["url"]]
    assert any(d["url"] == a["url"] and d["reason"].startswith("no_publication_day") for d in dropped)


def test_old_event_with_a_colon_stops_the_story(offline, monkeypatch):
    kept, _dropped, exa = _run_many(monkeypatch, 5, {"keep": False, "reason": "old_event: happened 2019"})
    assert kept == [] and len(exa.reads) == 1
    assert fetch.reason_code("old_event: happened 2019") == "old_event"
    assert fetch.reason_code("Old event 2019") == "old_event"


def test_log_reasons_at_the_copy_cap(offline, monkeypatch):
    _kept, dropped, _exa = _run_many(monkeypatch, 6, {"keep": False, "reason": "unsupported"})
    rest = [d["reason"] for d in dropped if d["reason"].startswith("same_story_as")]
    assert len(rest) == 3 and all(r.endswith("not tried, copy limit reached") for r in rest)
    _kept, dropped, _exa = _run_many(monkeypatch, 6, {"keep": False, "reason": "not_relevant"})
    rest = [d["reason"] for d in dropped if d["reason"].startswith("same_story_as")]
    assert len(rest) == 5 and all(r.endswith("rejected: not_relevant") for r in rest)


def test_fallback_items_without_a_link_are_all_checked(tmp_path, monkeypatch):
    # Final review of the fixes: the fallback dedupe keyed on the link, so
    # every item without a grounded link after the first was lost.
    items = [{"url": "", "title": "ANZ opens a new hub", "published": _days_ago(10)},
             {"url": "", "title": "ANZ names a new CFO", "published": _days_ago(12)},
             {"url": "", "title": "ANZ opens a new hub", "published": _days_ago(10)},
             {"url": "https://c.com/1", "title": "ANZ signs a deal", "published": _days_ago(11)}]
    seen, _state = _fetch_with_fallback(tmp_path, monkeypatch, [{**VALID, "event_url": "https://a.com/3"}], items)
    assert sorted(seen["checked_titles"]) == ["ANZ names a new CFO", "ANZ opens a new hub", "ANZ signs a deal"]
