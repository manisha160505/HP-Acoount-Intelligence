"""Gemini batch mode (scripts/live_signals/gemini_batch.py): one batch per
step across accounts, normal calls for what a batch does not answer, a time
limit, and a restart that does not resend what was answered.

Google's batch service is replaced by a stand-in; nothing here calls it.

Run: python -m pytest tests/test_live_signals_batch.py -v
"""

import json
import os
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

    def __init__(self, end="succeeded"):
        self.end, self.sent, self.cancelled, self.polled = end, [], [], []

    def submit(self, batch):
        self.sent.append(sorted(batch))
        return "job%d" % len(self.sent)

    def poll(self, job):
        self.polled.append(job)
        return self.end

    def results(self, job, batch):
        return {k: {"text": json.dumps({"echo": r["user"]}), "tokens_in": 100, "tokens_out": 10}
                for k, r in batch.items()}

    def cancel(self, job):
        self.cancelled.append(job)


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
    for end, kw, state in (("failed", {}, "failed"), ("running", {"timeout_s": 0.1}, "timed out")):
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
