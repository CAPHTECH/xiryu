"""Added after scoring: spend the steps that `actions` leaves on pairs in file order, and count detections offline."""

import itertools
import json
from pathlib import Path
import random

doc = json.loads(Path(__file__).with_name("strategy-results.json").read_text())
hits = {name: set(rows) for name, rows in doc["detecting_pairs"].items()}
pairs = ["".join(p) for p in itertools.product("ABCDEFGH", repeat=2)]
rows = {}
for r in doc["results"]:
    if r["pool"] == "pairs":
        rows.setdefault((r["seed"], r["extra_limit"]), {})[r["strategy"]] = r
print("seed extra | union, then reverse: actions / filled / adequacy (of 20)")
for (seed, extra), by in rows.items():
    filled = []
    for order, chosen in enumerate(by["actions"]["selected"]):
        rest = random.Random(order).sample(pairs, len(pairs))
        rest = [p for p in rest if p not in chosen]
        filled.append(chosen + rest[: extra // 2 - len(chosen)])
    shown = []
    for name, found in hits.items():
        count = sum(any(p in found for p in picked) for picked in filled)
        ends = [by[s]["detected"][name] for s in ("actions", "adequacy")]
        shown.append(f"{ends[0]:2} / {count:2} / {ends[1]:2}")
    print(f"{seed:4} {extra:5} | " + "   ".join(shown))
