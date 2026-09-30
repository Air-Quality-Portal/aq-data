#!/usr/bin/env python3
"""Combine HMS GeoPackages from a local directory or S3 prefix into one file."""

import argparse
import tempfile
from pathlib import Path
from typing import Union

import boto3
import geopandas as gpd


def _s3_location(uri: str):
    """Split an s3:// URI into bucket and key/prefix."""
    bucket, separator, key = uri.removeprefix("s3://").partition("/")
    if not bucket or not separator or not key:
        raise ValueError(f"Expected an S3 URI with a bucket and key/prefix: {uri}")
    return bucket, key


def _list_gpkg_keys(bucket: str, prefix: str):
    s3 = boto3.client("s3")
    paginator = s3.get_paginator("list_objects_v2")
    for page in paginator.paginate(Bucket=bucket, Prefix=prefix):
        for item in page.get("Contents", []):
            key = item["Key"]
            if key.lower().endswith(".gpkg"):
                yield key


def _source_files(input_path: Union[str, Path]):
    """Yield sorted local GeoPackages or S3 URIs, excluding an output file."""
    input_text = str(input_path)
    if input_text.startswith("s3://"):
        bucket, prefix = _s3_location(input_text)
        yield from (f"s3://{bucket}/{key}" for key in sorted(_list_gpkg_keys(bucket, prefix)))
        return

    root = Path(input_path)
    if root.is_file() and root.suffix.lower() == ".gpkg":
        yield root
        return
    if not root.is_dir():
        raise FileNotFoundError(f"Input directory does not exist: {root}")
    yield from sorted(root.rglob("*.gpkg"), key=str)


def _download_s3_gpkg(s3, uri: str, destination: Path):
    bucket, key = _s3_location(uri)
    try:
        s3.download_file(bucket, key, str(destination))
    except Exception as exc:
        raise RuntimeError(f"Failed to download {uri}: {exc}") from exc


def combine_gpkgs(input_path: Union[str, Path], output_path: Union[str, Path]):
    """Combine source layers by name into one GeoPackage, streaming one input at a time."""
    input_text = str(input_path)
    output_text = str(output_path)
    output_is_s3 = output_text.startswith("s3://")
    output_bucket = output_key = None
    if output_is_s3:
        output_bucket, output_key = _s3_location(output_text)

    is_s3_input = input_text.startswith("s3://")
    s3 = boto3.client("s3") if is_s3_input or output_is_s3 else None
    with tempfile.TemporaryDirectory(prefix="combine_hms_gpkg_") as work_dir:
        work = Path(work_dir)
        local_output = work / "combined.gpkg" if output_is_s3 else Path(output_text)
        if not output_is_s3:
            local_output.parent.mkdir(parents=True, exist_ok=True)

        source_files = []
        for source_index, source in enumerate(_source_files(input_path)):
            if is_s3_input:
                _, source_key = _s3_location(str(source))
                if output_is_s3 and source_key == output_key:
                    continue
                local_source = work / f"source_{source_index}.gpkg"
                _download_s3_gpkg(s3, str(source), local_source)
            else:
                local_source = Path(source)
                if not output_is_s3 and local_source.resolve() == local_output.resolve():
                    continue
            source_files.append((str(source), local_source))

        if not source_files:
            raise FileNotFoundError(f"No input GeoPackages found under {input_path}")

        if local_output.exists():
            local_output.unlink()

        layer_crs = {}
        created_layers = set()
        total_features = {}
        for source_name, local_source in source_files:
            try:
                layers = gpd.list_layers(local_source)
                for layer_name in layers["name"]:
                    frame = gpd.read_file(local_source, layer=layer_name)
                    if frame.empty:
                        continue
                    if frame.crs is None:
                        raise ValueError(f"Layer {layer_name!r} in {source_name} has no CRS")

                    if layer_name not in layer_crs:
                        layer_crs[layer_name] = frame.crs
                    elif frame.crs != layer_crs[layer_name]:
                        frame = frame.to_crs(layer_crs[layer_name])

                    mode = "a" if local_output.exists() else "w"
                    frame.to_file(
                        local_output,
                        layer=layer_name,
                        driver="GPKG",
                        mode=mode,
                    )
                    created_layers.add(layer_name)
                    total_features[layer_name] = total_features.get(layer_name, 0) + len(frame)
            except Exception as exc:
                raise RuntimeError(f"Failed processing {source_name}: {exc}") from exc

        if not created_layers:
            raise ValueError("The input GeoPackages contained no features")

        if output_is_s3:
            s3.upload_file(str(local_output), output_bucket, output_key)

    for layer_name in sorted(total_features):
        print(f"{layer_name}: combined {total_features[layer_name]} features")
    print(f"Wrote combined GeoPackage: {output_text}")


def main():
    parser = argparse.ArgumentParser(
        description="Combine HMS GeoPackages by layer into one GeoPackage."
    )
    parser.add_argument(
        "input",
        help="Directory, .gpkg file, or s3:// prefix containing source GeoPackages",
    )
    parser.add_argument(
        "output",
        help="Output .gpkg path or s3://bucket/key.gpkg",
    )
    args = parser.parse_args()
    combine_gpkgs(args.input, args.output)


if __name__ == "__main__":
    main()
