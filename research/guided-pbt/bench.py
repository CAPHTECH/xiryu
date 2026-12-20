"""From the checkout root, run with python3 -B. No writes to the source tree."""
import hashlib
import json
import os
from pathlib import Path
import shlex
import shutil
import subprocess
import sys
import tempfile
import time

CLI = "xiryu-forge-rs/target/release/xiryu"
PAY = Path("examples/conformance/payment")
SPEC = "examples/api/payment_v2_design.dsl"
OBS = "examples/api/payment_diff_obs.toml"
RETRY = "retry_gateway_timeout"
GUARD = 'st["auth_retries"] < limit'
GATE = ' and st["risk_passed"] and st["gateway_authed"]'
EDITS = [
    (RETRY, GUARD, GUARD.replace("<", "<=")),
    (RETRY, GUARD, GUARD + " - 1"),
    (RETRY, " and " + GUARD, ""),
    (RETRY, 'st["auth_retries"] += 1', "pass"),
    ("dispatch_async_checks", 'st["state"] = "gateway_retry"', "pass"),
    (RETRY, 'and s == "gateway_retry" and ' + GUARD, 'and s in ("fraud_screening","gateway_retry") and ' + GUARD),
    (RETRY, '"auth_retries": 0', '"auth_retries": old'),
    ("submit_payment", 'and s == "received"', 'and s in ("received","fraud_screening")'),
    ("pass_fraud_check", 'st["risk_passed"] = True', "pass"),
    ("receive_auth_webhook", 'st["gateway_authed"] = True', "pass"),
    ("complete_authorization", GATE, ' and st["risk_passed"]'),
    ("complete_authorization", GATE, ' and st["gateway_authed"]'),
    ("enqueue_settlement", 'st["state"] = "settlement_queued"', "pass"),
    ("settle_capture", 'st["state"] = "settled"', "pass"),
    ("complete_authorization", GATE, GATE + ' and st["auth_retries"] != 2'),
    ("settle_capture", 's == "settlement_queued"', 's == "settlement_queued" and st["auth_retries"] != 1'),
]
BUDGET = 1.0


def run(cmd):
    p = subprocess.run(cmd, text=True, capture_output=True, timeout=15)
    if p.returncode not in (0, 1):
        raise RuntimeError((p.returncode, p.stderr))
    return p


def unit(root):
    p = run([sys.executable, "-B", "-c", f"import runpy; runpy.run_path({str(root / 'unit.py')!r})['test_unit']()"])
    if p.returncode and not p.stderr.rstrip().endswith("AssertionError"):
        raise RuntimeError(p.stderr)
    return p.returncode


def cli(command, flags):
    p = run([CLI, "conformance", "--domain", "workflow", SPEC, OBS, "--cmd", command, "--json", *flags])
    doc = json.loads(p.stdout)
    assert doc["exit_code"] == p.returncode
    return doc


def trial(root, target, reference, focus, mode, seed):
    start = time.perf_counter()
    actions, states, edges = 0, set(), set()
    batches = []
    while True:
        if mode == "unit":
            assert unit(root / "original") == 0
            hit = unit(target)
            if hit:
                assert unit(target) == 1
            report = None
        else:
            cmd = shlex.join([sys.executable, "-B", str(target / "payment.py")])
            if mode == "fixed":
                flags = ["--plan", PAY / "plan.json", "--check-properties"]
                assert cli(reference, flags)["status"] == "CONFORMS"
                report = cli(cmd, flags)
                hit = report["status"] == "CONFORMANCE_VIOLATED"
                if hit:
                    assert report["violation"]["reason_code"] != "IMPLEMENTATION_ERROR"
                    assert cli(cmd, flags)["violation"] == report["violation"]
            else:
                flags = ["--pbt", root / f"{target.name}-{mode}-{seed}", "--pbt-strategy", mode,
                         "--reference-cmd", reference, "--seed", str(seed), "--episodes", "4",
                         "--depth", "12", "--shrink-budget", "0"]
                if mode == "mutation":
                    flags += ["--mutation-action", focus]
                report = cli(cmd, flags)
                verdict = report["pbt"]["mutation"]["status"]
                assert verdict in ("detected", "survived", "not_attempted"), verdict
                hit = verdict == "detected"
        elapsed = time.perf_counter() - start
        if elapsed > BUDGET:
            if not batches:
                raise RuntimeError("no completed trial within budget")
            break
        record = dict(seconds=elapsed, detected=bool(hit))
        if report:
            actions += report["stats"]["steps"]
            for case in report["plan"]["results"]:
                prev = None
                for row in case["observations"]:
                    state = json.dumps(row["state"], sort_keys=True) if row["candidates"] == 1 else None
                    if state is not None:
                        states.add(state)
                        if prev is not None and row.get("outcome") == "applied":
                            edges.add((prev, row["action"], state))
                    prev = state
            record.update(steps=actions, states=len(states), transitions=len(edges))
            if mode != "fixed":
                record["seed"] = seed
            if hit:
                v = report["violation"]
                record.update(reason=v["reason_code"], episode=v["episode"], step=v["step"],
                              witness=report["plan"]["document"]["cases"][v["episode"]]["steps"][:v["step"]])
        batches.append(record)
        if hit or mode in ("fixed", "unit"):
            break
        seed += 1
    return batches


def main():
    assert __debug__ and not os.getenv("STRONG") and not os.getenv("RESET_TEST")
    seed = int(sys.argv[1]) if len(sys.argv) > 1 else 7
    original = (PAY / "payment.py").read_text()
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        for i, (focus, old, new) in enumerate([("", "", ""), *EDITS]):
            target = root / (f"M{i}" if i else "original")
            target.mkdir()
            src = original
            if i:
                assert src.count(old) == 1
                src = src.replace(old, new)
                if i == 7:
                    src = src.replace("st.clear()", 'old = st.get("auth_retries", 0)\n        st.clear()')
                compile(src, "payment.py", "exec")
            (target / "payment.py").write_text(src)
            shutil.copy(PAY / "stdio_driver.py", target)
            test = Path("research/payment-mutation/poc/unit.py").read_text()
            test = test.replace("Path(__file__).resolve().parents[2]/'examples/conformance/payment'",
                                "Path(__file__).resolve().parent")
            (target / "unit.py").write_text(test)
            if not i:
                reference = shlex.join([sys.executable, "-B", str(target / "payment.py")])
                continue
            for mode in ("unit", "fixed", "random", "coverage", "mutation"):
                batches = trial(root, target, reference, focus, mode, seed)
                print(json.dumps(dict(id=target.name, digest=hashlib.sha256(src.encode()).hexdigest(),
                                      focus=focus, mode=mode, budget=BUDGET, batches=batches)), flush=True)
    assert original == (PAY / "payment.py").read_text()


if __name__ == "__main__":
    main()
