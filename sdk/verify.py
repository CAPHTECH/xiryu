"""Opt-in SDK parity checks. Run each selected framework in its own package."""
import argparse
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile

HERE = Path(__file__).resolve().parent
CASES = json.loads((HERE / "contracts/scenarios.json").read_text())
RUNNERS = {
    "pytest": ("python", [sys.executable, "-m", "pytest", "-v", "-rs"]),
    "vitest": ("typescript", ["node_modules/.bin/vitest", "run", "--reporter=verbose", "payment.vitest.test.mjs"]),
    "jest": ("typescript", ["node_modules/.bin/jest", "--runInBand", "--verbose", "payment.jest.test.cjs"]),
    "rust": ("rust", ["cargo", "test", "--locked", "--test", "payment"]),
    "go": ("go", ["go", "test", "-count=1", "-v", "."]),
    "swift": ("swift", ["swift", "test", "-j", "4", "--filter", "PaymentTests"]),
    "kotlin": ("kotlin", ["gradle", "--console=plain", "--max-workers=4", "test"]),
}
# Record invocations only in this isolated test directory. Successful runs exec the real CLI.
PROXY = '''#!/usr/bin/env python3
import os, sys, time, subprocess
with open(os.environ["SDK_COUNT"], "a") as f:
    print("start", file=f)
case = os.environ["SDK_SCENARIO"]
if case == "malformed":
    print("{")
elif case == "version":
    print('{"schema":"xiryu-conformance/v999"}')
elif case == "timeout":
    time.sleep(60)
else:
    p = subprocess.run([os.environ["SDK_CLI"], *sys.argv[1:]], stdout=subprocess.PIPE)
    with open(os.environ["SDK_REPORT"], "wb") as f:
        f.write(p.stdout)
    sys.stdout.buffer.write(p.stdout)
    sys.exit(p.returncode)
'''


def scenario(tmp, name):
    config = json.loads((HERE / "contracts/payment.json").read_text())
    for key in ("spec", "plan", "obs"):
        config[key] = str((HERE / "contracts" / config[key]).resolve())
    if name == "env":
        spec = Path(config["spec"]).read_text()
        config["spec"] = str(tmp / "env.dsl")
        Path(config["spec"]).write_text(spec.replace("transition retry_gateway_timeout:",
                                                     "#: x.conformance.role: env\ntransition retry_gateway_timeout:"))
    if name == "coverage":
        config["require_action_coverage"] = True
    if name == "projection":
        obs = Path(config["obs"]).read_text()
        config["obs"] = str(tmp / "missing.toml")
        Path(config["obs"]).write_text(obs.replace("$.auth_retries", "$.missing"))
    if name == "timeout":
        config["timeout"] = 1
    cfg = tmp / "suite with spaces.json"
    cfg.write_text(json.dumps(config))
    proxy = tmp / "test cli"
    count = tmp / "calls"
    count.write_text("")
    if name != "absent":
        proxy.write_text(PROXY)
        proxy.chmod(0o755)
    return dict(os.environ, SDK_COUNT=str(count), SDK_SCENARIO=name, SDK_REPORT=str(tmp / "raw.json"),
                SDK_CLI=str(HERE.parent / "xiryu-forge-rs/target/release/xiryu"),
                XIRYU_BIN=str(proxy), XIRYU_SUITE=str(cfg), PAYMENT_LIMIT="1" if name == "one_retry" else "2")


def check(runner, name, *, selected=False):
    directory, cmd = RUNNERS[runner]
    if selected:
        filters = {"pytest": ["-k", "second_retry"], "go": ["-run", "TestPayment/second_retry"],
                   "rust": ["second_retry"], "jest": ["-t", "second_retry"], "vitest": ["-t", "second_retry"]}
        cmd = [*cmd, *filters[runner]]
    expected = CASES[name]
    with tempfile.TemporaryDirectory(prefix="xiryu sdk ") as td:
        tmp = Path(td)
        env = scenario(tmp, name)
        if not shutil.which(cmd[0]) and not (HERE / directory / cmd[0]).is_file():
            raise RuntimeError(f"{runner} unavailable")
        if runner == "jest":
            cmd = [*cmd, "--json", f"--outputFile={tmp / 'jest.json'}"]
        p = subprocess.run(cmd, cwd=HERE / directory, env=env, text=True,
                           stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=150)
        output = p.stdout
        calls = (tmp / "calls").read_text().count("start")
        if "cases" in expected:
            if not (tmp / "raw.json").exists():
                raise AssertionError(f"{runner}/{name}: missing CLI report\n{output[-1500:]}")
            report = json.loads((tmp / "raw.json").read_bytes())
            rows = report["plan"]["results"]
            actual = (report["exit_code"], report["status"], [r["status"] for r in rows])
            if actual != (expected["exit"], expected["status"], expected["cases"]):
                raise AssertionError(f"{runner}/{name}: unexpected CLI results {actual}")
            if name == "normal" and (report["stats"]["episodes"], report["stats"]["steps"]) != (2, 9):
                raise AssertionError("unexpected reset or step count")
        if runner == "jest" and (tmp / "jest.json").exists():
            output += (tmp / "jest.json").read_text()
        if runner == "kotlin":
            for xml in (HERE / directory / "build/test-results/test").glob("TEST-*.xml"):
                output += xml.read_text()
        wanted = ["second_retry", "reject_third_retry"] if not expected["exit"] else []
        if selected:
            marker = {"pytest": "1 deselected", "rust": "1 filtered out", "vitest": "1 skipped",
                      "jest": '"numPassedTests":1', "go": "PASS: TestPayment/second_retry"}
            wanted = ["second_retry", marker[runner]]
            if runner == "go" and "TestPayment/reject_third_retry" in output:
                raise AssertionError("filter ran the other Go subtest")
        if name == "one_retry":
            wanted.extend(["ENABLED_REJECTED", "retry_gateway_timeout", "auth_retries=1", "step=4"])
            if runner == "kotlin":
                wanted.append("<skipped")
            else:
                wanted.append("NOT_RUN")
        if name == "coverage":
            wanted.append("COVERAGE_INSUFFICIENT")
        if name in ("env", "projection"):
            wanted.append(expected["reason"])
        missing = [s for s in wanted if s not in output]
        if (p.returncode == 0) != (expected["exit"] == 0) or calls != int(name != "absent") or missing:
            raise AssertionError(f"{runner}/{name}: exit {p.returncode}, {calls} calls, missing {missing}\n{output[-1600:]}")
        label = name + (" (filtered)" if selected else "")
        print(f"{runner}/{label}: expected runner exit {p.returncode}, CLI launches {calls}", flush=True)
        return p.returncode, calls, output


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("runner", choices=RUNNERS)
    parser.add_argument("scenarios", nargs="*")
    args = parser.parse_args()
    for case in args.scenarios or CASES:
        check(args.runner, case)
