# When Guard cannot decide

Use this when a first run exits 2. Look at the cause and hint before changing
the pack. For directory runs use `--json-out report.json` outside the inputs.
A no-match error can have a null summary. Check the working directory,
target paths, pack include patterns and exclusions. For SQL check the
dialect and migration directory name. If every selected unit is inapplicable,
check the format and resource types before running again. Otherwise check
`units_with_verdict`, `units_without_verdict` and `units_not_applicable`
against `units_selected`. Inspect `files_skipped` separately, including
unrendered Helm charts. Partial verdicts do not clear the rest of the run.

For SQL, pass one rollout and its actual baseline. From a built checkout:

```sh
x=xiryu-forge-rs/target/release/xiryu
d=research/native-guard/examples
"$x" guard postgres --from-stdin < "$d/baseline.sql.txt"
```

Expect ERROR (2), undeclared table orders. For this example only, the
existing table has one primary key named id. Supply that fact:

```sh
"$x" guard postgres --from-stdin --releases "$d/releases.toml" < "$d/baseline.sql.txt"
```

Expect PASS (0), five bounded checks. No application releases are declared,
so this does not check real readers, writers or deployment order. Do not
invent a baseline to clear an error. Adding a baseline cannot give semantics
to unsupported SQL. Unknown Terraform plan attributes also require review
of the input before relying on a verdict.

To reproduce both limits and the SQL pair offline:

```sh
python3 -B research/native-guard/check_examples.py
```

Expected results in order are ERROR (2), PASS (0), ERROR (2) for CREATE TYPE
and ERROR (2) for an unknown plan attribute. The script exits 0 if all match.
These are synthetic inputs. The historical comparison in
`research/native-guard/README.md` measures input compatibility, not field reliability.
