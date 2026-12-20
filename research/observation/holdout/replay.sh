#!/usr/bin/env bash
# Reproduce the frozen evaluator and compare results without editing the checkout.
set -eu
here=$(cd "$(dirname "$0")" && pwd)
repo=$(cd "$here/../../.." && pwd)
tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT
mkdir -p "$tmp/research/observation" "$tmp/scripts"
cp -R "$here" "$here/../outbox" "$tmp/research/observation/"
cp "$repo"/scripts/*.py "$tmp/scripts/"
cp "$here/dsfl_rank.py.frozen" "$tmp/scripts/dsfl_rank.py"
patch -s -R -p1 -d "$tmp" < "$here/plan.patch"
for dep in sdk domains xiryu-forge xiryu-forge-rs xiryu-kernel; do
    ln -s "$repo/$dep" "$tmp/$dep"
done
cd "$tmp/research/observation/holdout"
sha256sum -c --quiet frozen.sha256
python3 -B study.py
python3 -B summary.py > summary.json
sha256sum -c --quiet supplement.sha256
python3 -B sensitivity.py > sensitivity.json
for artifact in results.json summary.json sensitivity.json; do
    cmp "$artifact" "$here/$artifact"
done
echo "Frozen results match"
