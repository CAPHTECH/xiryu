"""Ask each requirement model which inputs still allow two results."""
import json
import os
import subprocess
from pathlib import Path

HERE = Path(__file__).resolve().parent
XIRYU = os.environ.get("XIRYU_UNDER_TEST") or HERE.parents[1] / "xiryu-forge-rs/target/release/xiryu"
EDITS = ["failed", "plan", "repeated", "state", "candidates", "extra", "truncated", "version"]
TARGETS = ["old", "input", "other", "pbt"]
MODELS = {
    "reports": (["accept", "refuse"], "phase", [["ask"]] + [[f"edit_{e}", "ask"] for e in EDITS]),
    "interrupt": (["die", "still_report", "die_with_file", "die_half"], "exit,file",
                  [["launch", "stop"], ["launch", "finish_steps", "stop"], ["launch", "finish_steps", "reap", "stop"]]),
    "outputs": (["write", "refuse", "drop_old", "leave"], "file",
                [[*t, r] for t in [[]] + [[f"to_{n}"] for n in TARGETS] for r in ("run_verdict", "run_error")]),
}


def xiryu(*args):
    return subprocess.run([XIRYU, *args], capture_output=True, text=True, check=False)


def main():
    total = opened = 0
    for name, (internal, observe, cases) in MODELS.items():
        spec = str(HERE / f"{name}.dsl")
        assert xiryu("check", "--domain", "protocol", spec).returncode == 0, name
        inputs = ",".join(sorted({a for case in cases for a in case}))
        for case in cases:
            run = xiryu("ambiguity", "--domain", "protocol", "--input-actions", inputs, "--internal-actions",
                        ",".join(internal), "--observe", observe, "--inputs", ",".join(case), "--json", spec)
            result = json.loads(run.stdout)
            assert (run.returncode, result["status"]) in ((0, "NO_DIVERGENCE"), (1, "DIVERGENT")), run.stdout
            total += 1
            opened += run.returncode
            seen = [result[k] for k in ("observation_a", "observation_b")] if run.returncode else ""
            print(name, ">".join(case), result["status"], *seen)
    print(f"{opened} of {total} inputs allow two results")
    return (opened, total) != (12, 22)


if __name__ == "__main__":
    raise SystemExit(main())
