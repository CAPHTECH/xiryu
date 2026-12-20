"""Second round, designed after unblinding: compare read methods and action order."""
from collections import Counter
from pathlib import Path
import argparse
import json

from select_probes import assess

HERE = Path(__file__).resolve().parent


def load(filename):
    return json.loads((HERE/filename).read_bytes())


def advise(plan, trial, chosen, surfaces):
    """Use only results of chosen probes, keeping an explicit control for each."""
    questions, quiet = [], []
    for key in chosen:
        probe = plan["candidates"][key]
        seed = probe["seed"]
        row = plan["seeds"][seed]
        if assess(row, trial["initial"][seed]) != "excess":
            continue
        question = dict(seed=seed, paths=row["paths"], extension=probe["suffix"],
                        expected=probe["expected"])
        if key in trial["failures"]:
            a,b = trial["failures"][key]
            question["observed"] = [a,b]
            if "error" in a or "error" in b or b["effects"] != probe["expected"]:
                question["status"] = "unresolved"
            else:
                question["status"] = "effect_difference"
        else:
            question["status"] = "no_difference_on_extension"
            quiet.append(seed)
        questions.append(question)

    # Reuse other initial histories reaching the same model state via the same control.
    # Vary only the order, preserving the multiset of operations.
    next_round = {}
    for k in quiet:
        path, control = plan["seeds"][k]["paths"]
        for other, row in plan["seeds"].items():
            candidate, reference = row["paths"]
            if (reference == control and Counter(candidate) == Counter(path)
                    and assess(row, trial["initial"][other]) == "excess"):
                next_round[other] = dict(paths=row["paths"], compare=surfaces)
    return dict(evidence=questions, follow_up=next_round)


def read_differences(report, results, history):
    """Replay the proposed subset on saved post-opening measurements, not new predictions."""
    differences = {}
    for p, r, _, _ in history["changes"]:
        a, b = [results["revisions"][rev] for rev in (p,r)]
        if a == b:
            continue
        for key in report["follow_up"]:
            old, new = [results["observations"][i][key] for i in (a,b)]
            for field in old[0]:
                previous, control = [value[field] for value in old]
                current, new_control = [value[field] for value in new]
                if previous != current and control == new_control == current:
                    differences.setdefault(r, []).append(dict(seed=key, field=field,
                                                               before=previous, after=current))
    return differences


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("domain",choices=["cache","listener"])
    parser.add_argument("--seed",choices=["7","19","31"],default="7")
    args = parser.parse_args()
    data = load("results.json")
    plan = load("plans.json")[args.domain]
    if args.domain == "cache":
        trial = data["trials"][data["outcomes"][data["baseline"]]["trial"]]
        methods = ["has","in","get_many"]
    else:
        trial, methods = data["listener"], []
    chosen = trial["selections"][args.seed]["adaptive"]
    report = advise(plan,trial,chosen,methods)
    if args.domain == "cache":
        report["posthoc_differences"] = read_differences(report,load("alternate.json"),data)
    print(json.dumps(report,indent=2))


if __name__ == "__main__":
    main()
