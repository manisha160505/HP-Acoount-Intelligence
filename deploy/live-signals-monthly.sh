#!/usr/bin/env bash
# The monthly Live Signals refresh, end to end, with nobody clicking anything.
#
# Run by hp-live-signals.timer on the 1st of each month at night
# (deploy/install-live-signals-timer.sh sets that up). By hand:
#
#     deploy/live-signals-monthly.sh                 # a full run now (or resume this month's)
#     LIVE_SIGNALS_DRY_RUN=1 deploy/live-signals-monthly.sh   # fetch + report, load nothing
#     LIVE_SIGNALS_NEW_RUN=1 deploy/live-signals-monthly.sh   # a second, fresh run this month
#     journalctl -u hp-live-signals -f               # watch the timer's run
#
# Steps, each in the backend image so it uses the platform's own settings and
# keys (the backend's .env, plus EXA_API_KEY):
#   1. fetch and check the news for every account   (fetch_news.py)
#   2. upload, replacing each account's google_news file, keeping a backup,
#      and start the dashboard refresh               (load_news.py load)
#   3. write the run report and client summary, and send the report - marked
#      FAILED when anything failed, DRY RUN for a dry run   (report.py --send)
#
# Recovery: a run that stopped part-way (crash, reboot, docker down) is picked
# up by simply running this again in the same month. The fetch keeps the
# accounts it already finished, and the load skips the accounts it already
# loaded, so nothing is paid for or uploaded twice. A run is finished once
# load and report are clean (the .complete marker in its folder), also when
# the report could not be sent: then send it again with report.py --send.
#
# History: each account's file builds on the run whose file is live for it on
# the platform (runs/_state/<slug>.json, written by the load), so a month in
# which an account failed does not lose its 12 months.
#
# Undo a run:  LIVE_SIGNALS_ROLLBACK=run_YYYYMM deploy/live-signals-monthly.sh
# Refresh only (after a failed refresh):  LIVE_SIGNALS_REFRESH=run_YYYYMM deploy/live-signals-monthly.sh
#
# Settings that are not the backend's live in $LIVE_SIGNALS_ENV (default
# ~/.hp-live-signals.env, mode 600, never in the repository):
#     HP_API_BASE, HP_SERVICE_EMAIL, HP_SERVICE_PASSWORD   the service user
#     LIVE_SIGNALS_ACCOUNTS_FILE                          the 220-account list (host path)
#     LIVE_SIGNALS_REPORT_TO, SMTP_HOST, SMTP_PORT, SMTP_USER, SMTP_PASSWORD, SMTP_FROM
#     LIVE_SIGNALS_WEBHOOK_URL                            instead of SMTP, if preferred
#     LIVE_SIGNALS_LOAD_ARGS                              extra load arguments, e.g. --force
#     LIVE_SIGNALS_FULL_YEAR_MONTHS                       e.g. "1 4 7 10": search the whole year in these months
#     LIVE_SIGNALS_ACCEPT_FAILED=1                        close the month with accounts still failing
#     LIVE_SIGNALS_ACCOUNTS="SLUG ..."                     with LIVE_SIGNALS_ROLLBACK: only these accounts

set -euo pipefail
umask 077   # run files hold client news and backups: the deploy user's only

REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
STATE_DIR="${HP_LIVE_SIGNALS_STATE:-$HOME/.hp-live-signals}"
RUNS="$STATE_DIR/runs"
ENV_FILE="${LIVE_SIGNALS_ENV:-$HOME/.hp-live-signals.env}"
COMPOSE=(docker compose -f "$REPO/docker-compose.prod.yml")

log() { echo "$(date -u +%FT%TZ) live-signals: $*"; }

mkdir -p "$RUNS/_state"
exec 9>"$STATE_DIR/lock"
# Another run holds the lock: not starting is a failure worth an alert (the
# timer's OnFailure), not a silent success.
flock -n 9 || { log "another run is in progress; not starting"; exit 75; }

[[ -f "$ENV_FILE" ]] || { log "missing $ENV_FILE"; exit 1; }
set -a; source "$ENV_FILE"; set +a
: "${LIVE_SIGNALS_ACCOUNTS_FILE:?set in $ENV_FILE}"

# Run one of the scripts in a throwaway backend container, as the deploy
# user (not root), so the run files stay readable only by it. The scripts and
# the runs folder are mounted in; the account list is mounted read-only.
in_backend() {
    # One label per run: the timer's timeout cleanup removes only its own
    # containers, never a load or rollback someone started by hand.
    "${COMPOSE[@]}" run --rm --no-deps -T --user "$(id -u):$(id -g)" --label "hp-live-signals=${INVOCATION_ID:-manual}" \
        -v "$REPO/scripts/live_signals:/opt/live_signals:ro" \
        -v "$RUNS:/runs" \
        -v "$LIVE_SIGNALS_ACCOUNTS_FILE:/config/accounts.csv:ro" \
        -e HOME=/tmp \
        -e LIVE_SIGNALS_ACCOUNTS_FILE=/config/accounts.csv \
        -e LIVE_SIGNALS_BACKEND_SRC=/app/src \
        -e LIVE_SIGNALS_STATE_DIR=/runs/_state \
        -e HP_API_BASE -e HP_SERVICE_EMAIL -e HP_SERVICE_PASSWORD \
        -e LIVE_SIGNALS_REPORT_TO -e SMTP_HOST -e SMTP_PORT -e SMTP_USER -e SMTP_PASSWORD -e SMTP_FROM \
        -e LIVE_SIGNALS_WEBHOOK_URL \
        -e LIVE_SIGNALS_BATCH -e LIVE_SIGNALS_BATCH_BUCKET -e LIVE_SIGNALS_BATCH_LOCATION \
        -e LIVE_SIGNALS_BATCH_PROJECT -e LIVE_SIGNALS_BATCH_TIMEOUT_HOURS -e LIVE_SIGNALS_BATCH_MAX_WAIT_MINUTES \
        backend python "$@"
}

if [[ -n "${LIVE_SIGNALS_ROLLBACK:-}" ]]; then
    log "rolling back $LIVE_SIGNALS_ROLLBACK${LIVE_SIGNALS_ACCOUNTS:+ (accounts: $LIVE_SIGNALS_ACCOUNTS)}"
    # LIVE_SIGNALS_ACCOUNTS="SLUG_A SLUG_B" (or "A,B"): only these accounts
    # (never expanded as file names; a slug not in the run fails the rollback).
    IFS=', ' read -r -a ONLY <<<"${LIVE_SIGNALS_ACCOUNTS:-}"
    in_backend /opt/live_signals/load_news.py rollback "/runs/$LIVE_SIGNALS_ROLLBACK" --wait 240 \
        ${ONLY[@]+--accounts "${ONLY[@]}"}
    exit $?
fi
if [[ -n "${LIVE_SIGNALS_REFRESH:-}" ]]; then
    log "refresh only for $LIVE_SIGNALS_REFRESH"
    in_backend /opt/live_signals/load_news.py refresh "/runs/$LIVE_SIGNALS_REFRESH" --wait 240
    exit $?
fi

# LIVE_SIGNALS_ACCOUNTS limits a rollback only; a monthly run always covers
# every account, so refuse rather than silently pay for all of them.
if [[ -n "${LIVE_SIGNALS_ACCOUNTS:-}" ]]; then
    log "LIVE_SIGNALS_ACCOUNTS is for LIVE_SIGNALS_ROLLBACK only; for one account see the live-test commands in docs"
    exit 1
fi

DRY="${LIVE_SIGNALS_DRY_RUN:-}"
MONTH="run_$(date -u +%Y%m)"
RESUME=()
if [[ -n "$DRY" ]]; then
    NAME="dryrun_$(date -u +%Y%m%d_%H%M)"
elif [[ -n "${LIVE_SIGNALS_NEW_RUN:-}" ]]; then
    # Asked for: a second, fresh (paid) run this month.
    NAME="${MONTH}_$(date -u +%d%H%M)"
else
    # This month's newest run that has not finished is resumed; if they all
    # finished, there is nothing to do - a plain rerun must not pay for all
    # 220 accounts again.
    # Only the newest run of the month: an older unfinished one must never be
    # resumed after a newer one, or its older files would go live again.
    NEWEST="$(ls -1d "$RUNS/$MONTH" "$RUNS/${MONTH}"_* 2>/dev/null | sort | tail -1 || true)"
    if [[ -z "$NEWEST" ]]; then
        NAME="$MONTH"
    elif [[ -e "$NEWEST/.complete" ]]; then
        log "this month's run is already done; nothing to do (LIVE_SIGNALS_NEW_RUN=1 for a fresh paid run)"
        exit 0
    else
        NAME="$(basename "$NEWEST")"
        log "resuming $NAME"
        RESUME=(--resume)
    fi
fi

log "fetch -> $NAME"
status=0
# LIVE_SIGNALS_FULL_YEAR_MONTHS="1 4 7 10" (optional): in these months every
# account searches the whole year again, so a story that failed once (no text
# yet, a date not confirmed) gets another chance. Off by default.
FULL=()
MONTHS_SET="${LIVE_SIGNALS_FULL_YEAR_MONTHS:-}"
read -r -a MONTHS <<<"${MONTHS_SET//,/ }"
for m in ${MONTHS[@]+"${MONTHS[@]}"}; do
    [[ "$m" =~ ^0*([1-9]|1[0-2])$ ]] || { log "LIVE_SIGNALS_FULL_YEAR_MONTHS: '$m' is not a month (1-12)"; exit 1; }
    [[ "$((10#$m))" == "$((10#$(date -u +%m)))" ]] && FULL=(--full-year)
done
in_backend /opt/live_signals/fetch_news.py --all --out "/runs/$NAME" ${RESUME[@]+"${RESUME[@]}"} ${FULL[@]+"${FULL[@]}"} || status=$?
# 2 = some accounts failed; the others are still loaded. Anything else = the run itself broke.
if [[ $status -ne 0 && $status -ne 2 ]]; then
    log "fetch broke (exit $status); nothing loaded"
    in_backend /opt/live_signals/report.py "/runs/$NAME" --send ${DRY:+--dry-run} \
        --subject-note "fetch broke (exit $status), nothing loaded" || true
    exit 1
fi

load_status=0
if [[ -n "$DRY" ]]; then
    in_backend /opt/live_signals/load_news.py load "/runs/$NAME" --dry-run || load_status=$?
    in_backend /opt/live_signals/report.py "/runs/$NAME" --send --dry-run --load-exit "$load_status" || status=2
else
    log "load and refresh"
    # LIVE_SIGNALS_LOAD_ARGS, e.g. "--force" after checking a refused load by hand.
    # shellcheck disable=SC2086
    in_backend /opt/live_signals/load_news.py load "/runs/$NAME" --wait 240 ${LIVE_SIGNALS_LOAD_ARGS:-} || load_status=$?
    report_status=0
    in_backend /opt/live_signals/report.py "/runs/$NAME" --send --load-exit "$load_status" || report_status=$?
    # 3 = a clean run whose report could not be sent: fails the job, so the
    # alert goes out, but does not keep a finished month open.
    [[ $report_status -eq 0 ]] || status=2
    # Finished only when everything loaded; otherwise running this again this
    # month retries just what failed (finished accounts are kept, loaded ones skipped).
    # LIVE_SIGNALS_ACCEPT_FAILED=1: the accounts still failing were checked by
    # hand and the month is closed anyway (one account that keeps failing must
    # not keep the month open for ever).
    # The report decides too: an account whose searches all failed still
    # loads last month's rows, so the load alone says nothing (fourth review).
    # ACCEPT_FAILED closes a month whose load ran (some accounts failed),
    # never one whose load broke or was refused (exit 1).
    if [[ ( $load_status -eq 0 && ( $report_status -eq 0 || $report_status -eq 3 ) ) || \
          ( -n "${LIVE_SIGNALS_ACCEPT_FAILED:-}" && ( $load_status -eq 0 || $load_status -eq 2 ) ) ]]; then
        touch "$RUNS/$NAME/.complete"
    fi
fi
[[ $load_status -eq 0 ]] || status=2
log "done: $NAME (exit $status)"
exit $status
