"""Athlete time zone resolution and the wake-poll shell scripts' zone handling."""
import os
import stat
import subprocess
from datetime import datetime, timezone
from pathlib import Path

import app.athlete_tz as tz

OPS_SRC = Path(__file__).resolve().parents[2] / "ops" / "wake-poll"


def test_resolution_order(monkeypatch):
    monkeypatch.delenv("GYMBRO_ATHLETE_TIMEZONE", raising=False)
    assert tz.resolve_tz_name() == tz.DEFAULT_TZ == "America/Los_Angeles"
    monkeypatch.setenv("GYMBRO_ATHLETE_TIMEZONE", "America/Denver")
    assert tz.resolve_tz_name() == "America/Denver"
    assert tz.resolve_tz_name(goals={"timezone": "America/Chicago"}) == "America/Chicago"
    assert tz.resolve_tz_name("Europe/London", {"timezone": "America/Chicago"}) == "Europe/London"
    # Garbage never wins.
    assert tz.resolve_tz_name("Not/AZone", {"timezone": "nope"}) == "America/Denver"


def test_local_today_is_local_not_utc(monkeypatch):
    monkeypatch.setenv("GYMBRO_ATHLETE_TIMEZONE", "America/Los_Angeles")
    # 5 PM PST Dec 5 is already Dec 6 in UTC.
    fixed = datetime(2026, 12, 6, 1, 0, tzinfo=timezone.utc)

    class FakeDT(datetime):
        @classmethod
        def now(cls, tzinfo=None):
            return fixed.astimezone(tzinfo) if tzinfo else fixed

    monkeypatch.setattr(tz, "datetime", FakeDT)
    monkeypatch.setattr(tz, "user_tz_name", lambda uid, explicit=None: "America/Los_Angeles")
    assert tz.local_today("2").isoformat() == "2026-12-05"


def _ops(tmp_path, env_file=None):
    ops = tmp_path / "ops"
    ops.mkdir()
    for name in ("athlete_tz.sh", "wake_poll_catchup.sh"):
        (ops / name).write_text((OPS_SRC / name).read_text())
    fake = ops / "wake_poll_cron.sh"
    fake.write_text('#!/usr/bin/env bash\necho "$@" >>"$GYMBRO_OPS_DIR/ran.txt"\n')
    for name in ("wake_poll_catchup.sh", "wake_poll_cron.sh"):
        (ops / name).chmod((ops / name).stat().st_mode | stat.S_IXUSR)
    if env_file is not None:
        (ops / "wake.env").write_text(env_file)
    return ops


def _catchup(ops, now, tzname=None):
    env = {k: v for k, v in os.environ.items() if k != "GYMBRO_ATHLETE_TIMEZONE"}
    env.update(GYMBRO_OPS_DIR=str(ops), WAKE_POLL_NOW=now)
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
