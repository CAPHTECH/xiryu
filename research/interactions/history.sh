#!/usr/bin/env bash
# Run from a built, trusted checkout with both historical commits and a local cargo cache.
set -euo pipefail
cd "$(dirname "$0")/../.."
base=4e6dfc454e1b80e954d8004c36a2e09ea5778580
fixed=368f8390be98a77d3d04797ae3c09ad20b667f04
work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT
unset XIRYU_HOME XIRYU_BIN XIRYU_KERNEL XIRYU_FORGE PYTHONPATH CARGO_TARGET_DIR
export PYTHONDONTWRITEBYTECODE=1
for rev in "$base" "$fixed"; do
    tree="$work/$rev"
    mkdir "$tree"
    git archive "$rev" | tar -xf - -C "$tree"
    for project in xiryu-kernel xiryu-forge-rs; do
        (cd "$tree/$project" && cargo build --release --locked --offline)
    done
done
python3 -B research/interactions/replay.py --before "$work/$base" --after "$work/$fixed"
