import argparse
from contextlib import closing
import os
import re
import sqlite3
import shutil
import tempfile
from pathlib import Path
from typing import Union

import boto3
import geopandas as gpd
import pandas as pd
from botocore.exceptions import ClientError


SMOKE_COLUMNS = [
    "datetime",
    "observed_datetime",
    "satellite",
    "method",
    "density",
    "density_rank",
    "source",
]

# Ascending so Heavy draws on top of Light when sorted by rank.
DENSITY_RANK = {"Light": 1, "Medium": 2, "Heavy": 3}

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


def _source_attributes(frame, derived, aliases):
    """Return every source attribute with lowercased names, ensuring the canonical fields exist."""
    attrs = pd.DataFrame(frame.drop(columns=frame.geometry.name))
    # GeoPackage/PostGIS column names are case-insensitive, so normalize and move aside clashes.
    renamed = {
        column: f"{str(column).lower()}_src" if str(column).lower() in derived else str(column).lower()
        for column in attrs.columns
    }
    if len(set(renamed.values())) != len(renamed):
        raise ValueError(f"Source columns collide when lowercased: {list(attrs.columns)}")
    attrs = attrs.rename(columns=renamed)

    for name, alternatives in aliases.items():
        if name not in attrs.columns:
            source = _column(attrs, *alternatives)
            attrs[name] = source if source is not None else None
    return attrs


def _with_derived_columns(frame, day, observed, attrs, leading_columns):
    """Place datetime columns and the known fields first, followed by all other source attributes."""
    # Values are UTC wall-clock times, stored without a timezone marker.
    derived = pd.DataFrame(
        {
            "datetime": pd.to_datetime([day] * len(frame)),
            "observed_datetime": pd.to_datetime(pd.Series(observed, dtype="object")).array,
        },
        index=frame.index,
    )
    ordered = [column for column in leading_columns if column in attrs.columns]
    ordered += [column for column in attrs.columns if column not in ordered]
    out = gpd.GeoDataFrame(
        pd.concat([derived, attrs[ordered]], axis=1),
        geometry=frame.geometry,
        crs=frame.crs or "EPSG:4326",
    )
    return out.to_crs("EPSG:4326")


def observation_day(shp_path: Union[str, Path]):
    """Convert a name like 'hms_fire20230608.shp' (YYYYMMDD) or 'hms_smoke_2024197.shp' (YYYYDDD) to a UTC day."""
    name = Path(str(shp_path)).name
    for digits in re.findall(r"(?<!\d)\d{7,8}(?!\d)", name):
        date_format = "%Y%m%d" if len(digits) == 8 else "%Y%j"
        try:
            return pd.to_datetime(digits, format=date_format).normalize()
        except ValueError:
            continue
    raise ValueError(f"Could not infer observation day from shapefile name: {shp_path}")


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
    observed = [
        parse_hms_timestamp(value)
        for value in (start if start is not None else [None] * len(frame))
    ]
    if observed and all(ts is pd.NaT for ts in observed):
        observed = [day] * len(frame)

    attrs = _source_attributes(
        frame,
        derived={"datetime", "observed_datetime", "density_rank"},
        aliases={"satellite": (), "method": (), "density": ("smokedensity",), "source": ()},
    )
    attrs["density_rank"] = (
        attrs["density"].astype("string").str.strip().str.title().map(DENSITY_RANK).astype("Int64")
    )
    return _with_derived_columns(frame, day, observed, attrs, SMOKE_COLUMNS)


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
        # Numeric Time fields drop the leading zero (930 for 09:30).
        observed = [
            parse_hms_timestamp(
                f"{str(year_day_value).strip().split('.')[0]} {str(time_value).strip().split('.')[0].zfill(4)}"
            )
            for year_day_value, time_value in zip(year_day, time)
        ]
    elif year_day is not None:
        observed = [parse_hms_timestamp(year_day_value) for year_day_value in year_day]
    else:
        observed = [day] * len(frame)

    attrs = _source_attributes(
        frame,
        derived={"datetime", "observed_datetime"},
        aliases={"satellite": (), "method": (), "ecosystem": (), "frp": ()},
    )
    attrs["frp"] = pd.to_numeric(attrs["frp"], errors="coerce").where(lambda frp: frp != FRP_NODATA)
    return _with_derived_columns(frame, day, observed, attrs, FIRE_COLUMNS)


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
    _download_s3_file(s3, bucket, key, local_shp_path)

    companions_prefix = f"{prefix}{source_stem}."
    paginator = s3.get_paginator("list_objects_v2")
    for page in paginator.paginate(Bucket=bucket, Prefix=companions_prefix):
        for obj in page.get("Contents", []):
            obj_key = obj["Key"]
            file_name = Path(obj_key).name
            if obj_key != key and file_name.lower().endswith(allowed_exts):
                _download_s3_file(s3, bucket, obj_key, local_dir / file_name)

    return local_shp_path


def _download_s3_file(s3, bucket: str, key: str, local_path: Union[str, Path]):
    """Download an S3 object and preserve its key and service error in failures."""
    try:
        s3.download_file(bucket, key, str(local_path))
    except ClientError as exc:
        error = exc.response.get("Error", {})
        code = error.get("Code", "Unknown")
        message = error.get("Message", str(exc))
        raise RuntimeError(
            f"Failed to download s3://{bucket}/{key} ({code}): {message}"
        ) from exc


def _renumber_gpkg_fids(gpkg_path: Union[str, Path], layer: str, first_fid: int):
    """Set a layer's primary-key FIDs to a requested starting value."""
    def quote_identifier(identifier):
        return '"' + identifier.replace('"', '""') + '"'

    table = quote_identifier(layer)
    with closing(sqlite3.connect(gpkg_path)) as connection:
        with connection:
            columns = connection.execute(f"PRAGMA table_info({table})").fetchall()
            primary_keys = [column[1] for column in columns if column[5] == 1]
            if len(primary_keys) != 1:
                raise ValueError(f"Expected one GeoPackage primary key in layer {layer!r}")

            fid_column = quote_identifier(primary_keys[0])
            count, max_fid = connection.execute(
                f"SELECT COUNT(*), COALESCE(MAX({fid_column}), 0) FROM {table}"
            ).fetchone()
            offset = first_fid - 1
            if count and offset:
                # SQLite's plain connection lacks the spatial functions used by
                # GDAL's RTree triggers, so suspend those triggers during ID updates.
                has_extensions = connection.execute(
                    "SELECT 1 FROM sqlite_master WHERE type = 'table' "
                    "AND name = 'gpkg_extensions'"
                ).fetchone()
                extensions = []
                if has_extensions:
                    extensions = connection.execute(
                        "SELECT column_name FROM gpkg_extensions "
                        "WHERE table_name = ? AND extension_name = 'gpkg_rtree_index'",
                        (layer,),
                    ).fetchall()

                trigger_prefix = f"rtree_{layer}_"
                triggers = [
                    (name, sql)
                    for name, sql in connection.execute(
                        "SELECT name, sql FROM sqlite_master "
                        "WHERE type = 'trigger' AND tbl_name = ?",
                        (layer,),
                    ).fetchall()
                    if name.startswith(trigger_prefix) and sql
                ]
                for name, _ in triggers:
                    connection.execute(f"DROP TRIGGER {quote_identifier(name)}")

                # Move IDs out of the destination range first to avoid transient PK clashes.
                temporary_shift = max(max_fid, first_fid + count) + 1
                connection.execute(
                    f"UPDATE {table} SET {fid_column} = {fid_column} + ?",
                    (temporary_shift,),
                )
                connection.execute(
                    f"UPDATE {table} SET {fid_column} = {fid_column} - ? + ?",
                    (temporary_shift, offset),
                )

                # Keep any GeoPackage RTree spatial index IDs in sync with the feature IDs.
                for (geometry_column,) in extensions:
                    rtree = quote_identifier(f"rtree_{layer}_{geometry_column}")
                    connection.execute(
                        f"UPDATE {rtree} SET id = id + ?", (temporary_shift,)
                    )
                    connection.execute(
                        f"UPDATE {rtree} SET id = id - ? + ?",
                        (temporary_shift, offset),
                    )
                for _, trigger_sql in triggers:
                    connection.execute(trigger_sql)


def _write_gpkg_to_target(
    geo, output_path: Union[str, Path], layer: str, first_fid: int = None
):
    """Write a geopackage to local or S3 output."""
    output_path = str(output_path)
    if output_path.startswith("s3://"):
        with tempfile.NamedTemporaryFile(suffix=".gpkg", delete=False) as tmp:
            tmp_path = tmp.name
        geo.to_file(tmp_path, layer=layer, driver="GPKG")
        if first_fid is not None:
            _renumber_gpkg_fids(tmp_path, layer, first_fid)
        bucket, key = output_path.replace("s3://", "", 1).split("/", 1)
        s3 = boto3.client("s3")
        s3.upload_file(tmp_path, bucket, key)
        os.remove(tmp_path)
        return

    out_path = Path(output_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    geo.to_file(out_path, layer=layer, driver="GPKG")
    if first_fid is not None:
        _renumber_gpkg_fids(out_path, layer, first_fid)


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
    next_daily_fid = 1

    try:
        if isinstance(input_dir, str) and input_dir.startswith("s3://"):
            temp_root = Path(tempfile.mkdtemp(prefix="hms_gpkg_"))
            for shp_path in sorted(iter_shapefiles(input_dir), key=str):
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
                        _write_gpkg_to_target(
                            frame,
                            _daily_target_path(output_path, shp_path),
                            layer,
                            first_fid=next_daily_fid,
                        )
                        next_daily_fid += len(frame)
                        wrote_output = True
                    elif yearly:
                        year = infer_year_from_path(local_path)
                        combined[(layer, year)] = combined.get((layer, year), []) + [frame]
                    else:
                        combined[layer].append(frame)
        else:
            input_dir = Path(input_dir)
            for shp_path in sorted(iter_shapefiles(input_dir), key=str):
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
                        _write_gpkg_to_target(
                            frame,
                            _daily_target_path(output_path, shp_path),
                            layer,
                            first_fid=next_daily_fid,
                        )
                        next_daily_fid += len(frame)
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
            yearly_items = [
                (key, frames)
                for key, frames in combined.items()
                if isinstance(key, tuple)
            ]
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
