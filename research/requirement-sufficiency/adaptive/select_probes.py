"""Rank prevalidated continuations. No access to continuation outcomes."""
import random


def assess(seed, pair):
    if len(pair) != 2 or any("error" in r for r in pair):
        return "unknown"
    if any(r["effects"] != seed["expected"] for r in pair):
        return "initial_mismatch"
    a, b = (r.get("slots") for r in pair)
    if any(type(n) is not int or n < 0 for n in (a,b)):
        return "unknown"
    if a > b == seed["slots"]:
        return "excess"
    return "consistent" if a == b == seed["slots"] else "unresolved"


def select(plan, initial, seed, budget):
    marks = {k:assess(row,initial[k]) for k,row in plan["seeds"].items()}
    candidates = plan["candidates"]
    order = [k for k,v in candidates.items() if marks[v["seed"]] in ("consistent","excess")]
    random.Random(seed).shuffle(order)

    def ranked(adaptive):
        chosen, starts, actions = [], set(), set()
        for _ in range(min(budget,len(order))):
            def priority(k):
                c = candidates[k]
                source = c["seed"]
                return (adaptive and marks[source] == "excess",
                        source not in starts, tuple(c["suffix"]) not in actions,
                        -len(c["suffix"]))
            key = max((k for k in order if k not in chosen), key=priority)
            chosen.append(key)
            starts.add(candidates[key]["seed"])
            actions.add(tuple(candidates[key]["suffix"]))
        return chosen

    return dict(random=order[:budget], model=ranked(False), adaptive=ranked(True))
