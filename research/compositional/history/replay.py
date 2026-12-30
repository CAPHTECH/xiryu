"""Run identical contract tests on two archived sources. No network required."""
import json
import os
from pathlib import Path
import subprocess
import tempfile
from time import perf_counter

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[2]
OLD = "1bab59bda4091057604ff5279446ba5fa48bb3b2"
FIX = "6dc9adec403caec8973510c497855ed9df77f22d"
TESTS = "xiryu-forge-rs/src/compose/contracts/tests.rs"


def timed(*cmd, cwd, env):
    start = perf_counter()
    result = subprocess.run(cmd, cwd=cwd, env=env, check=True, stdout=subprocess.PIPE, text=True)
    return perf_counter() - start, result.stdout


def measure(revision, common):
    with tempfile.TemporaryDirectory() as tmp:
        base = Path(tmp)
        with tempfile.TemporaryFile() as archive:
            subprocess.run(["git", "archive", revision], cwd=ROOT,
                           stdout=archive, check=True)
            archive.seek(0)
            subprocess.run(["tar", "-xf", "-"], cwd=base, stdin=archive, check=True)
        # Overlay only the test module. Leave both historical implementations intact.
        fixture = (HERE / "witness.rs").read_bytes()
        (base / TESTS).write_bytes(common + b'\nmod historical {\n' + fixture + b'\n}\n')
        cwd = base / "xiryu-forge-rs"
        env = dict(os.environ, CARGO_TARGET_DIR=str(base / "build"), CARGO_NET_OFFLINE="true")
        build, stream = timed("cargo", "test", "--lib", "-p", "xiryu-forge-rs", "--offline",
                              "--locked", "--no-run", "--message-format=json-render-diagnostics", cwd=cwd, env=env)
        binary, = (msg["executable"] for msg in map(json.loads, stream.splitlines())
                   if msg.get("executable") and msg["target"]["name"] == "xiryu_forge_rs")
        group = "compose::contracts::tests::"
        old, old_output = timed(binary, group, "--skip", "historical::", "--test-threads=1",
                                cwd=cwd, env=env)
        new, output = timed(binary, group + "historical::", "--nocapture", "--test-threads=1",
                            cwd=cwd, env=env)
        if "running 7 tests" not in old_output or "7 passed;" not in old_output:
            raise ValueError(old_output)
        print(f"{revision[:7]} build={build:.3f}s existing_7={old:.6f}s extra={new:.6f}s")
        lines = [line[line.index("case="):] for line in output.splitlines() if "case=" in line]
        for line in lines:
            print(line)
        # Q6: known missing witnesses. The Rust test independently requires replay
        # and membership in the full product for every witness that was returned.
        expected = ["1", "-", "-", "2"] if revision == OLD else ["1", "2", "1", "2"]
        if [line.split("cache=")[-1] for line in lines] != expected:
            raise ValueError(output)


if __name__ == "__main__":
    tests = subprocess.check_output(["git", "show", f"{OLD}:{TESTS}"], cwd=ROOT)
    for commit in [OLD, FIX]:
        measure(commit, tests)
