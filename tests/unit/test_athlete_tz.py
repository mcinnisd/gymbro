"""Athlete time zone resolution and the wake-poll shell scripts' zone handling."""
import os
import stat
import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import app.athlete_tz as tz
from app.supabase_client import supabase

OPS_SRC = Path(__file__).resolve().parents[2] / "ops" / "wake-poll"
UID = 9102


def _ms(dt: datetime) -> int:
    return int(dt.astimezone(timezone.utc).timestamp() * 1000)


def _local_ms(gmt: datetime, offset_hours: float) -> int:
    """Garmin stores local wall time as a Unix ms value as if it were UTC."""
    wall = gmt.astimezone(timezone.utc).replace(tzinfo=None) + timedelta(hours=offset_hours)
    return int(wall.replace(tzinfo=timezone.utc).timestamp() * 1000)


def _sleep_payload(offset_hours: float, end: datetime | None = None) -> dict:
    end = end or datetime.now(timezone.utc)
    start = end - timedelta(hours=8)
    return {
        "dailySleepDTO": {
            "id": 1,
            "calendarDate": end.astimezone(timezone.utc).date().isoformat(),
            "sleepStartTimestampGMT": _ms(start),
            "sleepStartTimestampLocal": _local_ms(start, offset_hours),
            "sleepEndTimestampGMT": _ms(end),
            "sleepEndTimestampLocal": _local_ms(end, offset_hours),
        },
        "sleepLevels": [{"startGMT": "x"}],
    }


def _wipe():
    for table, column in (
        ("garmin_sleep", "user_id"),
        ("garmin_activities", "user_id"),
        ("users", "id"),
    ):
        try:
            supabase.table(table).delete().eq(column, UID).execute()
        except Exception:
            pass


def setup_function():
    _wipe()


def teardown_function():
    _wipe()


def test_resolution_order(monkeypatch):
    monkeypatch.delenv("GYMBRO_ATHLETE_TIMEZONE", raising=False)
    assert tz.resolve_tz_name() == tz.DEFAULT_TZ == "America/Los_Angeles"
    monkeypatch.setenv("GYMBRO_ATHLETE_TIMEZONE", "America/Denver")
    assert tz.resolve_tz_name() == "America/Denver"
    assert tz.resolve_tz_name(goals={"timezone": "America/Chicago"}) == "America/Chicago"
    assert tz.resolve_tz_name(goals={"timezone": "America/Chicago"}, detected="Etc/GMT-3") == "Etc/GMT-3"
    assert tz.resolve_tz_name("Europe/London", {"timezone": "America/Chicago"}, "Etc/GMT-3") == "Europe/London"
    # Garbage never wins.
    assert tz.resolve_tz_name("Not/AZone", {"timezone": "nope"}) == "America/Denver"


def test_minus_eight_offset_resolves_to_los_angeles(monkeypatch):
    monkeypatch.delenv("GYMBRO_ATHLETE_TIMEZONE", raising=False)
    assert tz.zone_for_offset(-8 * 60, configured="America/Los_Angeles") == "America/Los_Angeles"
    assert tz.zone_for_offset(-8 * 60) == "America/Los_Angeles"
    # A payload whose local-GMT gap is -08:00.
    payload = _sleep_payload(-8)
    assert tz.offset_minutes_from_sleep(payload) == -8 * 60
    assert tz.zone_for_offset(tz.offset_minutes_from_sleep(payload)) == "America/Los_Angeles"


def test_plus_three_offset_resolves_to_tanzania_fixed_zone(monkeypatch):
    monkeypatch.setenv("GYMBRO_ATHLETE_TIMEZONE", "America/Los_Angeles")
    payload = _sleep_payload(3)
    offset = tz.offset_minutes_from_sleep(payload)
    assert offset == 3 * 60
    assert tz.zone_for_offset(offset, configured="America/Los_Angeles") == "Etc/GMT-3"
    # Etc/GMT-3 is UTC+3: 04:37 UTC is 07:37 there (inside the 7–11 local window).
    local = datetime(2026, 12, 25, 4, 37, tzinfo=timezone.utc).astimezone(ZoneInfo("Etc/GMT-3"))
    assert local.hour == 7 and local.minute == 37
    assert 7 * 60 <= local.hour * 60 + local.minute < 12 * 60
    early = datetime(2026, 12, 25, 3, 30, tzinfo=timezone.utc).astimezone(ZoneInfo("Etc/GMT-3"))
    assert early.hour == 6
    assert not (7 * 60 <= early.hour * 60 + early.minute < 12 * 60)


def test_malformed_sleep_rows_have_no_offset():
    assert tz.offset_minutes_from_sleep(None) is None
    assert tz.offset_minutes_from_sleep({}) is None
    assert tz.offset_minutes_from_sleep({"dailySleepDTO": {}}) is None
    assert tz.offset_minutes_from_sleep({"dailySleepDTO": {"sleepStartTimestampGMT": "nope"}}) is None
    # Only one side of the pair.
    assert tz.offset_minutes_from_sleep({
        "dailySleepDTO": {"sleepStartTimestampGMT": 1_700_000_000_000},
    }) is None
    # Absurd offset (20 hours) is rejected.
    gmt = datetime(2026, 12, 5, 8, 0, tzinfo=timezone.utc)
    assert tz.offset_minutes_from_sleep({
        "dailySleepDTO": {
            "sleepStartTimestampGMT": _ms(gmt),
            "sleepStartTimestampLocal": _local_ms(gmt, 20),
        },
    }) is None


def test_no_recent_sleep_falls_back_to_config(monkeypatch):
    monkeypatch.setenv("GYMBRO_ATHLETE_TIMEZONE", "America/Chicago")
    supabase.table("users").insert({"id": UID, "goals": {"timezone": "America/Chicago"}}).execute()
    # Empty shell, not a real session.
    supabase.table("garmin_sleep").insert({
        "user_id": UID,
        "date": datetime.now(timezone.utc).date().isoformat(),
        "sleep_data": {"dailySleepDTO": {"id": None}, "sleepLevels": []},
    }).execute()
    assert tz.user_tz_name(UID) == "America/Chicago"
    # A perfectly formed but stale night does not count.
    old = datetime.now(timezone.utc) - timedelta(days=10)
    supabase.table("garmin_sleep").insert({
        "user_id": UID,
        "date": old.date().isoformat(),
        "sleep_data": _sleep_payload(3, end=old),
    }).execute()
    assert tz.user_tz_name(UID) == "America/Chicago"


def test_recent_sleep_plus_three_overrides_configured_pacific(monkeypatch):
    monkeypatch.delenv("GYMBRO_ATHLETE_TIMEZONE", raising=False)
    supabase.table("users").insert({
        "id": UID, "goals": {"timezone": "America/Los_Angeles"},
    }).execute()
    today = datetime.now(timezone.utc).date().isoformat()
    supabase.table("garmin_sleep").insert({
        "user_id": UID,
        "date": today,
        "sleep_data": _sleep_payload(3),
    }).execute()
    assert tz.user_tz_name(UID) == "Etc/GMT-3"


def test_activity_used_when_no_sleep(monkeypatch):
    monkeypatch.delenv("GYMBRO_ATHLETE_TIMEZONE", raising=False)
    supabase.table("users").insert({
        "id": UID, "goals": {"timezone": "America/Los_Angeles"},
    }).execute()
    start_gmt = datetime.now(timezone.utc) - timedelta(hours=5)
    start_local = (start_gmt + timedelta(hours=3)).strftime("%Y-%m-%d %H:%M:%S")
    supabase.table("garmin_activities").insert({
        "user_id": UID,
        "activity_id": 555,
        "start_time_local": start_local,
        "raw_data": {
            "startTimeGMT": start_gmt.strftime("%Y-%m-%d %H:%M:%S"),
            "startTimeLocal": start_local,
        },
    }).execute()
    assert tz.offset_minutes_from_activity({
        "start_time_local": start_local,
        "raw_data": {
            "startTimeGMT": start_gmt.strftime("%Y-%m-%d %H:%M:%S"),
            "startTimeLocal": start_local,
        },
    }) == 3 * 60
    assert tz.user_tz_name(UID) == "Etc/GMT-3"


def test_persist_writes_detected_zone_into_goals(monkeypatch):
    monkeypatch.delenv("GYMBRO_ATHLETE_TIMEZONE", raising=False)
    supabase.table("users").insert({
        "id": UID, "goals": {"timezone": "America/Los_Angeles", "foo": 1},
    }).execute()
    today = datetime.now(timezone.utc).date().isoformat()
    supabase.table("garmin_sleep").insert({
        "user_id": UID, "date": today, "sleep_data": _sleep_payload(3),
    }).execute()
    assert tz.user_tz_name(UID, persist=True) == "Etc/GMT-3"
    goals = supabase.table("users").select("goals").eq("id", UID).execute().data[0]["goals"]
    assert goals["timezone"] == "America/Los_Angeles"
    assert goals["foo"] == 1
    assert goals[tz.GOALS_ZONE_KEY] == "Etc/GMT-3"
    assert goals[tz.GOALS_OFFSET_KEY] == "+03:00"
    assert goals[tz.GOALS_DATE_KEY] == today


def test_cli_print_is_only_the_zone_name(monkeypatch, capsys):
    monkeypatch.delenv("GYMBRO_ATHLETE_TIMEZONE", raising=False)
    supabase.table("users").insert({
        "id": UID, "goals": {"timezone": "America/Los_Angeles"},
    }).execute()
    today = datetime.now(timezone.utc).date().isoformat()
    supabase.table("garmin_sleep").insert({
        "user_id": UID, "date": today, "sleep_data": _sleep_payload(-8),
    }).execute()
    assert tz.main(["--print", "--user-id", str(UID), "--no-persist"]) == 0
    assert capsys.readouterr().out.strip() == "America/Los_Angeles"


def test_local_today_is_local_not_utc(monkeypatch):
    monkeypatch.setenv("GYMBRO_ATHLETE_TIMEZONE", "America/Los_Angeles")
    # 5 PM PST Dec 5 is already Dec 6 in UTC.
    fixed = datetime(2026, 12, 6, 1, 0, tzinfo=timezone.utc)

    class FakeDT(datetime):
        @classmethod
        def now(cls, tzinfo=None):
            return fixed.astimezone(tzinfo) if tzinfo else fixed

    monkeypatch.setattr(tz, "datetime", FakeDT)
    monkeypatch.setattr(tz, "user_tz_name", lambda uid, explicit=None, goals=None, persist=False: "America/Los_Angeles")
    assert tz.local_today("2").isoformat() == "2026-12-05"


def _ops(tmp_path, env_file=None, cache=None):
    ops = tmp_path / "ops"
    ops.mkdir(parents=True, exist_ok=True)
    for name in ("athlete_tz.sh", "wake_poll_catchup.sh"):
        (ops / name).write_text((OPS_SRC / name).read_text())
    fake = ops / "wake_poll_cron.sh"
    fake.write_text('#!/usr/bin/env bash\necho "$@" >>"$GYMBRO_OPS_DIR/ran.txt"\n')
    for name in ("wake_poll_catchup.sh", "wake_poll_cron.sh"):
        (ops / name).chmod((ops / name).stat().st_mode | stat.S_IXUSR)
    if env_file is not None:
        (ops / "wake.env").write_text(env_file)
    if cache is not None:
        (ops / "athlete-tz.cache").write_text(cache)
    return ops


def _catchup(ops, now, tzname=None):
    env = {k: v for k, v in os.environ.items() if k != "GYMBRO_ATHLETE_TIMEZONE"}
    # Point prod root at the empty tmp dir so athlete_tz.sh never opens the live checkout.
    env.update(GYMBRO_OPS_DIR=str(ops), GYMBRO_PROD_ROOT=str(ops), WAKE_POLL_NOW=now)
    if tzname:
        env["GYMBRO_ATHLETE_TIMEZONE"] = tzname
    subprocess.run(["bash", str(ops / "wake_poll_catchup.sh"), "catchup"], env=env, check=True)
    ran = ops / "ran.txt"
    return ran.read_text().strip() if ran.exists() else ""


def test_catchup_window_follows_athlete_zone_not_eastern(tmp_path):
    # 12:37 UTC = 04:37 PST (before the 07:00 window) but 07:37 EST (inside the old ET window).
    ops = _ops(tmp_path)
    assert _catchup(ops, "2026-12-05 12:37 UTC") == ""
    # 16:07 UTC = 08:07 PST: inside the window, slot 08:00 Pacific.
    out = _catchup(ops, "2026-12-05 16:07 UTC")
    assert "--slot 08:00" in out


def test_zone_from_wake_env_and_bad_zone_falls_back(tmp_path):
    ops = _ops(tmp_path, env_file="GYMBRO_ATHLETE_TIMEZONE=America/New_York\nSECRET=x\n")
    # 12:37 UTC = 07:37 EST: runs when the athlete is on Eastern.
    assert "--slot 07:30" in _catchup(ops, "2026-12-05 12:37 UTC")
    bad = tmp_path / "bad"
    bad.mkdir()
    ops2 = _ops(bad, env_file="GYMBRO_ATHLETE_TIMEZONE=Mars/Olympus\n")
    assert _catchup(ops2, "2026-12-05 12:37 UTC") == ""  # fell back to Pacific


def test_catchup_window_in_tanzania_offset(tmp_path):
    """7–11 local in Etc/GMT-3 (UTC+3), which is 04:00–08:00 UTC — not Pacific hours."""
    ops = _ops(tmp_path)
    # 04:37 UTC = 07:37 EAT, slot 07:30.
    assert "--slot 07:30" in _catchup(ops, "2026-12-25 04:37 UTC", tzname="Etc/GMT-3")
    early = _ops(tmp_path / "early")
    assert _catchup(early, "2026-12-25 03:30 UTC", tzname="Etc/GMT-3") == ""
    late = _ops(tmp_path / "late")
    assert _catchup(late, "2026-12-25 09:00 UTC", tzname="Etc/GMT-3") == ""
    # And 16:07 UTC (08:07 Pacific) is 19:07 EAT, well after the window.
    afternoon = _ops(tmp_path / "pt")
    assert _catchup(afternoon, "2026-12-25 16:07 UTC", tzname="Etc/GMT-3") == ""
