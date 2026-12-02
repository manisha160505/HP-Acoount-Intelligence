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
    fif = {"display_name": "FEDERAL INTERNATIONAL FINANCE, PT", "country": "ID", "parent_child_role": "Child",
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


def test_at_the_cap_unchecked_pages_are_dropped():
    meter = fetch.Meter()
    meter.cap_usd = 1.0
    meter.add(exa_usd=1.5)
    exa = fetch.Exa("k", meter, None)
    dropped = []
    out = fetch.page_check(exa, [{"url": "https://a.com/x", "headline": "h", "evidence": "e"}], dropped)
    assert out == [] and dropped[0]["reason"].startswith("skipped_cap")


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
    out = fetch.collapse_certain(items)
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
    assert len(fetch.collapse_certain(items)) == 2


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
        assert fetch.NO_EVENT.search(h), h
    assert not fetch.NO_EVENT.search("Mazda opens new parts export base")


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
    assert len(fetch.collapse_certain(items)) == 3
