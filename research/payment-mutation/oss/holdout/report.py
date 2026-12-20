"""Check logs independently from the trial process. Run from holdout/."""
import csv
import json
import re
import sys
from collections import Counter
from pathlib import Path
from statistics import median


def read(path):
    return json.loads(path.read_bytes())


def classify(path, key, arm, edit, source):
    run = read(path/"run.json")
    rc = run["rc"]
    text = (path/"log").read_text(errors="replace")
    evidence = [s.split() for s in (path/"hits").read_text().splitlines()]
    loads = [pid for event,pid,v in evidence if event=="loaded"]
    assert loads and all(v==edit.get("sha",source) for event,pid,v in evidence if event=="loaded")
    sdk = arm not in "UR"
    hits = [(pid,n) for event,pid,n in evidence if event=="hit"]
    assert all(pid in (loads[1:] if sdk else loads) and int(n)==edit["line"] for pid,n in hits)
    result = "timeout" if rc==-1 else "unresolved"
    case = reason = step = ""
    if sdk:
        file = path/"cli.json"
        if file.exists() and file.stat().st_size:
            doc = read(file)
            assert len(loads)>=2
            assert doc["schema"]=="xiryu-conformance/v1"
            cases = doc["plan"]["results"]
            statuses = [c["status"] for c in cases]
            plan = Path("../tinydb/plan.json") if key=="tinydb" and arm=="B" else Path(arm+".json")
            assert [c["id"] for c in cases]==[c["id"] for c in read(plan)["cases"]]
            if rc==0 and doc["status"]=="CONFORMS":
                assert statuses==["PASS"]*len(cases) and f"{len(cases)} passed" in text
                result = "pass"
            if rc==1 and doc["status"]=="CONFORMANCE_VIOLATED":
                v = doc["violation"]
                i = v["episode"]
                case, reason, step = cases[i]["id"], v["reason_code"], v["step"]
                assert statuses==["PASS"]*i+["CONFORMANCE_VIOLATED"]+["NOT_RUN"]*(len(cases)-i-1)
                assert "1 failed" in text and case in text and reason in text
                result = "killed"
    elif rc==0:
        expected = 1 if arm=="R" else {"tinydb":204,"cachetools":220}[key]
        assert re.search(rf"\b{expected} passed", text) and "skipped" not in text
        result = "pass"
    elif rc==1 and re.search(r"^E\s+(assert |AssertionError)",text,re.M):
        result = "killed"
    if result=="killed":
        assert hits
    if "op" not in edit:
        assert result=="pass"
    return dict(project=key,id=edit["id"],arm=arm,result=result,hit=bool(hits),
                case=case,step=step,reason=reason,**run)


def aggregate(data, arms, enhanced):
    green = {i for i,a in data.items() if a["U"]["result"]=="pass"}
    clean = {i for i,a in data.items() if all(r["result"] in ("pass","killed") for r in a.values())}
    def killed(k):
        return {i for i,a in data.items() if a[k]["result"]=="killed"}
    def passed(k):
        return {i for i,a in data.items() if a[k]["result"]=="pass"}
    return dict(n=len(data),green=sorted(green),joint_n=len(clean),
        arms={k:dict(count=Counter(a[k]["result"] for a in data.values()),
            pass_no_hit=sum(not data[i][k]["hit"] for i in passed(k)),
            median_seconds=round(median(a[k]["seconds"] for a in data.values()),3),
            joint_kills=len(clean & killed(k)),joint_union_U=len(clean & (killed("U")|killed(k))),
            extra=sorted(green & killed(k))) for k in arms},
        joint_union_UBX=len(clean & (killed("U")|killed("B")|killed(enhanced))),
        extra_over_UB=sorted(green & passed("B") & killed(enhanced)),
        improved_only=sorted(passed("S" if "S" in arms else "B") & killed(enhanced)),
        direct_difference=sorted(killed("R") ^ killed(enhanced)))


def main(folder):
    rows = []
    summary = {}
    for key,g in read(Path("edits.json")).items():
        data = {}
        arms = "UBSFR" if key=="tinydb" else "UBHR"
        for e in [{"id":key+"-base"},*g["edits"],{"id":key+"-restore"}]:
            path = folder/e["id"]
            assert (path/"restored").read_text()==g["source"]
            group = {k:classify(path/k,key,k,e,g["source"]) for k in arms}
            rows.extend(group.values())
            if "op" in e:
                data[e["id"]] = group
        summary[key] = aggregate(data,arms,arms[-2])
    with open("results.csv","w",newline="") as f:
        writer = csv.DictWriter(f,fieldnames=list(rows[0]),lineterminator="\n")
        writer.writeheader()
        writer.writerows(rows)
    Path("summary.json").write_text(json.dumps(summary,indent=2)+"\n")


if __name__=="__main__":
    main(Path(sys.argv[1]))
