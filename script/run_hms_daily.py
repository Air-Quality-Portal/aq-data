#!/usr/bin/env python3
"""Daily HMS job: fetch NOAA shapefiles to S3, then build daily GeoPackages.

With no arguments, processes yesterday (UTC) only. The current day is never
processed because NOAA's file for it is still incomplete.
"""

import argparse
from datetime import date, datetime, timedelta, timezone
import json
from pathlib import Path
import subprocess
import sys

import boto3
from botocore.exceptions import ClientError

SCRIPT_DIR = Path(__file__).resolve().parent
BUCKET = "airquality-data-store-develop"
KINDS = {
    # kind: (shapefile prefix, gpkg output prefix)
    "fire": ("hms_fire/hms_fire", "hms_fire/hms_fire_point_featuresdb"),
    "smoke": ("hms_smoke/hms/hms_smoke", "hms_smoke/hms_smoke_featuresdb"),
}


def yesterday_utc():
    return datetime.now(timezone.utc).date() - timedelta(days=1)


def parse_args():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--start-date", type=date.fromisoformat, help="YYYY-MM-DD (default: yesterday UTC)")
    p.add_argument("--end-date", type=date.fromisoformat, help="YYYY-MM-DD (default: yesterday UTC)")
    p.add_argument("--kind", choices=("all", "fire", "smoke"), default="all")
    p.add_argument("--output-dir", default="output", help="Where the run report is written (DPS keeps ./output)")
    args = p.parse_args()
    latest = yesterday_utc()
    args.end_date = args.end_date or latest
    args.start_date = args.start_date or args.end_date
    if args.end_date > latest:
        p.error(f"--end-date {args.end_date} is after yesterday ({latest}); today is never processed")
    if args.start_date > args.end_date:
        p.error("--start-date cannot be after --end-date")
    return args


def shapefile_exists(s3, kind, day):
    key = f"{KINDS[kind][0]}{day:%Y%m%d}.shp"
    try:
        s3.head_object(Bucket=BUCKET, Key=key)
        return True
    except ClientError as exc:
        if exc.response["Error"]["Code"] in ("404", "NoSuchKey", "NotFound"):
            return False
        raise


def run(cmd):
    print("+", " ".join(cmd), flush=True)
    return subprocess.run(cmd).returncode


def main():
    args = parse_args()
    kinds = list(KINDS) if args.kind == "all" else [args.kind]
    days = [args.start_date + timedelta(days=i) for i in range((args.end_date - args.start_date).days + 1)]
    print(f"Processing {args.start_date} .. {args.end_date} kinds={kinds}", flush=True)

    report = {"start_date": args.start_date.isoformat(), "end_date": args.end_date.isoformat(), "results": []}
    failed = False

    # 1. NOAA zip -> shapefile components in S3 (404s are reported, not fatal).
    rc = run([
        sys.executable, str(SCRIPT_DIR / "fetch_hms_to_s3.py"),
        "--start-date", args.start_date.isoformat(),
        "--end-date", args.end_date.isoformat(),
        "--kind", args.kind,
    ])
    report["fetch_exit_code"] = rc
    failed |= rc != 0

    # 2. Shapefiles -> daily GPKG, only for days that actually landed in S3.
    s3 = boto3.client("s3")
    for day in days:
        for kind in kinds:
            entry = {"date": day.isoformat(), "kind": kind}
            if not shapefile_exists(s3, kind, day):
                entry["status"] = "skipped_no_shapefile"
            else:
                src = f"s3://{BUCKET}/{KINDS[kind][0]}{day:%Y%m%d}"
                dst = f"s3://{BUCKET}/{KINDS[kind][1]}"
                rc = run([sys.executable, str(SCRIPT_DIR / "hms-gpkg.py"), src, dst, "--kind", kind, "--daily"])
                entry["status"] = "ok" if rc == 0 else "error"
                failed |= rc != 0
            report["results"].append(entry)

    out = Path(args.output_dir)
    out.mkdir(parents=True, exist_ok=True)
    (out / f"hms_daily_{args.end_date:%Y%m%d}.json").write_text(json.dumps(report, indent=2))
    print(json.dumps(report, indent=2))
    sys.exit(1 if failed else 0)


if __name__ == "__main__":
    main()
