"""Compare two frozen arms on a shared population and expose exclusions."""
import json
from pathlib import Path
import sys

folder = Path(__file__).resolve().parent
sys.path.insert(0, str(folder.parents[1]/"scripts"))
from paired_evidence import compare


def report(data):
    rows = data["rows"]
    current = compare(rows, ["unit", "basic", "extended"])
    if current != data["summary"]:
        raise ValueError("saved totals differ")
    population = set(data["population"])
    if len(population) != len(data["population"]) or any(r["id"] not in population for r in rows):
        raise ValueError("invalid population")
    common = set(current["comparable"])
    basic, extended = (set(current["detected"][k]) for k in ("basic", "extended"))
    unit = set(current["detected"]["unit"])
    costs = {k: sum(r["ms"] for row in rows if row["id"] in common for r in row["runs"][k])
             for k in ("unit", "basic", "extended")}
    return dict(population=len(population), candidates=len(rows), comparable=len(common),
                excluded=current["excluded"], added=sorted(extended-basic), lost=sorted(basic-extended),
                lost_combined=sorted(basic-extended-unit),
                net_points=100*(len(extended-unit)-len(basic-unit))/len(common) if common else None,
                vs_unit=current["vs_unit"], rates=current["rates"], ms=costs if common else None)


if __name__ == "__main__":
    samples = [json.loads((folder/name).read_bytes()) for name in ("results.json", "later-results.json")]
    if set(samples[0]["population"]) & set(samples[1]["population"]):
        raise ValueError("overlapping evaluation populations")
    print(json.dumps(list(map(report, samples)), indent=2))
