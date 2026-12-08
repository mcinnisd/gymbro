#!/usr/bin/env bash
# Production wake poll for Chiron. Runs wake-poll for users.id=2 from
# /workspace/gymbro-prod and, at most once per local sleep date, POSTs a
# wake_up event to CHIRON_WAKE_WEBHOOK_URL when that result is state=up.
# The same event is also fanned out to Metis's morning-brief webhook
# (METIS_WAKE_WEBHOOK_URL / METIS_WAKE_WEBHOOK_KEY from metis-wake.env) under
# its own once-per-day marker. The two deliveries are independent.
#
# Every invocation logs a START line with its 15-minute slot before anything
# else, and an END line with the exit code, so a skipped slot shows up as a
# missing START. wake_poll_catchup.sh re-runs a slot cron missed. See
# ops/wake-poll/README.md. Usage:
#   wake_poll_cron.sh [--trigger cron|catchup|manual] [--slot HH:MM]
set -euo pipefail

source "$(dirname "${BASH_SOURCE[0]}")/athlete_tz.sh"
ROOT="${GYMBRO_PROD_ROOT:-/workspace/gymbro-prod}"
OPS="${GYMBRO_OPS_DIR:-/workspace/gymbro-ops}"
LOG="$OPS/wake-poll.log"
LOCK="$OPS/wake_poll_cron.lock"
ENV_FILE="$OPS/wake.env"
MARKER_DIR="$OPS/markers"
SLOT_DIR="$OPS/slots"
USER_ID=2

trigger=manual
slot=""
while [[ $# -gt 0 ]]; do
  case "$1" in
    --trigger) trigger="$2"; shift 2 ;;
    --slot) slot="$2"; shift 2 ;;
    *) echo "unknown arg: $1" >&2; exit 2 ;;
  esac
done

# Local date/time in the resolved zone. WAKE_POLL_NOW is for tests.
_now="${WAKE_POLL_NOW:-now}"
ts="$(TZ="$ATHLETE_TZ" date -d "$_now" +'%Y-%m-%d %H:%M:%S %Z')"
today="$(TZ="$ATHLETE_TZ" date -d "$_now" +%F)"
read -r h m < <(TZ="$ATHLETE_TZ" date -d "$_now" +'%H %M')
mins=$(( 10#$h * 60 + 10#$m ))
# Cron now fires around the clock; only 07:00–11:00 local is a real slot.
# Catch-up already applied the same window. Manual runs are allowed anytime.
if [[ "$trigger" != "manual" ]]; then
  if (( mins < 7 * 60 || mins > 11 * 60 )); then
    exit 0
  fi
fi
if [[ -z "$slot" ]]; then
  # Floor to the 15-minute slot this run belongs to.
  slot="$(printf '%02d:%02d' "$((10#$h))" "$(( (10#$m / 15) * 15 ))")"
  if [[ "$trigger" == "cron" ]] && (( 10#$m % 15 != 0 || mins > 11 * 60 )); then
    exit 0
  fi
fi
unset _now

mkdir -p "$MARKER_DIR" "$OPS" "$SLOT_DIR"
slot_key="$SLOT_DIR/$today/${slot/:/}"
mkdir -p "$SLOT_DIR/$today"

echo "[$ts] START slot=$today $slot trigger=$trigger pid=$$" >>"$LOG"
# A paused box does not advance its boot clock, so btime moves later by the
# time it was frozen. Log the jump so missed slots have an explanation.
btime="$(awk '/^btime/{print $2}' /proc/stat 2>/dev/null || true)"
if [[ -n "$btime" && -f "$OPS/.last_btime" ]]; then
  prev="$(cat "$OPS/.last_btime" 2>/dev/null || echo "$btime")"
  if [[ "$prev" =~ ^[0-9]+$ ]] && (( btime - prev > 120 )); then
    echo "[$ts] box was frozen ~$(( (btime - prev) / 60 )) min since the previous run" >>"$LOG"
  fi
fi
[[ -n "$btime" ]] && echo "$btime" >"$OPS/.last_btime"
: >"$slot_key.started"

finish() {
  local rc="${1:-$?}"
  echo "$rc" >"$slot_key.done"
  echo "[$(TZ="$ATHLETE_TZ" date +'%Y-%m-%d %H:%M:%S %Z')] END slot=$today $slot trigger=$trigger exit=$rc" >>"$LOG"
}
trap 'finish $?' EXIT

exec 9>"$LOCK"
if ! flock -n 9; then
  echo "[$ts] skipped: another poll is running" >>"$LOG"
  exit 0
fi

if [[ ! -x "$ROOT/.venv/bin/python" ]]; then
  echo "[$ts] error: missing $ROOT/.venv/bin/python" >>"$LOG"
  exit 1
fi
if [[ ! -f "$ROOT/.env" ]]; then
  echo "[$ts] error: missing $ROOT/.env" >>"$LOG"
  exit 1
fi

set -a
# Prod secrets for Garmin decrypt + Supabase. Do not echo.
# shellcheck disable=SC1091
source "$ROOT/.env"
if [[ -f "$ENV_FILE" ]]; then
  # shellcheck disable=SC1091
  source "$ENV_FILE"
fi
METIS_ENV_FILE="$OPS/metis-wake.env"
if [[ -f "$METIS_ENV_FILE" ]]; then
  # Optional second webhook (Metis morning brief). Do not echo.
  # shellcheck disable=SC1091
  source "$METIS_ENV_FILE"
fi
set +a

tmp_out="$(mktemp)"
tmp_err="$(mktemp)"
tmp_vars="$(mktemp)"
cleanup() { rm -f "$tmp_out" "$tmp_err" "$tmp_vars"; }
trap 'rc=$?; cleanup; finish "$rc"' EXIT

set +e
(
  cd "$ROOT"
  PYTHONPATH=. .venv/bin/python -m app.garmin.cli wake-poll --user-id "$USER_ID" --timezone "$ATHLETE_TZ" --json
) >"$tmp_out" 2>"$tmp_err"
rc=$?
set -e

{
  echo "[$ts] exit=$rc"
  if [[ -s "$tmp_err" ]]; then
    # Flask limiter warning is noise; keep anything else.
    grep -v 'flask_limiter' "$tmp_err" | sed 's/^/  stderr: /' || true
  fi
  sed 's/^/  /' "$tmp_out"
} >>"$LOG"

if [[ "$rc" -ne 0 ]]; then
  exit "$rc"
fi

# Parse the JSON object from stdout (ignore any leading non-JSON lines).
"$ROOT/.venv/bin/python" - "$tmp_out" "$tmp_vars" <<'PY'
import json, shlex, sys
from pathlib import Path
raw = Path(sys.argv[1]).read_text()
start = raw.find("{")
end = raw.rfind("}")
if start < 0 or end < start:
    raise SystemExit("no JSON in wake-poll output")
data = json.loads(raw[start:end + 1])

def emit(key, value):
    if value is None:
        value = ""
    return f"{key}={shlex.quote(str(value))}"

Path(sys.argv[2]).write_text("\n".join([
    emit("WAKE_STATE", data.get("state") or ""),
    emit("WAKE_SIGNAL", data.get("signal") or ""),
    emit("WAKE_TIME", data.get("wake_time") or ""),
    emit("WAKE_DATE", data.get("sleep_date") or ""),
]) + "\n")
PY
# shellcheck disable=SC1090
source "$tmp_vars"

if [[ "${WAKE_STATE:-}" != "up" ]]; then
  exit 0
fi

day="${WAKE_DATE:-}"
if [[ -z "$day" ]]; then
  day="$(TZ="$ATHLETE_TZ" date +%F)"
fi
marker="$MARKER_DIR/wake-up-$day"
metis_marker="$MARKER_DIR/metis-wake-up-$day"

chiron_done=0
[[ -e "$marker" ]] && chiron_done=1
metis_configured=0
if [[ -n "${METIS_WAKE_WEBHOOK_URL:-}" && -n "${METIS_WAKE_WEBHOOK_KEY:-}" ]]; then
  metis_configured=1
fi
metis_done=0
[[ -e "$metis_marker" ]] && metis_done=1

if [[ "$chiron_done" -eq 1 ]]; then
  echo "[$ts] already notified for $day (marker exists)" >>"$LOG"
fi
# Nothing left to deliver today: same exit as before when Metis is not set up.
if [[ "$chiron_done" -eq 1 ]] && { [[ "$metis_configured" -eq 0 ]] || [[ "$metis_done" -eq 1 ]]; }; then
  exit 0
fi

url="${CHIRON_WAKE_WEBHOOK_URL:-}"
key="${CHIRON_WAKE_WEBHOOK_KEY:-}"
if [[ "$chiron_done" -eq 0 && -z "$url" ]]; then
  echo "[$ts] state=up date=$day; webhook unset, skipping POST" >>"$LOG"
  chiron_done=1  # nothing to send to Chiron; do not fail, still try Metis
fi

payload="$(
  WAKE_DATE="$day" WAKE_SIGNAL="${WAKE_SIGNAL:-}" WAKE_TIME="${WAKE_TIME:-}" \
  "$ROOT/.venv/bin/python" - <<'PY'
import json, os
print(json.dumps({
    "event": "wake_up",
    "date": os.environ.get("WAKE_DATE") or "",
    "signal": os.environ.get("WAKE_SIGNAL") or "",
    "wake_time": os.environ.get("WAKE_TIME") or "",
}))
PY
)"

# POST $payload to $1 (url) with bearer $2 (key); body goes to $3.
# Prints the HTTP status. Never prints the URL or key.
post_webhook() {
  curl -sS -o "$3" -w '%{http_code}' \
    -X POST "$1" \
    -H 'Content-Type: application/json' \
    -H "Authorization: Bearer $2" \
    --max-time 15 \
    --data "$payload"
}

ok_status() {
  [[ "$1" == 200 || "$1" == 201 || "$1" == 202 || "$1" == 204 ]]
}

chiron_rc=0
if [[ "$chiron_done" -eq 0 ]]; then
  set +e
  http_code="$(post_webhook "$url" "$key" /tmp/wake-webhook-body.txt)"
  post_rc=$?
  set -e
  if [[ "$post_rc" -ne 0 ]]; then
    echo "[$ts] webhook POST failed to start for $day" >>"$LOG"
    chiron_rc=1
  elif ! ok_status "$http_code"; then
    echo "[$ts] webhook POST failed date=$day http=$http_code" >>"$LOG"
    chiron_rc=1
  else
    printf '%s\n' "$ts" >"$marker"
    echo "[$ts] posted wake_up date=$day signal=${WAKE_SIGNAL:-} wake_time=${WAKE_TIME:-} http=$http_code" >>"$LOG"
  fi
fi

# Fan-out to Metis. Runs whether or not the Chiron POST above succeeded.
# Its result never changes this script's exit code or the Chiron marker; a
# failure leaves metis-wake-up-$day unwritten so a later slot retries Metis only.
if [[ "$metis_configured" -eq 1 && "$metis_done" -eq 0 ]]; then
  metis_body="$(mktemp)"
  set +e
  metis_http="$(post_webhook "$METIS_WAKE_WEBHOOK_URL" "$METIS_WAKE_WEBHOOK_KEY" "$metis_body")"
  metis_rc=$?
  set -e
  rm -f "$metis_body"
  if [[ "$metis_rc" -ne 0 ]]; then
    echo "[$ts] metis webhook POST failed to start date=$day (curl exit=$metis_rc)" >>"$LOG"
  elif ! ok_status "$metis_http"; then
    echo "[$ts] metis webhook POST failed date=$day http=$metis_http" >>"$LOG"
  else
    printf '%s\n' "$ts" >"$metis_marker"
    echo "[$ts] metis posted wake_up date=$day signal=${WAKE_SIGNAL:-} wake_time=${WAKE_TIME:-} http=$metis_http" >>"$LOG"
  fi
fi

exit "$chiron_rc"
