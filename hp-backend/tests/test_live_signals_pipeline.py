"""The whole fetch pipeline end to end - main() for a parent and its
subsidiary - with only the outside services faked: Exa, Google News RSS,
Gemini, page fetches and link checks. Nothing inside the pipeline is stubbed.

Why: every earlier test replaced the step under test's neighbours, and an
infinite loop in the merge step (a list grown while being iterated, 3 Dec
2026) passed all of them and hung the v4 sample run.

Run: python -m pytest tests/test_live_signals_pipeline.py -v
"""

import csv
import importlib.util
import json
import os
import sys
import threading
from datetime import timedelta
from typing import ClassVar

HERE = os.path.dirname(__file__)
SCRIPTS = os.path.join(HERE, "..", "..", "scripts", "live_signals")
sys.path.insert(0, os.path.join(HERE, "..", "src"))
sys.path.insert(0, SCRIPTS)
spec = importlib.util.spec_from_file_location("fetch_news_e2e", os.path.join(SCRIPTS, "fetch_news.py"))
fetch = importlib.util.module_from_spec(spec)
spec.loader.exec_module(fetch)

TODAY = fetch.now().date()


def day(n):
    return (TODAY - timedelta(days=n)).isoformat()


def article(url, title, sentence, days_ago):
    d = day(days_ago)
    return {"url": url, "title": title, "published": d, "publisher": fetch.host(url),
            "text": ("%s. %s More details followed in the announcement made on %s by the company. " % (sentence, title, d))
            + "The company said the decision follows a review of its operations and its plans for the coming year, "
              "and that further information would be shared with customers and staff in the weeks ahead."}


# What the searches find. ANZ Group's results include the NZ subsidiary's own
# news (to be handed over), two reports of one event (to be merged), a job
# cut (not growth) and more reports than one merge batch holds.
PARENT = [article("https://news.example.com/anz-nz-cro", "ANZ NZ appoints new chief risk officer",
                  "ANZ Bank New Zealand today appointed Jane Doe as its new chief risk officer for the bank", 20),
          article("https://news.example.com/anz-ai-hub", "ANZ opens new AI engineering hub in Melbourne",
                  "ANZ today opened a new AI engineering hub in Melbourne that will employ three hundred staff", 40),
          article("https://other.example.org/anz-ai-hub-2", "ANZ launches Melbourne AI engineering hub",
                  "ANZ has launched a Melbourne AI engineering hub that will employ three hundred engineers", 39),
          article("https://news.example.com/anz-cuts", "ANZ to cut 200 jobs in its Australian retail bank",
                  "ANZ will cut about 200 jobs in its Australian retail bank as loan growth slows this year", 60)]
PARENT += [article("https://bulk.example.com/anz-%d" % i, "ANZ signs technology partnership number %d" % i,
                   "ANZ today signed technology partnership number %d with a local software company" % i, 70 + i)
           for i in range(45)]
CHILD = [article("https://www.nzherald.co.nz/anz-branch", "ANZ opens new branch in Hamilton",
                 "ANZ today opened a new branch in Hamilton to serve local business customers in the region", 30),
         article("https://news.example.com/anz-worldline", "ANZ buys Worldline Australia stake",
                 "ANZ has agreed to acquire a majority stake in Worldline Australia, the payments business", 50)]
PAGES = {fetch.norm_url(a["url"]): a["text"] for a in PARENT + CHILD}


class FakeGemini:
    calls: ClassVar[dict] = {}

    def __init__(self, meter):
        self.meter = meter

    def json(self, system, user):
        kind = next((k for k, s in (("names", "You give the names"), ("triage", fetch.TRIAGE_SYSTEM[:40]),
                                    ("validate", fetch.VALIDATE_SYSTEM[:40]), ("evidence", fetch.EVIDENCE_SYSTEM[:40]),
                                    ("check", fetch.CHECK_SYSTEM[:40]), ("merge", fetch.MERGE_SYSTEM[:40]),
                                    ("screen", fetch.OLD_SCREEN_SYSTEM[:40]),
                                    ("pairs", fetch.CONFIRM_PAIRS_SYSTEM[:40]))
                     if system.startswith(s)), "?")
        FakeGemini.calls[kind] = FakeGemini.calls.get(kind, 0) + 1
        if kind == "names":
            return {"english_name": "ANZ", "local_names": []}
        items = json.loads(user[user.index("["):])
        if kind == "screen":
            return {"items": [{"n": it["n"], "url": it["url"], "re_report_of_year": ""} for it in items]}
        if kind == "triage":
            return {"keep": [it["n"] for it in items], "reject": {}}
        if kind == "pairs":
            # Every join is a confirmed pair: same event only for the AI-hub reports.
            return {"pairs": [{"id": p["id"], "same_event": "AI engineering hub" in p["a"]["headline"]
                               and "AI engineering hub" in p["b"]["headline"]} for p in items]}
        if kind == "merge":
            # Same event: the two AI-hub reports, by their wording.
            hub = [it["id"] for it in items if "AI engineering hub" in it["headline"]]
            return {"groups": [hub] if len(hub) > 1 else []}
        if kind == "check":
            return {"items": [{"n": it["n"], "url": it["url"], "same_story": True, "article_event_date": ""}
                              for it in items]}
        if kind == "evidence":
            return {"items": [{"n": it["n"], "url": it["url"], "evidence": it["article_text"].split(". ")[0] + "."}
                              for it in items]}
        out = []
        for it in items:
            head = it["headline"]
            about = "ANZ HOLDINGS (NEW ZEALAND) LIMITED" if "ANZ NZ" in head else ""
            topic = ("executive_leadership_change" if "officer" in head else
                     "hiring_workforce_expansion" if "jobs" in head else
                     "m_a_joint_ventures" if "stake" in head else
                     "strategic_technology_partnerships" if "partnership" in head else "office_workplace_expansion")
            out.append({"n": it["n"], "url": it["url"], "keep": True, "belongs_to": "subsidiary" if about else "account",
                        "about_account": about, "topic": topic, "event_date": it["published_metadata_may_be_wrong"],
                        "date_basis": "article_text", "date_precision": "day", "year_stated": True,
                        "direction": "neutral", "headline": head, "summary": "s", "confidence": "High",
                        "evidence": it["article_text"].split(". ")[0] + "."})
        return {"items": out}

    def grounded(self, prompt):
        return "", [], []


def test_the_whole_pipeline_for_a_parent_and_its_subsidiary(tmp_path, monkeypatch):
    accounts = tmp_path / "accounts.csv"
    with accounts.open("w", newline="", encoding="utf-8") as fh:
        w = csv.DictWriter(fh, fieldnames=["account_slug", "account_name", "domain", "country",
                                           "parent_child_group", "parent_child_role"])
        w.writeheader()
        w.writerow({"account_slug": "ANZ_GROUP", "account_name": "AUSTRALIA AND NEW ZEALAND BANKING GROUP LTD",
                    "domain": "anz.com.au", "country": "AU", "parent_child_group": "ANZ Group",
                    "parent_child_role": "Parent"})
        w.writerow({"account_slug": "ANZ_NZ", "account_name": "ANZ HOLDINGS (NEW ZEALAND) LIMITED",
                    "domain": "anz.co.nz", "country": "NZ", "parent_child_group": "ANZ Group",
                    "parent_child_role": "Child"})

    def search(self, name, query, **_kw):
        if name.startswith(("resolve", "site_")):
            return []
        return [dict(a) for a in (PARENT if "AUSTRALIA" in query else CHILD)]
    monkeypatch.setattr(fetch.Exa, "search", search)
    monkeypatch.setattr(fetch.Exa, "contents", lambda _self, urls: {fetch.norm_url(u): PAGES.get(fetch.norm_url(u), "")
                                                                   for u in urls})
    monkeypatch.setattr(fetch, "google_news_rss", lambda *_a, **_kw: [])
    monkeypatch.setattr(fetch, "check_link", lambda _url: "ok")
    monkeypatch.setattr(fetch, "Gemini", FakeGemini)
    from app.config.settings import settings
    monkeypatch.setattr(settings, "EXA_API_KEY", "test")
    out = tmp_path / "run"
    monkeypatch.setattr(sys, "argv", ["fetch_news.py", "--all", "--accounts-file", str(accounts), "--out", str(out),
                                      "--skip-fallback", "--workers", "2"])
    FakeGemini.calls = {}
    errors = []

    def go():
        try:
            fetch.main()
        except BaseException as exc:
            errors.append(exc)
    t = threading.Thread(target=go, daemon=True)
    t.start()
    t.join(timeout=120)
    assert not t.is_alive(), "the pipeline did not finish (a loop?)"
    assert not errors or (isinstance(errors[0], SystemExit) and errors[0].code in (0, None)), errors

    def rows(slug):
        with (out / slug / "google_news.csv").open(encoding="utf-8-sig") as fh:
            return list(csv.DictReader(fh))
    group, nz = rows("ANZ_GROUP"), rows("ANZ_NZ")
    reports = {r["account_slug"]: r for r in json.loads((out / "run_report.json").read_text(encoding="utf-8"))}
    assert set(reports) == {"ANZ_GROUP", "ANZ_NZ"}
    assert not any(str(r.get("error_samples", "")).startswith("FAILED") for r in reports.values())
    assert FakeGemini.calls.get("merge", 0) >= 2          # the real merge ran, over several batches
    group_urls = {r["event_url"] for r in group}
    # Handed over: NZ's own appointment is on NZ, not on the parent.
    assert "https://news.example.com/anz-nz-cro" not in group_urls
    assert "https://news.example.com/anz-nz-cro" in {r["event_url"] for r in nz}
    # Merged: two reports of the AI hub are one row, the other a supporting link.
    hub = [r for r in group if "AI engineering hub" in r["event_headline"] or "AI hub" in r["event_headline"]]
    assert len(hub) == 1 and hub[0]["supporting_urls"]
    # Not merged: the 45 separate partnerships stay 45 rows.
    assert sum(1 for r in group if "partnership number" in r["event_headline"]) == 45
    # A job cut is not growth.
    cut = next(r for r in group if "cut 200 jobs" in r["event_headline"])
    assert cut["event_type"] == "restructuring"
    # Group news that never names New Zealand stays off the subsidiary.
    assert "https://news.example.com/anz-worldline" not in {r["event_url"] for r in nz}
    assert "https://www.nzherald.co.nz/anz-branch" in {r["event_url"] for r in nz}
    # Every row's evidence is on its page.
    for r in group + nz:
        assert fetch.is_verbatim(r["news_announcements"], PAGES[fetch.norm_url(r["event_url"])])
        assert r["page_check"] == "evidence on page"


# --- third review: a second month, and a run that reaches the cost cap -------------

def _accounts_file(tmp_path):
    accounts = tmp_path / "accounts.csv"
    with accounts.open("w", newline="", encoding="utf-8") as fh:
        w = csv.DictWriter(fh, fieldnames=["account_slug", "account_name", "domain", "country",
                                           "parent_child_group", "parent_child_role"])
        w.writeheader()
        w.writerow({"account_slug": "ANZ_GROUP", "account_name": "AUSTRALIA AND NEW ZEALAND BANKING GROUP LTD",
                    "domain": "anz.com.au", "country": "AU", "parent_child_group": "ANZ Group",
                    "parent_child_role": "Parent"})
        w.writerow({"account_slug": "ANZ_NZ", "account_name": "ANZ HOLDINGS (NEW ZEALAND) LIMITED",
                    "domain": "anz.co.nz", "country": "NZ", "parent_child_group": "ANZ Group",
                    "parent_child_role": "Child"})
    return accounts


# The "since" of every Exa search the month helper's fake receives.
SEARCH_SINCE: list = []


def _run_month(tmp_path, monkeypatch, out, parent, child, extra=(), cost_per_search=0.0, ok_codes=(0, None)):
    pages = {fetch.norm_url(a["url"]): a["text"] for a in parent + child}

    def search(self, name, query, **_kw):
        SEARCH_SINCE.append((name, _kw.get("since")))
        if name.startswith(("resolve", "site_")):
            return []
        if self.meter.over_cap():
            self.meter.add(skipped_cap=1)
            return []
        self.meter.add(exa_calls=1, exa_usd=cost_per_search)
        return [dict(a) for a in (parent if "AUSTRALIA" in query else child)]
    monkeypatch.setattr(fetch.Exa, "search", search)
    monkeypatch.setattr(fetch.Exa, "contents", lambda _self, urls: {fetch.norm_url(u): pages.get(fetch.norm_url(u), "")
                                                                   for u in urls})
    monkeypatch.setattr(fetch, "google_news_rss", lambda *_a, **_kw: [])
    monkeypatch.setattr(fetch, "check_link", lambda _url: "ok")
    monkeypatch.setattr(fetch, "Gemini", FakeGemini)
    from app.config.settings import settings
    monkeypatch.setattr(settings, "EXA_API_KEY", "test")
    pick = [] if "--accounts" in extra else ["--all"]
    monkeypatch.setattr(sys, "argv", ["fetch_news.py", *pick, "--accounts-file", str(_accounts_file(tmp_path)),
                                      "--out", str(out), "--skip-fallback", "--workers", "2", *extra])
    errors = []

    def go():
        try:
            fetch.main()
        except BaseException as exc:
            errors.append(exc)
    t = threading.Thread(target=go, daemon=True)
    t.start()
    t.join(timeout=120)
    assert not t.is_alive(), "the pipeline did not finish"
    assert not errors or (isinstance(errors[0], SystemExit) and errors[0].code in ok_codes), errors
    reports = {r["account_slug"]: r for r in json.loads((out / "run_report.json").read_text(encoding="utf-8"))}

    def rows(slug):
        with (out / slug / "google_news.csv").open(encoding="utf-8-sig") as fh:
            return list(csv.DictReader(fh))
    return reports, rows


CLOSURE = article("https://news.example.com/anz-close-branch", "ANZ to close Bendigo branch next year",
                  "ANZ will close its Bendigo branch next year as more customers bank online, the bank said today", 50)


def test_a_second_month_builds_on_the_first(tmp_path, monkeypatch):
    month1 = tmp_path / "run_1"
    _, rows1 = _run_month(tmp_path, monkeypatch, month1, [*PARENT, CLOSURE], CHILD)
    closed = [r for r in rows1("ANZ_GROUP") if "close Bendigo" in r["event_headline"]]
    assert closed and closed[0]["event_type"] == "restructuring"
    # Month 2: the searches find one new story and some old ones again.
    new = article("https://news.example.com/anz-new-ceo", "ANZ appoints new chief executive officer",
                  "ANZ today appointed John Smith as its new chief executive officer, effective next month", 5)
    month2 = tmp_path / "run_2"
    reports2, rows2 = _run_month(tmp_path, monkeypatch, month2, [new, PARENT[1]], CHILD,
                                 extra=("--previous-run", str(month1)))
    group2 = rows2("ANZ_GROUP")
    urls2 = [r["event_url"] for r in group2]
    assert len(urls2) == len({fetch.norm_url(u) for u in urls2})          # nothing twice
    closed2 = [r for r in group2 if "close Bendigo" in r["event_headline"]]
    assert closed2 and closed2[0]["event_type"] == "restructuring"           # still a cut
    assert any("chief executive" in r["event_headline"] for r in group2)     # this month's news
    assert reports2["ANZ_GROUP"]["carried_from_previous"] > 0
    assert sum(1 for r in group2 if "partnership number" in r["event_headline"]) == 45


def test_a_run_that_reaches_the_cost_cap_finishes_and_keeps_what_it_checked(tmp_path, monkeypatch):
    out = tmp_path / "run_cap"
    reports, rows = _run_month(tmp_path, monkeypatch, out, PARENT, CHILD, extra=("--cap-usd", "1.0"),
                               cost_per_search=0.25)
    group = reports["ANZ_GROUP"]
    assert group["searching_stopped_early"] == "yes" and group["searches_skipped_at_cap"] > 0
    kept = rows("ANZ_GROUP")
    assert kept and all(r["page_check"] == "evidence on page" for r in kept)
    # Nothing new is not "finished"; found and checked rows are.
    assert fetch.finished_report(out / "ANZ_GROUP" / "report.json") is not None


def test_resuming_only_the_subsidiary_keeps_what_the_parent_handed_over(tmp_path, monkeypatch):
    # Month run once; the child's result is then thrown away (as if it failed)
    # and the run resumed: the parent is finished and does not run again, yet
    # the NZ appointment it handed over must still reach ANZ NZ.
    out = tmp_path / "run"
    _reports, rows = _run_month(tmp_path, monkeypatch, out, PARENT, CHILD)
    nz_before = {r["event_url"] for r in rows("ANZ_NZ")}
    handed = [u for u in nz_before if any(u == a["url"] for a in PARENT)]
    assert handed, "the fixture must hand something from the parent to NZ"
    (out / "ANZ_NZ" / "report.json").unlink()
    _reports, rows = _run_month(tmp_path, monkeypatch, out, PARENT, CHILD, extra=("--resume",))
    nz_after = {r["event_url"] for r in rows("ANZ_NZ")}
    assert set(handed) <= nz_after



def test_a_row_given_back_to_the_parent_is_not_recovered_onto_the_child(tmp_path, monkeypatch):
    # Run 1: ANZ NZ fails to finish, so what the parent handed it goes back to
    # the parent. On resume the child must not get it as well.
    out = tmp_path / "run"
    real = fetch.finish_account

    def nz_fails(state, args, out_root):
        if state["acc"]["account_slug"] == "ANZ_NZ":
            raise RuntimeError("disk full")
        return real(state, args, out_root)
    monkeypatch.setattr(fetch, "finish_account", nz_fails)
    _reports, rows = _run_month(tmp_path, monkeypatch, out, PARENT, CHILD, ok_codes=(2,))
    parent_urls = {r["event_url"] for r in rows("ANZ_GROUP")}
    monkeypatch.setattr(fetch, "finish_account", real)
    _reports, rows = _run_month(tmp_path, monkeypatch, out, PARENT, CHILD, extra=("--resume",))
    both = parent_urls & {r["event_url"] for r in rows("ANZ_NZ")}
    assert not both, both


def test_a_resume_of_only_the_child_recovers_its_handed_rows(tmp_path, monkeypatch):
    out = tmp_path / "run"
    _reports, rows = _run_month(tmp_path, monkeypatch, out, PARENT, CHILD)
    handed = {r["event_url"] for r in rows("ANZ_NZ")} & {a["url"] for a in PARENT}
    assert handed
    (out / "ANZ_NZ" / "report.json").unlink()
    _reports, rows = _run_month(tmp_path, monkeypatch, out, PARENT, CHILD, extra=("--resume", "--accounts", "ANZ_NZ"))
    assert handed <= {r["event_url"] for r in rows("ANZ_NZ")}


def test_a_damaged_saved_fetch_does_not_stop_the_resume(tmp_path, monkeypatch):
    out = tmp_path / "run"
    _run_month(tmp_path, monkeypatch, out, PARENT, CHILD)
    for damaged in ("[]", '{"handoff": ["x"]}'):
        (out / "ANZ_NZ" / "report.json").unlink()
        (out / "ANZ_GROUP" / fetch.FETCHED).write_text(damaged)
        reports, _rows = _run_month(tmp_path, monkeypatch, out, PARENT, CHILD, extra=("--resume",))
        assert reports["ANZ_NZ"]["rows_written"] > 0



# --- cost cut (4 Dec 2026): a month with history searches only recent days -----------

def test_a_second_month_searches_only_since_the_last_run_and_skips_known_links(tmp_path, monkeypatch):
    month1 = tmp_path / "run_1"
    SEARCH_SINCE.clear()
    _run_month(tmp_path, monkeypatch, month1, PARENT, CHILD)
    year_ago = (fetch.now() - fetch.timedelta(days=fetch.WINDOW_DAYS)).date().isoformat()
    assert {s_ for _n, s_ in SEARCH_SINCE} == {year_ago}         # no history: the whole year
    SEARCH_SINCE.clear()
    reports, _rows = _run_month(tmp_path, monkeypatch, tmp_path / "run_2", PARENT, CHILD,
                                extra=("--previous-run", str(month1)))
    # month 1 ran today: month 2 searches from its run date, less the margin
    recent = (fetch.now() - fetch.timedelta(days=fetch.HISTORY_MARGIN_DAYS)).date().isoformat()
    # Every topic search starts at the window; only look-ups of a known
    # headline may reach back the 12 months.
    topic_searches = {s_ for n, s_ in SEARCH_SINCE if s_ and not n.startswith("resolve")}
    assert topic_searches == {recent}
    assert reports["ANZ_GROUP"]["search_from"] == recent
    assert reports["ANZ_GROUP"]["skipped_already_in_history"] > 0   # last month's links are not paid for again


# --- Gemini batch mode: same rows, one batch per step for the whole run -----------------

_REAL_GEMINI = fetch.Gemini      # before any test swaps it for FakeGemini


class _BatchService:
    """A stand-in for Google's batch service that answers like FakeGemini."""

    def __init__(self):
        self.sent = []

    def submit(self, batch):
        self.sent.append(len(batch))
        return "job%d" % len(self.sent)

    def poll(self, _job):
        return "succeeded"

    def results(self, _job, batch):
        gem = FakeGemini(fetch.Meter())
        return {k: {"text": json.dumps(gem.json(r["system"], r["user"])), "tokens_in": 100, "tokens_out": 10}
                for k, r in batch.items()}

    def cancel(self, _job):
        pass


def test_batch_mode_gives_the_same_rows_with_one_batch_per_step(tmp_path, monkeypatch):
    from types import SimpleNamespace
    _r, normal = _run_month(tmp_path, monkeypatch, tmp_path / "normal", PARENT, CHILD)
    service = _BatchService()
    monkeypatch.setattr(fetch, "make_batch_broker", lambda _args, out_root: fetch.gemini_batch.BatchBroker(
        service, fetch.gemini_batch.BatchStore(out_root / "_batches"), slots=2, poll_s=0.01, settle_s=0.05))
    for name in ("json_many", "_json_plain"):
        monkeypatch.setattr(FakeGemini, name, getattr(_REAL_GEMINI, name), raising=False)
    monkeypatch.setattr(FakeGemini, "settings", SimpleNamespace(chat_model="google/gemini-2.5-flash"), raising=False)
    reports, batched = _run_month(tmp_path, monkeypatch, tmp_path / "batch", PARENT, CHILD)
    for slug in ("ANZ_GROUP", "ANZ_NZ"):
        assert sorted((r["event_url"], r["event_headline"]) for r in batched(slug)) == \
            sorted((r["event_url"], r["event_headline"]) for r in normal(slug)), slug
        assert reports[slug]["gemini_batch_calls"] > 0 and reports[slug]["gemini_batch_usd"] > 0
    # Both accounts' validation in one batch, both headline checks in another.
    assert len(service.sent) == 2, service.sent
    assert json.loads((tmp_path / "batch" / "batch_report.json").read_text(encoding="utf-8"))[0]["state"] == "succeeded"
