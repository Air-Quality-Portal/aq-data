#!/bin/bash
set -euo pipefail
# This script is the one that is called by the DPS.
# Use this script to prepare input paths for any files
# that are downloaded by the DPS and outputs that are
# required to be persisted

# Get current location of build script
basedir=$(dirname "$(readlink -f "$0")")

# Create output directory to store outputs.
# The name is output as required by the DPS.
# Note how we dont provide an absolute path
# but instead a relative one as the DPS creates
# a temp working directory for our code.

mkdir -p output

# Parse named arguments as defined in the CWL file
while [[ $# -gt 0 ]]; do
  case $1 in
    --day)
      day="$2"
      shift 2
      ;;
    *)
      echo "Unknown argument: $1"
      exit 1
      ;;
  esac
done

# Call the script using the absolute paths
# Use the updated environment when calling 'conda run'
# This lets us run the same way in a Terminal as in DPS
# Any output written to the stdout and stderr streams will be automatically captured and placed in the output dir
# echo conda run --live-stream --name notebook python ${basedir}/gdal_wrapper.py --input_file ${input_filename} --output_file output/${output_filename} --outsize ${reduction_size}

#conda run --live-stream --name notebook python ${basedir}/gdal_wrapper.py --input_file ${input_filename} --output_file output/${output_filename} --outsize ${reduction_size}

### Download Data ###
# TODO this won't work right now this script accepts the day in a different format 2026-10-13 vs 20261013
conda run --live-stream --name notebook python script/fetch_hms_to_s3.py --start-date ${day} --end-date ${day}

### Example from Readme to process data ###
#python hms-gpkg.py \
#    "s3://airquality-data-store-develop/hms_fire/hms_fire${day}" \
#    "s3://airquality-data-store-develop/hms_fire/hms_fire_point_featuresdb" \
#    --kind fire --daily

#python hms-gpkg.py \
#    "s3://airquality-data-store-develop/hms_smoke/hms/hms_smoke${day}" \
#    "s3://airquality-data-store-develop/hms_smoke/hms_smoke_featuresdb" \
#    --kind smoke --daily

# TODO would be better to used named args, I assume it's input output flags
# TODO change the output to final s3 location
conda run --live-stream --name notebook python hms-gpkg.py \
    "/tmp/hms_fire${day}" \
    "output/hms_fire/hms_fire_point_featuresdb" \
    --kind fire --daily

conda run --live-stream --name notebook python hms-gpkg.py \
    "/tmp/hms_smoke${day}" \
    "output/hms_smoke/hms_smoke_featuresdb" \
    --kind smoke --daily