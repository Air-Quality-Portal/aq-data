"""Shared helpers for the AirNow hourly fetch and preprocessing scripts."""

from datetime import date, datetime, timedelta, timezone

BASE_URL = "https://s3-us-west-1.amazonaws.com/files.airnowtech.org/airnow"
ACTIVE_SITES_NAME = "active-sites.dat"


def parse_date(text):
    """Accept YYYYMMDD or YYYY-MM-DD."""
    for fmt in ("%Y%m%d", "%Y-%m-%d"):
        try:
            return datetime.strptime(text, fmt).date()
        except ValueError:
            pass
    raise ValueError(f"Invalid date '{text}': use YYYYMMDD or YYYY-MM-DD")


def resolve_range(start, end):
    """Return the list of days from start to end inclusive (end defaults to today, UTC)."""
    if end is None:
        end = datetime.now(timezone.utc).date()
    if start > end:
        raise ValueError("--start-date cannot be after --end-date")
    return [start + timedelta(days=n) for n in range((end - start).days + 1)]


def hourly_name(day, hour):
    return f"HourlyData_{day:%Y%m%d}{hour:02d}.dat"


def raw_key(day, name):
    """Location of a raw file below the raw root; mirrors AirNow's airnow/YYYY/YYYYMMDD/."""
    return f"{day:%Y%m%d}/{name}"


class LocalStore:
    def __init__(self, root):
        from pathlib import Path
        self.root = Path(root)

    def write(self, key, data):
        path = self.root / key
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(path.name + ".part")
        tmp.write_bytes(data)
        tmp.replace(path)

    def read(self, key):
        path = self.root / key
        return path.read_bytes() if path.is_file() else None

    def exists(self, key):
        return (self.root / key).is_file()


class S3Store:
    def __init__(self, uri):
        import boto3  # imported lazily so local runs need no AWS packages
        bucket, _, prefix = uri[5:].partition("/")
        if not bucket:
            raise ValueError("S3 location must include a bucket: s3://bucket/prefix")
        self.bucket = bucket
        self.prefix = prefix.strip("/")
        self.client = boto3.client("s3")

    def _key(self, key):
        return f"{self.prefix}/{key}" if self.prefix else key

    def write(self, key, data):
        self.client.put_object(Bucket=self.bucket, Key=self._key(key), Body=data)

    def read(self, key):
        from botocore.exceptions import ClientError
        try:
            return self.client.get_object(Bucket=self.bucket, Key=self._key(key))["Body"].read()
        except ClientError as exc:
            if exc.response["Error"]["Code"] in ("NoSuchKey", "404"):
                return None
            raise

    def exists(self, key):
        from botocore.exceptions import ClientError
        try:
            self.client.head_object(Bucket=self.bucket, Key=self._key(key))
            return True
        except ClientError as exc:
            if exc.response["Error"]["Code"] in ("NoSuchKey", "404"):
                return False
            raise


def make_store(location):
    """A local directory path, or an s3://bucket/prefix URI."""
    if location.startswith("s3://"):
        return S3Store(location)
    return LocalStore(location)
