"""Coverage of complete runs on the original, without early termination on a kill."""
import json
import shlex
import sys
import tempfile
from pathlib import Path

from bench import EDITS, PAY, cli
from summary import SEEDS


def main():
    cmd = shlex.join([sys.executable, "-B", str(PAY / "payment.py")])
    with tempfile.TemporaryDirectory() as tmp:
        for seed in SEEDS:
            cases = [("fixed", None), ("random", None), ("coverage", None)]
            cases.extend(("mutation", action) for action in sorted({edit[0] for edit in EDITS}))
            for mode, focus in cases:
                flags = ["--plan", PAY / "plan.json", "--check-properties"]
                if mode != "fixed":
                    flags = ["--pbt", Path(tmp) / f"{seed}-{mode}-{focus}", "--pbt-strategy", mode,
                             "--episodes", "4", "--depth", "12", "--seed", str(seed)]
                    if focus:
                        flags.extend(["--reference-cmd", cmd, "--mutation-action", focus])
                doc = cli(cmd, flags)
                assert doc["status"] == "CONFORMS"
                states = set()
                probes = set()
                for case in doc["plan"]["results"]:
                    before = None
                    for row in case["observations"]:
                        assert row["candidates"] == 1
                        if before is not None:
                            probes.add((before, row["action"]))
                        before = json.dumps(row["state"], sort_keys=True)
                        states.add(before)
                print(json.dumps(dict(mode=mode, seed=seed, action=focus, states=len(states), pairs=len(probes),
                                      transitions=doc["coverage"]["plan"]["distinct_confirmed_transitions"])))


if __name__ == "__main__":
    main()
