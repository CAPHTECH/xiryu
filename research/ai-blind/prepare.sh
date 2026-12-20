#!/usr/bin/env bash
# Run in a fresh working directory. Only use trusted local repositories.
set -eu
: "${CACHE_REPO:?absolute path to tkem/cachetools checkout}"
: "${XIRYU:?absolute path to checkout release binary}"
here=$(cd "$(dirname "$0")" && pwd)
root=$(cd "$(dirname "$XIRYU")/../../.." && pwd)
test ! -e src
cp "$here"/{common.py,driver.py,generate.py,score.py,enumerate_rows.py,model.dsl,obs.toml} .
cp "$root/examples/conformance/payment/stdio_driver.py" .
git -C "$CACHE_REPO" archive b8a9bd911937cfaa590fd9d5c768bcff72ccd4ae src | tar xf -
status=0
"$XIRYU" test source --domain protocol --structure --probe-python python3 \
  --source "$PWD/src/cachetools/__init__.py" --driver "$PWD/driver.py" \
  "$PWD/model.dsl" "$PWD/obs.toml" >source.json || status=$?
test "$status" = 3
python3 -B - <<'PY'
import json
from common import ops
with open('source.json') as f:
    s=json.load(f)['structure']
assert s['result']=='FAIL' and set(s['repeatable'])==set(ops.values())
assert len(s['commuting'])==15
PY
