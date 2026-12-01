#!/usr/bin/env bash
# The monthly Live Signals refresh, end to end, with nobody clicking anything.
#
# Run by hp-live-signals.timer on the 1st of each month at night
# (deploy/install-live-signals-timer.sh sets that up). By hand:
#
#     deploy/live-signals-monthly.sh                 # a full run now
#     LIVE_SIGNALS_DRY_RUN=1 deploy/live-signals-monthly.sh   # fetch + report, load nothing
#     journalctl -u hp-live-signals -f               # watch the timer's run
#
# Steps, each in the backend image so it uses the platform's own settings and
# keys (the backend's .env, plus EXA_API_KEY):
#   1. fetch and check the news for every account   (fetch_news.py)
#   2. upload, replacing each account's google_news file, keeping a backup,
#      and start the dashboard refresh               (load_news.py load)
#   3. write the run report and client summary, and send the report - marked
#      FAILED when anything failed                   (report.py --send)
#
# One instance at a time (a lock), so a slow month cannot overlap the next.
# Undo a run:  LIVE_SIGNALS_ROLLBACK=run_YYYYMM deploy/live-signals-monthly.sh
#
# Settings that are not the backend's live in $LIVE_SIGNALS_ENV (default
# ~/.hp-live-signals.env, mode 600, never in the repository):
#     HP_API_BASE, HP_SERVICE_EMAIL, HP_SERVICE_PASSWORD   the service user
#     LIVE_SIGNALS_ACCOUNTS_FILE                          the 220-account list (host path)
#     LIVE_SIGNALS_REPORT_TO, SMTP_HOST, SMTP_PORT, SMTP_USER, SMTP_PASSWORD, SMTP_FROM
#     LIVE_SIGNALS_WEBHOOK_URL                            instead of SMTP, if preferred

set -euo pipefail

REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
STATE_DIR="${HP_LIVE_SIGNALS_STATE:-$HOME/.hp-live-signals}"
RUNS="$STATE_DIR/runs"
ENV_FILE="${LIVE_SIGNALS_ENV:-$HOME/.hp-live-signals.env}"
COMPOSE=(docker compose -f "$REPO/docker-compose.prod.yml")

log() { echo "$(date -u +%FT%TZ) live-signals: $*"; }

mkdir -p "$RUNS"
exec 9>"$STATE_DIR/lock"
flock -n 9 || { log "another run is in progress; not starting"; exit 0; }

[[ -f "$ENV_FILE" ]] || { log "missing $ENV_FILE"; exit 1; }
set -a; source "$ENV_FILE"; set +a
: "${LIVE_SIGNALS_ACCOUNTS_FILE:?set in $ENV_FILE}"

# Run one of the scripts in a throwaway backend container. The scripts and the
# runs folder are mounted in; the account list is mounted read-only.
in_backend() {
    "${COMPOSE[@]}" run --rm --no-deps -T \
        -v "$REPO/scripts/live_signals:/opt/live_signals:ro" \
        -v "$RUNS:/runs" \
        -v "$LIVE_SIGNALS_ACCOUNTS_FILE:/config/accounts.csv:ro" \
        -e LIVE_SIGNALS_ACCOUNTS_FILE=/config/accounts.csv \
        -e LIVE_SIGNALS_BACKEND_SRC=/app/src \
        -e HP_API_BASE -e HP_SERVICE_EMAIL -e HP_SERVICE_PASSWORD \
        -e LIVE_SIGNALS_REPORT_TO -e SMTP_HOST -e SMTP_PORT -e SMTP_USER -e SMTP_PASSWORD -e SMTP_FROM \
        -e LIVE_SIGNALS_WEBHOOK_URL \
        backend python "$@"
}

if [[ -n "${LIVE_SIGNALS_ROLLBACK:-}" ]]; then
    log "rolling back $LIVE_SIGNALS_ROLLBACK"
    in_backend /opt/live_signals/load_news.py rollback "/runs/$LIVE_SIGNALS_ROLLBACK"
    exit $?
fi

NAME="run_$(date -u +%Y%m)"
[[ ! -e "$RUNS/$NAME/load_manifest.json" ]] || NAME="${NAME}_$(date -u +%d%H%M)"
# Last month's run that reached the platform: the rolling 12 months and the backup.
PREVIOUS="$(ls -1d "$RUNS"/run_* 2>/dev/null | while read -r d; do
    [[ -f "$d/load_manifest.json" ]] && basename "$d"; done | sort | tail -1 || true)"
PREV_ARGS=(); [[ -z "$PREVIOUS" ]] || PREV_ARGS=(--previous-run "/runs/$PREVIOUS")

log "fetch -> $NAME (previous: ${PREVIOUS:-none})"
status=0
in_backend /opt/live_signals/fetch_news.py --all --out "/runs/$NAME" "${PREV_ARGS[@]}" || status=$?
# 2 = some accounts failed; the others are still loaded. Anything else = the run itself broke.
if [[ $status -ne 0 && $status -ne 2 ]]; then
    log "fetch broke (exit $status); nothing loaded"
    in_backend /opt/live_signals/report.py "/runs/$NAME" --send --subject-note "fetch broke, nothing loaded" || true
    exit 1
fi

if [[ -n "${LIVE_SIGNALS_DRY_RUN:-}" ]]; then
    in_backend /opt/live_signals/load_news.py load "/runs/$NAME" --dry-run "${PREV_ARGS[@]}" || status=2
else
    log "load and refresh"
    in_backend /opt/live_signals/load_news.py load "/runs/$NAME" --wait 240 "${PREV_ARGS[@]}" || status=2
fi

in_backend /opt/live_signals/report.py "/runs/$NAME" --send || status=2
log "done: $NAME (exit $status)"
exit $status
