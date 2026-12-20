#!/usr/bin/env bash
# Run in an empty temporary directory.
set -eu
: "${CACHE_REPO:?absolute path to the sortedcontainers repository}"
: "${XIRYU:?absolute path to the built checkout binary}"
here=$(cd "$(dirname "$0")" && pwd)
test ! -e sortedcontainers
git -C "$CACHE_REPO" archive a1f52d6713dd2c2713a881d4f4d86ed68ff71cab sortedcontainers | tar xf -
cp "$here"/{model.dsl,driver.py,obs.toml} "$here/../oss-blind/sorted/stdio_driver.py" .
rc=0
"$XIRYU" test source --domain protocol --structure --probe-python python3 \
    --source sortedcontainers/sortedset.py --driver driver.py model.dsl obs.toml >source.json || rc=$?
test "$rc" = 3
