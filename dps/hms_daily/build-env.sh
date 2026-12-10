#!/usr/bin/env -S bash --login
set -euo pipefail
# MAAP DPS build script. Run once per worker image build: creates the conda env
# that run.sh uses via `conda run`.
basedir=$( cd "$(dirname "$0")" ; pwd -P )
conda env update -f "${basedir}/environment.yml"
