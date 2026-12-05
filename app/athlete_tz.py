"""The athlete's local time zone. One place, so nothing hardcodes a zone."""
from __future__ import annotations

import os
from datetime import date, datetime
from typing import Any, Optional
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

# Used only when neither users.goals.timezone nor GYMBRO_ATHLETE_TIMEZONE is set.
# David is on Pacific time now; override with GYMBRO_DEFAULT_TIMEZONE when that changes.
DEFAULT_TZ = os.environ.get("GYMBRO_DEFAULT_TIMEZONE", "").strip() or "America/Los_Angeles"


def valid_tz(name: Any) -> Optional[str]:
    if not isinstance(name, str) or not name.strip():
        return None
    try:
        ZoneInfo(name.strip())
    except (ZoneInfoNotFoundError, ValueError):
        return None
    return name.strip()


def tz_from_goals(goals: Any) -> Optional[str]:
    if isinstance(goals, dict):
        for key in ("timezone", "time_zone", "tz"):
            found = valid_tz(goals.get(key))
            if found:
                return found
    return None


def resolve_tz_name(explicit: Optional[str] = None, goals: Any = None) -> str:
    """explicit argument, then goals.timezone, then GYMBRO_ATHLETE_TIMEZONE, then the default."""
    return (
        valid_tz(explicit)
        or tz_from_goals(goals)
        or valid_tz(os.environ.get("GYMBRO_ATHLETE_TIMEZONE"))
        or DEFAULT_TZ
    )


def user_tz_name(user_id: Any, explicit: Optional[str] = None) -> str:
    """Resolve the zone for a user id, reading users.goals. Never raises."""
    goals = None
    if not valid_tz(explicit):
        try:
            from app.supabase_client import supabase
            res = supabase.table("users").select("id,goals").eq("id", user_id).limit(1).execute()
            rows = res.data or []
            goals = rows[0].get("goals") if rows else None
        except Exception:
            goals = None
    return resolve_tz_name(explicit, goals)


def local_today(user_id: Any, explicit: Optional[str] = None) -> date:
    return datetime.now(ZoneInfo(user_tz_name(user_id, explicit))).date()
