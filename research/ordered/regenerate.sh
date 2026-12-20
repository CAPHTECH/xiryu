#!/usr/bin/env bash
# Run from the xiryu root with an isolated temporary directory and trusted Git history.
set -eu -o pipefail
repo=$2
p=research/$1
w=$(mktemp -d)
a=$w/app
mkdir "$a"
echo "Artifacts: $w"
case "$1" in
  ordered)
    git -C "$repo" archive 7e273d4b9fcb99f974f5b570a73904bcaaba4da1 | tar xf - -C "$a"
    source_file=$a/ordered_set.py ;;
  dotenv)
    git -C "$repo" archive e67796720403941538f826463f9fc610a431e899 src/dotenv tests/test_parser.py | tar xf - -C "$a"
    mv "$a/src/dotenv" "$a/dotenv"
    source_file=$a/dotenv/parser.py ;;
  *) exit 2 ;;
esac
cp "$p/driver.py" "$p/unit.py" "$a"
x=xiryu-forge-rs/target/release/xiryu
rc=0
"$x" test source --structure --domain protocol --probe-python python3 \
  --source "$source_file" --driver "$a/driver.py" --req "$p/required.txt" \
  --project "$a" --unit unit.py --unit-gaps --propose "$w/review" \
  "$p/model.dsl" "$p/obs.toml" || rc=$?
test "$rc" = 3
for arm in control guided; do
  options=()
  if [[ "$arm" == guided ]]; then options=(--unit-review "$w/review"); fi
  "$x" test triage --domain protocol "$p/model.dsl" "$p/obs.toml" \
    --cmd "python3 -B scripts/source_review/witness.py '$w/review/original.json' '$a/driver.py'" \
    --runs 24 --depth 12 --out "$w/$arm" "${options[@]}"
done
python3 -B research/ordered/freeze.py "$w" >"$w/plans.json"
cmp "$p/plans.json" "$w/plans.json"
