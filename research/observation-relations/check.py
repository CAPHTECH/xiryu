"""Check a weak contract, its completion and the recorded DiskCache observations."""
import json
from pathlib import Path
import subprocess
import sys
import tempfile

HERE = Path(__file__).resolve().parent
CLI = HERE.parents[1] / "xiryu-forge-rs/target/release/xiryu"


def invoke(code, command, *args):
    result = subprocess.run([CLI, command, "--domain", "protocol", *args],
                            capture_output=True, text=True, timeout=45)
    if result.returncode != code:
        raise ValueError((command, result.returncode, result.stderr, result.stdout))
    return result.stdout


def verify(model, expected):
    text = invoke(1 if expected == "VIOLATION" else 0, "check", model)
    if f"[xiryu] Result: {expected}" not in text:
        raise ValueError(text)


def ambiguity(model, observe, code):
    return json.loads(invoke(code, "ambiguity", "--json", "--depth", "3",
                             "--input-actions", "mark_delete,abort,commit,reopen",
                             "--observe", observe, model))


def check(data, tmp):
    weak = HERE / "rollback.dsl"
    source = weak.read_text()
    candidate = (HERE / "candidate.txt").read_text()
    strong = tmp / "strong.dsl"
    strong.write_text(source.replace("next.original -> aborted", "next.original <-> aborted")
                      + candidate)
    for spec in (weak, strong):
        verify(spec, "VERIFIED")
        invoke(0, "capability", spec, "--capability", "mark_delete -> abort -> reopen",
               "--capability", "mark_delete -> commit -> reopen")
    witness = ambiguity(weak, "original", 1)
    path = [a["action"] for a in witness["common_inputs"]]
    if (path != ["mark_delete", "abort", "reopen"] or witness["status"] != "DIVERGENT"
            or ambiguity(weak, "member", 0)["status"] != "NO_DIVERGENCE"
            or ambiguity(strong, "original", 0)["status"] != "NO_DIVERGENCE"):
        raise ValueError("unexpected observation model")
    negative = tmp / "negative.dsl"
    negative.write_text(source + candidate)
    verify(negative, "VIOLATION")
    threshold = data["hints"]["threshold"]
    if (len(data["rows"]) != 6 or {(r["length"], r["abort"]) for r in data["rows"]} !=
            {(n, a) for n in (threshold - 1, threshold, threshold + 1) for a in (False, True)}):
        raise ValueError("incomplete boundary comparison")
    alarms = []
    for row in data["rows"]:
        if (any(type(row[k]) is not bool for k in ("abort", "member", "readable", "original"))
                or row["marker"] not in (None, 1) or row["original"] and not row["readable"]):
            raise ValueError("invalid observation")
        # Pin observations as assignments, never filter them with the desired postcondition.
        recorded = tmp / "recorded.dsl"
        actions = []
        for line in source.splitlines():
            if line.startswith("action " + ("commit" if row["abort"] else "abort") + ":"):
                continue
            if line.startswith("action reopen:"):
                outputs = [("" if row[key] else "not ") + "next." + key
                           for key in ("member", "marker", "original")]
                line = line.split(" => ")[0] + " => next.reopened and " + " and ".join(outputs)
            actions.append(line)
        replay = "\n".join(actions) + "\n"
        recorded.write_text(replay)
        verify(recorded, "VERIFIED")
        recorded.write_text(replay + candidate)
        alarm = row["abort"] and not row["original"]
        verify(recorded, "VIOLATION" if alarm else "VERIFIED")
        if alarm:
            alarms.append(row["length"])
    return {"path": path, "weak_member": "NO_DIVERGENCE", "weak_original": "DIVERGENT",
            "strong_original": "NO_DIVERGENCE", "checked": len(data["rows"]),
            "violating_lengths": alarms, "source": data["hints"],
            "question": "中断時にキーとともに元の値も復元する必要がありますか？"}


if __name__ == "__main__":
    data = json.loads((Path(sys.argv[1]) if len(sys.argv) > 1 else HERE / "observations.json").read_text())
    with tempfile.TemporaryDirectory() as folder:
        print(json.dumps(check(data, Path(folder)), ensure_ascii=False))
