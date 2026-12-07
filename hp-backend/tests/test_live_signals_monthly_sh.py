"""deploy/live-signals-monthly.sh, run for real with a fake `docker` (and
`flock`) that records what the job asked for: which run folder, resume or not,
"already done", dry runs, the load's exit code reaching the report, rollback.

Run: python -m pytest tests/test_live_signals_monthly_sh.py -v
"""

import os
import shutil
import subprocess
from datetime import UTC, datetime
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
SCRIPT = REPO / "deploy" / "live-signals-monthly.sh"
BASH = shutil.which("bash")
pytestmark = pytest.mark.skipif(BASH is None, reason="bash is needed")

FAKE_DOCKER = r"""#!/usr/bin/env bash
# Records "<script> <args...>" after `python`, and exits as told per script.
args=("$@"); out=""; seen=""
for a in "${args[@]}"; do
  if [[ -n "$seen" ]]; then out="$out $a"; fi
  [[ "$a" == python ]] && seen=1
done
echo "${out# }" >> "$FAKE_LOG"
case "$out" in
  *fetch_news.py*)
    # Like the real fetch: the run folder exists afterwards.
    name="${out#*--out /runs/}"; mkdir -p "$FAKE_RUNS/${name%% *}"
    exit "${FAKE_FETCH_EXIT:-0}" ;;
  *"load_news.py load"*) exit "${FAKE_LOAD_EXIT:-0}" ;;
  *report.py*) exit "${FAKE_REPORT_EXIT:-0}" ;;
esac
exit 0
"""


def posix(p: Path) -> str:
    return str(p).replace("\\", "/")


@pytest.fixture
def job(tmp_path):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for name, body in (("docker", FAKE_DOCKER), ("flock", "#!/usr/bin/env bash\nexit 0\n")):
        (bin_dir / name).write_text(body, newline="\n")
        (bin_dir / name).chmod(0o755)
    home = tmp_path / "home"
    home.mkdir()
    accounts = tmp_path / "accounts.csv"
    accounts.write_text("account_slug\n")
    env_file = home / ".hp-live-signals.env"
    env_file.write_text("LIVE_SIGNALS_ACCOUNTS_FILE=%s\n" % posix(accounts), newline="\n")
    log = tmp_path / "docker.log"
    runs = home / ".hp-live-signals" / "runs"

    def run(**extra):
        log.write_text("")
        env = {**os.environ, "HOME": posix(home), "FAKE_LOG": posix(log), "FAKE_RUNS": posix(runs),
               "PATH": posix(bin_dir) + os.pathsep + os.environ.get("PATH", ""), **extra}
        for key in ("LIVE_SIGNALS_DRY_RUN", "LIVE_SIGNALS_NEW_RUN", "LIVE_SIGNALS_ROLLBACK", "LIVE_SIGNALS_REFRESH",
                    "LIVE_SIGNALS_ACCEPT_FAILED", "LIVE_SIGNALS_LOAD_ARGS", "LIVE_SIGNALS_ACCOUNTS",
                    "INVOCATION_ID"):
            if key not in extra:
                env.pop(key, None)
        p = subprocess.run([BASH, posix(SCRIPT)], env=env, capture_output=True, text=True, timeout=60, check=False)
        calls = [line for line in log.read_text().splitlines() if line]
        return p.returncode, calls, p.stdout + p.stderr
    return run, runs


MONTH = "run_" + datetime.now(UTC).strftime("%Y%m")


def test_first_run_then_already_done(job):
    run, runs = job
    code, calls, _ = run()
    assert code == 0
    assert calls[0].startswith("/opt/live_signals/fetch_news.py --all --out /runs/%s" % MONTH)
    assert "--resume" not in calls[0]
    assert calls[1].startswith("/opt/live_signals/load_news.py load /runs/%s --wait" % MONTH)
    assert calls[2].endswith("--send --load-exit 0")
    assert (runs / MONTH / ".complete").exists()
    code, calls, out = run()
    assert code == 0 and calls == [] and "already done" in out


def test_an_unfinished_run_is_resumed_and_a_failed_load_reported(job):
    run, runs = job
    (runs / MONTH).mkdir(parents=True)
    code, calls, _ = run(FAKE_LOAD_EXIT="2")
    assert code == 2
    assert "--resume" in calls[0]
    assert calls[2].endswith("--load-exit 2")
    assert not (runs / MONTH / ".complete").exists()


def test_only_the_newest_run_of_the_month_is_resumed(job):
    # An older unfinished run must never be resumed after a newer one.
    run, runs = job
    (runs / MONTH).mkdir(parents=True)
    newer = runs / (MONTH + "_051200")
    newer.mkdir()
    (newer / ".complete").write_text("")
    code, calls, out = run()
    assert code == 0 and calls == [] and "already done" in out


def test_a_new_paid_run_needs_asking_and_a_dry_run_is_marked(job):
    run, runs = job
    (runs / MONTH).mkdir(parents=True)
    (runs / MONTH / ".complete").write_text("")
    code, calls, _ = run(LIVE_SIGNALS_NEW_RUN="1")
    assert code == 0 and "/runs/%s_" % MONTH in calls[0] and "--resume" not in calls[0]
    code, calls, _ = run(LIVE_SIGNALS_DRY_RUN="1")
    assert "/runs/dryrun_" in calls[0]
    assert "--dry-run" in calls[1] and "--dry-run" in calls[2]


def test_a_broken_fetch_loads_nothing_and_rollback_waits(job):
    run, _runs = job
    code, calls, _ = run(FAKE_FETCH_EXIT="1")
    assert code == 1 and not any("load_news.py load" in c for c in calls)
    assert "fetch broke" in calls[-1]
    code, calls, _ = run(LIVE_SIGNALS_ROLLBACK="run_202612")
    assert calls == ["/opt/live_signals/load_news.py rollback /runs/run_202612 --wait 240"]


def test_a_month_can_be_closed_with_a_known_failing_account_and_force_passed(job):
    run, runs = job
    code, calls, _ = run(FAKE_LOAD_EXIT="2")
    assert code == 2 and not (runs / MONTH / ".complete").exists()
    code, calls, _ = run(FAKE_LOAD_EXIT="2", LIVE_SIGNALS_ACCEPT_FAILED="1", LIVE_SIGNALS_LOAD_ARGS="--force")
    assert "--force" in calls[1] and (runs / MONTH / ".complete").exists()



def test_a_month_the_report_flags_is_not_closed(job):
    # Fourth review, must-fix 1: every search failed, the old rows loaded fine,
    # the report says INCOMPLETE (exit 2) - the month stays open for a rerun.
    run, runs = job
    code, _calls, _ = run(FAKE_REPORT_EXIT="2")
    assert code == 2 and not (runs / MONTH / ".complete").exists()
    code, calls, _ = run()
    assert "--resume" in calls[0]                       # the rerun retries, not "already done"
    assert (runs / MONTH / ".complete").exists()


def test_one_account_can_be_rolled_back(job):
    run, _runs = job
    code, calls, _ = run(LIVE_SIGNALS_ROLLBACK="run_202612", LIVE_SIGNALS_ACCOUNTS="ANZ_NZ")
    assert code == 0 and calls == ["/opt/live_signals/load_news.py rollback /runs/run_202612 --wait 240 --accounts ANZ_NZ"]


def test_the_timeout_cleanup_removes_only_its_own_containers():
    script = SCRIPT.read_text(encoding="utf-8")
    unit = (REPO / "deploy" / "install-live-signals-timer.sh").read_text(encoding="utf-8")
    assert '--label "hp-live-signals=${INVOCATION_ID:-manual}"' in script
    assert "label=hp-live-signals=\\$\\$INVOCATION_ID" in unit



def test_accept_failed_never_closes_a_month_whose_load_broke(job):
    run, runs = job
    code, _calls, _ = run(FAKE_LOAD_EXIT="1", LIVE_SIGNALS_ACCEPT_FAILED="1")
    assert code == 2 and not (runs / MONTH / ".complete").exists()


def test_accounts_outside_a_rollback_are_refused_not_ignored(job):
    run, _runs = job
    code, calls, out = run(LIVE_SIGNALS_ACCOUNTS="ANZ_NZ")
    assert code == 1 and calls == [] and "ROLLBACK only" in out


def test_account_names_are_not_expanded_as_files(job):
    run, _runs = job
    _code, calls, _ = run(LIVE_SIGNALS_ROLLBACK="run_202612", LIVE_SIGNALS_ACCOUNTS="*")
    assert calls == ["/opt/live_signals/load_news.py rollback /runs/run_202612 --wait 240 --accounts *"]



def test_rollback_accounts_may_be_comma_separated(job):
    run, _runs = job
    _code, calls, _ = run(LIVE_SIGNALS_ROLLBACK="run_202612", LIVE_SIGNALS_ACCOUNTS="A,B")
    assert calls == ["/opt/live_signals/load_news.py rollback /runs/run_202612 --wait 240 --accounts A B"]


def test_a_report_that_was_not_sent_fails_the_job_but_closes_the_month(job):
    run, runs = job
    code, _calls, _ = run(FAKE_REPORT_EXIT="3")
    assert code == 2 and (runs / MONTH / ".complete").exists()


def test_a_chosen_month_searches_the_whole_year(job):
    run, _runs = job
    this_month = str(datetime.now(UTC).month)
    other = str(datetime.now(UTC).month % 12 + 1)
    code, calls, _ = run(LIVE_SIGNALS_FULL_YEAR_MONTHS="%s 0%s" % (other, this_month))
    assert code == 0 and "--full-year" in calls[0]
    code, calls, _ = run(LIVE_SIGNALS_FULL_YEAR_MONTHS=other, LIVE_SIGNALS_NEW_RUN="1")
    assert "--full-year" not in calls[0]



def test_months_may_be_given_with_commas_and_junk_stops_the_run(job):
    run, _runs = job
    this_month = str(datetime.now(UTC).month)
    code, calls, _ = run(LIVE_SIGNALS_FULL_YEAR_MONTHS="13,%s" % this_month)
    assert code != 0 and calls == []                        # 13 is not a month: nothing runs
    code, calls, _ = run(LIVE_SIGNALS_FULL_YEAR_MONTHS="1,%s" % this_month)
    assert code == 0 and "--full-year" in calls[0]
