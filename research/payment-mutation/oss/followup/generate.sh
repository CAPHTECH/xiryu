set -eu
cd "$(dirname "$0")"
for m in ids history; do
  python3 -B ../../../../scripts/dsfl_plan.py generate --domain protocol --req "$m.txt" "$m.dsl" "$m.toml" > "$m.json"
  echo "{\"domain\":\"protocol\",\"spec\":\"$m.dsl\",\"obs\":\"$m.toml\",\"plan\":\"$m.json\",\"whole_plan\":true,\"check_properties\":true}" > "$m-suite.json"
done
