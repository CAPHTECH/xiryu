#!/bin/sh
set -eu
p=research/oss-blind/sorted
ref=71480ca0dfe30ddf165cb2a9a225ffe9b9744d7a
end=a1f52d6713dd2c2713a881d4f4d86ed68ff71cab
mkdir "$2"
git -C "$1" log --no-merges -i --grep='fix\|bug' --format='%H %P' "$ref..$end" -- \
    sortedcontainers/sortedlist.py | LC_ALL=C sort >"$2/pairs"
git -C "$1" archive "$ref" sortedcontainers >"$2/ref.tar"
mkdir "$2/dev"
tar -xf "$2/ref.tar" -C "$2/dev"
cp "$p/driver.py" "$p/stdio_driver.py" "$2/dev/"
xiryu-forge-rs/target/release/xiryu test mutate --project "$2/dev" --source sortedcontainers/sortedlist.py \
    --function pop --driver driver.py --domain protocol --req "$p/required.txt" \
    --seed 7 --episodes 8 --depth 8 --suggest-obs --out "$2/train" \
    "$p/model.dsl" "$p/obs.toml" >"$2/train.json"
