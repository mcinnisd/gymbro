# Wake poll cron

Box cron fires `wake_poll_cron.sh` every 15 minutes around the clock, with
`CRON_TZ=America/Los_Angeles` (the box's zone). The scripts themselves exit
immediately unless it is 07:00–11:00 in the athlete's *resolved* zone.

That zone comes from `python -m app.athlete_tz --print` (via `athlete_tz.sh`):
the UTC offset of the most recent Garmin sleep, or activity, in the last ~2 days,
then `goals.timezone`, then `GYMBRO_ATHLETE_TIMEZONE`, then America/Los_Angeles.
If the offset matches the configured zone, that IANA name is kept (Pacific stays
`America/Los_Angeles`). Otherwise a fixed zone is used (`Etc/GMT-3` for UTC+3,
e.g. Tanzania). The result is cached in `athlete-tz.cache` for cheap re-reads
and optionally written to `users.goals.detected_timezone`. Catch-up and the
once-per-day marker use the same zone.

- Every in-window run logs `START slot=<date> <HH:MM> trigger=<cron|catchup|reboot|manual>` and `END ... exit=N` to `/workspace/gymbro-ops/wake-poll.log`. A slot with no START never ran. Out-of-window cron invocations exit without a START line.
- When the box was frozen (it hibernates while idle), the next run logs `box was frozen ~N min`.
- `wake_poll_catchup.sh` runs every minute and at `@reboot`. If the latest in-window slot never started and the wake-up has not fired, it runs that slot with `trigger=catchup`. Outside 07:00–11:59 local it exits immediately.
- `ensure_cron.sh` (every 10 minutes, and safe to call from any routine) restarts the cron daemon and reinstalls the crontab when needed, and logs fixes to `cron-health.log`. Cron cannot restart itself after a box rebuild, so routines that run on the box should call it too.

Promote: `git pull` in `/workspace/gymbro-prod`, then `ops/wake-poll/install.sh`.

## Webhook fan-out (Chiron + Metis)

When wake-poll returns `state=up`, the poller POSTs the JSON event
`{"event":"wake_up","date":"...","signal":"...","wake_time":"..."}` to each
configured webhook, with `Authorization: Bearer <key>`:

| Target | URL / key | Env file (mode 600, not in git) | Once-per-day marker |
|---|---|---|---|
| Chiron wake coach | `CHIRON_WAKE_WEBHOOK_URL` / `CHIRON_WAKE_WEBHOOK_KEY` | `/workspace/gymbro-ops/wake.env` | `markers/wake-up-<sleep date>` |
| Metis morning brief | `METIS_WAKE_WEBHOOK_URL` / `METIS_WAKE_WEBHOOK_KEY` | `/workspace/gymbro-ops/metis-wake.env` | `markers/metis-wake-up-<sleep date>` |

- The Metis fan-out is off unless **both** `METIS_WAKE_WEBHOOK_URL` and
  `METIS_WAKE_WEBHOOK_KEY` are set. `wake_poll_cron.sh` and
  `wake_poll_catchup.sh` source `metis-wake.env` if it exists.
- The two deliveries are independent. Metis is attempted after the Chiron POST
  whether or not that POST succeeded, and a Metis failure never changes the exit
  code or the Chiron marker. Each marker is written only after a 2xx from its
  own webhook, so a failed delivery is retried by a later slot without
  re-sending the one that already succeeded.
- Catch-up: `wake_poll_catchup.sh` skips a missed slot only when the Chiron
  marker exists and Metis is either not configured or already delivered
  (`metis-wake-up-<date>` exists). Otherwise it runs the slot, and
  `wake_poll_cron.sh` sends only the deliveries still missing.
- Log lines in `wake-poll.log`: `metis posted wake_up date=... http=...`,
  `metis webhook POST failed date=... http=...`, or
  `metis webhook POST failed to start ...`. URLs and keys are never logged.
- Enable: create `/workspace/gymbro-ops/metis-wake.env` (chmod 600) with the two
  `METIS_WAKE_WEBHOOK_*` variables. No crontab change is needed.

## sleep_ready webhook (Supabase trigger)

The box poller can see "up" before Garmin finalizes last night's sleep, so the
wake coach once ran on `sleep_status=pending`. `migrations/20261208_sleep_ready_webhook.sql`
adds a trigger on `public.garmin_sleep` that POSTs
`{"event":"sleep_ready","date":"<local date sleep ended>","wake_time":"<ISO with offset>"}`
to the same Chiron webhook as soon as a finalized row lands
(`dailySleepDTO.id` not null and `sleepWindowConfirmationType = 'enhanced_confirmed_final'`).

- Once per local date: `users.goals.sleep_ready_on` sits next to `wake_detected_on` and is
  claimed with one atomic UPDATE (only a strictly newer date wins). Rows whose sleep ended
  more than 24 h ago (backfills, re-pulls) are ignored.
- The box marker (`markers/wake-up-<date>`, `goals.wake_detected_on`) is still the source of
  truth for `wake_up`. `sleep_ready` is an additional, earlier signal; Chiron must handle
  `event=sleep_ready` (and de-dupe against `wake_up` via `checkin-<date>`).
- The URL and secret are in Supabase Vault (`chiron_wake_webhook_url`, `chiron_wake_webhook_key`),
  never in git. `vault_load_chiron_webhook.sh` copies them from the box
  (`CHIRON_WAKE_WEBHOOK_URL` in `wake.env`, secret from `$CHIRON_KEY_VAR`, default
  `ROUTINE_WEBHOOK_SECRET_9DBE38E7B1EF`). It prints only names and created/updated.
- pg_net is asynchronous: a 4xx/5xx from Chiron does not surface in the insert. Check with
  `select id, status_code, error_msg, created from net._http_response order by id desc limit 5;`
  (rows are kept ~6 h). The trigger never raises; failures before the request is queued emit a
  WARNING and roll the marker back so the next upsert retries.
- The Python `_remember_wake` rewrites the whole `goals` object, so a wake_detected_on write
  that races the trigger could drop `sleep_ready_on`; the worst case is one duplicate
  `sleep_ready` for the same date, so Chiron should be idempotent per date.

Apply (David approved 2026-12-08), in order:
1. `ops/wake-poll/vault_load_chiron_webhook.sh --dry-run`, then without the flag.
   (Vault is already enabled; the script only needs `SUPABASE_DB_URL` or `supabasepassword`.)
2. Apply `migrations/20261208_sleep_ready_webhook.sql` (Supabase MCP `apply_migration`, or psql).
3. `ops/wake-poll/test_chiron_webhook.sh box`, then `... pgnet` — each sends only `{"event":"test"}`.
4. Next morning, confirm `goals.sleep_ready_on` advanced and `net._http_response` shows 2xx.
Rollback: see the bottom of the comment header in the migration.

