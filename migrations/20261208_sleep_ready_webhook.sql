-- sleep_ready_webhook (2026-12-08)  -- approved by David 2026-12-08.
--
-- Why: the box wake poller can decide "up" (activity / off-wrist) before Garmin
-- has finalized last night's sleep, so Chiron's wake coach ran with
-- sleep_status=pending and stayed silent until the 9:30 sync (Dec 7 and 8).
-- This trigger tells Chiron the moment a *finalized* sleep row lands in
-- public.garmin_sleep, so the check-in can run on complete data.
--
-- What it does:
--   1. Enables pg_net (async HTTP from Postgres; functions live in schema "net").
--   2. Adds public.notify_sleep_ready() (SECURITY DEFINER, search_path = '').
--   3. Adds trigger garmin_sleep_ready AFTER INSERT OR UPDATE on garmin_sleep.
--
-- Where things live (verified read-only against the live project):
--   * public.garmin_sleep(user_id bigint, date date, sleep_data jsonb, ...)
--     UNIQUE(user_id, date). sleep_data->'dailySleepDTO' holds id,
--     sleepWindowConfirmationType, sleepEndTimestampGMT / sleepEndTimestampLocal
--     (epoch MILLISECONDS; "Local" is the local wall clock encoded as if it were UTC).
--   * Markers: public.users.goals (jsonb) already holds wake_detected_on.
--     This adds goals.sleep_ready_on (ISO local date) beside it.
--   * Secrets: Supabase Vault, names chiron_wake_webhook_url and
--     chiron_wake_webhook_key. They are NOT in this file. Load them with
--     ops/wake-poll/vault_load_chiron_webhook.sh (one-shot, run separately).
--
-- Fires only when ALL of these hold:
--   * user_id = 2 (sole athlete; Chiron's webhook is for this one person)
--   * sleep_data.dailySleepDTO.id is not null
--   * sleepWindowConfirmationType = 'enhanced_confirmed_final'
--   * sleep ended within the last 24 h (a backfill or re-pull of old rows is silent)
--   * local sleep-end date is strictly later than goals.sleep_ready_on
--     (the marker is claimed with one atomic UPDATE, so concurrent upserts
--     cannot both send, and old dates can never fire after newer ones)
--
-- Payload (Authorization: Bearer <vault key>, same scheme as wake_poll_cron.sh):
--   {"event":"sleep_ready","date":"YYYY-MM-DD","wake_time":"YYYY-MM-DDTHH:MM:SS+HH:MM"}
--   date is the LOCAL date the sleep ended (Chiron keys checkin-<date> on it).
--
-- Failure policy: this must never block or roll back a Garmin sync. Everything
-- sits in an EXCEPTION block that logs a WARNING and returns NEW. If anything
-- fails before net.http_post is queued, the marker claim rolls back with the
-- block, so the next upsert retries. pg_net is asynchronous: a 4xx/5xx from
-- Chiron is NOT seen here; check net._http_response (see ops/wake-poll/README.md).
-- The box marker (markers/wake-up-<date>, goals.wake_detected_on) stays the
-- source of truth for the wake_up event; this adds a second, earlier signal.
--
-- Rollback:
--   drop trigger if exists garmin_sleep_ready on public.garmin_sleep;
--   drop function if exists public.notify_sleep_ready();
--   (optionally) delete from vault.secrets where name like 'chiron_wake_webhook_%';

create extension if not exists pg_net with schema extensions;

create or replace function public.notify_sleep_ready()
returns trigger
language plpgsql
security definer
set search_path = ''
as $fn$
declare
  c_user_id  constant bigint := 2;
  v_data     jsonb;
  v_dto      jsonb;
  v_end_gmt  numeric;
  v_end_loc  numeric;
  v_end_ts   timestamptz;
  v_local    timestamp;
  v_off_secs integer;
  v_date     text;
  v_wake     text;
  v_url      text;
  v_key      text;
  v_claimed  boolean;
begin
  begin
    if NEW.user_id is distinct from c_user_id then
      return NEW;
    end if;

    -- sleep_data is normally a jsonb object; tolerate a JSON string stored as jsonb.
    v_data := NEW.sleep_data;
    if jsonb_typeof(v_data) = 'string' then
      v_data := (v_data #>> '{}')::jsonb;
    end if;
    v_dto := v_data -> 'dailySleepDTO';
    if jsonb_typeof(v_dto) is distinct from 'object' then
      return NEW;
    end if;

    -- Finalized rows only. An empty "shell" row has id = null.
    if (v_dto ->> 'id') is null
       or lower(btrim(v_dto ->> 'id')) in ('', 'null', 'none')
       or (v_dto ->> 'sleepWindowConfirmationType') is distinct from 'enhanced_confirmed_final' then
      return NEW;
    end if;

    v_end_gmt := nullif(v_dto ->> 'sleepEndTimestampGMT', '')::numeric;
    if v_end_gmt is null then
      return NEW;
    end if;
    v_end_ts := to_timestamp(v_end_gmt / 1000.0);

    -- Ignore backfills / re-pulls of old nights.
    if v_end_ts < now() - interval '24 hours' or v_end_ts > now() + interval '1 hour' then
      return NEW;
    end if;

    -- Local wall clock = GMT + (Local - GMT); date and ISO offset come from that.
    v_end_loc := nullif(v_dto ->> 'sleepEndTimestampLocal', '')::numeric;
    if v_end_loc is null then
      v_off_secs := 0;
      v_date := NEW.date::text;
    else
      v_off_secs := round((v_end_loc - v_end_gmt) / 1000.0)::integer;
      v_date := to_char((v_end_ts at time zone 'UTC') + make_interval(secs => v_off_secs), 'YYYY-MM-DD');
    end if;
    v_local := (v_end_ts at time zone 'UTC') + make_interval(secs => v_off_secs);
    v_wake := to_char(v_local, 'YYYY-MM-DD"T"HH24:MI:SS')
              || case when v_off_secs < 0 then '-' else '+' end
              || to_char(abs(v_off_secs) / 3600, 'FM00') || ':'
              || to_char((abs(v_off_secs) % 3600) / 60, 'FM00');

    select decrypted_secret into v_url from vault.decrypted_secrets where name = 'chiron_wake_webhook_url';
    select decrypted_secret into v_key from vault.decrypted_secrets where name = 'chiron_wake_webhook_key';
    if v_url is null or v_key is null then
      raise warning 'notify_sleep_ready: vault secrets chiron_wake_webhook_url/key not set; skipping';
      return NEW;
    end if;

    -- Atomic check-and-set of the once-per-local-date marker. Only a strictly
    -- newer date wins; a concurrent writer blocks on the row lock, then sees it.
    update public.users u
       set goals = jsonb_set(coalesce(u.goals, '{}'::jsonb), '{sleep_ready_on}', to_jsonb(v_date), true)
     where u.id = NEW.user_id
       and coalesce(u.goals ->> 'sleep_ready_on', '') < v_date
    returning true into v_claimed;
    if v_claimed is not true then
      return NEW;
    end if;

    perform net.http_post(
      url     := v_url,
      body    := jsonb_build_object('event', 'sleep_ready', 'date', v_date, 'wake_time', v_wake),
      headers := jsonb_build_object(
                   'Content-Type',  'application/json',
                   'Authorization', 'Bearer ' || v_key),
      timeout_milliseconds := 5000
    );
  exception when others then
    -- Never block the Garmin upsert. The block's subtransaction rolls back the
    -- marker claim, so the next upsert for this row retries.
    raise warning 'notify_sleep_ready failed: % (%)', sqlerrm, sqlstate;
  end;
  return NEW;
end;
$fn$;

comment on function public.notify_sleep_ready() is
  'AFTER INSERT/UPDATE on garmin_sleep: POST {event:sleep_ready,date,wake_time} to Chiron via pg_net once per local date, only for a finalized row. Never raises.';

-- Trigger functions are not callable as RPC, but do not leave EXECUTE open anyway.
revoke all on function public.notify_sleep_ready() from public, anon, authenticated;

drop trigger if exists garmin_sleep_ready on public.garmin_sleep;
create trigger garmin_sleep_ready
  after insert or update of sleep_data on public.garmin_sleep
  for each row
  when (NEW.sleep_data is not null)
  execute function public.notify_sleep_ready();
