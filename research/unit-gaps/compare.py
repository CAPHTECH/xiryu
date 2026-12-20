"""Replay six synthetic order faults after creating the unit-gaps example review."""
import itertools
import json
from pathlib import Path
import shlex
import shutil
import subprocess
import sys


def inject(app, before, after):
    shutil.copytree("research/unit-gaps/app", app)
    service = app / "service.py"
    with service.open("a", encoding="utf-8") as out:
        out.write(f"""
original = take
previous = None
def take(stream, limit):
    global previous
    before, previous = previous, limit
    if before == {before} and limit == {after}:
        next(stream)
    return original(stream, limit)
""")
    base = app / "base.py"
    base.write_text("import service\n" + base.read_text().replace(
        "def reset():", "def reset():\n    service.previous = None"))
    unit = subprocess.run([sys.executable, "-B", app/"unit.py"], capture_output=True, check=True)
    if json.loads(unit.stdout) != {"status": "pass"}:
        raise ValueError("unit reporter did not pass")


def run(review, app, out, guided):
    alt = review / "alternative"
    cmd = shlex.join([sys.executable, "-B", "scripts/source_review/witness.py",
                      str(alt/"rule.json"), str(app/"expanded.py")])
    flags = ["--unit-review", review, "--arm", "alternative"] if guided else []
    proc = subprocess.run(["xiryu-forge-rs/target/release/xiryu", "test", "triage",
                           "--domain", "protocol", alt/"model.dsl", alt/"obs.toml",
                           "--cmd", cmd, "--out", out, "--runs", "24", "--depth", "3",
                           "--shrink-budget", "2", *flags], stdout=subprocess.PIPE)
    runs = json.loads((out/"findings.json").read_bytes())["runs"]
    if (proc.returncode not in (0, 1) or len(runs) != 24
            or any(row["status"] != "CONFORMS" and not row.get("finding") for row in runs)):
        raise ValueError(f"incomplete or unconfirmed run in {out}")
    return {row["seed"] for row in runs if row.get("finding")}


def main(review, root):
    root.mkdir()
    for guided in (False, True):
        if run(review, Path("research/unit-gaps/app"), root/f"clean-{guided}", guided):
            raise ValueError("original failed")
    print("before after ordinary guided added lost")
    for before, after in itertools.permutations((-1, 0, 1), 2):
        app = root/f"app-{before}-{after}"
        inject(app, before, after)
        ordinary, guided = [run(review, app, root/f"{before}_{after}_{mode}", mode)
                            for mode in (False, True)]
        print(before, after, len(ordinary), len(guided), len(guided-ordinary), len(ordinary-guided), flush=True)


if __name__ == "__main__":
    main(Path(sys.argv[1]), Path(sys.argv[2]))
