#!/usr/bin/env bash
# Runs the most recent 07:00–11:00 (resolved-zone) slot if cron never started
# it, e.g. after the box was frozen or cron was down. Quiet when there is
# nothing to do. Cron calls this every minute and at @reboot; this script
# exits immediately outside 07:00–11:59 in the athlete's resolved zone.
set -euo pipefail

source "$(dirname "${BASH_SOURCE[0]}")/athlete_tz.sh"

OPS="${GYMBRO_OPS_DIR:-/workspace/gymbro-ops}"
SLOT_DIR="$OPS/slots"
MARKER_DIR="$OPS/markers"
trigger="${1:-catchup}"

# WAKE_POLL_NOW ("YYYY-MM-DD HH:MM" or with a zone) is for tests.
read -r today h m < <(TZ="$ATHLETE_TZ" date -d "${WAKE_POLL_NOW:-now}" +'%F %H %M')
mins=$(( 10#$h * 60 + 10#$m ))
# Window: slots 07:00 through 11:00, catch-up allowed until 11:59, in ATHLETE_TZ.
(( mins >= 7 * 60 && mins < 12 * 60 )) || exit 0
# The slot minute itself belongs to cron's own entry.
if (( 10#$m % 15 == 0 && mins <= 11 * 60 )) && [[ "$trigger" == catchup ]]; then
  exit 0
fi
slot_min=$(( mins / 15 * 15 ))
(( slot_min > 11 * 60 )) && slot_min=$(( 11 * 60 ))
slot="$(printf '%02d:%02d' $(( slot_min / 60 )) $(( slot_min % 60 )))"

# Optional Metis fan-out (metis-wake.env, mode 600). Do not echo.
METIS_ENV_FILE="$OPS/metis-wake.env"
if [[ -f "$METIS_ENV_FILE" ]]; then
  set -a
  # shellcheck disable=SC1090
  source "$METIS_ENV_FILE"
  set +a
fi
metis_pending=0
if [[ -n "${METIS_WAKE_WEBHOOK_URL:-}" && -n "${METIS_WAKE_WEBHOOK_KEY:-}" ]] \
   && [[ ! -e "$MARKER_DIR/metis-wake-up-$today" ]]; then
  metis_pending=1
fi
# Skip only when every configured delivery for today is done. The Metis marker
# is independent of the Chiron marker, so a Chiron wake-up does not hide a
# Metis delivery that still needs to happen (and vice versa).
if [[ -e "$MARKER_DIR/wake-up-$today" && "$metis_pending" -eq 0 ]]; then
  exit 0
fi
[[ -e "$SLOT_DIR/$today/${slot/:/}.started" ]] && exit 0
exec "$OPS/wake_poll_cron.sh" --trigger "$trigger" --slot "$slot"
