#!/usr/bin/env bash
# ONE-SHOT: copy Chiron's webhook URL and bearer secret from the box into
# Supabase Vault so the sleep_ready trigger (migrations/20261208_sleep_ready_webhook.sql)
# can read them. Creates or updates two Vault secrets:
#   chiron_wake_webhook_url   <- CHIRON_WAKE_WEBHOOK_URL (from $OPS/wake.env)
#   chiron_wake_webhook_key   <- the env var named by CHIRON_KEY_VAR
#                                (default ROUTINE_WEBHOOK_SECRET_9DBE38E7B1EF)
#
# Secret values are never printed, logged, or passed as command-line arguments:
# they travel via the environment into psql (\getenv) and over stdin. Output is
# only the secret names and "created"/"updated".
#
# Database connection (first match wins):
#   SUPABASE_DB_URL   a postgresql:// URI for a role that can use vault.*
#   else the direct host db.<ref>.supabase.co using `supabasepassword` from
#   $GYMBRO_PROD_ROOT/.env (user postgres)
#
#   vault_load_chiron_webhook.sh --dry-run   # only report which inputs are set
#   vault_load_chiron_webhook.sh             # do it (David must have approved)
set -euo pipefail

OPS="${GYMBRO_OPS_DIR:-/workspace/gymbro-ops}"
ROOT="${GYMBRO_PROD_ROOT:-/workspace/gymbro-prod}"
REF="${SUPABASE_PROJECT_REF:-frsoqqglyiepgoudxnyu}"
KEY_VAR="${CHIRON_KEY_VAR:-ROUTINE_WEBHOOK_SECRET_9DBE38E7B1EF}"
dry=0
[[ "${1:-}" == "--dry-run" ]] && dry=1

set -a
# shellcheck disable=SC1091
[[ -f "$OPS/wake.env" ]] && source "$OPS/wake.env"
set +a

WH_URL="${CHIRON_WAKE_WEBHOOK_URL:-}"
WH_KEY="${!KEY_VAR:-}"
export WH_URL WH_KEY

state() { [[ -n "$1" ]] && echo set || echo MISSING; }
echo "url (CHIRON_WAKE_WEBHOOK_URL): $(state "$WH_URL")"
echo "key ($KEY_VAR): $(state "$WH_KEY")"
if [[ -z "$WH_URL" || -z "$WH_KEY" ]]; then
  echo "error: missing input; nothing sent" >&2
  exit 1
fi

if [[ -z "${SUPABASE_DB_URL:-}" ]]; then
  pw="$(set -a; source "$ROOT/.env" >/dev/null 2>&1; printf '%s' "${supabasepassword:-}")"
  if [[ -z "$pw" ]]; then
    echo "error: set SUPABASE_DB_URL (no supabasepassword in $ROOT/.env)" >&2
    exit 1
  fi
  export PGPASSWORD="$pw"
  SUPABASE_DB_URL="postgresql://postgres@db.${REF}.supabase.co:5432/postgres?sslmode=require"
fi
echo "database: $( [[ -n "${SUPABASE_DB_URL:-}" ]] && echo configured )"

if (( dry )); then
  echo "dry-run: not connecting"
  exit 0
fi

# Pass the URI as the dbname argument (libpq does not expand a URI from $PGDATABASE).
# Keep the password out of the URI (use PGPASSWORD) so it stays out of `ps`.
psql -X -q -v ON_ERROR_STOP=1 -t -A "$SUPABASE_DB_URL" <<'SQL'
\getenv wh_url WH_URL
\getenv wh_key WH_KEY
-- update in place when the secret already exists ...
select 'updated ' || s.name from vault.secrets s, lateral (select vault.update_secret(s.id, :'wh_url')) u where s.name = 'chiron_wake_webhook_url';
select 'updated ' || s.name from vault.secrets s, lateral (select vault.update_secret(s.id, :'wh_key')) u where s.name = 'chiron_wake_webhook_key';
-- ... otherwise create it.
select 'created ' || n from (select vault.create_secret(:'wh_url', 'chiron_wake_webhook_url', 'Chiron gymbro-wake-coach webhook URL'), 'chiron_wake_webhook_url' n
  where not exists (select 1 from vault.secrets where name = 'chiron_wake_webhook_url')) c;
select 'created ' || n from (select vault.create_secret(:'wh_key', 'chiron_wake_webhook_key', 'Chiron gymbro-wake-coach webhook bearer secret'), 'chiron_wake_webhook_key' n
  where not exists (select 1 from vault.secrets where name = 'chiron_wake_webhook_key')) c;
select name || ' present' from vault.secrets where name like 'chiron_wake_webhook_%' order by name;
SQL
unset WH_URL WH_KEY PGPASSWORD
echo "done"
