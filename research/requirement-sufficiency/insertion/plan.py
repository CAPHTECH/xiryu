"""Compile insertion points to executable paths and callback expectations."""
from itertools import product
import json
from pathlib import Path
import sys
import tempfile

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
from probe import run

LIFETIMES = ("once", "twice", "persistent")
OPS = ("repeat", "cancel", "replace", "clear_all", "interrupt")
PHASES = ("before", "during", "after")


def schedule(lifetime, op, phase):
    steps = ["enter", "leave"]
    steps.insert(PHASES.index(phase), op)
    return [lifetime, *steps, "probe", "probe", "finish"]


def expected(witness):
    log, counts = [], []
    probe = 0
    for prev, row in zip(witness, witness[1:]):
        step = row["action"]
        if step == "probe":
            probe += 1
        label = {"enter":"outer", "repeat":"nested", "probe":f"probe{probe}"}.get(step)
        if label and prev["state"]["remaining"] > 0:
            log.append("+"+label)
            if step != "enter":
                log.append("-"+label)
        if step == "leave" and "+outer" in log:
            log.append("!outer" if row["state"]["interrupted"] else "-outer")
        if step == "probe" or (step != "finish" and probe == 0 and row["state"]["state"] == "returned"
                               and row["state"]["inserted"]):
            counts.append(int(row["state"]["remaining"] > 0))
    if len(counts) != 3:
        raise ValueError("missing checkpoints")
    return dict(log=log, registered=counts, interrupted=witness[-1]["state"]["interrupted"])


def compile_plan():
    model = HERE/"dispatch.dsl"
    if run("check", model)["status"] != "VERIFIED":
        raise ValueError("invalid model")
    candidates = {f"{life}_{op}_{phase}": (life, op, phase)
                  for life, op, phase in product(LIFETIMES, OPS, PHASES)}
    with tempfile.TemporaryDirectory() as tmp:
        req = Path(tmp)/"req.txt"
        req.write_text("".join(f"capability {key}: {' -> '.join(schedule(*case))}\n"
                               for key, case in candidates.items()))
        checks = run("capability", model, "--req", req)["checks"]
    if len(checks) != len(candidates) or {c["name"] for c in checks} != candidates.keys():
        raise ValueError("incomplete reachability")
    cases, rejected = {}, []
    for check in checks:
        key = check["name"]
        case = candidates[key]
        if check["status"] == "UNSATISFIED":
            rejected.append(key)
            continue
        if check["status"] != "SATISFIED":
            raise ValueError(check["status"])
        witness = check["witness"]
        if [r["action"] for r in witness[1:]] != schedule(*case):
            raise ValueError("witness disagreement")
        cases[key] = dict(inputs=case, expected=expected(witness))
    return dict(cases=cases, rejected=rejected)


if __name__ == "__main__":
    print(json.dumps(compile_plan(), indent=2))
