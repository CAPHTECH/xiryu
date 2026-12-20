import csv
import json
from pathlib import Path
import sys

root = Path(sys.argv[1])
rows = []
with open("../runs.csv") as f:
    baseline = [r for r in csv.DictReader(f) if r["arm"]=="D"]
assert len(baseline)==36
for variant, plan in [("full","plan.json"),("only","only.json")]:
    ids = [x["id"] for x in json.loads(Path(plan).read_bytes())["cases"]]
    for row in baseline:
        lang, name = row["language"],row["edit"]
        if variant=="only" and name not in ["base","cap_two","restore"]:
            continue
        folder = root/variant/lang/name
        info = json.loads((folder/"result.json").read_bytes())
        assert info["sha"]==row["sha"]
        hits = (folder/"hits").read_text().splitlines()
        assert hits and all(line.split()[0]==info["sha"] for line in hits)
        doc = json.loads((folder/"cli.json").read_bytes())
        results = doc["plan"]["results"]
        assert [r["id"] for r in results]==ids
        statuses = [r["status"] for r in results]
        case = step = reason = ""
        if doc["status"]=="CONFORMS":
            assert info["code"]==0 and statuses==["PASS"]*len(ids)
        else:
            assert doc["status"]=="CONFORMANCE_VIOLATED" and info["code"]==(1 if lang=="ts" else 101)
            v = doc["violation"]
            i, step, reason = v["episode"],v["step"],v["reason_code"]
            case = ids[i]
            assert statuses==["PASS"]*i+["CONFORMANCE_VIOLATED"]+["NOT_RUN"]*(len(ids)-i-1)
            log = (folder/"log").read_text()
            assert case in log and reason in log
        rows.append(dict(variant=variant,lang=lang,edit=name,old=row["outcome"],status=doc["status"],
                         first_case=case,step=step,reason=reason))
with open("results.csv","w") as f:
    w = csv.DictWriter(f,fieldnames=list(rows[0]),lineterminator="\n")
    w.writeheader()
    w.writerows(rows)
