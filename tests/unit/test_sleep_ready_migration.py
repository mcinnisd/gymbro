"""Static checks on the sleep_ready webhook migration and its ops scripts.

The SQL itself needs a live Postgres with pg_net and Vault, so these tests pin the
properties that must not regress: no secrets in git, SECURITY DEFINER with an empty
search_path, a never-raising EXCEPTION block, and the exact firing conditions.
"""
import os
import re
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SQL = (ROOT / "migrations" / "20261208_sleep_ready_webhook.sql").read_text()
OPS = ROOT / "ops" / "wake-poll"
SECRET = "s3cr3t-value-should-never-print"


def _code():
    return "\n".join(l for l in SQL.splitlines() if not l.lstrip().startswith("--"))


def test_extension_and_function_hardening():
    code = _code().lower()
    assert "create extension if not exists pg_net with schema extensions" in code
    assert "security definer" in code
    assert re.search(r"set search_path = ''", code)
    assert "exception when others then" in code
    assert "revoke all on function public.notify_sleep_ready()" in code


def test_fires_only_for_finalized_rows_once_per_date():
    code = _code()
    assert "'enhanced_confirmed_final'" in code
    assert "dailySleepDTO" in code and "(v_dto ->> 'id') is null" in code
    assert "sleep_ready_on" in code and "returning true into v_claimed" in code
    assert "after insert or update of sleep_data on public.garmin_sleep" in code
    assert "'event', 'sleep_ready'" in code and "'wake_time'" in code
    assert "'Authorization', 'Bearer ' || v_key" in code


def test_no_secret_or_url_in_migration():
    assert "https://" not in SQL and "http://" not in SQL
    assert "ROUTINE_WEBHOOK_SECRET" not in _code()
    assert "vault.decrypted_secrets" in SQL and "create_secret" not in _code()


def test_scripts_parse():
    for name in ("vault_load_chiron_webhook.sh", "test_chiron_webhook.sh"):
        subprocess.run(["bash", "-n", str(OPS / name)], check=True)


def test_vault_script_dry_run_never_prints_secrets(tmp_path):
    (tmp_path / "wake.env").write_text("CHIRON_WAKE_WEBHOOK_URL=https://example.invalid/hook-" + SECRET + "\n")
    env = {
        **os.environ,
        "GYMBRO_OPS_DIR": str(tmp_path),
        "GYMBRO_PROD_ROOT": str(tmp_path),
        "SUPABASE_DB_URL": "postgresql://u:" + SECRET + "@localhost/db",
        "CHIRON_KEY_VAR": "TEST_KEY_VAR",
        "TEST_KEY_VAR": SECRET,
    }
    res = subprocess.run([str(OPS / "vault_load_chiron_webhook.sh"), "--dry-run"],
                         env=env, capture_output=True, text=True)
    assert res.returncode == 0, res.stderr
    assert SECRET not in res.stdout + res.stderr
    assert "TEST_KEY_VAR): set" in res.stdout


def test_vault_script_fails_when_key_missing(tmp_path):
    (tmp_path / "wake.env").write_text("CHIRON_WAKE_WEBHOOK_URL=https://example.invalid/x\n")
    env = {k: v for k, v in os.environ.items() if k != "NO_SUCH_KEY"}
    env.update(GYMBRO_OPS_DIR=str(tmp_path), GYMBRO_PROD_ROOT=str(tmp_path), CHIRON_KEY_VAR="NO_SUCH_KEY")
    res = subprocess.run([str(OPS / "vault_load_chiron_webhook.sh"), "--dry-run"],
                         env=env, capture_output=True, text=True)
    assert res.returncode == 1 and "MISSING" in res.stdout
