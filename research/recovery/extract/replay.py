"""Check the independent extraction drafts, then replay their shared transitions."""
import json
from pathlib import Path
import shlex
import shutil
import subprocess
import sys
import tempfile
import time

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[2]
EX = ROOT/"research/observation/outbox"
CLI = ROOT/"xiryu-forge-rs/target/release/xiryu"


def check(expected, marker, *args):
    proc = subprocess.run(args, cwd=HERE, text=True, capture_output=True, timeout=30)
    text = proc.stdout+proc.stderr
    if proc.returncode != expected or marker not in text:
        raise AssertionError((args, proc.returncode, text))
    print(expected, marker)
    return text


def run(tmp):
    domain = ["--domain", "protocol"]
    gold = json.loads((HERE/"gold.json").read_text())
    for arm in "ABC":
        sample = json.loads((HERE/f"{arm}.json").read_text())
        for lang in ("py", "ts"):
            proposal = sample[lang]
            for kind in ["operations", "writes"]:
                assert sorted(proposal[kind]) == sorted(gold[lang][kind])
            # Guard and effect label variants are adjudicated in README.
            assert not proposal["unknown"]
            draft = tmp/"draft.dsl"
            draft.write_text(proposal["dsl"]+"\n")
            check(2, "unknown directive", CLI, "check", *domain, draft)
    check(3, '"queued"', sys.executable, "-B", ROOT/"scripts/dsfl_source.py", *domain,
          "--source", EX/"service.py", EX/"initial.dsl", EX/"initial.toml")
    check(1, "Result: FAIL", CLI, "structure", *domain, "--strict", EX/"initial.dsl")
    # A misspelled operation must never be dispatched as cancel.
    requests = [{"op": "reset"}, {"op": "step", "action": "submit"},
                {"op": "step", "action": "typo"}]
    invalid = subprocess.run(["node", HERE/"driver.mjs"], text=True, capture_output=True,
                             input="".join(json.dumps(r)+"\n" for r in requests), timeout=30)
    assert invalid.returncode != 0 and "unknown action: typo" in invalid.stderr
    reset, submitted = map(json.loads, invalid.stdout.splitlines())
    assert not reset["state"]["saved"] and submitted["state"]["saved"]
    shutil.copy(HERE/"driver.mjs", tmp)
    shutil.copy(HERE/"orders.ts", tmp)
    store = (HERE/"store.ts").read_text()
    (tmp/"store.ts").write_text(store.replace("target.queued = true", "target.queued = false"))
    for lang, model, plan, drivers in [
        ("py", "implementation.dsl", "plan.json", [
            ([sys.executable, "-B", EX/"service.py", mode], reason)
            for mode, reason in [("normal", None), ("missing_message", "EFFECT_MISMATCH"),
                                 ("lost_on_retry", "REJECTED_STATE_CHANGED")]]),
        ("ts", "orders.dsl", "cancel.json", [
            (["node", HERE/"driver.mjs"], None), (["node", tmp/"driver.mjs"], "EFFECT_MISMATCH")])]:
        check(0, "VERIFIED", CLI, "check", *domain, model)
        check(1, "Result: FAIL", CLI, "structure", *domain, "--strict", model)
        for index, (args, reason) in enumerate(drivers):
            cmd = shlex.join(list(map(str, args)))
            # Hold inputs fixed and hide the queue in the observation control.
            for obs, expected in [("obs.toml", None), ("reviewed.toml", reason)]:
                check(int(bool(expected)), expected or "CONFORMS", CLI, "conformance", *domain,
                      model, EX/obs, "--plan", plan, "--cmd", cmd)
            check(int(bool(reason)), reason or "CONFORMS", CLI, "conformance", *domain, model,
                  EX/"reviewed.toml", "--pbt", tmp/f"{lang}{index}", "--episodes", "12",
                  "--depth", "4", "--seed", "7", "--cmd", cmd)


if __name__ == "__main__":
    if not __debug__:
        raise RuntimeError("evidence checks require Python assertions; disable -O")
    start = time.monotonic()
    with tempfile.TemporaryDirectory() as folder:
        run(Path(folder))
    print("seconds", round(time.monotonic()-start, 2))
