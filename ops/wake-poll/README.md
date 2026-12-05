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
