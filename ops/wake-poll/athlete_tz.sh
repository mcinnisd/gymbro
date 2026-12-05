# Sourced by the wake-poll scripts. Sets ATHLETE_TZ to the athlete's resolved
# IANA (or Etc/GMT) zone so slot windows, log stamps and the once-per-day
# marker all use the same local time.
#
# Resolution is done by `python -m app.athlete_tz --print` (recent Garmin
# offset, then goals.timezone, then GYMBRO_ATHLETE_TIMEZONE, then
# America/Los_Angeles). A short-lived cache keeps out-of-window exits cheap.
# A pre-set ATHLETE_TZ, if valid, is left alone (tests and manual overrides).
_ops="${GYMBRO_OPS_DIR:-/workspace/gymbro-ops}"
_root="${GYMBRO_PROD_ROOT:-/workspace/gymbro-prod}"
_cache="$_ops/athlete-tz.cache"
_valid_tz() {
  local name="${1:-}"
  [[ -n "$name" ]] || return 1
  [[ -e "/usr/share/zoneinfo/$name" ]] && return 0
  [[ "$name" == Etc/GMT* || "$name" == Etc/UTC || "$name" == UTC || "$name" == UTC[+-]* ]] && return 0
  return 1
}

if ! _valid_tz "${ATHLETE_TZ:-}"; then
  ATHLETE_TZ=""
  if [[ -f "$_cache" ]]; then
    _zone="$(sed -n '1p' "$_cache" | tr -d '[:space:]')"
    _cached_at="$(sed -n '2p' "$_cache" | tr -d '[:space:]')"
    _now="$(date +%s)"
    if _valid_tz "$_zone" && [[ "$_cached_at" =~ ^[0-9]+$ ]] && (( _now - _cached_at < 21600 )); then
      ATHLETE_TZ="$_zone"
    fi
    unset _zone _cached_at _now
  fi
  if [[ -z "$ATHLETE_TZ" ]]; then
    _py="$_root/.venv/bin/python"
    if [[ -x "$_py" && -f "$_root/.env" ]]; then
      set -a
      # shellcheck disable=SC1091
      source "$_root/.env"
      if [[ -f "$_ops/wake.env" ]]; then
        # shellcheck disable=SC1091
        source "$_ops/wake.env"
      fi
      set +a
      _detected="$(
        cd "$_root" && PYTHONPATH=. "$_py" -m app.athlete_tz --print --user-id "${GYMBRO_ATHLETE_USER_ID:-2}" 2>/dev/null | tail -n 1 | tr -d '[:space:]' || true
      )"
      if _valid_tz "$_detected"; then
        ATHLETE_TZ="$_detected"
        mkdir -p "$_ops"
        printf '%s\n%s\n' "$ATHLETE_TZ" "$(date +%s)" >"$_cache"
      fi
      unset _detected
    fi
    unset _py
  fi
  if [[ -z "$ATHLETE_TZ" ]]; then
    ATHLETE_TZ="${GYMBRO_ATHLETE_TIMEZONE:-}"
    if [[ -z "$ATHLETE_TZ" && -f "$_ops/wake.env" ]]; then
      ATHLETE_TZ="$(sed -n 's/^\(export \)\{0,1\}GYMBRO_ATHLETE_TIMEZONE=//p' "$_ops/wake.env" | tail -n 1 | tr -d "\"' \r")"
    fi
    ATHLETE_TZ="${ATHLETE_TZ:-America/Los_Angeles}"
    if ! _valid_tz "$ATHLETE_TZ"; then
      ATHLETE_TZ="America/Los_Angeles"
    fi
  fi
fi
export ATHLETE_TZ
unset _ops _root _cache
unset -f _valid_tz
