#!/usr/bin/env python3
import argparse
import random
import tempfile
from pathlib import Path

import boto3
import geopandas as gpd


def split_s3_uri(s3_uri: str):
    if not s3_uri.startswith("s3://"):
        raise ValueError("Expected an s3:// URI")
    bucket, _, prefix = s3_uri.removeprefix("s3://").partition("/")
    return bucket, prefix.rstrip("/") + "/"


def list_gpkg_keys(bucket: str, prefix: str):
    s3 = boto3.client("s3")
    paginator = s3.get_paginator("list_objects_v2")
    for page in paginator.paginate(Bucket=bucket, Prefix=prefix):
        for item in page.get("Contents", []):
            key = item["Key"]
            if key.lower().endswith(".gpkg"):
                yield key


def validate_gpkg(s3, bucket: str, key: str):
    with tempfile.TemporaryDirectory(prefix="hms_gpkg_check_") as work_dir:
        local_path = Path(work_dir) / Path(key).name
        s3.download_file(bucket, key, str(local_path))
        layers = gpd.list_layers(local_path)
        if len(layers) != 1:
            raise ValueError(f"expected one layer, found {len(layers)}")

        layer_name = layers.iloc[0]["name"]
        features = gpd.read_file(local_path, layer=layer_name)
        if features.empty:
            raise ValueError("layer contains no features")
        return layer_name, len(features), features.crs


def main():
    parser = argparse.ArgumentParser(description="Sample and validate HMS daily GeoPackages in S3.")
    parser.add_argument("s3_prefix", help="S3 prefix containing the generated .gpkg files")
    parser.add_argument("--count", type=int, default=5, help="Number of random files to validate (default: 5)")
    args = parser.parse_args()

    if args.count < 1:
        parser.error("--count must be at least 1")

    bucket, prefix = split_s3_uri(args.s3_prefix)
    keys = list(list_gpkg_keys(bucket, prefix))
    if not keys:
        raise FileNotFoundError(f"No .gpkg files found under {args.s3_prefix}")

    samples = random.sample(keys, k=min(args.count, len(keys)))
    s3 = boto3.client("s3")
    failures = 0
    for key in samples:
        try:
            layer_name, feature_count, crs = validate_gpkg(s3, bucket, key)
            print(f"PASS s3://{bucket}/{key}: layer={layer_name}, features={feature_count}, crs={crs}")
        except Exception as exc:
            failures += 1
            print(f"FAIL s3://{bucket}/{key}: {exc}")

    if failures:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
