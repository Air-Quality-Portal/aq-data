# AQ Data

## HMS GeoPackage Export

The HMS conversion scripts require Python packages including `boto3`, `geopandas`, and `pandas`, plus AWS credentials with access to the input and output S3 prefixes.

Output GeoPackages keep every source shapefile column (lowercased) and add:

- `datetime`: observation day from the file name (`hms_fire20230608` → `2023-06-08T00:00:00`, UTC, no timezone suffix)
- `observed_datetime`: smoke `Start`, or fire `YearDay` + `Time`
- `density_rank` (smoke): Light = 1, Medium = 2, Heavy = 3
- `frp` (fire): HMS `-999` stored as NULL

### Daily GeoPackages

Fetch new daily files from NOAA HMS for both Fire and Smoke:

```zsh
python script/fetch_hms_to_s3.py   --start-date 2026-10-13 --end-date 2026-10-13
```

## Running the Script

The `hms-gpkg.py` script processes daily HMS Fire and Smoke data and generates GeoPackages in the corresponding S3 output directories.

### 1. Process a Range of Dates

Set `day` to the start date and update the end date in the loop. The script processes both Fire and Smoke data for each day in the range.

```bash
day=20260930

while [[ "$day" -le 20261012 ]]; do
    python hms-gpkg.py \
        "s3://airquality-data-store-develop/hms_fire/hms_fire${day}" \
        "s3://airquality-data-store-develop/hms_fire/hms_fire_point_featuresdb" \
        --kind fire --daily

    python hms-gpkg.py \
        "s3://airquality-data-store-develop/hms_smoke/hms/hms_smoke${day}" \
        "s3://airquality-data-store-develop/hms_smoke/hms_smoke_featuresdb" \
        --kind smoke --daily

    day=$(date -d "$day + 1 day" '+%Y%m%d')
done
```

**Configuration:**
- `day`: Start date in `YYYYMMDD` format.
- `20261012`: End date, inclusive.
- `--kind fire` or `--kind smoke`: Selects the data product to process.
- `--daily`: Enables daily processing.

The loop processes every date from September 30, 2026, through October 12, 2026, inclusive.

### 2. Process a Single Day

To process only one day, run the commands directly with the desired date. Replace `20261013` with the target date.

```bash
day=20261013

python hms-gpkg.py \
    "s3://airquality-data-store-develop/hms_fire/hms_fire${day}" \
    "s3://airquality-data-store-develop/hms_fire/hms_fire_point_featuresdb" \
    --kind fire --daily

python hms-gpkg.py \
    "s3://airquality-data-store-develop/hms_smoke/hms/hms_smoke${day}" \
    "s3://airquality-data-store-develop/hms_smoke/hms_smoke_featuresdb" \
    --kind smoke --daily
```

To process only Fire or only Smoke, run the corresponding command and omit the other.

**Note:** Ensure the source data exists for each requested date and that the script's output paths and S3 permissions are configured correctly.







Convert daily fire shapefiles from 2020 through 2026, one GeoPackage per day:

```zsh
python script/hms-gpkg.py \
  's3://airquality-data-store-develop/hms_fire/' \
  's3://airquality-data-store-develop/hms_fire/hms_fire_point_featuresdb' \
  --kind fire --daily \
  --start-year 2020 --end-year 2026
```

Convert daily smoke shapefiles from 2020 through 2026, one GeoPackage per day:

```zsh
python script/hms-gpkg.py \
  's3://airquality-data-store-develop/hms_smoke/hms/' \
  's3://airquality-data-store-develop/hms_smoke/hms_smoke_featuresdb' \
  --kind smoke --daily \
  --start-year 2020 --end-year 2026
```

Existing daily files with the same name are overwritten; other files in the output prefix are left untouched.

### Yearly GeoPackages

Write one GeoPackage per year (`fire_2020.gpkg`, …), one year at a time, in the background:

```zsh
nohup bash -c '
for year in $(seq 2020 2026); do
  echo "=== $year ==="
  python script/hms-gpkg.py "s3://airquality-data-store-develop/hms_fire/" \
    "s3://airquality-data-store-develop/hms_fire/hms_fire_point_yearly_featuresdb" \
    --kind fire --yearly --start-year "$year" --end-year "$year" || break
done' > fire_yearly.log 2>&1 &

tail -f fire_yearly.log   # Ctrl+C stops watching, not the job
```

Keep yearly and daily outputs in separate prefixes so they are never combined together.

### Test a single day locally

The input is an S3 key prefix, so passing one day's name converts only that day. Writing to a local folder uploads nothing:

```zsh
python script/hms-gpkg.py \
  's3://airquality-data-store-develop/hms_fire/hms_fire20200108' \
  ./sample_out --kind fire --daily
```

Inspect the stored values (viewers such as QGIS reformat dates for display):

```zsh
sqlite3 -header -column sample_out/hms_fire20200108.gpkg \
  "select datetime, observed_datetime, satellite, frp from fire limit 5;"
```

### Validate outputs

Validate five random output GeoPackages:

```zsh
python script/check_hms_gpkg.py \
  's3://airquality-data-store-develop/hms_fire/hms_fire_point_featuresdb/'

python script/check_hms_gpkg.py \
  's3://airquality-data-store-develop/hms_smoke/hms_smoke_featuresdb/'
```

Pass `--count 10` to validate ten random files instead.

## Combine HMS GeoPackages

Combine every GeoPackage under an input directory or S3 prefix into one GeoPackage.
Layers with the same name are appended together, and different layers (for example,
`fire` and `smoke`) remain separate layers in the output. The output file is skipped
if it sits inside the input prefix, so reruns do not combine it into itself.

Every `.gpkg` under the prefix, including subfolders, is combined, so point it at a
prefix that holds only one set of files (daily or yearly, not both).

Combine the yearly fire GeoPackages into one file:

```zsh
nohup python script/combine_hms_gpkg.py \
  's3://airquality-data-store-develop/hms_fire/hms_fire_point_yearly_featuresdb/' \
  's3://airquality-data-store-develop/hms_fire/hms_fire_point_yearly_featuresdb/fire_combined_01012020_09292026.gpkg' \
  > fire_combine.log 2>&1 &
```

Inputs and output are built on local disk before upload; check `df -h /tmp` first.
After combining, update `filename_regex` in the ingest config to the new file name and re-ingest.

Combine local GeoPackages:

```zsh
python script/combine_hms_gpkg.py ./gpkg_files ./combined_hms.gpkg
```

## EPA AirData to S3

[script/epa_airdata_to_s3.ipynb](script/epa_airdata_to_s3.ipynb) downloads EPA AirData ZIPs and uploads the CSVs to `s3://airquality-data-store-develop/aqs/daily/<pollutant>/`.

Set these in the parameters cell, then run the notebook top to bottom:

| Setting | Purpose |
|---|---|
| `SELECTED_GAS_CODES` | Gases to run, e.g. `["44201"]` for ozone; `[]` for none |
| `PROCESS_PM25_FRM` / `PROCESS_PM10` | Include PM2.5 (88101) / PM10 (`PM10_CODE`) |
| `RUN_FULL_RANGE` | `True` = 1980–2026; `False` = `TEST_START_YEAR`–`TEST_END_YEAR` |
| `DRY_RUN` | `True` downloads and processes without uploading |

AWS credentials are read from the environment (`AWS_ACCESS_KEY_ID`, `AWS_SECRET_ACCESS_KEY`, `AWS_SESSION_TOKEN`) or `AWS_PROFILE`; never paste keys into the notebook.
