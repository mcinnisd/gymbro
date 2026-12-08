#!/usr/bin/env bash
# One-off connectivity test for Chiron's gymbro-wake-coach webhook. Sends
# {"event":"test"} only, which Chiron treats as "confirm receipt, do nothing, tell
# nobody". Never prints the URL or secret; prints only the HTTP status.
#
#   test_chiron_webhook.sh box     # curl from the box (works today, no migration needed)
#   test_chiron_webhook.sh pgnet   # via Postgres pg_net + Vault (after the migration
#                                  # is applied and vault_load_chiron_webhook.sh has run)
#
# Env: CHIRON_KEY_VAR (default ROUTINE_WEBHOOK_SECRET_9DBE38E7B1EF) names the env var
# holding the bearer secret. URL comes from CHIRON_WAKE_WEBHOOK_URL in $OPS/wake.env.
# For pgnet, DB access works the same as vault_load_chiron_webhook.sh.
set -euo pipefail

mode="${1:-box}"
OPS="${GYMBRO_OPS_DIR:-/workspace/gymbro-ops}"
ROOT="${GYMBRO_PROD_ROOT:-/workspace/gymbro-prod}"
REF="${SUPABASE_PROJECT_REF:-frsoqqglyiepgoudxnyu}"
KEY_VAR="${CHIRON_KEY_VAR:-ROUTINE_WEBHOOK_SECRET_9DBE38E7B1EF}"

case "$mode" in
  box)
    set -a
    # shellcheck disable=SC1091
    [[ -f "$OPS/wake.env" ]] && source "$OPS/wake.env"
    set +a
    url="${CHIRON_WAKE_WEBHOOK_URL:-}"; key="${!KEY_VAR:-}"
    [[ -n "$url" && -n "$key" ]] || { echo "error: URL or $KEY_VAR unset" >&2; exit 1; }
    # Header goes through stdin config so the secret is not in `ps`.
    code="$(printf 'header = "Authorization: Bearer %s"\nurl = "%s"\n' "$key" "$url" |
      curl -sS -K - -o /dev/null -w '%{http_code}' -X POST \
        -H 'Content-Type: application/json' --max-time 15 --data '{"event":"test"}')"
    echo "box -> webhook: http=$code"
    [[ "$code" =~ ^2 ]]
    ;;
  pgnet)
    if [[ -z "${SUPABASE_DB_URL:-}" ]]; then
      pw="$(set -a; source "$ROOT/.env" >/dev/null 2>&1; printf '%s' "${supabasepassword:-}")"
      [[ -n "$pw" ]] || { echo "error: set SUPABASE_DB_URL" >&2; exit 1; }
      export PGPASSWORD="$pw"
      SUPABASE_DB_URL="postgresql://postgres@db.${REF}.supabase.co:5432/postgres?sslmode=require"
    fi
    psql -X -q -v ON_ERROR_STOP=1 -t -A "$SUPABASE_DB_URL" <<'SQL'
select net.http_post(
  url := (select decrypted_secret from vault.decrypted_secrets where name = 'chiron_wake_webhook_url'),
  body := '{"event":"test"}'::jsonb,
  headers := jsonb_build_object('Content-Type', 'application/json',
    'Authorization', 'Bearer ' || (select decrypted_secret from vault.decrypted_secrets where name = 'chiron_wake_webhook_key')),
  timeout_milliseconds := 5000) as request_id \gset
select pg_sleep(5);
select 'pg_net -> webhook: http=' || coalesce(status_code::text, 'none') || ' error=' || coalesce(error_msg, '-')
  from net._http_response where id = :request_id;
SQL
    ;;
  *) echo "usage: $0 box|pgnet" >&2; exit 2 ;;
esac
