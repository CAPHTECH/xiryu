"""Summarize the frozen experiment including separately adjudicated historical controls."""
import json
from pathlib import Path
import sys

from evaluate import METHODS, read, score


def summarize(folder):
    raw = read(folder/"raw.json")
    result = read(folder/"results.json")
    controls = {}
    for cohort in ("fresh", "known"):
        pairs = result[cohort]["pairs"]
        controls[cohort] = {k: [[raw[k+suffix][m]["status"] for m in ("regression", *METHODS)]
                                for suffix in ("", "-fixed")] for k in pairs}
    # Earlier human adjudication (oss-blind/README.md, rows 5 and 6).
    # An exception in a new upstream test identifies the defect but scores no arm.
    confirmed = {}
    for prefix, test in (("501d4a91", "test_setitem_empty_slice"), ("53ab610c", "test_extend")):
        key = next(k for k in controls["known"] if k.startswith(prefix))
        expected = ["tests/test_coverage_sortedlist.py::"+test]
        if (all(r.get("errors") == expected for r in raw[key]["regression"]["runs"])
                and raw[key+"-fixed"]["regression"]["status"] == "pass"):
            confirmed[key] = key+"-fixed"
    mutations = result["mutations"]
    if mutations != score(dict.fromkeys(result["edits"], "original"), raw):
        raise ValueError("inconsistent mutation results")
    return dict(mutations=mutations, known_confirmed=score(confirmed, raw),
                columns=["regression", *METHODS], history=controls,
                variants={name: dict(line=row["line"], before=row["before"], after=row["after"],
                                     outcomes=[raw[name][m]["status"] for m in METHODS])
                          for name, row in result["edits"].items()})


if __name__ == "__main__":
    print(json.dumps(summarize(Path(sys.argv[1])), indent=2))
