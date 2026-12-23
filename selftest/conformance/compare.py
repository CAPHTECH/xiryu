"""Replay the pre-registered serial verdict edits, now made in the Rust driver, on a built Linux checkout."""
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT/"selftest/feedback"))
from mutate import build  # noqa: E402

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
DRIVE = "xiryu-forge-rs/src/conformance/drive.rs"
NEVER = """c.results[*e].status = "CONFORMANCE_VIOLATED";
                    c.results[*e].reason = Some("NEVER_APPLIED");"""
EDITS = {
    "D1a": (DRIVE, "if probe && certain {", "if probe && certain && self.cases.is_empty() {"),
    "D1b": (DRIVE, 'let stop = set.pbt.is_some() || v.status != "INCOMPLETE";', "let stop = true;"),
    "D1c": (DRIVE, NEVER, 'if c.results[*e].status == "PASS" {' + NEVER + "}"),
    "H1": (DRIVE, "c.probes.keys().copied().filter(|&a| d.judge.stats[a].applied == 0)", "c.probes.keys().copied()"),
    "H2": (DRIVE, "if probe && certain {", "if certain {"),
    "H3": ("xiryu-forge-rs/src/conformance/report.rs", """"INVALID_TRACE" => 5,
            _ => 1,""", """"INVALID_TRACE" => 5,
            _ => 3,"""),
    "H4": (DRIVE, '"UNDRIVEN_ENV", format!("cannot drive', '"PATH_NOT_REACHED", format!("cannot drive'),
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
        for folder in ("xiryu-forge", "xiryu-forge-rs", "selftest", "tests", "examples", "scripts", "sdk/contracts", "domains"):
            shutil.copytree(ROOT/folder, root/folder, ignore=shutil.ignore_patterns(
                "target", "__pycache__", ".venv", "node_modules"))
        for file in ("sdk/bridge.py", "xiryu-forge-rs/target/release/xiryu-forge", "xiryu-kernel/target/release/xiryu-kernel",
                     "xiryu-kernel/target/release/xiryu-tt"):
            (root/file).parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(ROOT/file, root/file)
        binary = build(root)
        clean = ["ok"] * len(CASES)
        if measure(root, "original") != clean:
            raise RuntimeError("failed original")
        for name, (file, old, new) in EDITS.items():
            source = root/file
            original = source.read_text()
            if original.count(old) != 1:
                raise ValueError(name)
            source.write_text(original.replace(old, new))
            if build(root) == binary:
                raise RuntimeError("unchanged Rust binary")
            if measure(root, name) != measure(root, name):
                raise RuntimeError(f"unstable: {name}")
            source.write_text(original)
        build(root)
        if measure(root, "restored") != clean:
            raise RuntimeError("failed restoration")


if __name__ == "__main__":
    main()
