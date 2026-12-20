"""Audit primary runs from a log directory, preserving the raw labels."""
from pathlib import Path
from collections import Counter
from statistics import median
import json, csv, sys, re

root = Path(sys.argv[1])
spec = json.loads(Path("cohort.json").read_bytes())
summary = {}
rows = []
for key,data in spec.items():
    records = {}
    for edit in [{"id":key[0]+"base"},*data["edits"],{"id":key[0]+"restore"}]:
        mid = edit["id"]
        path = root/"run"/mid
        arm = {}
        for r in json.loads((path/"result.json").read_bytes()):
            k = r["arm"]
            p = path/k
            hits = [line.split() for line in (p/"hits").read_text().splitlines()]
            loads = [pid for event,pid,v in hits if event=="loaded"]
            assert r["loaded"] and loads and all(v==edit.get("sha",data["source"]) for event,pid,v in hits if event=="loaded")
            assert all(pid in (loads[1:] if k=="D" else loads) and int(v)==edit["line"] for event,pid,v in hits if event=="hit")
            log = (p/"log").read_text()
            label = r["outcome"]
            if r["status"]=="CONFORMANCE_VIOLATED":
                cases = json.loads((p/"cli.json").read_bytes())["plan"]["results"]
                statuses = [c["status"] for c in cases]
                i = statuses.index("CONFORMANCE_VIOLATED")
                assert statuses == ["PASS"]*i + ["CONFORMANCE_VIOLATED"] + ["NOT_RUN"]*(len(cases)-i-1)
                assert r["exit"]==1 and r["reason"] in log and r["case"] in log and "1 failed" in log
                if "skipped" in log:
                    assert f'{len(cases)-i-1} skipped' in log
                label = "killed"
            if label=="killed":
                assert r["hit"]
            if label=="pass":
                count = (204 if key=="tinydb" else 220) if k=="U" else (55 if key=="tinydb" else 71) if k=="D" else 1
                assert f"{count} passed" in log
            if "op" not in edit:
                assert label=="pass"
            if label=="pass" and not r["hit"] and "op" in edit:
                label="no_line_hit"
            arm[k] = label
            rows.append(dict(**r,audited=label))
        assert len(arm)==4
        if "op" in edit:
            records[mid]=arm
    complete={i:a for i,a in records.items() if not {"error","timeout"}.intersection(a[k] for k in "URD")}
    def killed(group,k):
        return {i for i,a in group.items() if a[k]=="killed"}
    summary[key]=dict(n=len(records),complete=len(complete),
        arms={k:dict(count=Counter(a[k] for a in records.values()),
            median_s=round(median(r["wall"] for r in rows if r["project"]==key and len(r["id"])==3 and r["arm"]==k),3),
            complete_kills=len(killed(complete,k)) if k!="E" else None,
            complete_union=len(killed(complete,k)|killed(complete,"U")) if k!="E" else None,
            extra_on_green=sorted(i for i in killed(records,k) if records[i]["U"]=="pass")) for k in "UERD"},
        upstream_pass=sorted(i for i,a in records.items() if a["U"]=="pass"),
        D_vs_R=sorted(killed(records,"D")^killed(records,"R")),
        D_unresolved_U=sorted(i for i in killed(records,"D") if records[i]["U"] in ["error","timeout"]),
        U_on_green_D=sorted(i for i in killed(records,"U") if records[i]["D"] in ["pass","no_line_hit"]))
with open("runs.csv","w") as f:
    w=csv.DictWriter(f,fieldnames=list(rows[0]))
    w.writeheader()
    w.writerows(rows)
Path("summary.json").write_text(json.dumps(summary,indent=2)+"\n")
