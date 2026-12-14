# fitbit-air-sync

Daily pull of Fitbit Air data from the Google Health API (v4) into Render Postgres.

- `sync.py`: the job. `SYNC_MODE=daily` (default) re-pulls the last 4 days. `SYNC_MODE=backfill` with `BACKFILL_START=YYYY-MM-DD` pulls history.
- `schema.sql`: raw tables (`raw_points`, `daily_rollups`, `heart_rate_5min`, `sync_log`).
- `views.sql`: typed views `v_daily` and `v_sleep`.
- `auth_bootstrap.py`: one-time Google sign-in on your own computer. It prints the refresh token.

Env: `GOOGLE_CLIENT_ID`, `GOOGLE_CLIENT_SECRET`, `GOOGLE_REFRESH_TOKEN`, `DATABASE_URL`, optional `LOCAL_TZ` (default Asia/Beirut).

Exit code 2 means the refresh token was revoked. Re-run `auth_bootstrap.py` and update the env var. Every run writes a row to `sync_log`.

Render cron: build `pip install -r requirements.txt`, command `python sync.py`, schedule `0 4 * * *` (06:00 Beirut in winter, 07:00 in summer; Render cron runs in UTC).
