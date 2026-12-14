-- Typed views over the raw JSON. Recreated on every sync, so they can evolve freely.

CREATE OR REPLACE VIEW v_sleep AS
SELECT
    day                                                           AS wake_date,
    (payload->'sleep'->'interval'->>'startTime')::timestamptz     AS start_time,
    (payload->'sleep'->'interval'->>'endTime')::timestamptz       AS end_time,
    (payload->'sleep'->'metadata'->>'mainSleep')::boolean         AS main_sleep,
    (payload->'sleep'->'metadata'->>'nap')::boolean               AS nap,
    (payload->'sleep'->'summary'->>'minutesAsleep')::int          AS minutes_asleep,
    (payload->'sleep'->'summary'->>'minutesAwake')::int           AS minutes_awake,
    (payload->'sleep'->'summary'->>'minutesInSleepPeriod')::int   AS minutes_in_bed,
    (payload->'sleep'->'summary'->>'minutesToFallAsleep')::int    AS minutes_to_fall_asleep,
    (SELECT (s->>'minutes')::int FROM jsonb_array_elements(payload->'sleep'->'summary'->'stagesSummary') s WHERE s->>'type'='DEEP')  AS deep_min,
    (SELECT (s->>'minutes')::int FROM jsonb_array_elements(payload->'sleep'->'summary'->'stagesSummary') s WHERE s->>'type'='LIGHT') AS light_min,
    (SELECT (s->>'minutes')::int FROM jsonb_array_elements(payload->'sleep'->'summary'->'stagesSummary') s WHERE s->>'type'='REM')   AS rem_min,
    (SELECT (s->>'minutes')::int FROM jsonb_array_elements(payload->'sleep'->'summary'->'stagesSummary') s WHERE s->>'type'='AWAKE') AS awake_min
FROM raw_points
WHERE data_type = 'sleep';

CREATE OR REPLACE VIEW v_daily AS
WITH days AS (
    SELECT day FROM raw_points UNION SELECT day FROM daily_rollups
),
r AS (
    SELECT day,
      avg((payload->'dailyRestingHeartRate'->>'beatsPerMinute')::numeric)                         AS resting_hr,
      avg((payload->'dailyHeartRateVariability'->>'averageHeartRateVariabilityMilliseconds')::numeric) AS hrv_rmssd_ms,
      avg((payload->'dailyHeartRateVariability'->>'deepSleepRootMeanSquareOfSuccessiveDifferencesMilliseconds')::numeric) AS hrv_deep_sleep_ms,
      avg((payload->'dailyOxygenSaturation'->>'averagePercentage')::numeric)                     AS spo2_avg_pct,
      avg((payload->'dailyRespiratoryRate'->>'breathsPerMinute')::numeric)                       AS breaths_per_min,
      avg(nullif((payload->'dailySleepTemperatureDerivations'->>'nightlyTemperatureCelsius')::numeric, 'NaN'))  AS nightly_temp_c,
      avg(nullif((payload->'dailySleepTemperatureDerivations'->>'baselineTemperatureCelsius')::numeric, 'NaN')) AS baseline_temp_c,
      avg((payload->'dailyVo2Max'->>'vo2Max')::numeric)                                          AS vo2_max,
      avg((payload->'weight'->>'weightGrams')::numeric / 1000)                                   AS weight_kg
    FROM raw_points GROUP BY day
),
u AS (
    SELECT day,
      max((payload->'steps'->>'countSum')::numeric)               FILTER (WHERE data_type='steps')        AS steps,
      max((payload->'distance'->>'millimetersSum')::numeric / 1e6) FILTER (WHERE data_type='distance') AS distance_km,
      max((payload->'floors'->>'countSum')::numeric)              FILTER (WHERE data_type='floors')       AS floors,
      max((payload->'totalCalories'->>'kcalSum')::numeric)        FILTER (WHERE data_type='total-calories') AS total_kcal,
      max((payload->'activeEnergyBurned'->>'kcalSum')::numeric)   FILTER (WHERE data_type='active-energy-burned') AS active_kcal,
      max(coalesce((payload->'activeZoneMinutes'->>'sumInFatBurnHeartZone')::numeric,0)
        + coalesce((payload->'activeZoneMinutes'->>'sumInCardioHeartZone')::numeric,0)
        + coalesce((payload->'activeZoneMinutes'->>'sumInPeakHeartZone')::numeric,0)) FILTER (WHERE data_type='active-zone-minutes') AS azm,
      max((payload->'heartRate'->>'beatsPerMinuteAvg')::numeric)  FILTER (WHERE data_type='heart-rate')   AS hr_avg,
      max((payload->'heartRate'->>'beatsPerMinuteMax')::numeric)  FILTER (WHERE data_type='heart-rate')   AS hr_max
    FROM daily_rollups GROUP BY day
),
s AS (
    SELECT DISTINCT ON (wake_date)
           wake_date AS day, minutes_asleep, deep_min, rem_min, light_min, awake_min, start_time AS bedtime, end_time AS wake_time
    FROM v_sleep WHERE main_sleep IS DISTINCT FROM false AND nap IS DISTINCT FROM true
    ORDER BY wake_date, minutes_asleep DESC NULLS LAST
)
SELECT d.day,
       u.steps, u.distance_km, u.floors, u.azm, u.total_kcal, u.active_kcal, u.hr_avg, u.hr_max,
       r.resting_hr, r.hrv_rmssd_ms, r.hrv_deep_sleep_ms, r.spo2_avg_pct, r.breaths_per_min,
       r.nightly_temp_c, r.baseline_temp_c, r.vo2_max, r.weight_kg,
       s.minutes_asleep, s.deep_min, s.rem_min, s.light_min, s.awake_min, s.bedtime, s.wake_time
FROM days d
LEFT JOIN r USING (day)
LEFT JOIN u USING (day)
LEFT JOIN s USING (day)
ORDER BY d.day;
