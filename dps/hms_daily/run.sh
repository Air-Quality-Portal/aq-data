#!/usr/bin/env -S bash --login
set -euo pipefail
# MAAP DPS run script. Inputs arrive as NAMED flags via "$@".
# Empty/missing dates fall through to the default (yesterday UTC).

basedir=$(dirname "$(readlink -f "$0")")
mkdir -p output

START_DATE=""
END_DATE=""
KIND="all"

while [[ $# -gt 0 ]]; do
  case "$1" in
    --start_date) START_DATE="${2:-}"; shift 2;;
    --end_date)   END_DATE="${2:-}"; shift 2;;
    --kind)       KIND="${2:-all}"; shift 2;;
    *) echo "WARN: ignoring unrecognized arg: $1"; shift;;
  esac
done

args=( --kind "${KIND:-all}" --output-dir "${PWD}/output" )
[[ -n "${START_DATE}" ]] && args+=( --start-date "${START_DATE}" )
[[ -n "${END_DATE}" ]]   && args+=( --end-date "${END_DATE}" )

conda run --live-stream --name aq_hms_dps python "${basedir}/../../script/run_hms_daily.py" "${args[@]}"
