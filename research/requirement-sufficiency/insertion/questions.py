"""Identify timing controls and suggest the next bounded re-entry probe."""
import json
from pathlib import Path

HERE = Path(__file__).resolve().parent


def questions(plan, differences):
    rows = []
    for key, actual in differences.items():
        case = plan["cases"][key]
        life, op, phase = case["inputs"]
        if phase != "during" or "execution_error" in actual:
            continue
        controls = {}
        for when in ("before", "after"):
            control = f"{life}_{op}_{when}"
            if control not in plan["cases"]:
                controls[when] = "unavailable"
            elif control in differences:
                controls[when] = "unresolved"
            else:
                controls[when] = "match"
        expected = case["expected"]
        row = dict(case=key, controls=controls, differing=[k for k in expected if expected[k] != actual[k]])
        # Only a follow-up question. A retained registration does not prove another invocation.
        if (op == "repeat" and all(v == "match" for v in controls.values())
                and actual["log"] == expected["log"]
                and expected["registered"][0] == 0 and actual["registered"][0] > 0):
            depth = sum(item.startswith("+") for item in actual["log"])
            row["next"] = dict(depth=depth, expected_max=depth,
                               question="Can another nested emit exceed the callback limit?")
        rows.append(row)
    return rows


if __name__ == "__main__":
    data = json.loads((HERE/"results.json").read_bytes())
    print(json.dumps(questions(json.loads((HERE/"plan.json").read_bytes()),
                               data["outcomes"][data["baseline"]]["deviations"]), indent=2))
