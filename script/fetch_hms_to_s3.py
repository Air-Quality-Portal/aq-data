#!/usr/bin/env python3
"""Download dated NOAA HMS ZIPs and upload their shapefile components to S3."""

import argparse
from datetime import date, datetime, timedelta, timezone
import hashlib
import io
import json
from pathlib import PurePosixPath
from urllib.error import HTTPError
from urllib.request import Request, urlopen
import zipfile


BASE_URL = "https://satepsanone.nesdis.noaa.gov/pub/FIRE/web/HMS"
TARGETS = {
    "fire": ("Fire_Points", "s3://airquality-data-store-develop/hms_fire/"),
    "smoke": ("Smoke_Polygons", "s3://airquality-data-store-develop/hms_smoke/hms/"),
}
ALLOWED_SUFFIXES = {
    ".shp", ".shx", ".dbf", ".prj", ".cpg", ".qix", ".sbn", ".sbx", ".shp.xml",
}
MAX_ZIP_BYTES = 100 * 1024 * 1024
MAX_EXTRACTED_BYTES = 500 * 1024 * 1024


def resolve_dates(single=None, start=None, end=None, current=False):
    if sum((single is not None, start is not None or end is not None, current)) != 1:
        raise ValueError("Choose --date, --current-date, or both --start-date and --end-date")
    if current:
        single = datetime.now(timezone.utc).date()
    if single is not None:
        return [single]
    if start is None or end is None:
        raise ValueError("--start-date and --end-date must be provided together")
    if start > end:
        raise ValueError("--start-date cannot be after --end-date")
    return [start + timedelta(days=offset) for offset in range((end - start).days + 1)]


def s3_location(uri):
    if not uri.startswith("s3://"):
        raise ValueError(f"Expected an s3:// destination: {uri}")
    bucket, _, prefix = uri[5:].partition("/")
    if not bucket:
        raise ValueError("S3 destination must include a bucket")
    return bucket, prefix.rstrip("/")


def build_url(kind, day):
    product = TARGETS[kind][0]
    return f"{BASE_URL}/{product}/Shapefile/{day:%Y/%m}/hms_{kind}{day:%Y%m%d}.zip"


def download_zip(url, timeout=120):
    request = Request(url, headers={"User-Agent": "aq-data-hms-downloader/1.0"})
    with urlopen(request, timeout=timeout) as response:
        payload = response.read(MAX_ZIP_BYTES + 1)
    if len(payload) > MAX_ZIP_BYTES:
        raise ValueError("ZIP download exceeds the 100 MiB limit")
    return payload


def extract_components(payload, kind, day):
    """Validate all components before uploading; flatten ZIP directories safely."""
    stem = f"hms_{kind}{day:%Y%m%d}"
    files = {}
    with zipfile.ZipFile(io.BytesIO(payload)) as archive:
        if sum(member.file_size for member in archive.infolist()) > MAX_EXTRACTED_BYTES:
            raise ValueError("Archive exceeds the 500 MiB extracted-size limit")
        for member in archive.infolist():
            if member.is_dir():
                continue
            name = PurePosixPath(member.filename).name
            suffix = name[len(stem):].lower() if name.startswith(stem) else ""
            if suffix not in ALLOWED_SUFFIXES:
                continue
            output_name = f"{stem}{suffix}"
            if output_name in files:
                raise ValueError(f"Duplicate component in ZIP: {output_name}")
            files[output_name] = archive.read(member)
    required = {f"{stem}{suffix}" for suffix in (".shp", ".shx", ".dbf", ".prj")}
    missing = required - files.keys()
    if missing:
        raise ValueError(f"ZIP lacks required components: {', '.join(sorted(missing))}")
    if any(not files[name] for name in required):
        raise ValueError("ZIP contains an empty required component")
    return files


def fetch_day(kind, day, destination, s3=None, dry_run=False, timeout=120):
    bucket, prefix = s3_location(destination)
    url = build_url(kind, day)
    payload = download_zip(url, timeout=timeout)
    checksum = hashlib.sha256(payload).hexdigest()
    files = extract_components(payload, kind, day)
    keys = []
    for filename, content in sorted(files.items()):
        key = f"{prefix}/{filename}" if prefix else filename
        if not dry_run:
            if s3 is None:
                raise ValueError("An S3 client is required unless --dry-run is set")
            s3.put_object(
                Bucket=bucket,
                Key=key,
                Body=content,
                ContentType="application/octet-stream",
                Metadata={"source-zip-sha256": checksum, "observation-day": day.isoformat()},
            )
        keys.append(f"s3://{bucket}/{key}")
    return {
        "status": "dry_run" if dry_run else "uploaded",
        "kind": kind, "date": day.isoformat(), "url": url,
        "zip_sha256": checksum, "file_count": len(keys), "files": keys,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--date", type=date.fromisoformat, help="Single observation day: YYYY-MM-DD")
    parser.add_argument("--start-date", type=date.fromisoformat, help="First day of an inclusive range")
    parser.add_argument("--end-date", type=date.fromisoformat, help="Last day of an inclusive range")
    parser.add_argument("--current-date", action="store_true", help="Use today's UTC date")
    parser.add_argument("--kind", choices=("all", "fire", "smoke"), default="all")
    parser.add_argument("--fire-prefix", default=TARGETS["fire"][1])
    parser.add_argument("--smoke-prefix", default=TARGETS["smoke"][1])
    parser.add_argument("--dry-run", action="store_true", help="Download and validate without S3 writes")
    parser.add_argument("--timeout", type=int, default=120, help="HTTP timeout in seconds")
    args = parser.parse_args()
    try:
        days = resolve_dates(args.date, args.start_date, args.end_date, args.current_date)
        s3_location(args.fire_prefix)
        s3_location(args.smoke_prefix)
        if args.timeout < 1:
            raise ValueError("--timeout must be positive")
    except ValueError as exc:
        parser.error(str(exc))
    s3 = None
    if not args.dry_run:
        import boto3

        s3 = boto3.client("s3")
    failures = missing = uploaded = 0
    for day in days:
        for kind in TARGETS if args.kind == "all" else (args.kind,):
            destination = args.fire_prefix if kind == "fire" else args.smoke_prefix
            try:
                report = fetch_day(kind, day, destination, s3, args.dry_run, args.timeout)
                uploaded += 1
            except HTTPError as exc:
                if exc.code == 404:
                    missing += 1
                    report = {"status": "not_available", "kind": kind, "date": day.isoformat(), "url": build_url(kind, day)}
                else:
                    failures += 1
                    report = {"status": "error", "kind": kind, "date": day.isoformat(), "error": str(exc)}
            except Exception as exc:
                failures += 1
                report = {"status": "error", "kind": kind, "date": day.isoformat(), "error": str(exc)}
            print(json.dumps(report), flush=True)
    print(json.dumps({"completed": uploaded, "not_available": missing, "failed": failures}), flush=True)
    if failures:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
