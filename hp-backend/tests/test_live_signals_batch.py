"""Gemini batch mode (scripts/live_signals/gemini_batch.py): one batch per
step across accounts, normal calls for what a batch does not answer, a time
limit, and a restart that does not resend what was answered.

Google's batch service is replaced by a stand-in; nothing here calls it.

Run: python -m pytest tests/test_live_signals_batch.py -v
"""

import json
import os
import re
import sys
import threading
import time
from types import SimpleNamespace

HERE = os.path.dirname(__file__)
SCRIPTS = os.path.join(HERE, "..", "..", "scripts", "live_signals")
sys.path.insert(0, os.path.join(HERE, "..", "src"))
sys.path.insert(0, SCRIPTS)
import fetch_news as fetch
import gemini_batch as gb


class Backend:
    """Answers every request with {"echo": <user prompt>}; its jobs end in `end`."""

    def __init__(self, end="succeeded", partial=None, refuse_cancel=False):
        # partial: the keys a job that did not succeed had still finished.
        self.partial, self.refuse_cancel = partial, refuse_cancel
        self.end, self.sent, self.cancelled, self.polled = end, [], [], []
        self.jobs = {}

    def submit(self, batch):
        self.sent.append(sorted(batch))
        self.jobs["job%d" % len(self.sent)] = set(batch)
        return "job%d" % len(self.sent)

    def poll(self, job):
        self.polled.append(job)
        return self.end

    def results(self, job, batch):
        # Only the requests this job carries (a job from before a restart:
        # the ones the caller says it carries).
        carried = self.jobs.get(job, set(batch))
        if self.end != "succeeded":
            if self.partial is None:
                raise RuntimeError("the job reports no output folder")
            carried = carried & set(self.partial)
        return {k: {"text": json.dumps({"echo": r.get("user", k)}), "tokens_in": 100, "tokens_out": 10}
                for k, r in batch.items() if k in carried}

    def cancel(self, job):
        self.cancelled.append(job)
        if self.refuse_cancel:
            raise _HttpError(403)


def _broker(tmp_path, backend, **kw):
    kw = {"slots": 2, "poll_s": 0.01, "settle_s": 0.05, **kw}
    return gb.BatchBroker(backend, gb.BatchStore(tmp_path / "_batches"), **kw)


def _member(broker, requests, out, name, delay=0.0):
    broker.join()
    try:
        time.sleep(delay)
        out[name] = broker.ask(requests)
    finally:
        broker.leave()


def _req(text):
    return ("google/gemini-2.5-flash", "system", text)


def test_two_accounts_waiting_share_one_batch(tmp_path):
    backend, out = Backend(), {}
    broker = _broker(tmp_path, backend)
    threads = [threading.Thread(target=_member, args=(broker, [_req("a1"), _req("a2")], out, "a")),
               threading.Thread(target=_member, args=(broker, [_req("b1")], out, "b"), kwargs={"delay": 0.2})]
    for t in threads:
        t.start()
    for t in threads:
        t.join(10)
    assert len(backend.sent) == 1 and len(backend.sent[0]) == 3            # one job, both accounts
    assert [json.loads(a["text"])["echo"] for a in out["a"]] == ["a1", "a2"]
    assert json.loads(out["b"][0]["text"])["echo"] == "b1"
    jobs = json.loads((tmp_path / "_batches" / "jobs.json").read_text(encoding="utf-8"))
    assert jobs[0]["state"] == "succeeded" and jobs[0]["answered"] == 3 and "minutes" in jobs[0]


def test_an_account_still_working_holds_the_batch_until_it_finishes(tmp_path):
    backend, out = Backend(), {}
    broker = _broker(tmp_path, backend)
    broker.join()                                   # an account still searching
    t = threading.Thread(target=_member, args=(broker, [_req("x")], out, "x"))
    t.start()
    time.sleep(0.4)
    assert backend.sent == []                       # not sent while one account is working
    broker.leave()                                  # it finishes without a batch step
    t.join(10)
    assert len(backend.sent) == 1 and out["x"][0]


def test_a_failed_or_slow_batch_is_answered_by_normal_calls(tmp_path):
    for end, kw, state in (("failed", {}, "failed"), ("running", {"timeout_s": 0.1, "cancel_grace_s": 0.05}, "timed out")):
        backend, out = Backend(end), {}
        broker = _broker(tmp_path / end, backend, **kw)
        _member(broker, [_req("x")], out, "x")
        assert out["x"] == [None]                   # the caller asks the usual way
        assert backend.cancelled == ["job1"]
        assert broker.batches[0]["state"] == state and broker.batches[0]["fallback"] == 1


def test_a_restart_does_not_resend_what_was_answered_or_is_still_running(tmp_path):
    backend, out = Backend(), {}
    _member(_broker(tmp_path, backend), [_req("x")], out, "first")
    again = Backend()
    _member(_broker(tmp_path, again), [_req("x")], out, "second")        # same run folder, restarted
    assert again.sent == [] and json.loads(out["second"][0]["text"])["echo"] == "x"
    # A job sent before a crash and not finished is picked up, not sent again.
    store = gb.BatchStore(tmp_path / "other" / "_batches")
    key = gb.request_key(*_req("y"))
    store.save_job({"job": "old-job", "keys": [key], "requests": 1, "sent": "", "sent_ts": time.time(),
                    "finished": "", "state": "running"})
    picked = Backend()
    broker = gb.BatchBroker(picked, store, slots=1, poll_s=0.01, settle_s=0.05)
    _member(broker, [_req("y")], out, "third")
    assert picked.sent == [] and picked.polled == ["old-job"] and json.loads(out["third"][0]["text"])["echo"] == "y"


def test_batch_answers_are_priced_at_half_and_unreadable_ones_asked_again():
    gem = fetch.Gemini.__new__(fetch.Gemini)
    gem.meter = fetch.Meter()
    gem.settings = SimpleNamespace(chat_model="google/gemini-2.5-flash")
    asked = []
    gem.json = lambda _system, user, model="": asked.append(user + model) or {"normal": user}

    class Ask:
        def ask(self, requests):
            return [{"text": '{"items": []}', "tokens_in": 1_000_000, "tokens_out": 0, "waited_s": 60},
                    None, {"text": "not json", "tokens_in": 0, "tokens_out": 1_000_000}]
    gem.batch = Ask()
    out = gem.json_many([("s", "u1", ""), ("s", "u2", ""), ("s", "u3", "")])
    assert out == [{"items": []}, {"normal": "u2"}, {"normal": "u3"}] and sorted(asked) == ["u2", "u3"]
    half = (fetch.GEMINI_IN_PER_M + fetch.GEMINI_OUT_PER_M) * gb.BATCH_PRICE_SHARE
    assert abs(gem.meter.batch_usd() - half) < 1e-9 and gem.meter.batch_calls == 2
    assert gem.meter.batch_wait_s == 60


def test_output_lines_of_both_services_are_read():
    vertex = {"request": {"labels": {"key": "k1"}},
              "response": {"candidates": [{"content": {"parts": [{"text": "think", "thought": True},
                                                                 {"text": '{"a": 1}'}]}}],
                           "usageMetadata": {"promptTokenCount": 5, "candidatesTokenCount": 2, "thoughtsTokenCount": 1}}}
    assert gb._parse_line(vertex) == ("k1", {"text": '{"a": 1}', "tokens_in": 5, "tokens_out": 3})
    api = {"key": "k2", "response": {"candidates": [{"content": {"parts": [{"text": "{}"}]}}]}}
    assert gb._parse_line(api)[0] == "k2"
    assert gb._parse_line({"key": "k3", "status": "error"}) is None


def test_batch_mode_is_off_unless_asked_and_a_missing_setup_falls_back(tmp_path, monkeypatch):
    args = SimpleNamespace(batch="off", workers=2, batch_timeout_hours=24, batch_poll_seconds=30)
    assert fetch.make_batch_broker(args, tmp_path) is None
    import app.config.settings as cfg
    monkeypatch.setattr(cfg, "ENV_FILES", ())        # not the developer's own .env
    monkeypatch.delenv("LIVE_SIGNALS_BATCH_BUCKET", raising=False)
    args.batch = "vertex"                           # no bucket: the run goes on with normal calls
    assert fetch.make_batch_broker(args, tmp_path) is None
    args.batch = "something-else"
    assert fetch.make_batch_broker(args, tmp_path) is None


def test_each_run_writes_to_its_own_folder_in_the_bucket():
    calls = []

    class Http:
        def post(self, url, **kw):
            calls.append((url, kw))
            return SimpleNamespace(raise_for_status=lambda: None,
                                   json=lambda: {"name": "projects/p/locations/us-central1/batchPredictionJobs/1"})
    backend = gb.VertexBatchBackend("p", "us-central1", "gs://bucket-x", session=Http(), run="run_2026-12")
    job = backend.submit({"k1": {"model": "google/gemini-2.5-flash", "system": "s", "user": "u"}})
    upload, create = calls
    assert upload[1]["params"]["name"].startswith("runs/run_2026-12/batch-1-") and job.endswith("/1")
    line = json.loads(upload[1]["data"].decode("utf-8"))
    assert line["request"]["labels"] == {"key": "k1"} and line["request"]["generationConfig"]["temperature"] == 0.1
    assert create[0].startswith("https://us-central1-aiplatform.googleapis.com/v1/projects/p/locations/us-central1/")
    assert create[1]["json"]["model"] == "publishers/google/models/gemini-2.5-flash"


def test_a_setting_comes_from_the_environment_or_the_env_files(tmp_path, monkeypatch):
    env = tmp_path / ".env"
    env.write_text('OTHER=1\nLIVE_SIGNALS_TEST_SETTING="from-file"\n', encoding="utf-8")
    import app.config.settings as cfg
    monkeypatch.setattr(cfg, "ENV_FILES", (str(tmp_path / "missing.env"), str(env)))
    monkeypatch.delenv("LIVE_SIGNALS_TEST_SETTING", raising=False)
    assert fetch.env_setting("LIVE_SIGNALS_TEST_SETTING") == "from-file"
    monkeypatch.setenv("LIVE_SIGNALS_TEST_SETTING", "from-env")
    assert fetch.env_setting("LIVE_SIGNALS_TEST_SETTING") == "from-env"


# --- review of #120 ------------------------------------------------------------------------

def test_a_request_repeated_within_one_call_is_sent_and_answered_each_time(tmp_path):
    # The old-event screen asks the same question twice on purpose.
    backend, out = Backend(), {}
    broker = _broker(tmp_path, backend)
    _member(broker, [_req("same"), _req("same")], out, "x")
    assert len(backend.sent[0]) == 2 and all(out["x"])


def test_an_error_while_running_a_batch_freezes_no_account_and_stops_the_job(tmp_path, monkeypatch):
    backend, out = Backend(), {}
    broker = _broker(tmp_path, backend)

    def broken(_job, _first):
        raise RuntimeError("something unexpected")
    monkeypatch.setattr(broker, "_poll", broken)
    threads = [threading.Thread(target=_member, args=(broker, [_req(n)], out, n)) for n in ("a", "b")]
    for t in threads:
        t.start()
    for t in threads:
        t.join(10)
    assert not any(t.is_alive() for t in threads)              # nobody is left waiting
    assert out["a"] == [None] and out["b"] == [None]           # both answered by normal calls
    assert broker.disabled and broker.waiting == 0
    assert backend.cancelled == ["job1"]                       # not paid for twice


def test_answers_in_hand_are_used_even_if_saving_them_fails(tmp_path, monkeypatch):
    backend, out = Backend(), {}
    broker = _broker(tmp_path, backend)

    def disk_full(*_a):
        raise OSError("disk full")
    monkeypatch.setattr(broker.store, "save_job", disk_full)
    monkeypatch.setattr(broker.store, "save_answers", disk_full)
    _member(broker, [_req("x")], out, "x")
    assert json.loads(out["x"][0]["text"])["echo"] == "x"


def test_after_a_failed_batch_the_run_and_its_restart_use_normal_calls(tmp_path):
    backend, out = Backend("failed"), {}
    _member(_broker(tmp_path, backend), [_req("x")], out, "first")
    again = Backend()
    broker = _broker(tmp_path, again)                          # restarted: the store remembers
    assert broker.disabled
    _member(broker, [_req("x"), _req("y")], out, "second")
    assert again.sent == [] and out["second"] == [None, None]


def test_no_access_fails_at_once_instead_of_waiting_for_the_deadline(tmp_path):
    class NoAccess(Backend):
        def poll(self, job):
            raise _HttpError(403)
    backend, out = NoAccess("failed"), {}
    broker = _broker(tmp_path, backend, timeout_s=3600)
    started = time.time()
    _member(broker, [_req("x")], out, "x")
    assert time.time() - started < 5 and out["x"] == [None] and broker.batches[0]["state"] == "failed"


class _HttpError(Exception):
    def __init__(self, status):
        super().__init__("HTTP %d" % status)
        self.response = SimpleNamespace(status_code=status)


def test_a_job_left_running_by_an_earlier_attempt_is_cancelled_at_the_end(tmp_path):
    store = gb.BatchStore(tmp_path / "_batches")
    store.save_job({"job": "orphan", "keys": ["k-not-asked"], "requests": 1, "sent_ts": time.time(),
                    "finished": "", "state": "running"})
    backend = Backend()
    broker = gb.BatchBroker(backend, store, slots=1, poll_s=0.01, settle_s=0.05)
    broker.close()
    assert backend.cancelled == ["orphan"] and store.jobs[0]["state"].startswith("cancelled")


def test_answers_saved_before_a_restart_are_not_charged_again(tmp_path):
    out = {}
    _member(_broker(tmp_path, Backend()), [_req("x")], out, "first")
    gem = fetch.Gemini.__new__(fetch.Gemini)
    gem.meter = fetch.Meter()
    gem.settings = SimpleNamespace(chat_model="google/gemini-2.5-flash")
    gem.json = lambda *_a, **_kw: None
    broker = _broker(tmp_path, Backend())
    broker.join()
    gem.batch = broker
    try:
        res = gem.json_many([("system", "x", "")])
    finally:
        broker.leave()
    assert res == [{"echo": "x"}] and gem.meter.batch_usd() == 0 and gem.meter.batch_calls == 0


def test_a_line_cut_short_by_a_crash_does_not_swallow_the_next_answer(tmp_path):
    store = gb.BatchStore(tmp_path / "_b")
    store.save_answers({"k1": {"text": "{}"}})
    with (tmp_path / "_b" / "answers.jsonl").open("a", encoding="utf-8") as fh:
        fh.write('{"key": "k2", "text": "cut sh')                 # the crash
    gb.BatchStore(tmp_path / "_b").save_answers({"k3": {"text": "{}"}})
    assert set(gb.BatchStore(tmp_path / "_b").answers) == {"k1", "k3"}


def test_the_cost_cap_is_checked_per_request(tmp_path):
    asked = []
    gem = fetch.Gemini.__new__(fetch.Gemini)
    gem.meter = fetch.Meter()
    gem.meter.cap_usd = 0.002                       # room for about one request
    gem.settings = SimpleNamespace(chat_model="google/gemini-2.5-flash")
    gem.json = lambda _s, user, _model="": asked.append(user) or {"normal": user}

    class Ask:
        def ask(self, requests):
            return [{"text": '{"b": 1}', "tokens_in": 10, "tokens_out": 10} for _ in requests]
    gem.batch = Ask()
    out = gem.json_many([("s", "u1", ""), ("s", "u2", ""), ("s", "u3", "")])
    assert out[0] == {"b": 1} and asked == ["u2", "u3"]       # the rest asked the usual way (it stops at the cap)


def test_the_prompts_carry_the_runs_own_day(monkeypatch):
    monkeypatch.setattr(fetch, "RUN_DAY", ["2026-12-01"])
    user = fetch._judge_user({"display_name": "X", "domain": "x.com", "country": "AU"},
                             [{"url": "https://a.com/1", "title": "t", "publisher": "p", "published": ""}])
    assert "Today (UTC): 2026-12-01" in user


def test_vertex_results_never_list_the_whole_bucket_and_follow_pages():
    class Http:
        def __init__(self, out_dir):
            self.out_dir, self.listed = out_dir, []

        def get(self, url, params=None, **_kw):
            if "batchPredictionJobs" in url:
                return SimpleNamespace(raise_for_status=lambda: None,
                                       json=lambda: {"outputInfo": {"gcsOutputDirectory": self.out_dir}})
            if params and "alt" in params:
                key = "l1" if url.endswith("p1.jsonl") else "l2"
                line = json.dumps({"request": {"labels": {"key": key}},
                                   "response": {"candidates": [{"content": {"parts": [{"text": "{}"}]}}]}})
                return SimpleNamespace(raise_for_status=lambda: None, text=line)
            self.listed.append(dict(params))
            page = params.get("pageToken")
            body = {"items": [{"name": "runs/r/batch-1/output/p%s.jsonl" % (page or "1")}]}
            if not page:
                body["nextPageToken"] = "2"
            return SimpleNamespace(raise_for_status=lambda: None, json=lambda: body)
    empty = gb.VertexBatchBackend("p", "us-central1", "b", session=Http(""))
    try:
        empty.results("projects/p/locations/us-central1/batchPredictionJobs/1", {})
        raise AssertionError("expected an error")
    except RuntimeError:
        pass
    http = Http("gs://b/runs/r/batch-1/output")
    backend = gb.VertexBatchBackend("p", "us-central1", "b", session=http)
    got = backend.results("projects/p/locations/us-central1/batchPredictionJobs/1", {"l1": {}, "l2": {}})
    assert len(http.listed) == 2 and all(p["prefix"] == "runs/r/batch-1/output/" for p in http.listed)
    assert set(got) == {"l1", "l2"}



# --- independent review of #120 (round 3) ------------------------------------------------

def test_every_key_is_a_valid_vertex_label():
    keys = gb.BatchBroker.keys_for([_req("same"), _req("same"), _req("same"), _req("other")])
    assert len(set(keys)) == 4 and all(re.fullmatch(r"[a-z0-9_-]{1,63}", k) for k in keys)


def test_a_restart_takes_the_old_jobs_answers_and_sends_the_rest(tmp_path):
    store = gb.BatchStore(tmp_path / "_batches")
    old_key = gb.request_key(*_req("a"))
    store.save_job({"job": "old-job", "keys": [old_key], "requests": 1, "sent_ts": time.time(),
                    "finished": "", "state": "running"})
    backend, out = Backend(), {}
    broker = gb.BatchBroker(backend, store, slots=1, poll_s=0.01, settle_s=0.05)
    _member(broker, [_req("a"), _req("b")], out, "x")
    assert backend.polled[0] == "old-job" and len(backend.sent) == 1 and len(backend.sent[0]) == 1
    assert [json.loads(a["text"])["echo"] for a in out["x"]] == ["a", "b"]


def test_a_restart_harvests_a_finished_job_and_does_not_count_an_unneeded_one_as_failed(tmp_path):
    store = gb.BatchStore(tmp_path / "_batches")
    done_key = gb.request_key(*_req("done"))
    store.save_job({"job": "job-done", "keys": [done_key], "requests": 1, "sent_ts": time.time(),
                    "finished": "", "state": "running"})
    backend = Backend()
    broker = gb.BatchBroker(backend, store, slots=1, poll_s=0.01, settle_s=0.05)
    broker.recover()
    assert done_key in store.answers and store.jobs[0]["state"] == "succeeded"
    out = {}
    _member(broker, [_req("done")], out, "x")
    assert backend.sent == [] and not out["x"][0].get("paid")      # harvested: charged once, now
    again = {}
    _member(broker, [_req("done")], again, "y")
    assert again["y"][0]["paid"]
    store.save_job({"job": "job-left", "keys": ["k-unused"], "requests": 1, "sent_ts": time.time(),
                    "finished": "", "state": "running"})
    broker.close()
    assert not gb.BatchStore(tmp_path / "_batches").failed_before()


def test_a_short_outage_does_not_end_batching_but_a_long_one_does(tmp_path, monkeypatch):
    class Flaky(Backend):
        def __init__(self, errors):
            super().__init__()
            self.errors = errors

        def results(self, job, batch):
            if self.errors:                 # the service is still down: no output readable
                raise RuntimeError("service unavailable")
            return super().results(job, batch)

        def poll(self, job):
            if self.errors:
                self.errors -= 1
                raise _HttpError(503)
            return "succeeded"
    out = {}
    broker = _broker(tmp_path / "short", Flaky(3))
    _member(broker, [_req("x")], out, "x")
    assert out["x"][0] and not broker.disabled
    monkeypatch.setattr(gb, "POLL_ERROR_WINDOW_S", 0)
    broker = _broker(tmp_path / "long", Flaky(100))
    _member(broker, [_req("y")], out, "y")
    assert out["y"] == [None] and broker.disabled


def test_a_partly_succeeded_vertex_job_counts_as_done():
    http = SimpleNamespace(get=lambda *_a, **_kw: SimpleNamespace(
        raise_for_status=lambda: None, json=lambda: {"state": "JOB_STATE_PARTIALLY_SUCCEEDED"}))
    backend = gb.VertexBatchBackend("p", "us-central1", "b", session=http)
    assert backend.poll("projects/p/locations/us-central1/batchPredictionJobs/1") == "succeeded"


def test_the_same_request_from_two_accounts_is_charged_once(tmp_path):
    backend, out = Backend(), {}
    broker = _broker(tmp_path, backend)
    threads = [threading.Thread(target=_member, args=(broker, [_req("same")], out, n)) for n in ("a", "b")]
    for t in threads:
        t.start()
    for t in threads:
        t.join(10)
    assert sorted(bool(out[n][0].get("paid")) for n in ("a", "b")) == [False, True]


def test_a_restart_on_a_later_day_sends_the_same_requests(monkeypatch):
    monkeypatch.setattr(fetch, "RUN_DAY", ["2026-12-01"])
    item = [{"url": "https://a.com/1", "title": "t", "publisher": "p", "published": ""}]
    acc = {"display_name": "X", "domain": "x.com", "country": "AU"}
    keys = []
    for today in ("2026-12-01", "2026-12-03"):
        monkeypatch.setattr(fetch, "now", lambda d=today: fetch.datetime.fromisoformat(d + "T10:00:00+00:00"))
        system = fetch.VALIDATE_SYSTEM.format(cutoff=fetch.window_start(), topics=", ".join(fetch.PERIPHERAL_AREAS))
        keys.append(gb.request_key("m", system, fetch._judge_user(acc, item)))
    assert keys[0] == keys[1]


# --- fixes for the review of #120 ------------------------------------------------------

def test_the_oldest_request_deadline_sends_while_one_member_is_stuck(tmp_path):
    backend, out = Backend(), {}
    broker = _broker(tmp_path, backend, max_wait_s=0.3)
    broker.join()                                   # a stuck account: never asks, never leaves
    t = threading.Thread(target=_member, args=(broker, [_req("x")], out, "x"))
    t.start()
    t.join(10)
    assert not t.is_alive() and len(backend.sent) == 1 and out["x"][0]
    broker.leave()


def test_answers_a_cancelled_job_finished_are_used_and_only_the_rest_fall_back(tmp_path):
    done = gb.request_key(*_req("a"))
    backend, out = Backend("running", partial={done}), {}
    broker = _broker(tmp_path, backend, timeout_s=0.1, cancel_grace_s=0.05)
    _member(broker, [_req("a"), _req("b")], out, "x")
    assert backend.cancelled == ["job1"]
    assert json.loads(out["x"][0]["text"])["echo"] == "a" and out["x"][1] is None
    assert broker.batches[0]["answered"] == 1 and broker.batches[0]["fallback"] == 1
    assert broker.disabled and done in broker.store.answers


def test_recover_cancels_a_job_still_running_and_keeps_batching_on(tmp_path):
    store = gb.BatchStore(tmp_path / "_batches")
    store.save_job({"job": "old", "keys": ["k"], "requests": 1, "sent_ts": time.time(),
                    "finished": "", "state": "running"})
    backend = Backend("running")
    broker = gb.BatchBroker(backend, store, slots=1, poll_s=0.01, settle_s=0.05, cancel_grace_s=0.05)
    broker.recover()
    assert backend.cancelled == ["old"] and store.jobs[0]["state"] == gb.CANCELLED_UNUSED
    assert store.jobs[0]["finished"] and not broker.disabled
    # Not resumed later, and closing does not cancel it again.
    broker.close()
    assert backend.cancelled == ["old"]


def test_recover_turns_batching_off_after_a_failed_old_job_but_not_a_saved_one(tmp_path):
    store = gb.BatchStore(tmp_path / "_batches")
    store.save_job({"job": "old", "keys": ["k"], "finished": "", "state": "running"})
    broker = gb.BatchBroker(Backend("failed"), store, slots=1)
    assert not broker.disabled
    broker.recover()
    assert broker.disabled
    ok = gb.BatchStore(tmp_path / "ok" / "_batches")
    ok.save_job({"job": "j", "keys": [], "finished": "now", "state": "succeeded (answers not saved: disk)"})
    assert not ok.failed_before()


def test_answers_recover_harvested_are_charged_once(tmp_path):
    store = gb.BatchStore(tmp_path / "_batches")
    key = gb.request_key(*_req("done"))
    store.save_job({"job": "job-done", "keys": [key], "requests": 1, "finished": "", "state": "running"})
    broker = gb.BatchBroker(Backend(), store, slots=1, poll_s=0.01, settle_s=0.05)
    broker.recover()
    broker.join()
    try:
        first = broker.ask([_req("done")])[0]
        second = broker.ask([_req("done")])[0]
    finally:
        broker.leave()
    assert not first.get("paid") and second["paid"]


def test_a_key_answered_or_in_flight_is_not_sent_again(tmp_path):
    backend, out = Backend(), {}
    broker = _broker(tmp_path, backend)
    # Two accounts ask the same request at the same time: one send, both answered.
    threads = [threading.Thread(target=_member, args=(broker, [_req("same")], out, n)) for n in "ab"]
    for t in threads:
        t.start()
    for t in threads:
        t.join(10)
    assert len(backend.sent) == 1 and len(backend.sent[0]) == 1 and out["a"][0] and out["b"][0]
    # Asked again once answered: no new job.
    _member(broker, [_req("same")], out, "c")
    assert len(backend.sent) == 1 and out["c"][0]
    # A key already pooled or in flight is not pooled twice.
    key = gb.request_key(*_req("busy"))
    broker.inflight = {key}
    broker.join()
    t = threading.Thread(target=lambda: out.update(d=broker.ask([_req("busy")])))
    t.start()
    time.sleep(0.2)
    assert key not in broker.pending
    with broker.cv:
        broker.answers[key] = {"text": "{}", "tokens_in": 1, "tokens_out": 1}
        broker.inflight = set()
        broker.cv.notify_all()
    t.join(10)
    broker.leave()
    assert out["d"][0] and len(backend.sent) == 1


def test_a_storage_error_in_recover_falls_back_to_normal_calls(tmp_path, monkeypatch):
    store = gb.BatchStore(tmp_path / "_batches")
    store.save_job({"job": "job-done", "keys": ["k"], "requests": 1, "finished": "", "state": "running"})
    broker = gb.BatchBroker(Backend(), store, slots=1, poll_s=0.01, settle_s=0.05)

    def broken(*_a, **_kw):
        raise OSError("disk full")
    monkeypatch.setattr(store, "save_answers", broken)
    broker.recover()
    out = {}
    _member(broker, [_req("x")], out, "x")
    assert broker.disabled and out["x"] == [None]


def test_make_batch_broker_survives_a_recover_error(tmp_path, monkeypatch):
    import app.config.settings as cfg
    monkeypatch.setattr(cfg, "ENV_FILES", ())
    monkeypatch.setenv("LIVE_SIGNALS_BATCH_BUCKET", "b")
    monkeypatch.setattr(gb, "VertexBatchBackend", lambda *_a, **_kw: Backend())

    def boom(self):
        raise RuntimeError("broken")
    monkeypatch.setattr(gb.BatchBroker, "recover", boom)
    args = SimpleNamespace(batch="vertex", workers=1, batch_timeout_hours=1, batch_poll_seconds=1)
    broker = fetch.make_batch_broker(args, tmp_path)
    assert broker is not None and broker.disabled


def test_a_mixed_output_file_is_read_per_key():
    def line(key, text="{}", **extra):
        return json.dumps({"request": {"labels": {"key": key}},
                           "response": {"candidates": [{"content": {"parts": [{"text": text}]}}]}, **extra})
    files = {"runs/r/output/a.jsonl": "\n".join([
        line("k1", "first"), "not json", json.dumps({"request": {"labels": {"key": "k2"}}, "status": "boom"}),
        line("unknown"), line("k1", "second")]),
        "runs/r/output/b.jsonl": line("k3", "third"),
        "runs/r/output/errors.txt": "ignored"}

    class Http:
        def get(self, url, params=None, **_kw):
            if "batchPredictionJobs" in url:
                return SimpleNamespace(raise_for_status=lambda: None,
                                       json=lambda: {"outputInfo": {"gcsOutputDirectory": "gs://b/runs/r/output"}})
            if params and "alt" in params:
                name = url.rsplit("/o/", 1)[1]
                assert "/" not in name                      # the object name is fully quoted
                return SimpleNamespace(raise_for_status=lambda: None,
                                       text=files[name.replace("%2F", "/")])
            return SimpleNamespace(raise_for_status=lambda: None,
                                   json=lambda: {"items": [{"name": n} for n in files]})
    got = gb.VertexBatchBackend("p", "us-central1", "b", session=Http()).results(
        "projects/p/locations/us-central1/batchPredictionJobs/1", {"k1": {}, "k2": {}, "k3": {}})
    assert set(got) == {"k1", "k3"} and got["k1"]["text"] == "second" and got["k3"]["text"] == "third"


def test_a_job_with_two_models_is_split_and_submit_refuses_a_mixed_one(tmp_path):
    backend, out = Backend(), {}
    broker = _broker(tmp_path, backend)
    _member(broker, [("google/gemini-2.5-flash", "s", "a"), ("google/gemini-2.5-pro", "s", "b")], out, "x")
    assert len(backend.sent) == 2 and all(out["x"])
    vb = gb.VertexBatchBackend("p", "us-central1", "b", session=SimpleNamespace())
    try:
        vb.submit({"k1": {"model": "m1", "system": "", "user": ""}, "k2": {"model": "m2", "system": "", "user": ""}})
        raise AssertionError("expected an error")
    except ValueError:
        pass


# --- second round of review fixes ------------------------------------------------------

def test_a_request_asked_during_a_send_goes_in_the_next_round_without_an_age_send(tmp_path):
    class Slow(Backend):
        def submit(self, batch):
            time.sleep(0.4)             # a send in flight (0.3 - 0.7s) while b asks at 0.45s
            return super().submit(batch)
    backend, out = Slow(), {}
    broker = _broker(tmp_path, backend, max_wait_s=0.3)
    broker.join()                       # a stuck account: only inactivity can send
    ta = threading.Thread(target=_member, args=(broker, [_req("a")], out, "a"))
    tb = threading.Thread(target=_member, args=(broker, [_req("b")], out, "b"), kwargs={"delay": 0.45})
    ta.start()
    tb.start()
    time.sleep(0.85)                    # the send ended at ~0.7s; b was pooled at 0.45s
    assert len(backend.sent) == 1 and "b" not in out    # no immediate send because of b's age
    ta.join(10)
    tb.join(10)                         # then b goes in round two after its own inactivity wait
    assert len(backend.sent) == 2 and out["b"][0] and out["a"][0]
    broker.leave()


def test_accounts_arriving_spread_out_with_activity_do_not_split_the_step(tmp_path):
    backend, out = Backend(), {}
    broker = _broker(tmp_path, backend, max_wait_s=0.5, slots=4)
    threads = [threading.Thread(target=_member, args=(broker, [_req("r%d" % i)], out, i), kwargs={"delay": 0.3 * i})
               for i in range(4)]       # each ~0.3s after the last, total age 0.9s > max_wait_s
    for t in threads:
        t.start()
    for t in threads:
        t.join(20)
    assert len(backend.sent) == 1 and len(backend.sent[0]) == 4 and all(out[i][0] for i in range(4))


def test_a_truly_stuck_account_triggers_a_send_after_max_wait_of_inactivity(tmp_path):
    backend, out = Backend(), {}
    broker = _broker(tmp_path, backend, max_wait_s=0.4)
    broker.join()
    t = threading.Thread(target=_member, args=(broker, [_req("x")], out, "x"))
    t0 = time.time()
    t.start()
    t.join(10)
    assert not t.is_alive() and len(backend.sent) == 1 and time.time() - t0 >= 0.35
    broker.leave()


def test_recover_cancels_salvages_and_charges_the_finished_answers_once(tmp_path):
    store = gb.BatchStore(tmp_path / "_batches")
    done, other = gb.request_key(*_req("done")), gb.request_key(*_req("other"))
    store.save_job({"job": "old", "keys": [done, other], "requests": 2, "finished": "", "state": "running"})
    backend = Backend("running", partial={done})
    backend.jobs["old"] = {done, other}
    broker = gb.BatchBroker(backend, store, slots=1, poll_s=0.01, settle_s=0.05, cancel_grace_s=0.05)
    broker.recover()
    assert backend.cancelled == ["old"] and store.jobs[0]["finished"] and store.jobs[0]["answered"] == 1
    assert done in store.answers and other not in store.answers and not broker.disabled
    broker.join()
    try:
        first = broker.ask([_req("done")])[0]
        second = broker.ask([_req("done")])[0]
    finally:
        broker.leave()
    assert not first.get("paid") and second["paid"] and backend.sent == []


def test_a_refused_cancel_raises_and_is_handled(tmp_path):
    http_calls = []
    class R:
        def raise_for_status(self):
            raise _HttpError(403)
    http = SimpleNamespace(post=lambda *a, **_k: http_calls.append(a) or R())
    vb = gb.VertexBatchBackend("p", "us-central1", "b", session=http)
    try:
        vb.cancel("projects/p/locations/us-central1/batchPredictionJobs/1")
        raise AssertionError("expected an error")
    except _HttpError:
        pass
    # recover(): the job is left for close() to retry.
    store = gb.BatchStore(tmp_path / "_batches")
    store.save_job({"job": "old", "keys": ["k"], "finished": "", "state": "running"})
    backend = Backend("running", refuse_cancel=True)
    broker = gb.BatchBroker(backend, store, slots=1, poll_s=0.01, cancel_grace_s=30)
    t0 = time.time()
    broker.recover()
    assert not store.jobs[0]["finished"] and time.time() - t0 < 5
    # _wait: a refused cancel does not wait the grace; the requests fall back right away.
    out = {}
    broker2 = _broker(tmp_path / "w", Backend("running", refuse_cancel=True), timeout_s=0.1, cancel_grace_s=30)
    t0 = time.time()
    _member(broker2, [_req("a")], out, "x")
    assert out["x"][0] is None and time.time() - t0 < 5


def test_disabled_releases_pooled_requests_at_once(tmp_path):
    backend, out = Backend(), {}
    broker = _broker(tmp_path, backend, max_wait_s=60)
    broker.join()                       # a stuck account keeps the batch from going
    t = threading.Thread(target=_member, args=(broker, [_req("x")], out, "x"))
    t.start()
    time.sleep(0.3)
    assert t.is_alive()
    with broker.cv:
        broker.disabled = True
        broker.cv.notify_all()
    t.join(5)
    assert not t.is_alive() and out["x"] == [None] and backend.sent == []
    broker.leave()


def test_two_models_are_submitted_before_either_is_waited_for(tmp_path):
    order = []
    class Spy(Backend):
        def submit(self, batch):
            order.append("submit")
            return super().submit(batch)
        def poll(self, job):
            order.append("poll")
            return super().poll(job)
    out = {}
    broker = _broker(tmp_path, Spy())
    _member(broker, [("google/gemini-2.5-flash", "s", "a"), ("google/gemini-2.5-pro", "s", "b")], out, "x")
    assert order[:2] == ["submit", "submit"] and all(out["x"])
