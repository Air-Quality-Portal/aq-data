import argparse
import os
import re
import shutil
import tempfile
from pathlib import Path
from typing import Union

import boto3
import geopandas as gpd
import pandas as pd


SMOKE_COLUMNS = [
    "datetime",
    "observed_datetime",
    "satellite",
    "method",
    "density",
    "source",
]

FIRE_COLUMNS = [
    "datetime",
    "observed_datetime",
    "satellite",
    "method",
    "ecosystem",
    "frp",
]

# HMS writes fire radiative power as -999 where it was not measured -- every ANALYSIS
# (analyst-drawn) detection and some FDC ones, ~24% of a typical day. It is stored as
# NULL instead: a sentinel left in place silently wrecks any color ramp or aggregate.
FRP_NODATA = -999.0


def _column(frame, *names):
    """Return the first matching column from a GeoDataFrame."""
    for name in names:
        if name in frame.columns:
            return frame[name]
    return None


def observation_day(shp_path: Union[str, Path]):
    """Convert a shapefile name like 'hms_smoke_2024197.shp' to a UTC day."""
    path = Path(shp_path)
    match = re.search(r"(\d{4})(\d{3})", path.name)
    if not match:
        raise ValueError(f"Could not infer observation day from shapefile name: {shp_path}")
    year_day = f"{match.group(1)}{match.group(2)}"
    return pd.to_datetime(year_day, format="%Y%j").normalize()


def parse_hms_timestamp(value):
    """Parse HMS timestamps that look like 'YYYYDDD HHMM' or 'YYYYDDDHHMM'."""
    if pd.isna(value):
        return pd.NaT
    if isinstance(value, pd.Timestamp):
        return value
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return pd.NaT
        text = re.sub(r"\s+", " ", text)
        if re.fullmatch(r"\d{7}\s+\d{4}", text):
            return pd.to_datetime(text, format="%Y%j %H%M")
        if re.fullmatch(r"\d{11}", text):
            return pd.to_datetime(text, format="%Y%j%H%M")
        if re.fullmatch(r"\d{7}", text):
            return pd.to_datetime(text, format="%Y%j")
        try:
            return pd.Timestamp(text)
        except (TypeError, ValueError):
            return pd.NaT
    try:
        return pd.Timestamp(value)
    except (TypeError, ValueError):
        return pd.NaT


def read_smoke_day(shp_path: Union[str, Path]):
    """Read one daily smoke shapefile into the target schema."""
    frame = gpd.read_file(str(shp_path))
    if frame.empty:
        return None

    day = observation_day(shp_path)
    start = _column(frame, "StartDate", "Date", "Start", "DateTime", "Datetime")
    end = _column(frame, "EndDate", "End", "EndTime")
    observed = [
        parse_hms_timestamp(value)
        for value in (start if start is not None else [None] * len(frame))
    ]
    if observed and all(ts is pd.NaT for ts in observed):
        observed = [day] * len(frame)

    density = _column(frame, "Density", "SmokeDensity", "density")
    source = _column(frame, "Source", "source")
    satellite = _column(frame, "Satellite", "satellite")
    method = _column(frame, "Method", "method")

    columns = {
        "datetime": [day] * len(frame),
        "observed_datetime": observed,
        "satellite": satellite if satellite is not None else [None] * len(frame),
        "method": method if method is not None else [None] * len(frame),
        "density": density if density is not None else [None] * len(frame),
        "source": source if source is not None else [None] * len(frame),
    }
    out = gpd.GeoDataFrame(columns, geometry=frame.geometry, crs=frame.crs or "EPSG:4326")
    return out.to_crs("EPSG:4326")


def read_fire_day(shp_path: Union[str, Path]):
    """Read one daily fire shapefile into the target schema."""
    frame = gpd.read_file(str(shp_path))
    if frame.empty:
        return None

    day = observation_day(shp_path)
    year_day = _column(frame, "YearDay", "year_day")
    time = _column(frame, "Time", "time")
    observed = []
    if year_day is not None and time is not None:
        observed = [
            parse_hms_timestamp(f"{year_day_value} {time_value}")
            for year_day_value, time_value in zip(year_day, time)
        ]
    elif year_day is not None:
        observed = [parse_hms_timestamp(year_day_value) for year_day_value in year_day]
    else:
        observed = [day] * len(frame)

    columns = {
        "datetime": [day] * len(frame),
        "observed_datetime": observed,
        "satellite": _column(frame, "Satellite", "satellite") if _column(frame, "Satellite", "satellite") is not None else [None] * len(frame),
        "method": _column(frame, "Method", "method") if _column(frame, "Method", "method") is not None else [None] * len(frame),
        "ecosystem": _column(frame, "Ecosystem", "ecosystem") if _column(frame, "Ecosystem", "ecosystem") is not None else [None] * len(frame),
        "frp": _column(frame, "FRP", "frp"),
    }
    if columns["frp"] is not None:
        columns["frp"] = columns["frp"].where(columns["frp"] != FRP_NODATA)
    out = gpd.GeoDataFrame(columns, geometry=frame.geometry, crs=frame.crs or "EPSG:4326")
    return out.to_crs("EPSG:4326")


READERS = {
    "smoke": (read_smoke_day, SMOKE_COLUMNS),
    "fire": (read_fire_day, FIRE_COLUMNS),
}


def infer_year_from_path(path: Union[str, Path]) -> int:
    """Infer a year from an HMS file name such as hms_fire20200101.shp."""
    name = Path(str(path)).name
    match = re.search(r"(19\d{2}|20\d{2}|21\d{2}|22\d{2}|23\d{2}|24\d{2}|25\d{2}|26\d{2})", name)
    if match:
        return int(match.group(1))

    try:
        return observation_day(path).year
    except ValueError as exc:
        raise ValueError(f"Could not infer year from HMS filename: {path}") from exc


def is_in_year_range(path: Union[str, Path], start_year: int = None, end_year: int = None) -> bool:
    """Return whether an HMS file falls within the inclusive requested year range."""
    year = infer_year_from_path(path)
    return (start_year is None or year >= start_year) and (end_year is None or year <= end_year)


def iter_shapefiles(base_dir: Union[str, Path]):
    """Yield shapefiles in a directory tree, ignoring non-shapefile files."""
    if isinstance(base_dir, str) and base_dir.startswith("s3://"):
        bucket, prefix = base_dir.replace("s3://", "", 1).split("/", 1)
        s3 = boto3.client("s3")
        paginator = s3.get_paginator("list_objects_v2")
        for page in paginator.paginate(Bucket=bucket, Prefix=prefix):
            for item in page.get("Contents", []):
                key = item["Key"]
                if key.lower().endswith(".shp"):
                    yield f"s3://{bucket}/{key}"
        return

    for path in Path(base_dir).rglob("*.shp"):
        yield path


def _s3_to_local(s3_uri: str, work_dir: Union[str, Path]):
    """Download an S3 shapefile and all companion files to a local work directory."""
    s3_uri = s3_uri.rstrip("/")
    bucket, key = s3_uri.replace("s3://", "", 1).split("/", 1)
    s3 = boto3.client("s3")
    prefix = key.rsplit("/", 1)[0] + "/" if "/" in key else ""
    source_stem = Path(key).stem
    allowed_exts = (".shp", ".shx", ".dbf", ".prj", ".cpg", ".qix", ".sbn", ".sbx", ".shp.xml")
    local_dir = Path(work_dir) / source_stem
    local_dir.mkdir(parents=True, exist_ok=True)
    local_shp_path = local_dir / Path(key).name
    s3.download_file(bucket, key, str(local_shp_path))

    companions_prefix = f"{prefix}{source_stem}."
    paginator = s3.get_paginator("list_objects_v2")
    for page in paginator.paginate(Bucket=bucket, Prefix=companions_prefix):
        for obj in page.get("Contents", []):
            obj_key = obj["Key"]
            file_name = Path(obj_key).name
            if obj_key != key and file_name.lower().endswith(allowed_exts):
                s3.download_file(bucket, obj_key, str(local_dir / file_name))

    return local_shp_path


def _write_gpkg_to_target(geo, output_path: Union[str, Path], layer: str):
    """Write a geopackage to local or S3 output."""
    output_path = str(output_path)
    if output_path.startswith("s3://"):
        with tempfile.NamedTemporaryFile(suffix=".gpkg", delete=False) as tmp:
            tmp_path = tmp.name
        geo.to_file(tmp_path, layer=layer, driver="GPKG")
        bucket, key = output_path.replace("s3://", "", 1).split("/", 1)
        s3 = boto3.client("s3")
        s3.upload_file(tmp_path, bucket, key)
        os.remove(tmp_path)
        return

    out_path = Path(output_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    geo.to_file(out_path, layer=layer, driver="GPKG")


def _yearly_target_path(output_path: Union[str, Path], layer: str, year: int):
    """Return a per-year output path for a layered export."""
    output_str = str(output_path)
    if output_str.startswith("s3://"):
        bucket, key = output_str.replace("s3://", "", 1).split("/", 1)
        prefix = key.rstrip("/")
        return f"s3://{bucket}/{prefix}/{layer}_{year}.gpkg"

    out_dir = Path(output_path)
    out_dir.mkdir(parents=True, exist_ok=True)
    return out_dir / f"{layer}_{year}.gpkg"


def _daily_target_path(output_path: Union[str, Path], shp_path: Union[str, Path]):
    """Return the target path for one source day's GeoPackage."""
    filename = f"{Path(str(shp_path)).stem}.gpkg"
    output_str = str(output_path)
    if output_str.startswith("s3://"):
        return f"{output_str.rstrip('/')}/{filename}"

    out_dir = Path(output_path)
    out_dir.mkdir(parents=True, exist_ok=True)
    return out_dir / filename


def build_gpkg(
    input_dir: Union[str, Path],
    output_path: Union[str, Path],
    kind: str = "all",
    yearly: bool = False,
    daily: bool = False,
    start_year: int = None,
    end_year: int = None,
):
    """Read HMS shapefiles and write combined, yearly, or one-file-per-day GeoPackages."""
    if yearly and daily:
        raise ValueError("Choose either yearly or daily output, not both.")
    if start_year is not None and end_year is not None and start_year > end_year:
        raise ValueError("start_year cannot be later than end_year.")

    kind = kind.lower()
    combined = {"smoke": [], "fire": []}
    temp_root = None
    wrote_output = False

    try:
        if isinstance(input_dir, str) and input_dir.startswith("s3://"):
            temp_root = Path(tempfile.mkdtemp(prefix="hms_gpkg_"))
            for shp_path in iter_shapefiles(input_dir):
                if not is_in_year_range(shp_path, start_year, end_year):
                    continue
                local_path = _s3_to_local(str(shp_path), temp_root)
                name = local_path.stem.lower()
                if "fire" in name:
                    layer = "fire"
                elif "smoke" in name:
                    layer = "smoke"
                else:
                    continue

                if kind not in {"all", layer}:
                    continue

                frame = READERS[layer][0](local_path)
                if frame is not None:
                    if daily:
                        _write_gpkg_to_target(frame, _daily_target_path(output_path, shp_path), layer)
                        wrote_output = True
                    elif yearly:
                        year = infer_year_from_path(local_path)
                        combined[(layer, year)] = combined.get((layer, year), []) + [frame]
                    else:
                        combined[layer].append(frame)
        else:
            input_dir = Path(input_dir)
            for shp_path in iter_shapefiles(input_dir):
                if not is_in_year_range(shp_path, start_year, end_year):
                    continue
                name = shp_path.stem.lower()
                if "fire" in name:
                    layer = "fire"
                elif "smoke" in name:
                    layer = "smoke"
                else:
                    continue

                if kind not in {"all", layer}:
                    continue

                frame = READERS[layer][0](shp_path)
                if frame is not None:
                    if daily:
                        _write_gpkg_to_target(frame, _daily_target_path(output_path, shp_path), layer)
                        wrote_output = True
                    elif yearly:
                        year = infer_year_from_path(shp_path)
                        combined[(layer, year)] = combined.get((layer, year), []) + [frame]
                    else:
                        combined[layer].append(frame)

        if daily:
            if not wrote_output:
                raise FileNotFoundError(f"No HMS shapefiles found under {input_dir}")
            return

        if yearly:
            yearly_items = list(combined.items())
            if not yearly_items:
                raise FileNotFoundError(f"No HMS shapefiles found under {input_dir}")
            for (layer, year), frames in yearly_items:
                geo = gpd.GeoDataFrame(pd.concat(frames, ignore_index=True), geometry="geometry", crs="EPSG:4326")
                target = _yearly_target_path(output_path, layer, year)
                _write_gpkg_to_target(geo, target, layer)
            return

        for layer in list(combined):
            if not combined[layer]:
                continue
            geo = gpd.GeoDataFrame(pd.concat(combined[layer], ignore_index=True), geometry="geometry", crs="EPSG:4326")
            _write_gpkg_to_target(geo, output_path, layer)

        if not any(combined.values()):
            raise FileNotFoundError(f"No HMS shapefiles found under {input_dir}")
    finally:
        if temp_root is not None and temp_root.exists():
            shutil.rmtree(temp_root, ignore_errors=True)


def main():
    parser = argparse.ArgumentParser(description="Convert HMS smoke/fire shapefiles to GeoPackage format.")
    parser.add_argument("input_dir", help="Directory or s3:// prefix containing the daily HMS shapefiles")
    parser.add_argument("output_gpkg", help="Output GeoPackage path or output directory when --yearly/--daily is used")
    parser.add_argument("--kind", choices=["all", "smoke", "fire"], default="all", help="Which HMS layers to export")
    parser.add_argument("--yearly", action="store_true", help="Write one GeoPackage per year under the output location")
    parser.add_argument("--daily", action="store_true", help="Write and upload one GeoPackage per source daily shapefile")
    parser.add_argument("--start-year", type=int, help="First source year to include, inclusive")
    parser.add_argument("--end-year", type=int, help="Last source year to include, inclusive")
    args = parser.parse_args()
    build_gpkg(
        args.input_dir,
        args.output_gpkg,
        kind=args.kind,
        yearly=args.yearly,
        daily=args.daily,
        start_year=args.start_year,
        end_year=args.end_year,
    )


if __name__ == "__main__":
    main()
