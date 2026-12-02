#!/usr/bin/env bash
# Sent by systemd when the monthly Live Signals job fails before it could send
# its own report (missing env file, docker down, the lock, a crash): the
# timer's OnFailure= runs this on the host, without docker or Python.
#
# Uses the same settings file as the job: LIVE_SIGNALS_WEBHOOK_URL, or
# SMTP_HOST/SMTP_PORT/SMTP_USER/SMTP_PASSWORD/SMTP_FROM with
# LIVE_SIGNALS_REPORT_TO. Needs curl.

set -uo pipefail
umask 077
ENV_FILE="${LIVE_SIGNALS_ENV:-$HOME/.hp-live-signals.env}"
[[ -f "$ENV_FILE" ]] && { set -a; source "$ENV_FILE"; set +a; }

HOST="$(hostname)"
SUBJECT="FAILED - HP220 Live Signals monthly job on $HOST"
TEXT="The monthly Live Signals job failed on $HOST at $(date -u +%FT%TZ) before sending its report.
Last log lines:

$(journalctl -u hp-live-signals --no-pager -n 30 2>/dev/null || echo '(journal not readable)')

Running deploy/live-signals-monthly.sh again this month resumes the run."

if [[ -n "${LIVE_SIGNALS_WEBHOOK_URL:-}" ]]; then
    payload="$(printf '%s\n%s' "*$SUBJECT*" "$TEXT" | head -c 3500 | tr '\t\r' '  ' | tr -d '\000-\010\013\014\016-\037' | sed 's/\\/\\\\/g; s/"/\\"/g' | awk '{printf "%s\\n", $0}')"
    # The webhook URL carries its secret token: given to curl through a file
    # only this user can read, never on the command line.
    cfg="$(mktemp)"
    printf 'url = "%s"\n' "$LIVE_SIGNALS_WEBHOOK_URL" >"$cfg"
    curl -fsS -m 60 -K "$cfg" -H 'Content-Type: application/json' -d "{\"text\": \"$payload\"}" >/dev/null
    rc=$?
    rm -f "$cfg"
    exit $rc
fi
if [[ -n "${SMTP_HOST:-}" && -n "${LIVE_SIGNALS_REPORT_TO:-}" ]]; then
    FROM="${SMTP_FROM:-${SMTP_USER:-}}"
    rcpts=()
    IFS=',' read -ra to <<<"$LIVE_SIGNALS_REPORT_TO"
    for r in "${to[@]}"; do r="${r// /}"; [[ -n "$r" ]] && rcpts+=(--mail-rcpt "$r"); done
    msg="$(mktemp)"; netrc="$(mktemp)"
    printf 'From: %s\nTo: %s\nSubject: %s\n\n%s\n' "$FROM" "$LIVE_SIGNALS_REPORT_TO" "$SUBJECT" "$TEXT" >"$msg"
    # The password goes through a file only it can read, never the command line.
    printf 'machine %s login %s password %s\n' "$SMTP_HOST" "${SMTP_USER:-}" "${SMTP_PASSWORD:-}" >"$netrc"
    curl -fsS -m 60 --ssl-reqd "smtp://$SMTP_HOST:${SMTP_PORT:-587}" --netrc-file "$netrc" \
        --mail-from "$FROM" "${rcpts[@]}" --upload-file "$msg"
    rc=$?
    rm -f "$msg" "$netrc"
    exit $rc
fi
echo "live-signals alert: no webhook or SMTP configured in $ENV_FILE" >&2
exit 1
