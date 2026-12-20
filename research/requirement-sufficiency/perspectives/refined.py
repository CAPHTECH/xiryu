"""Two separate post-opening contracts, evaluated at each specified prefix."""
from review import HERE, review, contracts
import sys
import json

cases = {
    "zero": ["boundary", "connect", "sender 0 delivers", "filter_zero emit_zero", {"count":1}],
    "other": ["identity", "connect", "sender 1 excluded", "filter_zero emit_zero emit_one", {"count":0}],
    "pair": ["effects", "send_async", "original receiver returned", "attach await_wrapped",
             {"returned_original":True}],
}
mapping = {"count":"$.count", "returned_original":"$.original"}


def replay(api, row):
    traces = []
    if isinstance(row["zero"], list):
        for label, sender in (("zero",0), ("other",1)):
            traces.append(dict(steps=cases[label][3].split(),
                               snapshot=dict(count=row["zero"].count(sender))))
    traces.append(dict(steps=cases["pair"][3].split(),
                       snapshot=dict(original=row["wrapped"][1][0][0])))
    report = review(cases, api, HERE/"refined.dsl", mapping, traces)
    if any(item["model"] != "match" for item in report.values()):
        raise ValueError("refined DSFL does not encode the supplied expectations")
    return {k: r["effect"] for k,r in report.items()}


if __name__ == "__main__":
    doc = json.loads((HERE/"followup.json").read_bytes())
    api = contracts(sys.argv[1])
    print(json.dumps([replay(api, row) for row in doc["outcomes"]], indent=2))
