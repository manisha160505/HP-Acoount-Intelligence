"""The Live Signals loader (scripts/live_signals/load_news.py) against the REAL
platform API: the actual FastAPI routes for data files and regeneration, on
the test database. A fake platform written alongside the loader agreed with
the loader's assumptions - it returned content_sha256 where the real API
dropped it (PR review, 3 Dec 2026) - so these tests go through the real
routes, schema and all, and only the network is simulated (a lost reply, a
crash).

Run: python -m pytest tests/test_live_signals_loader_api.py -v
"""

import argparse
import csv
import hashlib
import importlib.util
import json
import os
import time

import pytest
from bson import ObjectId
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.core import deps
from app.database import mongodb
from app.services.regen import engine as engine_mod, manifest
from app.services.regen.graph import DEFAULT
from regen_fakes import FakeDb

HERE = os.path.dirname(__file__)
SCRIPTS = os.path.join(HERE, "..", "..", "scripts", "live_signals")


def _load(name):
    spec = importlib.util.spec_from_file_location(name, os.path.join(SCRIPTS, name + ".py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


load = _load("load_news")
USER = {"id": "u1", "email": "admin@example.com", "full_name": "Admin", "role": "super_admin"}


class Reply:
    """A requests-like view of a TestClient response (the loader reads .ok)."""

    def __init__(self, r):
        self.status_code, self.content, self.text = r.status_code, r.content, r.text
        self.ok = r.status_code < 400
        self._r = r

    def json(self):
        return self._r.json()


class Crash(BaseException):
    """The process dying (not an exception the loader may catch)."""


class RealApi(load.Api):
    """load_news.Api over the real routes. lose_reply: the next upload is
    stored but its reply is lost (a 502 while the backend restarts).
    crash_after_upload: the process dies right after the next upload."""

    def __init__(self, client):
        self.client, self.token, self.signed_in = client, "t", time.time()
        self.lose_reply = self.crash_after_upload = False
        self.uploads = 0

    def call(self, method, path, retry=True, **kw):
        r = Reply(self.client.request(method, "/api/v1" + path, **kw))
        if method == "POST" and path.endswith("/data"):
            self.uploads += 1
            if self.crash_after_upload:
                self.crash_after_upload = False
                raise Crash()
            if self.lose_reply and r.ok:
                self.lose_reply = False
                r.status_code, r.ok = 502, False
        return r

    def logout(self):
        pass


@pytest.fixture
def platform(monkeypatch, tmp_path):
    db = FakeDb()
    monkeypatch.setattr(mongodb.db_instance, "db", db)
    engine = engine_mod.Engine(db=db, graph=DEFAULT, versions=manifest.StaticVersions(),
                               file_exists=lambda _row: True)
    engine.ensure_indexes()
    monkeypatch.setattr(engine_mod, "_default_engine", engine)
    from app.config.settings import settings
    # Stored files are found as "data/accounts/..." from the working
    # directory, as in the backend folder in production.
    monkeypatch.setattr(settings, "DATA_STORAGE_DIR", str(tmp_path / "data" / "accounts"))
    monkeypatch.chdir(tmp_path)
    from app.services.regen import producers

    def boom(*_a, **_kw):
        raise AssertionError("an extractor ran inside a request")
    for name in dir(producers):
        if not name.startswith("_") and callable(getattr(producers, name)):
            monkeypatch.setattr(producers, name, boom)
    from app.api.v1.account_data import router as data_router
    from app.api.v1.regeneration import router as regen_router
    app = FastAPI()
    for router in (data_router, regen_router):
        app.include_router(router, prefix="/api/v1")
    for dep in (deps.require_user_role, deps.require_admin_role, deps.require_super_admin,
                deps.get_current_user_flexible):
        app.dependency_overrides[dep] = lambda: USER
    app.dependency_overrides[deps.require_account_access_flexible] = lambda: USER
    monkeypatch.setattr(load, "sleep", lambda _s: None)
    ids = {}
    for slug in "ABCDE":
        ids[slug] = str(ObjectId())
        db["accounts"].insert_one({"_id": ObjectId(ids[slug]), "name": "%s - X" % slug})
    monkeypatch.setattr(load, "platform_accounts", lambda _api: {"%s - X" % s: i for s, i in ids.items()})
    api = RealApi(TestClient(app))
    return api, db, ids


def news_csv(rows: int, tag: str = "") -> bytes:
    lines = ["company_name,event_headline,event_url,event_date,event_type"]
    lines += ["Acme,News %s %d,https://x.com/%s%d,2026-11-01,launch" % (tag, i, tag, i) for i in range(rows)]
    return ("\n".join(lines) + "\n").encode()


def live_upload(api, account_id, rows, tag="old", replace=""):
    r = api.client.post("/api/v1/accounts/%s/data" % account_id,
                        data={"dataset_key": "google_news", "file_id_to_replace": replace},
                        files={"file": ("google_news.csv", news_csv(rows, tag), "text/csv")})
    assert r.status_code == 201, r.text
    return r.json()


def active(api, account_id):
    return load.active_news_files(api, account_id)


def setup_run(tmp_path, rows_by_slug, run="run_202612"):
    run_dir = tmp_path / "runs" / run
    run_dir.mkdir(parents=True, exist_ok=True)
    reps = []
    for slug, rows in rows_by_slug.items():
        (run_dir / slug).mkdir(exist_ok=True)
        (run_dir / slug / "google_news.csv").write_bytes(news_csv(rows, "new" + run[-2:]))
        reps.append({"account_slug": slug, "rows_written": rows})
    (run_dir / "run_report.json").write_text(json.dumps(reps))
    accounts = tmp_path / "accounts.csv"
    with accounts.open("w", newline="", encoding="utf-8") as fh:
        w = csv.DictWriter(fh, fieldnames=["account_slug", "sales_territory_name"])
        w.writeheader()
        for slug in "ABCDE":
            w.writerow({"account_slug": slug, "sales_territory_name": slug + " - X"})
    return run_dir


def args(run_dir, tmp_path, **kw):
    base = {"run_dir": str(run_dir), "state_dir": "", "accounts": None,
            "accounts_file": str(tmp_path / "accounts.csv"), "allow_name_fallback": False, "dry_run": False,
            "force": False, "no_refresh": False, "wait": 0, "load_after_rollback": False}
    return argparse.Namespace(**{**base, **kw})


def test_the_real_api_returns_the_hash_the_loader_relies_on(platform):
    api, _db, ids = platform
    f = live_upload(api, ids["A"], 3)
    assert f["content_sha256"] == hashlib.sha256(news_csv(3, "old")).hexdigest()
    assert active(api, ids["A"])[0]["content_sha256"] == f["content_sha256"]


def test_an_upload_whose_reply_was_lost_is_recognised_not_resent(platform, tmp_path):
    # #1: stored, then a 502. The retry finds the bytes live and stops.
    api, _db, ids = platform
    live_upload(api, ids["A"], 40)
    run_dir = setup_run(tmp_path, {"A": 30})
    api.lose_reply = True
    assert load.cmd_load(args(run_dir, tmp_path, accounts=["A"]), api) == 0
    live = active(api, ids["A"])
    assert len(live) == 1 and live[0]["row_count"] == 30 and api.uploads == 1


def test_a_crash_right_after_the_upload_keeps_the_true_backup(platform, tmp_path):
    # #2: the rerun must not save the NEW file as the backup.
    api, _db, ids = platform
    live_upload(api, ids["A"], 40)
    run_dir = setup_run(tmp_path, {"A": 30})
    api.crash_after_upload = True
    with pytest.raises(Crash):
        load.cmd_load(args(run_dir, tmp_path, accounts=["A"]), api)
    assert load.cmd_load(args(run_dir, tmp_path, accounts=["A"]), api) == 0
    entry = json.loads((run_dir / "load_manifest.json").read_text())[0]
    assert entry["result"] == "loaded" and api.uploads == 1
    assert (run_dir / entry["backups"][0]).read_bytes() == news_csv(40, "old")
    # And the rollback puts the original back.
    assert load.cmd_rollback(args(run_dir, tmp_path), api) == 0
    assert active(api, ids["A"])[0]["row_count"] == 40


def test_a_rerun_with_held_back_accounts_still_completes(platform, tmp_path):
    # #5: 4 loaded, 1 held back (empty file). The rerun is not refused for
    # "1 of 1" and still refreshes the loaded ones.
    api, _db, ids = platform
    for s in "ABCDE":
        live_upload(api, ids[s], 40)
    run_dir = setup_run(tmp_path, {"A": 0, "B": 30, "C": 30, "D": 30, "E": 30})
    assert load.cmd_load(args(run_dir, tmp_path), api) == 2
    assert load.cmd_load(args(run_dir, tmp_path), api) == 2
    results = {m["account_slug"]: m["result"] for m in json.loads((run_dir / "load_manifest.json").read_text())}
    assert results["B"] == "already loaded" and results["A"].startswith("FAILED: new file has 0 rows")
    assert json.loads((run_dir / "refresh_run.json").read_text()).get("status") != "FAILED"
    assert active(api, ids["A"])[0]["row_count"] == 40


def test_the_refresh_covers_every_section_that_reads_the_news(platform, tmp_path):
    api, _db, ids = platform
    live_upload(api, ids["A"], 40)
    run_dir = setup_run(tmp_path, {"A": 30})
    assert load.cmd_load(args(run_dir, tmp_path, accounts=["A"]), api) == 0
    run = json.loads((run_dir / "refresh_run.json").read_text())
    planned = json.dumps(run)
    for node in ("news", "objection"):
        assert node in planned, node


def test_several_live_files_are_all_replaced_and_restored(platform, tmp_path):
    # #6: two active files before; one after; both back after a rollback.
    api, _db, ids = platform
    live_upload(api, ids["A"], 20, "one")
    live_upload(api, ids["A"], 25, "two")
    assert len(active(api, ids["A"])) == 2
    run_dir = setup_run(tmp_path, {"A": 30})
    assert load.cmd_load(args(run_dir, tmp_path, accounts=["A"]), api) == 0
    assert [f["row_count"] for f in active(api, ids["A"])] == [30]
    assert load.cmd_rollback(args(run_dir, tmp_path), api) == 0
    assert sorted(f["row_count"] for f in active(api, ids["A"])) == [20, 25]
    # Twice: nothing more happens.
    assert load.cmd_rollback(args(run_dir, tmp_path), api) == 0
    assert sorted(f["row_count"] for f in active(api, ids["A"])) == [20, 25]


def test_an_account_with_no_news_before_rolls_back_to_none(platform, tmp_path):
    api, _db, ids = platform
    run_dir = setup_run(tmp_path, {"A": 30})
    assert load.cmd_load(args(run_dir, tmp_path, accounts=["A"]), api) == 0
    assert load.cmd_rollback(args(run_dir, tmp_path), api) == 0
    assert active(api, ids["A"]) == []


def test_an_older_run_is_not_rolled_back_over_a_newer_one(platform, tmp_path):
    api, _db, ids = platform
    live_upload(api, ids["A"], 40)
    run1 = setup_run(tmp_path, {"A": 30}, run="run_202611")
    assert load.cmd_load(args(run1, tmp_path, accounts=["A"]), api) == 0
    run2 = setup_run(tmp_path, {"A": 31}, run="run_202612")
    assert load.cmd_load(args(run2, tmp_path, accounts=["A"]), api) == 0
    assert load.cmd_rollback(args(run1, tmp_path), api) == 2
    assert active(api, ids["A"])[0]["row_count"] == 31


def test_a_refetched_file_is_loaded_again_not_skipped(platform, tmp_path):
    # #7: the run folder must match what is live.
    api, _db, ids = platform
    live_upload(api, ids["A"], 40)
    run_dir = setup_run(tmp_path, {"A": 30})
    assert load.cmd_load(args(run_dir, tmp_path, accounts=["A"]), api) == 0
    (run_dir / "A" / "google_news.csv").write_bytes(news_csv(33, "refetched"))
    assert load.cmd_load(args(run_dir, tmp_path, accounts=["A"]), api) == 0
    assert [f["row_count"] for f in active(api, ids["A"])] == [33]
    # The rollback still goes back to the file from before the run.
    assert load.cmd_rollback(args(run_dir, tmp_path), api) == 0
    assert active(api, ids["A"])[0]["row_count"] == 40


def test_two_uploads_replacing_the_same_file_leave_one_live(platform):
    api, _db, ids = platform
    old = live_upload(api, ids["A"], 40)
    live_upload(api, ids["A"], 30, "first", replace=old["id"])
    r = api.client.post("/api/v1/accounts/%s/data" % ids["A"],
                        data={"dataset_key": "google_news", "file_id_to_replace": old["id"]},
                        files={"file": ("google_news.csv", news_csv(31, "second"), "text/csv")})
    assert r.status_code == 409
    assert len(active(api, ids["A"])) == 1


def test_two_files_uploaded_in_the_same_second_keep_their_own_bytes(platform):
    # Found by the test above: names were "<dataset>_<seconds>_<name>", so
    # the second upload overwrote the first file's bytes.
    api, _db, ids = platform
    a = live_upload(api, ids["A"], 20, "one")
    b = live_upload(api, ids["A"], 25, "two")
    for f, rows, tag in ((a, 20, "one"), (b, 25, "two")):
        r = api.client.get("/api/v1/accounts/%s/data/download/google_news" % ids["A"], params={"file_id": f["id"]})
        assert r.content == news_csv(rows, tag)


def test_an_error_after_a_landed_upload_keeps_the_true_backup(platform, tmp_path, monkeypatch):
    # Independent review: a crash after the upload, then one HTTP 500 on the
    # rerun, used to mark the entry FAILED; the next rerun then backed up the
    # NEW file and a rollback "restored" it.
    api, _db, ids = platform
    live_upload(api, ids["A"], 40)
    run_dir = setup_run(tmp_path, {"A": 30})
    api.crash_after_upload = True
    with pytest.raises(Crash):
        load.cmd_load(args(run_dir, tmp_path, accounts=["A"]), api)
    real = load.active_news_files
    calls = [0]

    def flaky(a, acc):
        calls[0] += 1
        if calls[0] == 1:
            raise load.ApiError("file list: HTTP 500")
        return real(a, acc)
    monkeypatch.setattr(load, "active_news_files", flaky)
    assert load.cmd_load(args(run_dir, tmp_path, accounts=["A"]), api) == 2
    entry = json.loads((run_dir / "load_manifest.json").read_text())[0]
    assert entry["result"] == "uploading" and "500" in entry["error"]
    # The rollback finds the landed upload and puts the original back (it no
    # longer leaves the account stuck between "run the load first" and
    # "check by hand" - third review).
    monkeypatch.setattr(load, "active_news_files", real)
    assert load.cmd_rollback(args(run_dir, tmp_path), api) == 0
    assert [f["row_count"] for f in active(api, ids["A"])] == [40]


def test_an_interrupted_reload_is_finished_by_the_next_run(platform, tmp_path, monkeypatch):
    api, _db, ids = platform
    live_upload(api, ids["A"], 40)
    run_dir = setup_run(tmp_path, {"A": 30})
    assert load.cmd_load(args(run_dir, tmp_path, accounts=["A"]), api) == 0
    (run_dir / "A" / "google_news.csv").write_bytes(news_csv(33, "refetched"))
    real = load.upload

    def crash(*_a, **_kw):
        raise Crash()
    monkeypatch.setattr(load, "upload", crash)
    with pytest.raises(Crash):
        load.cmd_load(args(run_dir, tmp_path, accounts=["A"]), api)
    monkeypatch.setattr(load, "upload", real)
    assert load.cmd_load(args(run_dir, tmp_path, accounts=["A"]), api) == 0
    assert [f["row_count"] for f in active(api, ids["A"])] == [33]
    assert load.cmd_rollback(args(run_dir, tmp_path), api) == 0
    assert [f["row_count"] for f in active(api, ids["A"])] == [40]


def test_a_refused_reload_keeps_the_loaded_accounts_rollbackable(platform, tmp_path):
    # Independent review: a refused re-load used to mark loaded accounts
    # FAILED, so the rollback restored nothing.
    api, _db, ids = platform
    for s in "ABCDE":
        live_upload(api, ids[s], 40)
    run_dir = setup_run(tmp_path, dict.fromkeys("ABCDE", 30))
    assert load.cmd_load(args(run_dir, tmp_path), api) == 0
    for s in "ABCDE":
        (run_dir / s / "google_news.csv").write_bytes(news_csv(0))
    assert load.cmd_load(args(run_dir, tmp_path), api) == 1
    entries = json.loads((run_dir / "load_manifest.json").read_text())
    assert {e["result"] for e in entries} == {"loaded"} and all("refused" in e["error"] for e in entries)
    assert load.cmd_rollback(args(run_dir, tmp_path), api) == 0
    assert [f["row_count"] for f in active(api, ids["A"])] == [40]



# --- third review: loader Mediums ---------------------------------------------------

def test_a_failed_reload_is_not_taken_for_loaded(platform, tmp_path, monkeypatch):
    api, _db, ids = platform
    live_upload(api, ids["A"], 40)
    run_dir = setup_run(tmp_path, {"A": 30})
    assert load.cmd_load(args(run_dir, tmp_path, accounts=["A"]), api) == 0
    (run_dir / "A" / "google_news.csv").write_bytes(news_csv(33, "refetched"))

    real = load.upload

    def broken(*_a, **_kw):
        raise load.ApiError("upload failed: HTTP 500")
    monkeypatch.setattr(load, "upload", broken)
    assert load.cmd_load(args(run_dir, tmp_path, accounts=["A"]), api) == 2
    monkeypatch.setattr(load, "upload", real)
    # The next run reloads (it does not say "already loaded" with the old file live).
    assert load.cmd_load(args(run_dir, tmp_path, accounts=["A"]), api) == 0
    assert [f["row_count"] for f in active(api, ids["A"])] == [33]
    entry = json.loads((run_dir / "load_manifest.json").read_text())[0]
    assert "error" not in entry                       # the old error does not outlive a good rerun


def test_a_reload_never_replaces_someone_elses_file(platform, tmp_path):
    api, _db, ids = platform
    live_upload(api, ids["A"], 40)
    run_dir = setup_run(tmp_path, {"A": 30})
    assert load.cmd_load(args(run_dir, tmp_path, accounts=["A"]), api) == 0
    live_upload(api, ids["A"], 12, "admin")            # an admin adds a file
    (run_dir / "A" / "google_news.csv").write_bytes(news_csv(33, "refetched"))
    assert load.cmd_load(args(run_dir, tmp_path, accounts=["A"]), api) == 2
    assert sorted(f["row_count"] for f in active(api, ids["A"])) == [12, 30]


def test_a_rolled_back_run_is_not_loaded_again_by_accident(platform, tmp_path):
    api, _db, ids = platform
    live_upload(api, ids["A"], 40)
    run_dir = setup_run(tmp_path, {"A": 30})
    assert load.cmd_load(args(run_dir, tmp_path, accounts=["A"]), api) == 0
    assert load.cmd_rollback(args(run_dir, tmp_path), api) == 0
    assert load.cmd_load(args(run_dir, tmp_path, accounts=["A"]), api) == 2
    assert [f["row_count"] for f in active(api, ids["A"])] == [40]
    assert load.cmd_load(args(run_dir, tmp_path, accounts=["A"], load_after_rollback=True), api) == 0
    assert [f["row_count"] for f in active(api, ids["A"])] == [30]


def test_an_upload_lost_while_the_backend_retired_the_old_file_is_finished(platform, tmp_path):
    # The backend stopped between marking the old file replaced and storing the
    # new one: no live file at all. The rerun uploads again from the backup state.
    api, db, ids = platform
    old = live_upload(api, ids["A"], 40)
    run_dir = setup_run(tmp_path, {"A": 30})
    api.crash_after_upload = True
    with pytest.raises(Crash):
        load.cmd_load(args(run_dir, tmp_path, accounts=["A"]), api)
    # Simulate that the new row never got stored: only the old file, now replaced.
    new_rows = list(db["account_data_files"].find({"account_id": ids["A"], "status": "active"}))
    for d in new_rows:
        db["account_data_files"].update_one({"_id": d["_id"]}, {"$set": {"status": "deleted"}})
    assert active(api, ids["A"]) == []
    assert load.cmd_load(args(run_dir, tmp_path, accounts=["A"]), api) == 0
    assert [f["row_count"] for f in active(api, ids["A"])] == [30]
    entry = json.loads((run_dir / "load_manifest.json").read_text())[0]
    assert (run_dir / entry["backups"][0]).read_bytes() == news_csv(40, "old") and old["id"]


def test_a_rollback_of_an_upload_that_never_landed_has_nothing_to_do(platform, tmp_path, monkeypatch):
    api, _db, ids = platform
    live_upload(api, ids["A"], 40)
    run_dir = setup_run(tmp_path, {"A": 30})

    def crash(*_a, **_kw):
        raise Crash()
    monkeypatch.setattr(load, "upload", crash)
    with pytest.raises(Crash):
        load.cmd_load(args(run_dir, tmp_path, accounts=["A"]), api)
    assert load.cmd_rollback(args(run_dir, tmp_path), api) == 0
    assert [f["row_count"] for f in active(api, ids["A"])] == [40]


def test_a_long_outage_stops_the_load(platform, tmp_path, monkeypatch):
    api, _db, ids = platform
    for s_ in "ABCDE":
        live_upload(api, ids[s_], 40)
    run_dir = setup_run(tmp_path, dict.fromkeys("ABCDE", 30))
    calls = []

    def down(*_a, **_kw):
        calls.append(1)
        raise load.ApiError("POST /accounts/x/data: the platform could not be reached")
    monkeypatch.setattr(load, "upload", down)
    assert load.cmd_load(args(run_dir, tmp_path), api) == 2
    assert len(calls) == load.UNREACHABLE_LIMIT
    results = [m["result"] for m in json.loads((run_dir / "load_manifest.json").read_text())]
    assert sum("not attempted" in str(r) for r in results) == 5 - load.UNREACHABLE_LIMIT


def test_sections_that_cannot_run_are_not_a_success():
    run = {"planned": [{"account_name": "ANZ", "cannot_run": ["objection"]}, {"account_name": "B", "cannot_run": []}]}
    assert load.cannot_run(run) == ["ANZ:objection"]


def test_after_rolling_back_an_upload_that_never_landed_the_load_does_not_upload_it(platform, tmp_path, monkeypatch):
    api, _db, ids = platform
    live_upload(api, ids["A"], 40)
    run_dir = setup_run(tmp_path, {"A": 30})
    real = load.upload

    def crash(*_a, **_kw):
        raise Crash()
    monkeypatch.setattr(load, "upload", crash)
    with pytest.raises(Crash):
        load.cmd_load(args(run_dir, tmp_path, accounts=["A"]), api)
    monkeypatch.setattr(load, "upload", real)
    assert load.cmd_rollback(args(run_dir, tmp_path), api) == 0
    assert load.cmd_load(args(run_dir, tmp_path, accounts=["A"]), api) == 2
    assert [f["row_count"] for f in active(api, ids["A"])] == [40]


def test_an_outage_while_planning_stops_the_load(platform, tmp_path, monkeypatch):
    api, _db, ids = platform
    for s_ in "ABCDE":
        live_upload(api, ids[s_], 40)
    run_dir = setup_run(tmp_path, dict.fromkeys("ABCDE", 30))
    calls = []

    def down(*_a, **_kw):
        calls.append(1)
        raise load.ApiError("GET /accounts/x/data: the platform could not be reached")
    monkeypatch.setattr(load, "active_news_files", down)
    assert load.cmd_load(args(run_dir, tmp_path), api) == 2
    assert len(calls) == load.UNREACHABLE_LIMIT


def test_rolling_back_an_upload_lost_half_way_puts_the_backup_back(platform, tmp_path, monkeypatch):
    api, db, ids = platform
    live_upload(api, ids["A"], 40)
    run_dir = setup_run(tmp_path, {"A": 30})
    real = load.upload

    def lost(*_a, **_kw):
        # The backend retired the old file, then died before storing ours.
        for d in list(db["account_data_files"].find({"account_id": ids["A"], "status": "active"})):
            db["account_data_files"].update_one({"_id": d["_id"]}, {"$set": {"status": "deleted"}})
        raise Crash()
    monkeypatch.setattr(load, "upload", lost)
    with pytest.raises(Crash):
        load.cmd_load(args(run_dir, tmp_path, accounts=["A"]), api)
    monkeypatch.setattr(load, "upload", real)
    assert active(api, ids["A"]) == []
    assert load.cmd_rollback(args(run_dir, tmp_path), api) == 0
    assert [f["row_count"] for f in active(api, ids["A"])] == [40]


def test_an_interrupted_restore_of_two_backups_is_finished_on_the_rerun(platform, tmp_path, monkeypatch):
    api, db, ids = platform
    live_upload(api, ids["A"], 40)
    live_upload(api, ids["A"], 12, "second")
    run_dir = setup_run(tmp_path, {"A": 30})
    real = load.upload

    def lost(*_a, **_kw):
        for d in list(db["account_data_files"].find({"account_id": ids["A"], "status": "active"})):
            db["account_data_files"].update_one({"_id": d["_id"]}, {"$set": {"status": "deleted"}})
        raise Crash()
    monkeypatch.setattr(load, "upload", lost)
    with pytest.raises(Crash):
        load.cmd_load(args(run_dir, tmp_path, accounts=["A"], force=True), api)
    calls = []

    def first_then_crash(*a, **kw):
        calls.append(1)
        if len(calls) == 2:
            raise Crash()
        return real(*a, **kw)
    monkeypatch.setattr(load, "upload", first_then_crash)
    with pytest.raises(Crash):
        load.cmd_rollback(args(run_dir, tmp_path), api)
    monkeypatch.setattr(load, "upload", real)
    assert load.cmd_rollback(args(run_dir, tmp_path), api) == 0
    assert sorted(f["row_count"] for f in active(api, ids["A"])) == [12, 40]



# --- fourth review: before the timer ------------------------------------------------

def test_a_file_fetched_again_after_a_landed_upload_is_loaded(platform, tmp_path, monkeypatch):
    api, _db, ids = platform
    live_upload(api, ids["A"], 40)
    run_dir = setup_run(tmp_path, {"A": 30})
    api.crash_after_upload = True
    with pytest.raises(Crash):
        load.cmd_load(args(run_dir, tmp_path, accounts=["A"]), api)
    api.crash_after_upload = False
    (run_dir / "A" / "google_news.csv").write_bytes(news_csv(35, "refetched"))
    assert load.cmd_load(args(run_dir, tmp_path, accounts=["A"]), api) == 0
    assert [f["row_count"] for f in active(api, ids["A"])] == [35]
    assert load.cmd_rollback(args(run_dir, tmp_path), api) == 0
    assert [f["row_count"] for f in active(api, ids["A"])] == [40]


def test_a_forced_small_file_is_marked_for_the_report(platform, tmp_path):
    api, _db, ids = platform
    live_upload(api, ids["A"], 40)
    run_dir = setup_run(tmp_path, {"A": 5})
    assert load.cmd_load(args(run_dir, tmp_path, accounts=["A"], force=True), api) == 0
    entry = json.loads((run_dir / "load_manifest.json").read_text())[0]
    assert entry["forced"] is True



def test_a_rollback_after_a_failed_reload_puts_the_original_back(platform, tmp_path, monkeypatch):
    # Fourth review, must-fix 2: it used to say "nothing to roll back" and
    # leave this run's file live.
    api, _db, ids = platform
    live_upload(api, ids["A"], 40)
    run_dir = setup_run(tmp_path, {"A": 30})
    assert load.cmd_load(args(run_dir, tmp_path, accounts=["A"]), api) == 0
    (run_dir / "A" / "google_news.csv").write_bytes(news_csv(33, "refetched"))
    real = load.upload

    def broken(*_a, **_kw):
        raise load.ApiError("upload failed: HTTP 500")
    monkeypatch.setattr(load, "upload", broken)
    assert load.cmd_load(args(run_dir, tmp_path, accounts=["A"]), api) == 2
    monkeypatch.setattr(load, "upload", real)
    assert load.cmd_rollback(args(run_dir, tmp_path), api) == 0
    assert [f["row_count"] for f in active(api, ids["A"])] == [40]
    assert load.cmd_load(args(run_dir, tmp_path, accounts=["A"]), api) == 2      # rolled back: refused
    assert load.cmd_load(args(run_dir, tmp_path, accounts=["A"], load_after_rollback=True), api) == 0
    assert [f["row_count"] for f in active(api, ids["A"])] == [33]
    assert load.cmd_rollback(args(run_dir, tmp_path), api) == 0                   # the backup is still there
    assert [f["row_count"] for f in active(api, ids["A"])] == [40]



def test_an_interrupted_rollback_of_a_failed_reload_is_finished(platform, tmp_path, monkeypatch):
    api, _db, ids = platform
    live_upload(api, ids["A"], 40)
    run_dir = setup_run(tmp_path, {"A": 30})
    assert load.cmd_load(args(run_dir, tmp_path, accounts=["A"]), api) == 0
    (run_dir / "A" / "google_news.csv").write_bytes(news_csv(33, "refetched"))
    real = load.upload

    def broken(*_a, **_kw):
        raise load.ApiError("upload failed: HTTP 500")
    monkeypatch.setattr(load, "upload", broken)
    assert load.cmd_load(args(run_dir, tmp_path, accounts=["A"]), api) == 2

    def crash(*_a, **_kw):
        raise Crash()
    monkeypatch.setattr(load, "upload", crash)              # the rollback dies before its upload
    with pytest.raises(Crash):
        load.cmd_rollback(args(run_dir, tmp_path), api)
    monkeypatch.setattr(load, "upload", real)
    assert load.cmd_rollback(args(run_dir, tmp_path), api) == 0
    assert [f["row_count"] for f in active(api, ids["A"])] == [40]


def test_a_rollback_of_an_account_not_in_the_run_fails(platform, tmp_path):
    api, _db, ids = platform
    live_upload(api, ids["A"], 40)
    run_dir = setup_run(tmp_path, {"A": 30})
    assert load.cmd_load(args(run_dir, tmp_path, accounts=["A"]), api) == 0
    assert load.cmd_rollback(args(run_dir, tmp_path, accounts=["A,B"]), api) == 2
    assert [f["row_count"] for f in active(api, ids["A"])] == [30]          # nothing touched
