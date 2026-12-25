"""Run sealed acceptance_v1.py and acceptance_v2.py against reference and all 6 arms."""
import json
import os
from pathlib import Path
import subprocess
import sys

ARMS = ["P1", "P2", "P3", "D1", "D2", "D3"]

RUNNER = r"""
import json, os, sys, unittest, importlib.util
test_path = sys.argv[1]
spec = importlib.util.spec_from_file_location("acceptance_mod", test_path)
mod = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mod)
suite = unittest.defaultTestLoader.loadTestsFromModule(mod)
results = {}
class RecResult(unittest.TestResult):
    def _name(self, test):
        return test.id().split(".")[-1]
    def addSuccess(self, test):
        results[self._name(test)] = "pass"
    def addFailure(self, test, err):
        results[self._name(test)] = "fail"
    def addError(self, test, err):
        results[self._name(test)] = "error"
res = RecResult()
suite.run(res)
print(json.dumps(results, sort_keys=True))
"""


def run_suite(test_file: Path, module_file: Path) -> dict[str, str]:
    env = dict(os.environ)
    env["SERVICE_MODULE_PATH"] = str(module_file.resolve())
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    proc = subprocess.run(
        [sys.executable, "-B", "-c", RUNNER, str(test_file.resolve())],
        capture_output=True,
        text=True,
        env=env,
        timeout=30,
        check=False,
    )
    if proc.returncode != 0:
        raise RuntimeError(f"runner failed for {module_file}: {proc.stderr or proc.stdout}")
    return json.loads(proc.stdout)


def main(argv: list[str]) -> int:
    if len(argv) != 3:
        print("usage: evaluate.py TARGETS_DIR PROPOSALS_DIR", file=sys.stderr)
        return 2
    targets = Path(argv[1])
    proposals = Path(argv[2])
    acc_v1 = targets / "escrow" / "acceptance_v1.py"
    acc_v2 = targets / "escrow" / "acceptance_v2.py"
    ref_v1 = targets / "escrow" / "reference_v1.py"
    ref_v2 = targets / "escrow" / "reference_v2.py"

    out = {"reference": {}, "arms": {}}
    r1 = run_suite(acc_v1, ref_v1)
    r2 = run_suite(acc_v2, ref_v2)
    out["reference"] = {"v1": r1, "v2": r2}
    if len(r1) != 24 or any(v != "pass" for v in r1.values()):
        print("ERROR: reference_v1 did not pass 24/24", file=sys.stderr)
        print(json.dumps(r1, indent=2), file=sys.stderr)
        return 1
    if len(r2) != 24 or any(v != "pass" for v in r2.values()):
        print("ERROR: reference_v2 did not pass 24/24", file=sys.stderr)
        print(json.dumps(r2, indent=2), file=sys.stderr)
        return 1

    for arm in ARMS:
        try:
            a1 = run_suite(acc_v1, proposals / arm / "v1" / "service.py")
        except Exception as exc:
            a1 = {k: "error" for k in r1}
            print(f"WARN {arm} v1: {exc}", file=sys.stderr)
        try:
            a2 = run_suite(acc_v2, proposals / arm / "v2" / "service.py")
        except Exception as exc:
            a2 = {k: "error" for k in r2}
            print(f"WARN {arm} v2: {exc}", file=sys.stderr)
        out["arms"][arm] = {"v1": a1, "v2": a2}

    print(json.dumps(out, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
