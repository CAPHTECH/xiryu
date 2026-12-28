"""Run the baseline and independently break each repaired design in a copy."""
import os
from pathlib import Path
import shutil
import subprocess
import tempfile

ROOT = Path(__file__).resolve().parent
BINARY = ROOT.parents[1] / "xiryu-forge-rs/target/release/xiryu"


def replay(folder):
    return subprocess.run(
        ["bash", "replay.sh"], cwd=folder, text=True, capture_output=True,
        env={**os.environ, "XIRYU_BIN": os.environ.get("XIRYU_BIN", str(BINARY))},
    )


def main():
    baseline = replay(ROOT)
    if baseline.returncode:
        raise SystemExit(baseline.stdout + baseline.stderr)

    cases = [
        ("membership/rows", "join_b",
         [("transition join_b: none -> row_b set joined", "")]),
        ("api/lookup", "lose_reply -> lookup_paid",
         [("lookup_paid: unknown -> done", "lookup_paid: unknown -> unknown")]),
        ("events/reason", "customer_cancel -> stock_cancel",
         [("first_saved -> both_saved", "first_saved -> first_saved"),
          ("set right_cancelled, right_stock", "set right_cancelled")]),
    ]
    for model, actions, changes in cases:
        with tempfile.TemporaryDirectory() as temp:
            folder = shutil.copytree(ROOT, Path(temp) / "example")
            path = folder / (model + ".dsl")
            source = path.read_text()
            for before, after in changes:
                if source.count(before) != 1:
                    raise SystemExit(f"Stale mutation in {model}: {before}")
                source = source.replace(before, after)
            path.write_text(source)
            result = replay(folder)
            expected = f"History failed: {model} / {actions}"
            if actions == "join_b":
                expected = f"History unavailable: {model} / {actions}"
                if 'unknown action "join_b"' not in result.stderr:
                    raise SystemExit(result.stderr)
            if result.returncode != 1 or expected not in result.stderr.splitlines():
                raise SystemExit(f"Expected {expected}\n{result.stdout}\n{result.stderr}")
            print(f"Detected: {model} / {actions}")


if __name__ == "__main__":
    main()
