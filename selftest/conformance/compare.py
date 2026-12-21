"""Replay the pre-registered serial verdict edits on a built Linux checkout."""
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[2]
CASES = [
    *["test_sdk_contract.BridgeContract.test_" + name for name in (
        "collection_and_ids", "conflicting_evidence_never_passes", "plan_wide_acceptance_and_coverage",
        "only_permitted_observations_are_displayed")],
    "test_dsfl_plan.PlanTest.test_incomplete_witness_does_not_mask_probe_failure",
    "test_selftest.SelfConformance.test_payment",
    "test_selftest.SelfConformance.test_mixed_probe",
    # Post-study sensitivity only. This case is outside the registered U.
    "test_dsfl_plan.PlanTest.test_properties_and_undriven",
]
EDITS = {
    "D1a": ("probe_enabled.setdefault(act, set()).add(index)", "pass"),
    "D1b": ('if pbt or v.status != "INCOMPLETE":', "if True:"),
    "D1c": ("results[index].update(status=status, reason=REASON_NEVER_APPLIED)",
            'if results[index]["status"] == "PASS":\n                        results[index].update(status=status, reason=REASON_NEVER_APPLIED)'),
    "H1": ('st["applied"] == 0 and a in probe_enabled', 'a in probe_enabled'),
    "H2": ("if probe and certain:", "if certain:"),
    "H3": ('.get(status, 1)', '.get(status, 3)'),
    "H4": ('REASON_UNDRIVEN_ENV, f"cannot drive', '"PATH_NOT_REACHED", f"cannot drive'),
}


def measure(root, name):
    def run(case):
        path = root / (case + ".json")
        path.unlink(missing_ok=True)
        proc = subprocess.run([sys.executable, "-B", "tests/run_tests.py", "--_worker", case, path],
                              cwd=root, timeout=180)
        row = json.loads(path.read_bytes())
        status = row["status"]
        if row["tests_run"] != 1 or status not in ("ok", "fail", "error") or proc.returncode != int(status != "ok"):
            raise RuntimeError(row["runner_output"])
        return status, row["runner_output"] if status != "ok" else ""

    with ThreadPoolExecutor(max_workers=4) as pool:
        rows = list(pool.map(run, CASES))
    print(json.dumps(dict(edit=name, cases=dict(zip(CASES, rows)))), flush=True)
    return [status for status, _ in rows]


def main():
    for key in list(os.environ):
        if key.startswith("XIRYU_") or key in ("PYTHONPATH", "PAYMENT_LIMIT"):
            del os.environ[key]
    os.environ["PYTHONDONTWRITEBYTECODE"] = "1"
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        for folder in ("xiryu-forge", "selftest", "tests", "examples", "scripts", "sdk/contracts", "domains"):
            shutil.copytree(ROOT/folder, root/folder, ignore=shutil.ignore_patterns(
                "target", "__pycache__", ".venv", "node_modules"))
        for file in ("sdk/bridge.py", "xiryu-forge-rs/Cargo.toml", "xiryu-forge-rs/target/release/xiryu",
                     "xiryu-forge-rs/target/release/xiryu-forge", "xiryu-kernel/target/release/xiryu-kernel",
                     "xiryu-kernel/target/release/xiryu-tt"):
            (root/file).parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(ROOT/file, root/file)
        source = root/"xiryu-forge/conformance.py"
        original = source.read_text()
        clean = ["ok"] * len(CASES)
        if measure(root, "original") != clean:
            raise RuntimeError("failed original")
        for name, (old, new) in EDITS.items():
            if original.count(old) != 1:
                raise ValueError(name)
            source.write_text(original.replace(old, new))
            if measure(root, name) != measure(root, name):
                raise RuntimeError(f"unstable: {name}")
            source.write_text(original)
        if measure(root, "restored") != clean:
            raise RuntimeError("failed restoration")


if __name__ == "__main__":
    main()
