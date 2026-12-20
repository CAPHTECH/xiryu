"""Secondary analyses only. Compare repeat observations and calculate subset expectations."""
from math import comb
from report import read, classify
from pathlib import Path
import sys
import re
import json

root = Path(sys.argv[1])
groups = read(Path("edits.json"))
stats = {}
for key, group in groups.items():
    arms = "UBSFR" if key=="tinydb" else "UBHR"
    counts = []
    for edit in [{"id":key+"-base"},*group["edits"],{"id":key+"-restore"}]:
        mid = edit["id"]
        base = root/"vrun"/mid
        a = {k:classify(base/k,key,k,edit,group["source"]) for k in arms}
        if a["U"]["result"]=="pass":
            repeat = root/"repeat"/mid
            assert (repeat/"restored").read_text()==group["source"]
            for k,r in a.items():
                alt = classify(repeat/k,key,k,edit,group["source"])
                assert all(alt[field]==v for field,v in r.items() if field!="seconds")
        if "op" not in edit or key!="tinydb" or any(r["result"] not in ["killed","pass"] for r in a.values()):
            continue
        log = (base/"U"/"log").read_text()
        m = re.search(r"^(?:(\d+) failed, )?(\d+) passed in ",log,re.M)
        failed = int(m[1] or 0)
        assert failed+int(m[2])==204
        counts.append((failed,a))
    if key=="tinydb":
        for n in (51,102,153,204):
            stats[n] = {k: round(sum(comb(204-f,n)/comb(204,n) for f,a in counts
                               if k=="green" or a[k]["result"]=="killed"),4)
                        for k in ["green","B","S","F","R"]}
Path("subset.json").write_text(json.dumps(stats,indent=2)+"\n")
print("Repetitions matched.")
