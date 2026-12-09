#!/usr/bin/env python3
"""Script 1: download AirNow hourly .dat files and each day's active-sites.dat.

For every day in the range this fetches HourlyData_YYYYMMDDHH.dat for hours
00-23 plus active-sites.dat, and stores them unchanged under
<output>/YYYYMMDD/ (a local directory or an s3://bucket/prefix).

Files that already exist are skipped, except hourly files from the last 48
hours: AirNow keeps revising those, so they are always downloaded again.
Use --overwrite to download everything again.

Example:
    python script/fetch_airnow_hourly.py --start-date 20260601 --end-date 20260607
    python script/fetch_airnow_hourly.py --start-date 20260601 \
        --output s3://airquality-data-store-develop/airnow/raw
"""

import argparse
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
import sys
import time
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

from airnow_common import (
    ACTIVE_SITES_NAME, BASE_URL, hourly_name, make_store, parse_date, raw_key,
    resolve_range,
)

MAX_BYTES = 100 * 1024 * 1024
RETRIES = 3
REFRESH_WINDOW = timedelta(hours=48)


def download(url, timeout=120):
    """Return the file bytes, or None if the server has no such file (404)."""
    request = Request(url, headers={"User-Agent": "aq-data-airnow-fetcher/1.0"})
    for attempt in range(1, RETRIES + 1):
        try:
            with urlopen(request, timeout=timeout) as response:
                payload = response.read(MAX_BYTES + 1)
            if len(payload) > MAX_BYTES:
                raise ValueError(f"{url} exceeds the {MAX_BYTES // 2**20} MiB limit")
            return payload
        except HTTPError as exc:
            if exc.code == 404:
                return None
            error = exc
        except (URLError, TimeoutError, ConnectionError) as exc:
            error = exc
        if attempt == RETRIES:
            raise error
        time.sleep(2 ** attempt)


def build_tasks(days, now):
    tasks = []
    for day in days:
        tasks.append((day, ACTIVE_SITES_NAME, None))
        for hour in range(24):
            start = datetime(day.year, day.month, day.day, hour, tzinfo=timezone.utc)
            tasks.append((day, hourly_name(day, hour), start))
    return tasks


def run_task(task, store, overwrite, now):
    day, name, hour_start = task
    key = raw_key(day, name)
    recent = hour_start is not None and now - hour_start < REFRESH_WINDOW
    if not overwrite and not recent and store.exists(key):
        return name, "skipped"
    payload = download(f"{BASE_URL}/{day:%Y}/{day:%Y%m%d}/{name}")
    if payload is None:
        return name, "missing"
    store.write(key, payload)
    return name, "downloaded"


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--start-date", required=True, type=parse_date,
                        help="First day to fetch (YYYYMMDD or YYYY-MM-DD)")
    parser.add_argument("--end-date", type=parse_date,
                        help="Last day to fetch, inclusive (default: today, UTC)")
    parser.add_argument("--output", default="data/airnow/raw",
                        help="Local directory or s3://bucket/prefix (default: %(default)s)")
    parser.add_argument("--workers", type=int, default=4,
                        help="Parallel downloads (default: %(default)s)")
    parser.add_argument("--overwrite", action="store_true",
                        help="Download files that already exist")
    args = parser.parse_args(argv)

    days = resolve_range(args.start_date, args.end_date)
    store = make_store(args.output)
    now = datetime.now(timezone.utc)
    tasks = build_tasks(days, now)
    print(f"Fetching {len(days)} day(s), {len(tasks)} files -> {args.output}")

    counts = {"downloaded": 0, "skipped": 0, "missing": 0}
    failures = []

    def guarded(task):
        try:
            return run_task(task, store, args.overwrite, now)
        except Exception as exc:  # keep going; report at the end
            return raw_key(task[0], task[1]), f"failed: {exc}"

    with ThreadPoolExecutor(max_workers=args.workers) as pool:
        for name, status in pool.map(guarded, tasks):
            if status in counts:
                counts[status] += 1
            else:
                failures.append((name, status))
                print(f"  {name}: {status}", file=sys.stderr)

    print(f"Done: {counts['downloaded']} downloaded, {counts['skipped']} skipped, "
          f"{counts['missing']} not on server, {len(failures)} failed")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
