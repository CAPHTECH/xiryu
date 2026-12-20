#!/bin/sh
# Run from the repository root with an unused output directory.
set -eu
p=research/mutation-holdout
tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT
cp "$p/delivery.py" "$p/unit.py" examples/conformance/payment/stdio_driver.py "$tmp/"
xiryu-forge-rs/target/release/xiryu test mutate --project "$tmp" --source delivery.py \
  --function step --unit unit.py --domain workflow --req "$p/required.txt" \
  --rounds "${2:-3}" --holdout-lines 11,15,17,19 --out "${1:?output directory}" "$p/delivery.dsl" "$p/obs.toml"
