#!/usr/bin/env bash
# Copy these scripts into /workspace/gymbro-ops and (re)install the crontab.
# Run from a pulled /workspace/gymbro-prod. Backs up what it replaces.
# Optional: Metis morning-brief fan-out. If /workspace/gymbro-ops/metis-wake.env
# (mode 600, not in git) sets both METIS_WAKE_WEBHOOK_URL and
# METIS_WAKE_WEBHOOK_KEY, each wake_up event is also POSTed there, at most once
# per day (marker markers/metis-wake-up-<date>), independently of Chiron's
# wake-up-<date> marker. This installer does not create or touch that file.
set -euo pipefail
SRC="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
OPS="${GYMBRO_OPS_DIR:-/workspace/gymbro-ops}"
bak="$OPS/backup-$(date +%Y%m%d-%H%M%S)"
mkdir -p "$bak"
for f in wake_poll_cron.sh wake_poll_catchup.sh ensure_cron.sh athlete_tz.sh crontab.installed; do
  [[ -e "$OPS/$f" ]] && cp -p "$OPS/$f" "$bak/"
done
install -m 755 "$SRC/wake_poll_cron.sh" "$SRC/wake_poll_catchup.sh" "$SRC/ensure_cron.sh" "$SRC/athlete_tz.sh" "$OPS/"
install -m 644 "$SRC/crontab" "$OPS/crontab.installed"
"$OPS/ensure_cron.sh"
crontab -l
echo "installed; previous files in $bak"
