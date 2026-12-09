#!/usr/bin/env python3
"""Script 2: turn raw AirNow hourly .dat files into CSVs per parameter and site.

Reads the files saved by fetch_airnow_hourly.py and writes one CSV per
parameter, site and day with every hour of that day as a row:
    <output>/<parameter folder>/YYYYMMDD_<AQSID>.csv
e.g. airnow/hourly/co/20260601_000010601.csv

Each CSV row carries the hourly record plus the site's latitude/longitude
(from that day's active-sites.dat, converted from degrees/minutes/seconds to
decimal degrees) so the files can be loaded straight into a spatial layer.

Example:
    python script/process_airnow_hourly.py --start-date 20260601 --end-date 20260607
    python script/process_airnow_hourly.py --start-date 20260601 \
        --input s3://airquality-data-store-develop/airnow/raw \
        --output s3://airquality-data-store-develop/airnow/hourly
"""

import argparse
from decimal import Decimal, InvalidOperation
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
import re
import sys

from airnow_common import (
    ACTIVE_SITES_NAME, hourly_name, make_store, parse_date, raw_key, resolve_range,
)

# AirNow parameter name -> output folder
PARAMETERS = {
    "NO2T": "no2",
    "SO2": "so2",
    "CO": "co",
    "PM2.5": "pm25",
    "PM10": "pm10",
    "OZONE": "ozone",
}

COLUMNS = [
    "datetime_gmt_utc", "aqsid", "site_name", "gmt_offset", "parameter",
    "units", "value", "data_source", "latitude", "longitude", "network_code",
]

TEXT_COLUMNS = {"aqsid", "site_name", "parameter", "units", "data_source", "network_code"}

# 000010601, 53, 18, 16, -60, 21, 51,'Goose Bay    ',CN2
ACTIVE_SITE_RE = re.compile(
    r"^\s*([^,]+?)\s*,\s*(-?\d+)\s*,\s*(\d+)\s*,\s*(\d+)\s*,"
    r"\s*(-?\d+)\s*,\s*(\d+)\s*,\s*(\d+)\s*,\s*'(.*)'\s*,\s*([^,]*?)\s*$"
)
SAFE_ID_RE = re.compile(r"[^A-Za-z0-9_-]")


def dms_to_decimal(degrees, minutes, seconds):
    """The sign sits on the degrees field; check the text so "-0" is not lost."""
    sign = -1 if degrees.strip().startswith("-") else 1
    value = abs(int(degrees)) + int(minutes) / 60 + int(seconds) / 3600
    return round(sign * value, 6)


def to_number(text, kind):
    """Parse a numeric field; None when it is not a number (written as an empty cell)."""
    try:
        return kind(text)
    except (ValueError, InvalidOperation):
        return None


def parse_active_sites(text):
    """Return {aqsid: (latitude, longitude, network_code)}."""
    sites = {}
    for line in text.splitlines():
        match = ACTIVE_SITE_RE.match(line)
        if not match:
            continue
        aqsid, lat_d, lat_m, lat_s, lon_d, lon_m, lon_s, _name, code = match.groups()
        sites[aqsid] = (dms_to_decimal(lat_d, lat_m, lat_s),
                        dms_to_decimal(lon_d, lon_m, lon_s), code)
    return sites


def parse_hourly(text, parameters):
    """Return ([(parameter, aqsid, record)], unreadable_line_count) for the wanted parameters."""
    records = []
    bad = 0
    for line in text.splitlines():
        if not line.strip():
            continue
        fields = line.split("|", 8)
        if len(fields) != 9 or fields[5] not in parameters:
            if len(fields) != 9:
                bad += 1
            continue
        date_text, time_text, aqsid, site, offset, parameter, units, value, source = (
            f.strip() for f in fields)
        try:
            stamp = datetime.strptime(f"{date_text} {time_text}", "%m/%d/%y %H:%M")
        except ValueError:
            bad += 1
            continue
        records.append((parameter, aqsid, {
            "datetime_gmt_utc": stamp.strftime("%Y-%m-%dT%H:%M:%SZ"),
            "aqsid": aqsid, "site_name": site, "gmt_offset": to_number(offset, int),
            "parameter": parameter, "units": units, "value": to_number(value, Decimal),
            "data_source": source,
        }))
    return records, bad


def csv_cell(column, value):
    """Quote text columns, leave numbers, timestamps and blanks bare.

    Quoting makes GDAL (QUOTED_FIELDS_AS_STRING=YES) keep IDs such as 060410001
    as strings instead of guessing a different type for every file.
    """
    if value is None:
        return ""
    if column in TEXT_COLUMNS:
        return '"' + str(value).replace('"', '""') + '"'
    return str(value)


def build_outputs(day, records, sites, parameters):
    """Group (parameter, aqsid, record) tuples into {key: csv bytes}, one file per site.

    Also returns how many files have no coordinates.
    """
    grouped = {}
    for parameter, aqsid, record in records:
        grouped.setdefault((parameter, aqsid), []).append(record)
    outputs = {}
    no_coords = 0
    for (parameter, aqsid), rows in grouped.items():
        rows.sort(key=lambda row: row["datetime_gmt_utc"])
        lat, lon, code = sites.get(aqsid, (None, None, ""))
        if lat is None:
            no_coords += 1
        lines = [",".join(COLUMNS)]
        for row in rows:
            record = {**row, "latitude": lat, "longitude": lon, "network_code": code}
            lines.append(",".join(csv_cell(column, record[column]) for column in COLUMNS))
        key = f"{parameters[parameter]}/{day:%Y%m%d}_{SAFE_ID_RE.sub('_', aqsid)}.csv"
        outputs[key] = ("\n".join(lines) + "\n").encode("utf-8")
    return outputs, no_coords


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--start-date", required=True, type=parse_date,
                        help="First day to process (YYYYMMDD or YYYY-MM-DD)")
    parser.add_argument("--end-date", type=parse_date,
                        help="Last day to process, inclusive (default: today, UTC)")
    parser.add_argument("--input", default="data/airnow/raw",
                        help="Raw files from script 1: directory or s3://bucket/prefix "
                             "(default: %(default)s)")
    parser.add_argument("--output", default="data/airnow/hourly",
                        help="Where to write the CSVs: directory or s3://bucket/prefix "
                             "(default: %(default)s)")
    parser.add_argument("--parameters", default=",".join(PARAMETERS),
                        help="AirNow parameter names to keep (default: %(default)s). "
                             "Known: " + ", ".join(PARAMETERS) + ". Others go to a folder "
                             "named after the lower-cased parameter.")
    parser.add_argument("--workers", type=int, default=16,
                        help="Parallel file writes (default: %(default)s)")
    args = parser.parse_args(argv)

    wanted = {}
    for name in (p.strip() for p in args.parameters.split(",") if p.strip()):
        wanted[name] = PARAMETERS.get(name, SAFE_ID_RE.sub("_", name.lower()))
    days = resolve_range(args.start_date, args.end_date)
    source, target = make_store(args.input), make_store(args.output)

    written = no_coords = bad_lines = missing_hours = 0
    failures = []

    def put(item):
        try:
            target.write(*item)
            return None
        except Exception as exc:
            return f"{item[0]}: {exc}"

    sites, sites_day = {}, None

    with ThreadPoolExecutor(max_workers=args.workers) as pool:
        for day in days:
            payload = source.read(raw_key(day, ACTIVE_SITES_NAME))
            if payload is not None:
                sites = parse_active_sites(payload.decode("utf-8", errors="replace"))
                sites_day = day
            elif sites_day is None:
                print(f"{day}: no {ACTIVE_SITES_NAME}; coordinates will be blank",
                      file=sys.stderr)
            else:
                print(f"{day}: no {ACTIVE_SITES_NAME}; using the one from {sites_day}",
                      file=sys.stderr)

            day_records = []
            for hour in range(24):
                payload = source.read(raw_key(day, hourly_name(day, hour)))
                if payload is None:
                    missing_hours += 1
                    continue
                records, bad = parse_hourly(payload.decode("utf-8", errors="replace"), wanted)
                bad_lines += bad
                day_records.extend(records)

            outputs, missing = build_outputs(day, day_records, sites, wanted)
            no_coords += missing
            for error in pool.map(put, outputs.items()):
                if error:
                    failures.append(error)
            written += len(outputs)
            print(f"{day}: {len(outputs)} CSV files")

    print(f"Done: {written - len(failures)} files written to {args.output}; "
          f"{missing_hours} hourly file(s) not found in {args.input}; "
          f"{no_coords} file(s) with no coordinates; {bad_lines} unreadable line(s)")
    for error in failures[:20]:
        print(f"  write failed: {error}", file=sys.stderr)
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
