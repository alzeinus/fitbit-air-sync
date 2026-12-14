-- Fitbit Air / Google Health API storage. Idempotent: safe to run on every sync.

-- Raw data points from dataPoints.list (daily summaries, sleep/exercise sessions, samples).
-- One row per data point. Re-fetched windows are deleted and re-inserted per (data_type, day).
CREATE TABLE IF NOT EXISTS raw_points (
    data_type   text        NOT NULL,
    day         date        NOT NULL,          -- user's local (civil) date the point belongs to
    point_hash  text        NOT NULL,          -- md5 of the payload, dedupes identical points
    payload     jsonb       NOT NULL,          -- the full DataPoint as returned by the API
    fetched_at  timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (data_type, point_hash)
);
CREATE INDEX IF NOT EXISTS raw_points_type_day ON raw_points (data_type, day);

-- Per-day aggregates from dataPoints:dailyRollUp (steps, distance, calories, HR avg/min/max ...).
CREATE TABLE IF NOT EXISTS daily_rollups (
    data_type   text        NOT NULL,
    day         date        NOT NULL,
    payload     jsonb       NOT NULL,          -- the full DailyRollupDataPoint
    fetched_at  timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (data_type, day)
);

-- Heart rate in 5-minute buckets from dataPoints:rollUp.
CREATE TABLE IF NOT EXISTS heart_rate_5min (
    start_time  timestamptz PRIMARY KEY,
    bpm_avg     numeric,
    bpm_min     numeric,
    bpm_max     numeric,
    fetched_at  timestamptz NOT NULL DEFAULT now()
);

-- One row per sync run, plus per-type errors, so failures are visible from SQL.
CREATE TABLE IF NOT EXISTS sync_log (
    id          bigserial   PRIMARY KEY,
    run_at      timestamptz NOT NULL DEFAULT now(),
    mode        text        NOT NULL,          -- daily | backfill
    status      text        NOT NULL,          -- ok | partial | auth_failed | failed
    range_start date,
    range_end   date,
    detail      jsonb
);
