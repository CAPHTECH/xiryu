"""Isolated source edits for the feedback contracts. Run from a built Linux checkout."""
from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time

ROOT = Path(__file__).resolve().parents[2]
PBT = "xiryu-forge-rs/src/conformance/pbt.rs"
DIAGNOSE = "xiryu-forge-rs/src/cli/test_diagnose.rs"
RANK = "xiryu-forge-rs/src/cli/test_rank.rs"
OPTIONS = "xiryu-forge-rs/src/cli/options.rs"
MODULES = ("test_stateful_pbt", "test_dsfl_diagnose", "test_dsfl_rank", "test_selftest_feedback")
EDITS = {
    "once": ("xiryu-forge-rs/src/conformance/plan.rs", "for _ in 0..2 {", "for _ in 0..1 {"),
    "wrong_plan": (PBT, "self.replay(&regression, report, true)?", "self.replay(plan, report, true)?"),
    "skip_recheck": (PBT, "if self.reference.is_some() && self.replay(&regression",
                     "if false && self.replay(&regression"),
    "early_credit": (DIAGNOSE, 'usize::from(finding == "DETECTED")',
                     'usize::from(["DETECTED", "OBSERVATION_GAP"].contains(&finding.as_str()))'),
    "overlap": (RANK, "rate(additional.len())", "rate(found.len())"),
    "refit": (RANK, "let next = match training {", "let next = match training.filter(|_| false) {"),
    "exit": (OPTIONS, "|()| ExitCode::from(code)", "|()| ExitCode::from(if code == 3 { 0 } else { code })"),
}


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def build(root):
    forge = root/"xiryu-forge-rs"
    subprocess.run(["cargo", "build", "--locked", "--offline", "--release", "--bin", "xiryu"],
                   cwd=forge, check=True, timeout=300, stdout=sys.stderr)
    return digest(forge/"target/release/xiryu")


def run_case(root, case):
    # Use the normal test runner's single-case protocol, including its distinction
    # between a test assertion and an exception or skip.
    path = root/(case + ".json")
    path.unlink(missing_ok=True)
    start = time.monotonic()
    cp = subprocess.run([sys.executable, "-B", "tests/run_tests.py", "--_worker", case, path],
                        cwd=root, timeout=180)
    elapsed = time.monotonic() - start
    result = json.loads(path.read_bytes())
    status = result["status"]
    if (result["tests_run"] != 1 or status not in ("ok", "fail")
            or cp.returncode != int(status == "fail")):
        raise RuntimeError(result["runner_output"][-1500:])
    failure = None
    if status == "fail":
        output = result["runner_output"]
        if "AssertionError: " not in output:
            raise RuntimeError(output[-1500:])
        failure = output.split("AssertionError: ", 1)[1].splitlines()[0][:240]
    return case, elapsed, failure


def compare(root, cases, label, binary, expected=None):
    results = {group: dict(tests=0, seconds=0, failures={}) for group in ("existing", "feedback")}
    with ThreadPoolExecutor(max_workers=8) as pool:
        for case, elapsed, failure in pool.map(lambda c: run_case(root, c), cases):
            row = results["feedback" if case.startswith("test_selftest_feedback.") else "existing"]
            row["tests"] += 1
            row["seconds"] += elapsed
            if failure is not None:
                row["failures"][case] = failure
    for group in results.values():
        group["seconds"] = round(group["seconds"], 3)
    signatures = {k: r["failures"] for k, r in results.items()}
    row = dict(label=label, binary=binary, results=results)
    if label in EDITS:
        row["source"] = digest(root/EDITS[label][0])
    print(json.dumps(row), flush=True)
    if expected is not None and signatures != expected:
        raise RuntimeError(f"{label}: unexpected failure signature")
    return signatures


def main():
    for k in list(os.environ):
        if k.startswith("XIRYU_") or k in ("CARGO_TARGET_DIR", "PYTHONPATH", "PAYMENT_LIMIT"):
            del os.environ[k]
    os.environ["PYTHONDONTWRITEBYTECODE"] = "1"
    sys.path.insert(0, str(ROOT/"tests"))
    from run_tests import _discover_test_ids
    cases = []
    for module in MODULES:
        found = _discover_test_ids(module + ".py")
        if not found:
            raise RuntimeError(f"missing tests for {module}")
        cases.extend(found)
    clean = dict(existing={}, feedback={})
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        for folder in ("xiryu-forge", "xiryu-forge-rs", "selftest", "tests", "scripts",
                       "domains", "examples", "sdk/python", "research/observation/outbox"):
            shutil.copytree(ROOT/folder, root/folder, ignore=shutil.ignore_patterns(
                "target", "__pycache__", ".venv", "node_modules"))
        for path in ("xiryu-kernel/target/release/xiryu-kernel", "xiryu-kernel/target/release/xiryu-tt",
                     "xiryu-forge-rs/target/release/xiryu-forge"):
            (root/path).parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(ROOT/path, root/path)
        for path in (ROOT/"sdk").glob("*.py"):
            shutil.copy2(path, root/"sdk")
        original = build(root)
        compare(root, cases, "original", original, clean)
        for name, (file, old, new) in EDITS.items():
            source = root/file
            before = source.read_bytes()
            if before.count(old.encode()) != 1:
                raise ValueError(name)
            source.write_bytes(before.replace(old.encode(), new.encode()))
            rust = file.endswith(".rs")
            binary = build(root) if rust else original
            if rust and binary == original:
                raise RuntimeError("unchanged Rust binary")
            failures = compare(root, cases, name, binary)
            compare(root, cases, name, binary, failures)
            source.write_bytes(before)
            if source.read_bytes() != (ROOT/file).read_bytes():
                raise RuntimeError("restore failed")
            if rust:
                build(root)
        compare(root, cases, "restored", digest(root/"xiryu-forge-rs/target/release/xiryu"), clean)


if __name__ == "__main__":
    main()
