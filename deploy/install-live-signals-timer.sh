#!/usr/bin/env bash
# One-time setup on the VM: run the Live Signals refresh once a month.
#
#     cd ~/hp && deploy/install-live-signals-timer.sh
#
# Installs a systemd timer that runs deploy/live-signals-monthly.sh on the 1st
# of each month at 01:00 UTC (night in the client's Asia-Pacific time zones),
# as the current user, who must be able to run docker. If the VM was off at
# that time, the run happens when it starts again (Persistent=true). The
# script's own lock stops two runs overlapping. Re-running this is harmless.
# If the job fails before it can send its own report, hp-live-signals-alert
# sends one from the host (deploy/live-signals-alert.sh, curl only).
#
#     systemctl list-timers hp-live-signals.timer   # next run
#     journalctl -u hp-live-signals -f              # what it did
#     sudo systemctl disable --now hp-live-signals.timer   # turn it off
#
# Before the first run, create ~/.hp-live-signals.env (mode 600) with the
# settings listed at the top of deploy/live-signals-monthly.sh, and add
# EXA_API_KEY to the backend's .env.

set -euo pipefail

REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
RUN_AS="$(id -un)"
ENV_FILE="${LIVE_SIGNALS_ENV:-$HOME/.hp-live-signals.env}"

[[ "$RUN_AS" != root ]] || { echo "run as the deploy user, not root"; exit 1; }
docker info >/dev/null 2>&1 || { echo "$RUN_AS cannot run docker"; exit 1; }
[[ -f "$ENV_FILE" ]] || { echo "create $ENV_FILE first (see deploy/live-signals-monthly.sh)"; exit 1; }
[[ "$(stat -c %a "$ENV_FILE")" == 600 ]] || { echo "$ENV_FILE holds passwords: chmod 600 it"; exit 1; }
grep -q '^EXA_API_KEY=.' "$REPO/.env" || { echo "EXA_API_KEY is missing from $REPO/.env"; exit 1; }
chmod +x "$REPO/deploy/live-signals-monthly.sh" "$REPO/deploy/live-signals-alert.sh"
# Gemini batch mode waits for batch rounds, so the service is allowed longer.
# Read the settings the way fetch_news does: the env file (what the run
# exports), then the repository's and the backend's .env files.
batch_setting() {
    local f v
    for f in "$ENV_FILE" "$REPO/.env" "$REPO/hp-backend/.env"; do
        [[ -f "$f" ]] || continue
        v="$(grep -E "^$1=" "$f" 2>/dev/null | tail -1 | cut -d= -f2- | tr -d "\"' \r" || true)"
        if [[ -n "$v" ]]; then printf '%s' "$v"; return; fi
    done
}
BATCH_MODE="$(batch_setting LIVE_SIGNALS_BATCH | tr '[:upper:]' '[:lower:]')"
BATCH_HOURS="$(batch_setting LIVE_SIGNALS_BATCH_TIMEOUT_HOURS | tr -cd '0-9.')"
BATCH_HOURS="${BATCH_HOURS%%.*}"
# With batch mode: 12h of normal work, two batch steps each possibly waiting on
# a resumed job and then a new one (4 waits of up to LIVE_SIGNALS_BATCH_TIMEOUT_HOURS,
# 6 by default), plus 2 more for the partial rounds a stuck account can cause
# (a round goes without it after MAX_WAIT of inactivity; a strict bound is not
# possible, but any failed or timed-out round turns batching off for the rest of
# the run), plus 1h each for cancelling and reading, and 4h for the normal calls
# a failed batch falls back to.
case "$BATCH_MODE" in ""|off|none) RUN_LIMIT=12h ;; *) RUN_LIMIT="$((12 + 6 * (${BATCH_HOURS:-6} + 1) + 4))h" ;; esac
command -v curl >/dev/null || { echo "curl is needed for the failure alert"; exit 1; }

sudo tee /etc/systemd/system/hp-live-signals.service >/dev/null <<EOF
[Unit]
Description=HP 220 Live Signals monthly news refresh
Wants=network-online.target
After=network-online.target docker.service
# Any failure before the job's own report (env file, docker, lock, crash).
OnFailure=hp-live-signals-alert.service

[Service]
Type=oneshot
User=$RUN_AS
Environment=HOME=$HOME
# Run files hold client news and backups: readable by the deploy user only.
UMask=0077
ExecStart=$REPO/deploy/live-signals-monthly.sh
# 220 accounts, five at a time, then the dashboard refresh (12h; with Gemini
# batch mode, more for its two batch rounds: 30h with the 6h default).
TimeoutStartSec=$RUN_LIMIT
# On a timeout systemd stops the script, but a container it started would keep
# running with the lock released; remove every container of this job.
# Only this run's containers (labelled with its invocation id), never a
# load or rollback started by hand.
ExecStopPost=/bin/sh -c 'docker ps -q --filter label=hp-live-signals=\$\$INVOCATION_ID | xargs -r docker rm -f'
EOF

sudo tee /etc/systemd/system/hp-live-signals-alert.service >/dev/null <<EOF
[Unit]
Description=Alert: the HP 220 Live Signals monthly job failed

[Service]
Type=oneshot
User=$RUN_AS
Environment=HOME=$HOME
UMask=0077
ExecStart=$REPO/deploy/live-signals-alert.sh
EOF

sudo tee /etc/systemd/system/hp-live-signals.timer >/dev/null <<EOF
[Unit]
Description=Run the HP 220 Live Signals refresh on the 1st of each month

[Timer]
OnCalendar=*-*-01 01:00:00 UTC
Persistent=true
RandomizedDelaySec=15min

[Install]
WantedBy=timers.target
EOF

sudo systemctl daemon-reload
sudo systemctl enable --now hp-live-signals.timer
systemctl list-timers hp-live-signals.timer --no-pager
