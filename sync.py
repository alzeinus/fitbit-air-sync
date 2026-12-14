"""Pull Fitbit Air data from the Google Health API (v4) into Postgres.

Modes (env SYNC_MODE):
  daily     re-pull the last DAILY_LOOKBACK_DAYS days up to today (default 4), so late phone syncs are caught
  backfill  pull everything from BACKFILL_START (YYYY-MM-DD) up to today

Required env: GOOGLE_CLIENT_ID, GOOGLE_CLIENT_SECRET, GOOGLE_REFRESH_TOKEN, DATABASE_URL
Exit codes: 0 ok/partial, 2 auth failed (refresh token revoked or expired), 1 other failure.
"""
import datetime as dt
import hashlib
import json
import os
import sys
import time
from pathlib import Path
from zoneinfo import ZoneInfo

import psycopg
import requests
from psycopg.types.json import Jsonb

API = "https://health.googleapis.com/v4/users/me/dataTypes"
TOKEN_URL = "https://oauth2.googleapis.com/token"
LOCAL_TZ = ZoneInfo(os.environ.get("LOCAL_TZ", "Asia/Beirut"))
MIN_INTERVAL_S = 0.25  # stays under the 300 requests/minute per-user limit

# dataPoints.list types -> filter field (API filter syntax, snake_case) and where the civil date lives.
LIST_TYPES = {
    "daily-resting-heart-rate": "daily",
    "daily-heart-rate-variability": "daily",
    "daily-oxygen-saturation": "daily",
    "daily-respiratory-rate": "daily",
    "daily-sleep-temperature-derivations": "daily",
    "daily-vo2-max": "daily",
    "daily-heart-rate-zones": "daily",
    "sleep": "sleep",
    "exercise": "session",
    "heart-rate-variability": "sample",
    "respiratory-rate-sleep-summary": "sample",
    "weight": "sample",
    "body-fat": "sample",
}
LIST_CHUNK_DAYS = 30

# dataPoints:dailyRollUp types -> max range in days per request.
ROLLUP_TYPES = {
    "steps": 90,
    "distance": 90,
    "floors": 90,
    "altitude": 90,
    "active-zone-minutes": 90,
    "active-energy-burned": 90,
    "sedentary-period": 90,
    "time-in-heart-rate-zone": 90,
    "core-body-temperature": 90,
    "active-minutes": 14,
    "total-calories": 14,
    "heart-rate": 14,
    "calories-in-heart-rate-zone": 14,
}
HR_CHUNK_DAYS = 13  # 14-day API cap; a DST shift can push 14 civil days past 14x24h


class AuthError(Exception):
    pass


def camel(kebab):
    head, *rest = kebab.split("-")
    return head + "".join(p.capitalize() for p in rest)


def date_obj(d):
    return {"year": d.year, "month": d.month, "day": d.day}


def to_date(o):
    try:
        return dt.date(int(o["year"]), int(o["month"]), int(o["day"]))
    except (KeyError, TypeError, ValueError):
        return None


def chunks(start, end, days):
    cur = start
    while cur < end:
        nxt = min(cur + dt.timedelta(days=days), end)
        yield cur, nxt
        cur = nxt


class Client:
    def __init__(self):
        self.s = requests.Session()
        self.token = None
        self.last = 0.0

    def refresh(self):
        r = requests.post(TOKEN_URL, data={
            "grant_type": "refresh_token",
            "client_id": os.environ["GOOGLE_CLIENT_ID"],
            "client_secret": os.environ["GOOGLE_CLIENT_SECRET"],
            "refresh_token": os.environ["GOOGLE_REFRESH_TOKEN"],
        }, timeout=30)
        if r.status_code in (400, 401):
            raise AuthError(r.text[:500])
        r.raise_for_status()
        self.token = r.json()["access_token"]

    def call(self, method, url, **kw):
        for attempt in range(6):
            wait = MIN_INTERVAL_S - (time.monotonic() - self.last)
            if wait > 0:
                time.sleep(wait)
            self.last = time.monotonic()
            r = self.s.request(method, url, headers={"Authorization": f"Bearer {self.token}"}, timeout=60, **kw)
            if r.status_code == 401 and attempt == 0:
                self.refresh()
                continue
            if r.status_code in (429, 500, 502, 503, 504):
                time.sleep(min(60, 2 ** attempt * 2))
                continue
            if r.status_code >= 400:
                raise requests.HTTPError(f"{r.status_code} {url}: {r.text[:400]}")
            return r.json()
        raise requests.HTTPError(f"gave up after retries: {url}")


def list_filter(dtype, kind, start, end):
    snake = dtype.replace("-", "_")
    if kind == "daily":
        field, lo, hi = f"{snake}.date", start.isoformat(), end.isoformat()
    elif kind == "sleep":
        field, lo, hi = "sleep.interval.civil_end_time", start.isoformat(), end.isoformat()
    elif kind == "session":
        field, lo, hi = f"{snake}.interval.civil_start_time", start.isoformat(), end.isoformat()
    else:  # sample
        field, lo, hi = f"{snake}.sample_time.civil_time", start.isoformat(), end.isoformat()
    return f'{field} >= "{lo}" AND {field} < "{hi}"'


def local_date(ts, offset):
    """Physical RFC-3339 time + UTC offset like '7200s' -> the user's local calendar date."""
    if not ts:
        return None
    try:
        t = dt.datetime.fromisoformat(ts.replace("Z", "+00:00"))
        secs = int(float(str(offset or "0s").rstrip("s")))
        return (t + dt.timedelta(seconds=secs)).date()
    except ValueError:
        return None


def point_day(dtype, kind, point, fallback):
    body = point.get(camel(dtype)) or {}
    iv = body.get("interval") or {}
    if kind == "daily":
        d = to_date(body.get("date"))
    elif kind == "sleep":  # sleep intervals carry no civil times: derive the wake-up date
        d = to_date((iv.get("civilEndTime") or {}).get("date")) or local_date(iv.get("endTime"), iv.get("endUtcOffset"))
    elif kind == "session":
        d = to_date((iv.get("civilStartTime") or {}).get("date")) or local_date(iv.get("startTime"), iv.get("startUtcOffset"))
    else:
        st = body.get("sampleTime") or {}
        d = to_date((st.get("civilTime") or {}).get("date")) or local_date(st.get("physicalTime"), st.get("utcOffset"))
    return d or fallback


def sync_list(api, db, dtype, kind, start, end):
    n = 0
    page_size = 25 if kind in ("sleep", "session") else 1000
    for a, b in chunks(start, end, LIST_CHUNK_DAYS):
        points, token = [], None
        while True:
            params = {"filter": list_filter(dtype, kind, a, b), "pageSize": page_size}
            if token:
                params["pageToken"] = token
            resp = api.call("GET", f"{API}/{dtype}/dataPoints", params=params)
            points += resp.get("dataPoints", [])
            token = resp.get("nextPageToken")
            if not token:
                break
        with db.transaction():
            db.execute("DELETE FROM raw_points WHERE data_type=%s AND day>=%s AND day<%s", (dtype, a, b))
            for p in points:
                h = hashlib.md5(json.dumps(p, sort_keys=True).encode()).hexdigest()
                db.execute(
                    "INSERT INTO raw_points (data_type, day, point_hash, payload) VALUES (%s,%s,%s,%s) "
                    "ON CONFLICT (data_type, point_hash) DO UPDATE SET day=EXCLUDED.day, fetched_at=now()",
                    (dtype, point_day(dtype, kind, p, a), h, Jsonb(p)))
        n += len(points)
    return n


def sync_rollup(api, db, dtype, max_days, start, end):
    n = 0
    for a, b in chunks(start, end, max_days):
        token = None
        while True:
            body = {"range": {"start": {"date": date_obj(a)}, "end": {"date": date_obj(b)}},
                    "windowSizeDays": 1, "pageSize": max_days}
            if token:
                body["pageToken"] = token
            resp = api.call("POST", f"{API}/{dtype}/dataPoints:dailyRollUp", json=body)
            with db.transaction():
                for p in resp.get("rollupDataPoints", []):
                    day = to_date((p.get("civilStartTime") or {}).get("date"))
                    if not day:
                        continue
                    db.execute(
                        "INSERT INTO daily_rollups (data_type, day, payload) VALUES (%s,%s,%s) "
                        "ON CONFLICT (data_type, day) DO UPDATE SET payload=EXCLUDED.payload, fetched_at=now()",
                        (dtype, day, Jsonb(p)))
                    n += 1
            token = resp.get("nextPageToken")
            if not token:
                break
    return n


def sync_hr_5min(api, db, start, end):
    n = 0
    for a, b in chunks(start, end, HR_CHUNK_DAYS):
        lo = dt.datetime.combine(a, dt.time(), LOCAL_TZ).astimezone(dt.timezone.utc)
        hi = dt.datetime.combine(b, dt.time(), LOCAL_TZ).astimezone(dt.timezone.utc)
        token = None
        while True:
            body = {"range": {"startTime": lo.isoformat().replace("+00:00", "Z"),
                              "endTime": hi.isoformat().replace("+00:00", "Z")},
                    "windowSize": "300s", "pageSize": 10000}
            if token:
                body["pageToken"] = token
            resp = api.call("POST", f"{API}/heart-rate/dataPoints:rollUp", json=body)
            with db.transaction():
                for p in resp.get("rollupDataPoints", []):
                    hr = p.get("heartRate")
                    if not hr or not p.get("startTime"):
                        continue
                    db.execute(
                        "INSERT INTO heart_rate_5min (start_time, bpm_avg, bpm_min, bpm_max) VALUES (%s,%s,%s,%s) "
                        "ON CONFLICT (start_time) DO UPDATE SET bpm_avg=EXCLUDED.bpm_avg, bpm_min=EXCLUDED.bpm_min, "
                        "bpm_max=EXCLUDED.bpm_max, fetched_at=now()",
                        (p["startTime"], hr.get("beatsPerMinuteAvg"), hr.get("beatsPerMinuteMin"),
                         hr.get("beatsPerMinuteMax")))
                    n += 1
            token = resp.get("nextPageToken")
            if not token:
                break
    return n


def main():
    mode = os.environ.get("SYNC_MODE", "daily")
    today = dt.datetime.now(LOCAL_TZ).date()
    end = today + dt.timedelta(days=1)
    if mode == "backfill":
        start = dt.date.fromisoformat(os.environ.get("BACKFILL_START", (today - dt.timedelta(days=730)).isoformat()))
    else:
        start = today - dt.timedelta(days=int(os.environ.get("DAILY_LOOKBACK_DAYS", "4")))

    db = psycopg.connect(os.environ["DATABASE_URL"], autocommit=True)
    db.execute((Path(__file__).parent / "schema.sql").read_text())
    db.execute((Path(__file__).parent / "views.sql").read_text())

    def log(status, detail):
        db.execute("INSERT INTO sync_log (mode, status, range_start, range_end, detail) VALUES (%s,%s,%s,%s,%s)",
                   (mode, status, start, end, Jsonb(detail)))

    api = Client()
    try:
        api.refresh()
    except AuthError as e:
        log("auth_failed", {"error": str(e)})
        print(f"AUTH FAILED: re-run auth_bootstrap.py and update GOOGLE_REFRESH_TOKEN. {e}", file=sys.stderr)
        return 2

    counts, errors = {}, {}
    jobs = [(t, lambda t=t, k=k: sync_list(api, db, t, k, start, end)) for t, k in LIST_TYPES.items()]
    jobs += [(t, lambda t=t, m=m: sync_rollup(api, db, t, m, start, end)) for t, m in ROLLUP_TYPES.items()]
    jobs += [("heart-rate-5min", lambda: sync_hr_5min(api, db, start, end))]
    for name, job in jobs:
        try:
            counts[name] = job()
            print(f"{name}: {counts[name]}")
        except Exception as e:  # one bad type must not stop the others
            errors[name] = str(e)[:500]
            print(f"{name}: ERROR {errors[name]}", file=sys.stderr)

    status = "ok" if not errors else ("failed" if not counts else "partial")
    log(status, {"counts": counts, "errors": errors})
    print(f"done: {status} {start}..{end}")
    return 0 if status != "failed" else 1


if __name__ == "__main__":
    sys.exit(main())
