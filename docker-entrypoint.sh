#!/bin/sh
# Start as root so a fresh volume can be given to the app user, then drop privileges.
set -eu
data_dir="${STORAGE_LOCAL_PATH:-/data/blobs}"
mkdir -p "$data_dir"
chown -R app:app "$data_dir"
exec gosu app python -m ipolens.entrypoint "$@"
