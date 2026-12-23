# Your structure: a DSFL model at the centre, reinforced by unit tests

Put states, order of operations, guards, permissions, limits and required side effects in a declarative DSFL model.
Check the model itself, then drive the real service through a small adapter with `xiryu conformance`, using fixed Plans
and generated sequences (`--pbt`). Then add pytest tests (Hypothesis allowed) for what the model does not
express well: calculations, value boundaries, error details, data that the observations do not show, and a few
requirements checked directly from SPEC.md so that a mistake in the model does not go unnoticed.

- `check.sh dsfl` runs the model and conformance part, `check.sh unit` the pytest part. Both must exit 0 on a correct
  service. Several conformance runs may be combined; any violation must make the part fail.
- `XIRYU` is the built CLI. `stdio_driver.py` (supplied, not counted) serves the driver protocol: call
  `serve(reset, step, snapshot)`. Start drivers with `"$PYTHON" -B driver.py`; they inherit the environment.
- A Plan is written by hand or generated. Generated JSON kept in the suite does not count as lines, but the script or
  command that generated it must be named in your report. `--pbt DIR` needs a new directory (use `mktemp -d`).
- You may read, in /home/rizumita/workspace/xiryu: `skills/xiryu/`, `docs/declarative-dsfl.en.md`,
  `docs/conformance-driver.en.md`, `docs/stateful-pbt.ja.md`, `examples/`, `xiryu-forge/declarative_templates/`.
  Start with `skills/xiryu/references/test-plans.md` (sections "Generate, replay and reduce", "Stateful property
  testing", "Plan contract") and `examples/conformance/payment/`. Do not read `research/` or `docs/dsfl-adoption.ja.md`.
