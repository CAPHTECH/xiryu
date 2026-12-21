"""Recalculate the manually adjudicated cohort, preserving both-side alarms."""
from pathlib import Path
import json
import sys
import re

from evaluate import HERE, load_key


def response(record):
    return record.get("exception"), json.dumps(record.get("value"))


def signature(record):
    detail = record.get("detail", "")
    if isinstance(detail, list):
        detail = re.sub(r" in [0-9.]+s", "", "\n".join(detail))
    return record["exit"], response(record), detail


def verify_prediction(call, parent, observed, baseline):
    # Check both oracles against the same response, even for the reference archive.
    if ("value" in observed) == ("exception" in observed):
        raise ValueError("expected one value or exception")
    value = observed.get("value")
    expected = call["expected"]
    match = "value" in observed and type(value) is type(expected) and value == expected
    if observed["exit"] != int(not match):
        raise ValueError(f"inconsistent prediction verdict for {call}")
    if "value" not in parent:
        if baseline != {"exit": None, "detail": "no parent value"}:
            raise ValueError("a parent exception cannot supply a baseline")
        return
    if response(observed) != response(baseline):
        raise ValueError("different responses for the same call")
    if baseline["exit"] != int(response(observed) != response(parent)):
        raise ValueError("inconsistent parent-value verdict")


def score(path):
    if not __debug__:
        raise RuntimeError("evidence checks require Python assertions; disable -O")
    data = json.loads(path.read_text())
    frozen = json.loads((HERE/"frozen.json").read_text())
    key = load_key(HERE/"key.json")
    archive = json.loads((HERE/"raw.json").read_text())
    elapsed = 0
    totals = {arm: dict(detected=0, eligible=0, alarms=0, returned=0) for arm in ("code", "guide")}
    for i, ((_, fix, parent), pair) in enumerate(zip(key["pairs"], data, strict=True)):
        old, new = pair[parent], pair[fix]
        assert set(pair) == {parent, fix}
        for revision, trials in pair.items():
            saved = archive[i][revision][0]
            one, two = trials
            assert one.keys() == two.keys() == saved.keys()
            for name, rows in one.items():
                if name in ("U", "R"):
                    assert signature(rows) == signature(two[name]) == signature(saved[name])
                    failures = rows["detail"][:-1]
                    summary = rows["detail"][-1]
                    failed = re.search(r"(\d+) failed", summary)
                    assert len(failures) == (int(failed[1]) if failed else 0)
                    assert all(line.startswith("FAILED ") for line in failures)
                    assert len({line.partition(" - ")[0] for line in failures}) == len(failures)
                    assert re.fullmatch(r"(?:\d+ failed, )?\d+ passed in [0-9.]+s", summary), summary
                    elapsed += sum(t[name]["ms"] for t in trials)
                else:
                    assert len(rows) == 12 and list(map(signature, rows)) == list(map(signature, two[name]))
                    assert list(map(signature, rows)) == list(map(signature, saved[name]))
                    elapsed += sum(r.get("ms", 0) for t in trials for r in t[name])
        before, after = old[0], new[0]
        assert [before["U"]["exit"], after["U"]["exit"], before["R"]["exit"], after["R"]["exit"]] == [
            0, int(i == 0), 1, 0]
        assert before["U"]["detail"][-1].split(" in ")[0] == frozen[i]["U"]["detail"][-1].split(" in ")[0]
        for arm, total in totals.items():
            calls = json.loads((HERE/f"{arm}{i}.json").read_text())
            for trial in (before, after):
                for args in zip(calls, frozen[i][arm], trial[arm], trial[arm+"0"], strict=True):
                    verify_prediction(*args)
            assert list(map(signature, before[arm])) == list(map(signature, frozen[i][arm]))
            for label in (arm, arm+"0"):
                a, b = before[label], after[label]
                pairs = [(x["exit"], y["exit"]) for x, y in zip(a, b, strict=True)]
                assert set(pairs) <= {(0, 0), (1, 0), (0, 1), (1, 1), (None, None)}
                hits = [n for n, results in enumerate(pairs) if results == (1, 0)]
                # Causal adjudication in README. Candidate 0 changed the contract.
                assert hits == ([] if label.endswith("0") or i == 1 else
                                [6 if i == 2 and arm == "guide" else 5])
                if i != 0 and label == arm:
                    total["eligible"] += 1
                    total["detected"] += bool(hits)
                    returned = [r for r in b if "value" in r]
                    total["returned"] += len(returned)
                    total["alarms"] += sum(r["exit"] for r in returned)
                print(i, label, "parent-only", hits, "both", pairs.count((1, 1)),
                      "fixed-only", pairs.count((0, 1)), "unavailable", pairs.count((None, None)))
    for arm, total in totals.items():
        print(arm, "detected {detected}/{eligible} alarms {alarms}/{returned}".format(**total))
    print("process ms", elapsed)


if __name__ == "__main__":
    score(Path(sys.argv[1]) if len(sys.argv) > 1 else HERE/"raw.json")
