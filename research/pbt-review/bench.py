"""Run from repository root. XIRYU_HOME selects the baseline or candidate checkout."""
from pathlib import Path
import hashlib
import json
import random
import shlex
import shutil
import subprocess
import sys
import tempfile
import time

HERE = Path(__file__).resolve().parent
QUEUE = HERE.parent / "payment-mutation/queue"
CLI = "xiryu-forge-rs/target/release/xiryu"
INPUTS = {"shipping": ("state_machine", HERE/"shipping.dsl", HERE/"shipping.toml"),
          "queue": ("protocol", QUEUE/"queue.dsl", QUEUE/"D.toml")}


def faults(project):
    # Every predicate is reachable by construction. Flip one permission decision.
    if project == "shipping":
        actions = "charge pack route load dispatch deliver archive".split()
        for i, action in enumerate(actions):
            yield action, f"self.stage == {i}"
            yield action, f"self.stage == {i+1}"
    else:
        for contents in ("", "a", "b", "aa", "ab", "ba", "bb"):
            for action in ("push_a", "pop"):
                yield action, f"self.items == {list(contents)!r}"


def run(project, cmd, dest, mode, action, seed, reference):
    domain, spec, obs = INPUTS[project]
    args = [CLI, "conformance", "--domain", domain, spec, obs, "--cmd", cmd, "--pbt", dest,
            "--pbt-strategy", mode, "--episodes", "3", "--depth", "8", "--seed", str(seed),
            "--shrink-budget", "0", "--json"]
    if reference:
        args += ["--reference-cmd", reference]
    if mode == "mutation":
        args += ["--mutation-action", action]
    start = time.perf_counter()
    p = subprocess.run(args, capture_output=True, text=True, timeout=20)
    elapsed = time.perf_counter() - start
    if p.returncode not in (0, 1):
        raise RuntimeError(p.stderr)
    doc = json.loads(p.stdout)
    if reference:
        status = doc["pbt"]["mutation"]["status"]
        assert status in ("survived", "not_attempted", "detected")
    else:
        assert doc["status"] == "CONFORMS"
        status = "clean"
    return dict(status=status, seconds=elapsed, steps=doc["stats"]["steps"],
                transitions=doc["coverage"]["plan"]["distinct_confirmed_transitions"],
                plan=doc["plan"]["sha256"], reason=(doc["violation"] or {}).get("reason_code"))


def main():
    source = (HERE / "service.py").read_text()
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        shutil.copy("examples/conformance/payment/stdio_driver.py", root)
        shutil.copy(HERE/"service.py", root)
        for project in INPUTS:
            reference = shlex.join([sys.executable, "-B", str(root/"service.py"), project])
            for seed in [13, 53, 97]:
                for mode in ["random", "coverage"]:
                    row = run(project, reference, root/f"{project}-{seed}-{mode}", mode, None, seed, None)
                    print(json.dumps(dict(project=project, seed=seed, mode=mode, **row)), flush=True)
            roster = list(faults(project))
            random.Random(20261220).shuffle(roster)
            for i, (action, predicate) in enumerate(roster):
                if (i % 2 == 0) != (sys.argv[1] == "holdout"):
                    continue
                prefix, queue = source.split("class Queue:")
                parts = [prefix, queue]
                idx = int(project == "queue")
                edit = f"        if action == {action!r} and {predicate}:\n            allowed = not allowed\n"
                parts[idx] = parts[idx].replace("        if not allowed:", edit + "        if not allowed:")
                mutated = "class Queue:".join(parts)
                assert mutated.count(edit) == 1
                path = root / f"{project}{i}.py"
                path.write_text(mutated)
                cmd = shlex.join([sys.executable, "-B", str(path), project])
                for mode in ("random", "coverage", "mutation"):
                    for seed in (13, 53, 97):
                        row = run(project, cmd, root/f"{path.stem}-{mode}-{seed}", mode, action, seed, reference)
                        print(json.dumps(dict(project=project, seed=seed, mode=mode, mutant=i, action=action,
                                              predicate=predicate, sha256=hashlib.sha256(mutated.encode()).hexdigest(),
                                              **row)), flush=True)


if __name__ == "__main__":
    assert __debug__ and sys.argv[1:] in (["dev"], ["holdout"])
    main()
