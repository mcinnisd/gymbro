"""Wake poller fan-out to Metis's morning-brief webhook.

Runs ops/wake-poll/*.sh against a temp ops dir and a fake prod root whose
python prints a canned wake-poll JSON. curl is replaced by a stub on PATH that
records each POST, so no webhook (live or local) is ever contacted.
"""
import json
import os
import stat
import subprocess
from pathlib import Path

import pytest

OPS_SRC = Path(__file__).resolve().parents[2] / "ops" / "wake-poll"
REAL_PY = "/workspace/gymbro/.venv/bin/python"
if not os.path.exists(REAL_PY):
    import sys
    REAL_PY = sys.executable

DAY = "2026-12-08"
NOW = "2026-12-08 08:07"  # inside the 07:00-11:00 window, Pacific
CHIRON_URL = "http://chiron.invalid/hook"
METIS_URL = "http://metis.invalid/hook"
CHIRON_KEY = "chiron-test-key"
METIS_KEY = "metis-test-key"


def _write_exec(path: Path, text: str):
    path.write_text(text)
    path.chmod(path.stat().st_mode | stat.S_IXUSR)


class Env:
    def __init__(self, tmp_path: Path, state="up"):
        self.tmp = tmp_path
        self.ops = tmp_path / "ops"
        self.root = tmp_path / "root"
        self.bin = tmp_path / "bin"
        for d in (self.ops, self.root, self.bin, self.ops / "markers"):
            d.mkdir(parents=True, exist_ok=True)
        for name in ("athlete_tz.sh", "wake_poll_cron.sh", "wake_poll_catchup.sh"):
            _write_exec(self.ops / name, (OPS_SRC / name).read_text())
        (self.ops / "athlete-tz.cache").write_text("America/Los_Angeles\n9999999999\n")
        (self.root / ".env").write_text("")
        (self.root / ".venv" / "bin").mkdir(parents=True)
        payload = json.dumps({
            "state": state, "signal": "sleep_end",
            "wake_time": "07:41", "sleep_date": DAY,
        })
        _write_exec(self.root / ".venv" / "bin" / "python", f'''#!/usr/bin/env bash
if [[ "$*" == *app.garmin.cli* ]]; then
  echo '{payload}'
  exit 0
fi
exec {REAL_PY} "$@"
''')
        # curl stub: records url, auth header and body; answers per-target codes.
        _write_exec(self.bin / "curl", '''#!/usr/bin/env bash
url=""; auth=""; body=""; out=""
while [[ $# -gt 0 ]]; do
  case "$1" in
    -X) shift ;;
    -o) out="$2"; shift ;;
    -w) shift ;;
    -H) [[ "$2" == Authorization:* ]] && auth="$2"; shift ;;
    --max-time) shift ;;
    --data) body="$2"; shift ;;
    *) url="$1" ;;
  esac
  shift
done
[[ -n "$out" ]] && : >"$out"
target=other
[[ "$url" == *chiron* ]] && target=chiron
[[ "$url" == *metis* ]] && target=metis
printf '%s\\t%s\\t%s\\n' "$target" "$auth" "$body" >>"$CURL_LOG"
code="$(cat "$CURL_CODES/$target" 2>/dev/null || echo 200)"
if [[ "$code" == fail ]]; then exit 7; fi
printf '%s' "$code"
''')
        self.codes = tmp_path / "codes"
        self.codes.mkdir()
        self.curl_log = tmp_path / "curl.log"
        (self.ops / "wake.env").write_text(
            f"CHIRON_WAKE_WEBHOOK_URL={CHIRON_URL}\nCHIRON_WAKE_WEBHOOK_KEY={CHIRON_KEY}\n"
        )

    def metis_env(self, url=METIS_URL, key=METIS_KEY):
        lines = []
        if url is not None:
            lines.append(f"METIS_WAKE_WEBHOOK_URL={url}")
        if key is not None:
            lines.append(f"METIS_WAKE_WEBHOOK_KEY={key}")
        (self.ops / "metis-wake.env").write_text("\n".join(lines) + "\n")

    def code(self, target, code):
        (self.codes / target).write_text(str(code))

    def run(self, script="wake_poll_cron.sh", args=("--trigger", "manual")):
        env = {k: v for k, v in os.environ.items()
               if not k.startswith(("METIS_", "CHIRON_", "GYMBRO_ATHLETE_TIMEZONE"))}
        env.update(
            PATH=f"{self.bin}:{env['PATH']}",
            GYMBRO_OPS_DIR=str(self.ops),
            GYMBRO_PROD_ROOT=str(self.root),
            WAKE_POLL_NOW=NOW,
            CURL_LOG=str(self.curl_log),
            CURL_CODES=str(self.codes),
        )
        return subprocess.run(["bash", str(self.ops / script), *args], env=env,
                              capture_output=True, text=True)

    def posts(self):
        if not self.curl_log.exists():
            return []
        out = []
        for line in self.curl_log.read_text().splitlines():
            target, auth, body = line.split("\t", 2)
            out.append({"target": target, "auth": auth, "body": json.loads(body)})
        return out

    def targets(self):
        return [p["target"] for p in self.posts()]

    def marker(self, name):
        return (self.ops / "markers" / name).exists()

    def log(self):
        p = self.ops / "wake-poll.log"
        return p.read_text() if p.exists() else ""


@pytest.fixture
def env(tmp_path):
    return Env(tmp_path)


def test_fans_out_identical_payload_with_bearer_key(env):
    env.metis_env()
    r = env.run()
    assert r.returncode == 0, r.stderr
    posts = env.posts()
    assert [p["target"] for p in posts] == ["chiron", "metis"]
    assert posts[0]["body"] == posts[1]["body"] == {
        "event": "wake_up", "date": DAY, "signal": "sleep_end", "wake_time": "07:41",
    }
    assert posts[0]["auth"] == f"Authorization: Bearer {CHIRON_KEY}"
    assert posts[1]["auth"] == f"Authorization: Bearer {METIS_KEY}"
    assert env.marker(f"wake-up-{DAY}")
    assert env.marker(f"metis-wake-up-{DAY}")


def test_metis_off_when_env_file_missing(env):
    r = env.run()
    assert r.returncode == 0
    assert env.targets() == ["chiron"]
    assert not env.marker(f"metis-wake-up-{DAY}")


@pytest.mark.parametrize("url,key", [(METIS_URL, None), (None, METIS_KEY)])
def test_metis_needs_both_url_and_key(env, url, key):
    env.metis_env(url=url, key=key)
    assert env.run().returncode == 0
    assert env.targets() == ["chiron"]


def test_at_most_once_per_day_each(env):
    env.metis_env()
    env.run()
    env.run()
    assert env.targets() == ["chiron", "metis"]


def test_chiron_failure_does_not_block_metis(env):
    env.metis_env()
    env.code("chiron", 500)
    r = env.run()
    assert r.returncode == 1  # Chiron failure still reported as before
    assert env.targets() == ["chiron", "metis"]
    assert not env.marker(f"wake-up-{DAY}")
    assert env.marker(f"metis-wake-up-{DAY}")
    # Next slot retries Chiron only.
    env.code("chiron", 200)
    assert env.run().returncode == 0
    assert env.targets() == ["chiron", "metis", "chiron"]
    assert env.marker(f"wake-up-{DAY}")


def test_chiron_curl_error_does_not_block_metis(env):
    env.metis_env()
    env.code("chiron", "fail")
    assert env.run().returncode == 1
    assert env.targets() == ["chiron", "metis"]
    assert env.marker(f"metis-wake-up-{DAY}")


def test_metis_failure_does_not_block_or_retry_chiron(env):
    env.metis_env()
    env.code("metis", 503)
    r = env.run()
    assert r.returncode == 0
    assert env.marker(f"wake-up-{DAY}")
    assert not env.marker(f"metis-wake-up-{DAY}")
    assert "metis webhook POST failed" in env.log()
    # Later slot retries Metis only; Chiron is not re-sent.
    env.code("metis", 200)
    assert env.run().returncode == 0
    assert env.targets() == ["chiron", "metis", "metis"]
    assert env.marker(f"metis-wake-up-{DAY}")


def test_chiron_unset_still_delivers_metis(env):
    (env.ops / "wake.env").write_text("")
    env.metis_env()
    assert env.run().returncode == 0
    assert env.targets() == ["metis"]


def test_no_secrets_in_log_or_output(env):
    env.metis_env()
    env.code("metis", 500)
    r = env.run()
    blob = env.log() + r.stdout + r.stderr
    for secret in (CHIRON_KEY, METIS_KEY, CHIRON_URL, METIS_URL):
        assert secret not in blob


def test_not_up_sends_nothing(tmp_path):
    env = Env(tmp_path, state="asleep")
    env.metis_env()
    assert env.run().returncode == 0
    assert env.targets() == []


# --- catch-up path -------------------------------------------------------

def _catchup(env):
    return env.run("wake_poll_catchup.sh", ("catchup",))


def test_catchup_runs_slot_when_chiron_done_but_metis_pending(env):
    env.metis_env()
    (env.ops / "markers" / f"wake-up-{DAY}").write_text("x\n")
    r = _catchup(env)
    assert r.returncode == 0, r.stderr
    assert env.targets() == ["metis"]
    assert env.marker(f"metis-wake-up-{DAY}")


def test_catchup_skips_when_both_done(env):
    env.metis_env()
    (env.ops / "markers" / f"wake-up-{DAY}").write_text("x\n")
    (env.ops / "markers" / f"metis-wake-up-{DAY}").write_text("x\n")
    assert _catchup(env).returncode == 0
    assert env.targets() == []
    assert not (env.ops / "slots").exists()


def test_catchup_unchanged_when_metis_not_configured(env):
    (env.ops / "markers" / f"wake-up-{DAY}").write_text("x\n")
    assert _catchup(env).returncode == 0
    assert env.targets() == []
    assert not (env.ops / "slots").exists()


def test_catchup_delivers_both_when_neither_done(env):
    env.metis_env()
    assert _catchup(env).returncode == 0
    assert env.targets() == ["chiron", "metis"]
