"""The athlete's local time zone. One place, so nothing hardcodes a zone.

Resolver order: an explicit argument, then a zone detected from the most recent
Garmin sleep (or, if none, the latest activity) in the last ~2 days, then
users.goals.timezone, then GYMBRO_ATHLETE_TIMEZONE, then America/Los_Angeles.

Detection uses the UTC offset implied by Garmin's local vs GMT timestamps.
If that offset matches the configured zone's current offset, the configured
IANA name is kept (so Pacific stays America/Los_Angeles, not Etc/GMT+8).
Otherwise the offset is mapped to a fixed zone (Etc/GMT-3 for UTC+3; the
Etc/GMT sign is inverted). Travel, such as a trip to Tanzania, is picked up
from the previous night's sleep without a manual config change.

CLI (for the wake-poll scripts; prints only the zone name):

    PYTHONPATH=. python -m app.athlete_tz --print --user-id 2
"""
from __future__ import annotations

import argparse
import os
import sys
from datetime import date, datetime, timedelta, timezone
from typing import Any, Optional
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

# Used only when neither a detected offset, users.goals.timezone, nor
# GYMBRO_ATHLETE_TIMEZONE is set. Override with GYMBRO_DEFAULT_TIMEZONE.
DEFAULT_TZ = os.environ.get("GYMBRO_DEFAULT_TIMEZONE", "").strip() or "America/Los_Angeles"

# Sleep/activity rows older than this are ignored for detection.
DETECT_MAX_AGE = timedelta(hours=60)
DETECT_DATE_LOOKBACK_DAYS = 3
# Cached zone written by the --print CLI / athlete_tz.sh, for cheap shell reads.
CACHE_MAX_AGE_SEC = 6 * 3600
DEFAULT_USER_ID = os.environ.get("GYMBRO_ATHLETE_USER_ID", "").strip() or "2"

# goals JSON keys written on --print (no schema migration).
GOALS_ZONE_KEY = "detected_timezone"
GOALS_OFFSET_KEY = "detected_timezone_offset"
GOALS_DATE_KEY = "detected_timezone_on"


def valid_tz(name: Any) -> Optional[str]:
    if not isinstance(name, str) or not name.strip():
        return None
    text = name.strip()
    try:
        ZoneInfo(text)
    except (ZoneInfoNotFoundError, ValueError):
        if _parse_fixed_offset(text) is None:
            return None
    return text


def tz_from_goals(goals: Any) -> Optional[str]:
    if isinstance(goals, dict):
        for key in ("timezone", "time_zone", "tz"):
            found = valid_tz(goals.get(key))
            if found:
                return found
    return None


def configured_tz_name(goals: Any = None) -> str:
    """The zone the athlete (or env) has configured, ignoring Garmin detection."""
    return (
        tz_from_goals(goals)
        or valid_tz(os.environ.get("GYMBRO_ATHLETE_TIMEZONE"))
        or DEFAULT_TZ
    )


def resolve_tz_name(
    explicit: Optional[str] = None,
    goals: Any = None,
    detected: Optional[str] = None,
) -> str:
    """explicit argument, then a detected zone, then goals, then env, then the default."""
    return (
        valid_tz(explicit)
        or valid_tz(detected)
        or tz_from_goals(goals)
        or valid_tz(os.environ.get("GYMBRO_ATHLETE_TIMEZONE"))
        or DEFAULT_TZ
    )


def as_zone(name: Optional[str]) -> timezone | ZoneInfo:
    """A tzinfo for an IANA / Etc/GMT name, or a UTC±HH:MM fixed offset."""
    text = valid_tz(name) or DEFAULT_TZ
    try:
        return ZoneInfo(text)
    except (ZoneInfoNotFoundError, ValueError):
        fixed = _parse_fixed_offset(text)
        if fixed is not None:
            return timezone(timedelta(minutes=fixed), name=text)
        return ZoneInfo(DEFAULT_TZ)


def local_today(user_id: Any, explicit: Optional[str] = None) -> date:
    return datetime.now(as_zone(user_tz_name(user_id, explicit))).date()


def user_tz_name(
    user_id: Any,
    explicit: Optional[str] = None,
    goals: Any = None,
    persist: bool = False,
) -> str:
    """Resolve the zone for a user id. Never raises. Does not persist unless asked."""
    if valid_tz(explicit):
        return valid_tz(explicit)
    loaded_goals = goals
    if loaded_goals is None:
        loaded_goals = _load_goals(user_id)
    configured = configured_tz_name(loaded_goals)
    detected, source_date, offset_minutes = detect_zone_for_user(user_id, configured)
    name = resolve_tz_name(None, loaded_goals, detected)
    if persist and detected and user_id is not None:
        _persist_detected(user_id, loaded_goals, detected, offset_minutes, source_date)
    return name


def detect_zone_for_user(
    user_id: Any,
    configured: Optional[str] = None,
) -> tuple[Optional[str], Optional[str], Optional[int]]:
    """Return (zone_name, source_date, offset_minutes) from recent Garmin rows."""
    configured = configured or configured_tz_name()
    rows = _recent_sleep_rows(user_id)
    for row in rows:
        offset = offset_minutes_from_sleep((row or {}).get("sleep_data"))
        if offset is None:
            continue
        if not _timestamp_is_recent(_sleep_gmt((row or {}).get("sleep_data"))):
            continue
        source_date = str((row or {}).get("date") or "") or None
        return zone_for_offset(offset, configured), source_date, offset
    for row in _recent_activity_rows(user_id):
        offset = offset_minutes_from_activity(row)
        if offset is None:
            continue
        gmt = _activity_gmt(row)
        if not _timestamp_is_recent(gmt):
            continue
        source_date = None
        if gmt is not None:
            source_date = gmt.astimezone(timezone.utc).date().isoformat()
        elif (row or {}).get("start_time_local"):
            source_date = str(row.get("start_time_local"))[:10]
        return zone_for_offset(offset, configured), source_date, offset
    return None, None, None


def zone_for_offset(offset_minutes: int, configured: Optional[str] = None) -> str:
    """Map a UTC offset (minutes east of UTC) to an IANA or Etc/GMT zone."""
    configured_name = valid_tz(configured) or configured_tz_name()
    if _zone_has_offset(configured_name, offset_minutes):
        return configured_name
    return _fixed_zone_for_offset(offset_minutes)


def offset_minutes_from_sleep(payload: Any) -> Optional[int]:
    """Local minus GMT, in minutes, from a garmin_sleep.sleep_data payload."""
    data = payload if isinstance(payload, dict) else {}
    dto = data.get("dailySleepDTO") if isinstance(data.get("dailySleepDTO"), dict) else data
    for local_key, gmt_key in (
        ("sleepStartTimestampLocal", "sleepStartTimestampGMT"),
        ("sleepEndTimestampLocal", "sleepEndTimestampGMT"),
    ):
        offset = _offset_from_pair(dto.get(local_key), dto.get(gmt_key))
        if offset is not None:
            return offset
    return None


def offset_minutes_from_activity(row: Any) -> Optional[int]:
    """Local minus GMT, in minutes, from a garmin_activities row or raw_data dict."""
    raw = _activity_raw(row)
    return _offset_from_pair(
        raw.get("startTimeLocal") or (row or {}).get("start_time_local") if isinstance(row, dict) else None,
        raw.get("startTimeGMT") or raw.get("startTimeGmt"),
    )


def format_offset(offset_minutes: int) -> str:
    sign = "+" if offset_minutes >= 0 else "-"
    hours, minutes = divmod(abs(offset_minutes), 60)
    return f"{sign}{hours:02d}:{minutes:02d}"


def _fixed_zone_for_offset(offset_minutes: int) -> str:
    if offset_minutes == 0:
        return "Etc/UTC"
    hours, rem = divmod(offset_minutes, 60)
    # Etc/GMT sign is inverted: Etc/GMT-3 is UTC+3.
    if rem == 0 and -14 <= hours <= 14:
        sign = "-" if hours > 0 else "+"
        return f"Etc/GMT{sign}{abs(hours)}"
    return f"UTC{format_offset(offset_minutes)}"


def _zone_has_offset(name: str, offset_minutes: int, at: Optional[datetime] = None) -> bool:
    instant = at or datetime.now(timezone.utc)
    try:
        current = instant.astimezone(as_zone(name)).utcoffset()
    except Exception:
        return False
    if current is None:
        return False
    return int(current.total_seconds() // 60) == offset_minutes


def _offset_from_pair(local_raw: Any, gmt_raw: Any) -> Optional[int]:
    local_dt, gmt_dt = _as_naive(local_raw), _as_naive(gmt_raw)
    if local_dt is None or gmt_dt is None:
        return None
    minutes = int(round((local_dt - gmt_dt).total_seconds() / 60.0))
    if abs(minutes) > 14 * 60:
        return None
    return minutes


def _as_naive(value: Any) -> Optional[datetime]:
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        return value.replace(tzinfo=None)
    if isinstance(value, (int, float)) or (isinstance(value, str) and value.strip().lstrip("-").isdigit()):
        try:
            ms = int(float(value))
        except (TypeError, ValueError):
            return None
        if abs(ms) < 10_000_000_000:
            ms *= 1000
        try:
            return datetime.fromtimestamp(ms / 1000.0, tz=timezone.utc).replace(tzinfo=None)
        except (OSError, OverflowError, ValueError):
            return None
    if not isinstance(value, str):
        return None
    text = value.strip().replace("T", " ")
    if text.endswith("Z"):
        text = text[:-1]
    # Drop a trailing offset if present; these Garmin fields are naive wall times.
    if len(text) > 19 and (text[19] == "+" or (text[19] == "-" and text[16] == ":")):
        text = text[:19]
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M:%S.%f", "%Y-%m-%d %H:%M"):
        try:
            return datetime.strptime(text[:26].rstrip(), fmt)
        except ValueError:
            continue
    return None


def _sleep_gmt(payload: Any) -> Optional[datetime]:
    data = payload if isinstance(payload, dict) else {}
    dto = data.get("dailySleepDTO") if isinstance(data.get("dailySleepDTO"), dict) else data
    naive = _as_naive((dto or {}).get("sleepEndTimestampGMT") or (dto or {}).get("sleepStartTimestampGMT"))
    return None if naive is None else naive.replace(tzinfo=timezone.utc)


def _activity_raw(row: Any) -> dict:
    if not isinstance(row, dict):
        return {}
    raw = row.get("raw_data") or row.get("raw") or row
    return raw if isinstance(raw, dict) else {}


def _activity_gmt(row: Any) -> Optional[datetime]:
    raw = _activity_raw(row)
    naive = _as_naive(raw.get("startTimeGMT") or raw.get("startTimeGmt") or raw.get("beginTimestamp"))
    return None if naive is None else naive.replace(tzinfo=timezone.utc)


def _timestamp_is_recent(instant: Optional[datetime], now: Optional[datetime] = None) -> bool:
    if instant is None:
        # Date-window already limited the query; allow rows with a date but no GMT.
        return True
    current = now or datetime.now(timezone.utc)
    if instant.tzinfo is None:
        instant = instant.replace(tzinfo=timezone.utc)
    age = current - instant
    return timedelta(0) - timedelta(hours=1) <= age <= DETECT_MAX_AGE


def _cutoff_date() -> str:
    return (datetime.now(timezone.utc).date() - timedelta(days=DETECT_DATE_LOOKBACK_DAYS)).isoformat()


def _load_goals(user_id: Any) -> Any:
    try:
        from app.supabase_client import supabase
        if not supabase or user_id is None:
            return None
        res = supabase.table("users").select("id,goals").eq("id", user_id).limit(1).execute()
        rows = res.data or []
        return rows[0].get("goals") if rows else None
    except Exception:
        return None


def _recent_sleep_rows(user_id: Any) -> list:
    try:
        from app.supabase_client import supabase
        if not supabase or user_id is None:
            return []
        res = (
            supabase.table("garmin_sleep")
            .select("date,sleep_data,synced_at")
            .eq("user_id", user_id)
            .gte("date", _cutoff_date())
            .order("date", desc=True)
            .limit(8)
            .execute()
        )
        return list(res.data or [])
    except Exception:
        return []


def _recent_activity_rows(user_id: Any) -> list:
    try:
        from app.supabase_client import supabase
        if not supabase or user_id is None:
            return []
        res = (
            supabase.table("garmin_activities")
            .select("start_time_local,raw_data,synced_at")
            .eq("user_id", user_id)
            .gte("start_time_local", _cutoff_date())
            .order("start_time_local", desc=True)
            .limit(20)
            .execute()
        )
        return list(res.data or [])
    except Exception:
        return []


def _persist_detected(
    user_id: Any,
    goals: Any,
    zone_name: str,
    offset_minutes: Optional[int],
    source_date: Optional[str],
) -> None:
    current = dict(goals) if isinstance(goals, dict) else {}
    offset_text = format_offset(offset_minutes) if offset_minutes is not None else None
    if (
        current.get(GOALS_ZONE_KEY) == zone_name
        and current.get(GOALS_OFFSET_KEY) == offset_text
        and current.get(GOALS_DATE_KEY) == source_date
    ):
        return
    current[GOALS_ZONE_KEY] = zone_name
    if offset_text is not None:
        current[GOALS_OFFSET_KEY] = offset_text
    if source_date:
        current[GOALS_DATE_KEY] = source_date
    try:
        from app.supabase_client import supabase
        if not supabase:
            return
        supabase.table("users").update({"goals": current}).eq("id", user_id).execute()
    except Exception:
        return


def _parse_fixed_offset(name: str) -> Optional[int]:
    text = name.strip().upper().replace("UTC", "").replace("GMT", "")
    if text in {"", "Z", "0"}:
        return 0
    if not text[0] in "+-":
        return None
    sign = 1 if text[0] == "+" else -1
    rest = text[1:].replace(":", "")
    if rest.isdigit() and len(rest) in {1, 2, 4}:
        if len(rest) <= 2:
            return sign * int(rest) * 60
        return sign * (int(rest[:2]) * 60 + int(rest[2:]))
    return None


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Print the athlete's resolved time zone.")
    parser.add_argument("--print", action="store_true", dest="do_print", default=True, help="Print the zone name (default).")
    parser.add_argument("--user-id", default=DEFAULT_USER_ID, help="users.id (default 2).")
    parser.add_argument("--persist", action="store_true", default=True, help="Write detected_timezone into users.goals (default).")
    parser.add_argument("--no-persist", action="store_false", dest="persist")
    args = parser.parse_args(argv)
    # Only the zone name goes to stdout; the wake-poll scripts parse this.
    sys.stdout.write(user_tz_name(args.user_id, persist=args.persist))
    sys.stdout.write("\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
