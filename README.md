# AQ Data

## HMS GeoPackage Export

The HMS conversion scripts require Python packages including `boto3`, `geopandas`, and `pandas`, plus AWS credentials with access to the input and output S3 prefixes.

Convert daily fire shapefiles from 2022 through 2026 and write one GeoPackage per day:

```zsh
python script/hms-gpkg.py \
  's3://airquality-data-store-develop/hms_fire/' \
  's3://airquality-data-store-develop/hms_fire/hms_fire_featuresdb' \
  --kind fire --daily \
  --start-year 2022 --end-year 2026
```

Convert daily smoke shapefiles from 2022 through 2026 and write one GeoPackage per day:

```zsh
python script/hms-gpkg.py \
  's3://airquality-data-store-develop/hms_smoke/hms/' \
  's3://airquality-data-store-develop/hms_smoke/hms_smoke_featuresdb' \
  --kind smoke --daily \
  --start-year 2022 --end-year 2026
```

Validate five random output GeoPackages:

```zsh
python script/check_hms_gpkg.py \
  's3://airquality-data-store-develop/hms_fire/hms_fire_featuresdb/'

python script/check_hms_gpkg.py \
  's3://airquality-data-store-develop/hms_smoke/hms_smoke_featuresdb/'
```

Pass `--count 10` to validate ten random files instead.
