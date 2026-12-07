"""Gemini batch mode for the monthly Live Signals run (half the list price).

Only the main round of the two largest Gemini steps goes through here: the
full validation, and the headline check with the old-event screen. Every
account runs on its own up to that step, hands its requests to the run's
BatchBroker and waits; when every unfinished account is waiting, one batch job
carries all their requests. Prompts, model and settings are the ones a normal
call uses; only the way they are sent changes.

- Retries (mixed-up or failed answers) are normal calls: an answer the batch
  did not give comes back as None and the caller asks again the usual way.
- A batch that fails, or runs past its time limit, is cancelled and its
  requests are answered by normal calls, so the month still finishes.
- Every answer is saved under its request's fingerprint, and every job under
  the fingerprints it carries, so a restarted run never sends a request again
  that was answered, and picks up a job still running instead of resending it.

Backend: Vertex AI batch prediction on the same model as the normal calls
(gemini-2.5-flash). Its input and output go through a Cloud Storage bucket,
signed in as the VM's service account (Application Default Credentials); the
express-mode key the normal calls use cannot run batch jobs.
"""
from __future__ import annotations

import hashlib
import json
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

# Batch requests are billed at half the list price.
BATCH_PRICE_SHARE = 0.5


def request_key(model: str, system: str, user: str) -> str:
    """A request's fingerprint: the same model and prompts are the same request."""
    raw = json.dumps([model, system, user], ensure_ascii=False)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:32]


# The state of a job a restart found running and did not need any more.
CANCELLED_UNUSED = "cancelled (not needed after a restart)"
# How long polling may keep failing (network, 5xx, 429) before the batch is
# given up: a short outage must not cost the whole run its batching.
POLL_ERROR_WINDOW_S = 30 * 60


def _now() -> float:
    return time.time()


def _iso(ts: float) -> str:
    return datetime.fromtimestamp(ts, timezone.utc).isoformat(timespec="seconds")


class BatchStore:
    """<run>/_batches/: answers.jsonl (one answered request per line) and
    jobs.json (each job: its id, its requests' fingerprints, when it was sent
    and finished, how it ended)."""

    def __init__(self, folder: Path):
        self.folder = folder
        folder.mkdir(parents=True, exist_ok=True)
        self.lock = threading.Lock()
        self.answers: dict[str, dict] = {}
        path = folder / "answers.jsonl"
        if path.exists():
            for line in path.read_text(encoding="utf-8").splitlines():
                try:
                    rec = json.loads(line)
                except ValueError:
                    continue      # a line cut short by a crash
                if isinstance(rec, dict) and rec.get("key"):
                    self.answers[rec["key"]] = rec
        try:
            jobs = json.loads((folder / "jobs.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            jobs = []
        self.jobs: list[dict] = [j for j in jobs if isinstance(j, dict)] if isinstance(jobs, list) else []

    def save_answers(self, answers: dict[str, dict]) -> None:
        if not answers:
            return
        with self.lock:
            path = self.folder / "answers.jsonl"
            # A line cut short by a crash must not swallow the next record.
            starts_clean = not path.exists() or path.stat().st_size == 0 or path.read_bytes()[-1:] == b"\n"
            with path.open("a", encoding="utf-8") as fh:
                if not starts_clean:
                    fh.write("\n")
                for key, rec in answers.items():
                    self.answers[key] = {"key": key, **rec}
                    fh.write(json.dumps(self.answers[key], ensure_ascii=False) + "\n")

    def save_job(self, job: dict) -> None:
        with self.lock:
            if not any(j is job for j in self.jobs):
                self.jobs.append(job)
            tmp = self.folder / "jobs.json.tmp"
            tmp.write_text(json.dumps(self.jobs, indent=1), encoding="utf-8")
            tmp.replace(self.folder / "jobs.json")

    def running_job(self, keys: set[str]) -> dict | None:
        """A job sent before a restart that carries some of these requests and
        has not finished."""
        with self.lock:
            return next((j for j in self.jobs if j.get("job") and not j.get("finished")
                         and keys & set(j.get("keys") or [])), None)

    def failed_before(self) -> bool:
        """An earlier batch of this run failed, timed out or could not be sent
        (a job cancelled because a restart did not need it does not count)."""
        with self.lock:
            return any(j.get("finished") and j.get("state") not in ("succeeded", CANCELLED_UNUSED)
                       for j in self.jobs)


class BatchBroker:
    """Collects the batched requests of all accounts in a run and sends them as
    one job when every unfinished account is waiting.

    Accounts join() when they start and leave() when their fetch ends. While
    working, an account holds one of `slots` work slots (the run's --workers);
    it gives its slot up while it waits for a batch, so the others can reach
    the batch step too.

    After a batch fails, times out or cannot be sent, batching is off for the
    rest of the run (and for a restart of it): every request is then answered
    by a normal call, and nothing is sent twice."""

    def __init__(self, backend, store: BatchStore, slots: int, timeout_s: float = 6 * 3600,
                 poll_s: float = 30.0, settle_s: float = 2.0):
        self.backend, self.store = backend, store
        self.timeout_s, self.poll_s, self.settle_s = timeout_s, poll_s, settle_s
        self.slots = threading.BoundedSemaphore(max(1, slots))
        self.cv = threading.Condition()
        self.members = 0          # accounts started and not finished
        self.waiting = 0          # of those, waiting for a batch
        self.pending: dict[str, dict] = {}
        self.answers: dict[str, dict | None] = {}
        self.failed: set[str] = set()     # keys a batch did not answer: normal calls from now on
        self.sending = False
        self.last_ask = 0.0
        self.batches: list[dict] = []
        self.resumed_jobs: set[str] = set()
        self.delivered: set[str] = set()   # keys already handed to an account (charged once)
        self.current_job = ""               # the job being waited for, cancelled if something breaks
        self.disabled = store.failed_before()

    # --- membership ------------------------------------------------------------------
    def join(self) -> None:
        with self.cv:
            self.members += 1
        self.slots.acquire()

    def leave(self) -> None:
        self.slots.release()
        with self.cv:
            self.members -= 1
            self.cv.notify_all()

    class _Working:
        def __init__(self, broker):
            self.broker = broker

        def __enter__(self):
            self.broker.slots.acquire()

        def __exit__(self, *_exc):
            self.broker.slots.release()

    def working(self):
        """A work slot for work outside an account's fetch (e.g. its merge)."""
        return self._Working(self)

    # --- asking ----------------------------------------------------------------------
    @staticmethod
    def keys_for(requests: list[tuple[str, str, str]]) -> list[str]:
        """Each request's fingerprint. A request repeated within one call (the
        old-event screen asks the same question twice on purpose) gets its own
        key per repeat, so each repeat is sent and answered on its own (#120
        review); the same request from another account shares the answer."""
        seen: dict[str, int] = {}
        out = []
        for r in requests:
            base = request_key(*r)
            n = seen.get(base, 0)
            seen[base] = n + 1
            out.append(base if n == 0 else "%s-%d" % (base, n))   # a Vertex label: [a-z0-9_-] only
        return out

    def ask(self, requests: list[tuple[str, str, str]]) -> list[dict | None]:
        """(model, system, user) each; per request {"text", "tokens_in",
        "tokens_out"}, or None when it is to be asked the usual way (batching
        off, or a batch that gave no answer). An answer already saved (a
        restart, or another account's identical request) comes back with
        "paid": True, so it is not charged again."""
        keys = self.keys_for(requests)
        out: dict[str, dict | None] = {}
        for k in keys:
            if k in self.store.answers:
                out[k] = {**self.store.answers[k], "paid": True}
        todo = {k: {"model": m, "system": s, "user": u} for k, (m, s, u) in zip(keys, requests)
                if k not in out and k not in self.failed}
        if todo and not self.disabled:
            self.slots.release()
            started = _now()
            try:
                with self.cv:
                    self.pending.update(todo)
                    self.waiting += 1
                    self.last_ask = _now()
                    self.cv.notify_all()
                    try:
                        while any(k not in self.answers for k in todo):
                            if self._should_send():
                                self._send_locked()
                                continue
                            self.cv.wait(timeout=1.0)
                        for k in todo:
                            got = self.answers.get(k)
                            # Another account's identical request in the same
                            # batch was charged already.
                            out[k] = {**got, "paid": True} if got is not None and k in self.delivered else got
                            self.delivered.add(k)
                    finally:
                        self.waiting -= 1
                        self.cv.notify_all()
            finally:
                self.slots.acquire()
            waited = _now() - started
            for k in todo:
                if out.get(k) is not None:
                    out[k] = {**out[k], "waited_s": waited}
        return [out.get(k) for k in keys]

    def _should_send(self) -> bool:
        return (not self.sending and bool(self.pending) and self.waiting >= self.members
                and _now() - self.last_ask >= self.settle_s)

    def _send_locked(self) -> None:
        """Called with the lock held; sends what is pending without it. Every
        key of the batch gets an entry, whatever happens, so no account waits
        for an answer that will never come (#120 review)."""
        batch, self.pending = self.pending, {}
        self.sending = True
        self.cv.release()
        try:
            got = self._run_batch(batch)
        except Exception as exc:  # noqa: BLE001 - a broken batch must not freeze the run
            got = {}
            if self.current_job:
                # Its requests are asked again as normal calls: stop the job,
                # so they are not paid for twice.
                try:
                    self.backend.cancel(self.current_job)
                except Exception:  # noqa: BLE001 - best effort
                    pass
            self.batches.append({"job": self.current_job, "requests": len(batch), "answered": 0,
                                 "fallback": len(batch), "state": "error: %s" % str(exc)[:200], "sent": "",
                                 "finished": _iso(_now()), "minutes": 0})
            self.disabled = True
        finally:
            self.current_job = ""
            self.cv.acquire()
            self.sending = False
        for k in batch:
            self.answers[k] = got.get(k)
            if got.get(k) is None:
                self.failed.add(k)
        self.cv.notify_all()

    def _poll(self, job: str, first_error: float) -> tuple[str, float]:
        """The job's state, and when the current run of errors began (0: none).
        A 4xx answer other than 429 (no access, no such job) is a failure at
        once; a network error, 429 or 5xx only after POLL_ERROR_WINDOW_S of
        them in a row (#120 review: a short outage must not end batching)."""
        try:
            return self.backend.poll(job), 0.0
        except Exception as exc:  # noqa: BLE001
            status = getattr(getattr(exc, "response", None), "status_code", None)
            if isinstance(status, int) and 400 <= status < 500 and status != 429:
                return "failed", first_error or _now()
            first_error = first_error or _now()
            return ("failed" if _now() - first_error >= POLL_ERROR_WINDOW_S else "unknown"), first_error

    def _run_batch(self, batch: dict[str, dict]) -> dict[str, dict]:
        """Answers for a batch: from a job an earlier attempt of this run left
        running, for the requests it carries, and from a new job for the rest
        (#120 review: the rest used to go to normal calls)."""
        got: dict[str, dict] = {}
        old = self.store.running_job(set(batch))
        if old is not None:
            self.resumed_jobs.add(old["job"])
            mine = {k: v for k, v in batch.items() if k in set(old.get("keys") or [])}
            got.update(self._wait(old, mine))
            batch = {k: v for k, v in batch.items() if k not in mine}
        if batch and not self.disabled:
            record = {"job": "", "keys": sorted(batch), "requests": len(batch), "sent": _iso(_now()),
                      "sent_ts": _now(), "finished": "", "state": "sending", "fallback": 0}
            try:
                record["job"] = self.backend.submit(batch)
                record["state"] = "running"
            except Exception as exc:  # noqa: BLE001 - a batch that cannot be sent falls back
                record.update(state="not sent: %s" % str(exc)[:200], finished=_iso(_now()))
            got.update(self._wait(record, batch))
        return got

    def _wait(self, record: dict, batch: dict[str, dict]) -> dict[str, dict]:
        """Waits for one job and reads its answers for `batch`. Saving the
        record or the answers is best effort: answers in hand are used even
        if they could not be saved."""
        self.current_job = record.get("job") or ""
        self._save_job(record)
        got: dict[str, dict] = {}
        if record["job"] and not record.get("finished"):
            deadline = float(record.get("sent_ts") or _now()) + self.timeout_s
            first_error = 0.0
            while True:
                state, first_error = self._poll(record["job"], first_error)
                if state == "succeeded":
                    try:
                        got = self.backend.results(record["job"], batch)
                        record["state"] = "succeeded"
                    except Exception as exc:  # noqa: BLE001
                        record["state"] = "results unreadable: %s" % str(exc)[:200]
                    break
                if state == "failed" or _now() > deadline:
                    record["state"] = "failed" if state == "failed" else "timed out"
                    try:
                        self.backend.cancel(record["job"])
                    except Exception:  # noqa: BLE001 - cancelling is best effort
                        pass
                    break
                time.sleep(self.poll_s)
            record["finished"] = _iso(_now())
        if record.get("state") != "succeeded":
            self.disabled = True          # the rest of the run uses normal calls
        self.current_job = ""
        record["minutes"] = round((_now() - float(record.get("sent_ts") or _now())) / 60, 1)
        answered = {k: v for k, v in got.items() if k in batch and v and v.get("text")}
        record["answered"] = len(answered)
        record["fallback"] = len(batch) - len(answered)
        try:
            self.store.save_answers(answered)
        except OSError as exc:
            record["state"] += " (answers not saved: %s)" % str(exc)[:100]
        self._save_job(record)
        self.batches.append({k: record.get(k) for k in ("job", "requests", "answered", "fallback", "state",
                                                         "sent", "finished", "minutes")})
        return answered

    def _save_job(self, record: dict) -> None:
        try:
            self.store.save_job(record)
        except OSError:
            pass      # the job is still waited for; only the restart record is missing

    def recover(self) -> None:
        """At the start of a restarted run: a job an earlier attempt left
        unfinished is checked once. Its answers are saved if it is done (the
        restart then finds them), it is marked failed if it failed, and if it
        is still running it is left to be picked up; close() cancels it at the
        end if nothing needed it (#120 review)."""
        for job in list(self.store.jobs):
            if not job.get("job") or job.get("finished"):
                continue
            try:
                state = self.backend.poll(job["job"])
            except Exception:  # noqa: BLE001 - checked again when picked up
                continue
            if state == "succeeded":
                try:
                    got = self.backend.results(job["job"], {k: {} for k in job.get("keys") or []})
                except Exception:  # noqa: BLE001
                    continue
                answered = {k: v for k, v in got.items() if v and v.get("text")}
                self.store.save_answers(answered)
                job.update(state="succeeded", finished=_iso(_now()), answered=len(answered))
                self.store.save_job(job)
            elif state == "failed":
                job.update(state="failed", finished=_iso(_now()))
                self.store.save_job(job)

    def close(self) -> None:
        """At the end of the run: a job left running by an earlier attempt of
        this run and not picked up again is cancelled, so it stops billing
        (#120 review)."""
        for job in list(self.store.jobs):
            if job.get("job") and not job.get("finished") and job["job"] not in self.resumed_jobs:
                try:
                    self.backend.cancel(job["job"])
                except Exception:  # noqa: BLE001 - best effort
                    pass
                job.update(finished=_iso(_now()), state=CANCELLED_UNUSED)
                self.store.save_job(job)


# ---------------------------------------------------------------------------------------
# Backends. Each turns {key: {"model", "system", "user"}} into a job and the job's output
# back into {key: {"text", "tokens_in", "tokens_out"}}. Request settings match a normal
# call: JSON output, temperature 0.1, the configured thinking budget.
# ---------------------------------------------------------------------------------------

def _generation_config(thinking_budget: int) -> dict:
    cfg = {"temperature": 0.1, "responseMimeType": "application/json"}
    if thinking_budget >= 0:
        cfg["thinkingConfig"] = {"thinkingBudget": int(thinking_budget)}
    return cfg


def _model_id(model: str) -> str:
    return (model or "").split("/")[-1] or "gemini-2.5-flash"


def _parse_line(rec: dict) -> tuple[str, dict] | None:
    """(key, answer) from one output line of either service."""
    req = rec.get("request") or {}
    key = rec.get("key") or ((req.get("labels") or {}).get("key") if isinstance(req, dict) else "")
    resp = rec.get("response") or {}
    if not key or not resp or not isinstance(resp, dict):
        return None
    cands = resp.get("candidates") or []
    parts = ((cands[0] or {}).get("content") or {}).get("parts") or [] if cands else []
    text = "".join(p.get("text") or "" for p in parts if isinstance(p, dict) and not p.get("thought"))
    usage = resp.get("usageMetadata") or {}
    return key, {"text": text, "tokens_in": int(usage.get("promptTokenCount") or 0),
                 "tokens_out": int(usage.get("candidatesTokenCount") or 0) + int(usage.get("thoughtsTokenCount") or 0)}


class VertexBatchBackend:
    """Vertex AI batch prediction: the requests are written as JSONL to a
    Cloud Storage bucket, the job reads them and writes its answers next to
    them. Needs a service account (Application Default Credentials) with
    Vertex AI User and Storage Object Admin on the bucket. A batch may hold
    several steps' requests (accounts reach steps at different times)."""

    def __init__(self, project: str, location: str, bucket: str, thinking_budget: int = 0, session=None,
                 run: str = "run"):
        if not (project and bucket):
            raise RuntimeError("Vertex batch needs VERTEX_PROJECT and LIVE_SIGNALS_BATCH_BUCKET")
        self.project, self.location = project, location
        self.bucket = bucket.removeprefix("gs://").strip("/")
        self.thinking_budget = thinking_budget
        self.run, self.sent = run, 0
        if session is None:
            import google.auth
            from google.auth.transport.requests import AuthorizedSession
            creds, _ = google.auth.default(scopes=["https://www.googleapis.com/auth/cloud-platform"])
            session = AuthorizedSession(creds)
        self.http = session
        self.host = "aiplatform.googleapis.com" if location == "global" else "%s-aiplatform.googleapis.com" % location
        self.api = "https://%s/v1/projects/%s/locations/%s" % (self.host, project, location)

    def submit(self, batch: dict[str, dict]) -> str:
        # A folder per run and batch: runs/<run>/batch-<n>-<time>/ (input.jsonl, output/).
        self.sent += 1
        name = "runs/%s/batch-%d-%s" % (self.run, self.sent, datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S"))
        lines = []
        model = ""
        for key, r in batch.items():
            model = model or _model_id(r["model"])
            lines.append(json.dumps({"request": {
                "contents": [{"role": "user", "parts": [{"text": r["user"]}]}],
                "systemInstruction": {"parts": [{"text": r["system"]}]},
                "generationConfig": _generation_config(self.thinking_budget),
                "labels": {"key": key}}}, ensure_ascii=False))
        up = self.http.post("https://storage.googleapis.com/upload/storage/v1/b/%s/o" % self.bucket,
                            params={"uploadType": "media", "name": name + "/input.jsonl"},
                            data="\n".join(lines).encode("utf-8"), headers={"Content-Type": "application/jsonl"},
                            timeout=600)
        up.raise_for_status()
        job = self.http.post(self.api + "/batchPredictionJobs", timeout=120, json={
            "displayName": name.replace("/", "-"),
            "model": "publishers/google/models/%s" % model,
            "inputConfig": {"instancesFormat": "jsonl", "gcsSource": {"uris": ["gs://%s/%s/input.jsonl" % (self.bucket, name)]}},
            "outputConfig": {"predictionsFormat": "jsonl",
                             "gcsDestination": {"outputUriPrefix": "gs://%s/%s/output" % (self.bucket, name)}}})
        job.raise_for_status()
        return job.json()["name"]

    def _job(self, job: str) -> dict:
        r = self.http.get("https://%s/v1/%s" % (self.host, job), timeout=60)
        r.raise_for_status()
        return r.json()

    def poll(self, job: str) -> str:
        state = self._job(job).get("state", "")
        if state in ("JOB_STATE_SUCCEEDED", "JOB_STATE_PARTIALLY_SUCCEEDED"):
            return "succeeded"
        if state in ("JOB_STATE_FAILED", "JOB_STATE_CANCELLED", "JOB_STATE_EXPIRED"):
            return "failed"
        return "running"

    def results(self, job: str, batch: dict[str, dict]) -> dict[str, dict]:
        out_dir = (self._job(job).get("outputInfo") or {}).get("gcsOutputDirectory", "")
        prefix = out_dir.removeprefix("gs://%s/" % self.bucket).strip("/")
        if not out_dir or not prefix:
            # Never list the whole bucket (#120 review).
            raise RuntimeError("the job reports no output folder")
        objects, page = [], ""
        while True:
            listing = self.http.get("https://storage.googleapis.com/storage/v1/b/%s/o" % self.bucket,
                                    params={"prefix": prefix + "/", **({"pageToken": page} if page else {})},
                                    timeout=60)
            listing.raise_for_status()
            body = listing.json()
            objects += body.get("items") or []
            page = body.get("nextPageToken") or ""
            if not page:
                break
        got: dict[str, dict] = {}
        for obj in objects:
            if not obj.get("name", "").endswith(".jsonl"):
                continue
            body = self.http.get("https://storage.googleapis.com/storage/v1/b/%s/o/%s" % (
                self.bucket, obj["name"].replace("/", "%2F")), params={"alt": "media"}, timeout=600)
            body.raise_for_status()
            for line in body.text.splitlines():
                try:
                    parsed = _parse_line(json.loads(line))
                except ValueError:
                    continue
                if parsed and parsed[0] in batch:
                    got[parsed[0]] = parsed[1]
        return got

    def cancel(self, job: str) -> None:
        self.http.post("https://%s/v1/%s:cancel" % (self.host, job), timeout=60)
