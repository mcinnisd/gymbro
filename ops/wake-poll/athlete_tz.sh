# Sourced by the wake-poll scripts. Sets ATHLETE_TZ to the athlete's current
# IANA time zone so slot windows, log stamps and the once-per-day marker all use
# local time, not a hardcoded zone.
#
# Order: GYMBRO_ATHLETE_TIMEZONE in the environment, then in wake.env, then
# America/Los_Angeles. The cron script passes it to wake-poll via --timezone, so the
# shell and Python agree; also set users.goals.timezone to the same zone for the MCP tools.
# Change it when the athlete changes zone, and change CRON_TZ in the crontab to match.
_ops="${GYMBRO_OPS_DIR:-/workspace/gymbro-ops}"
ATHLETE_TZ="${GYMBRO_ATHLETE_TIMEZONE:-}"
if [[ -z "$ATHLETE_TZ" && -f "$_ops/wake.env" ]]; then
  ATHLETE_TZ="$(sed -n 's/^\(export \)\{0,1\}GYMBRO_ATHLETE_TIMEZONE=//p' "$_ops/wake.env" | tail -n 1 | tr -d "\"' \r")"
fi
ATHLETE_TZ="${ATHLETE_TZ:-America/Los_Angeles}"
# An unknown zone makes date fall back to UTC silently; refuse it instead.
if [[ ! -e "/usr/share/zoneinfo/$ATHLETE_TZ" ]]; then
  ATHLETE_TZ="America/Los_Angeles"
fi
export ATHLETE_TZ
unset _ops
