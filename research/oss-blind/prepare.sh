#!/bin/sh
# From the repository root. Arguments: local clone and new workspace.
set -eu
p=research/oss-blind
ref=e919f2fbfca1c404a9d9e313ddc0a1f4fe119f76
end=ca7508fd56103a1b6d6f17c8e93e36c60b44ca25
mkdir "$2"
git -C "$1" log --no-merges -i --grep=fix --format='%H %P' "$ref..$end" -- \
    src/cachetools/__init__.py src/cachetools/ttl.py | LC_ALL=C sort >"$2/pairs"
git -C "$1" archive "$ref" src >"$2/ref.tar"
mkdir "$2/dev"
tar -xf "$2/ref.tar" -C "$2/dev"
cp "$p/driver.py" examples/conformance/payment/stdio_driver.py "$2/dev/"
xiryu-forge-rs/target/release/xiryu test mutate --project "$2/dev" --source src/cachetools/ttl.py \
    --function __contains__ --driver driver.py --domain protocol --req "$p/required.txt" \
    --seed 7 --episodes 16 --depth 12 --suggest-obs --out "$2/train" \
    "$p/model.dsl" "$p/obs.toml" >"$2/train.json"
