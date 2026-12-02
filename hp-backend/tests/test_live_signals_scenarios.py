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
            "ANZ Loop now gives customers cash back automatically on eligible purchases. More text follows here.",
            "2026-04-30")
DUNEDIN = cand("https://b.com/dunedin", "ANZ proposes closing its Dunedin contact centre",
               "ANZ is considering closing its Dunedin contact centre and moving the jobs. More text here.",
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
                       "ANZ NZ opened an AI hub in Auckland for its engineers. More text here.", "2026-09-01",
                       found_by="google_search_gemini")}
    row, dropped = _one(grounded, {"event_date": "2026-09-01"})
    assert row is None and dropped[0]["reason"].startswith(("placeholder_date", "date_unconfirmed"))
    # When the link itself carries the day, that day is used and the row says so.
    dated = {**grounded, "url": "https://news.example.com/2026/09/14/story"}
    row, _ = _one(dated, {"event_date": "2026-09-01"})
    assert row["event_date"] == "2026-09-14" and row["date_note"]


def test_a_period_end_is_never_the_event_date():
    results = cand("https://a.com/results", "ANZ NZ 2026 half-year results",
                   "ANZ NZ today reported its result for the half-year to 31 March. More text here.", "2026-05-07")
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
    assert row is None and dropped[0]["reason"].startswith("future_date")
    old = cand("https://www.ricos.co.jp/en/updates/mazda-ai-cae-accelerate20250318/", "Mazda accelerates CAE with AI",
               "Mazda uses AI to accelerate CAE simulations across its design teams. More text here.", "2026-08-07")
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
    out = fetch.merge_events(None, items)
    assert sorted(o["url"] for o in out) == ["https://a.com/0", "https://a.com/2"]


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
        return {"belongs_to": "parent_group_wide", "headline": "h", "evidence": "", "text": text}
    suncorp = row("ANZ has confirmed that 197 Suncorp Bank roles are being impacted. Australia and New Zealand "
                  "Banking Group Limited said the integration continues.")
    nz = row("The new platform will roll out across Australia and New Zealand from March.")
    # Tagged as the account's own, but a group contract that never names NZ.
    knowiq = {"belongs_to": "account", "headline": "ANZ Signs 2-year KnowledgeIQ Contract Extension", "evidence": "",
              "text": "Knosys is pleased to announce that ANZ has signed a two year contract extension.",
              "url": "https://www.knoiq.co/x"}
    nz_site = {"belongs_to": "account", "headline": "ANZ proposes closing its Dunedin contact centre", "evidence": "",
               "text": "ANZ is considering closing its contact centre.", "url": "https://www.rnz.co.nz/news/1"}
    dropped = []
    out = fetch.keep_group_news_that_covers(acc, [suncorp, nz, knowiq, nz_site], dropped)
    assert out == [nz, nz_site]
    assert {d["reason"] for d in dropped} == {"group_news_not_covering_this_account"} and len(dropped) == 2
