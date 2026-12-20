"""PBT augmentation: sample three extra scenarios without replacement."""
import json
import sys
from pathlib import Path
from hypothesis import given, settings, seed, strategies as st


def choose(rows, names, report):
    plans = {}
    for row in rows:
        if "arm" not in row:
            continue
        key = str(row["seed"])
        arm = row["arm"]
        unique = "".join(dict.fromkeys(row["raw"].split()))
        if len(unique) < 6 or set(unique) - names:
            raise ValueError("insufficient distinct choices")
        plans.setdefault(key, {})[arm] = unique[:6]
        if arm == "X":
            def already_checked(k):
                return report[k]["model"] == "match" and report[k]["effect"] == "consistent"
            plans[key]["X2"] = "".join(sorted(unique, key=already_checked)[:6])
        if arm == "A":
            first = unique[:3]
            extra = []

            @seed(row["seed"])
            @settings(max_examples=3, database=None, deadline=None)
            @given(st.sampled_from(sorted(names - set(first))))
            def draw(case):
                extra.append(case)
            draw()
            if len(set(extra)) != 3:
                raise ValueError("PBT sample")
            plans[key]["P"] = first + "".join(extra)
    return plans


if __name__ == "__main__":
    base = Path(__file__).resolve().parent
    inputs = [json.loads(line) for line in (base/("reverse.jsonl" if "--reverse" in sys.argv else "choices.jsonl")).read_text().splitlines()]
    print(json.dumps(choose(inputs, set(json.loads((base/"cases.json").read_text())), json.loads((base/"diagnosis.json").read_text())), indent=2))
