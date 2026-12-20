"""Audit assertion/CLI outcomes. Abort rather than count an unexplained failure."""
import csv
import json
from pathlib import Path
from statistics import median
import sys
from edits import edits

work = Path(sys.argv[1])
rows = []
stats = {}
ids = [c["id"] for c in json.loads(Path("D.json").read_text())["cases"]]
mutants = [e[0] for e in edits if e[0]!="equivalent_control"]
assert len(set(mutants))==15


def inspect(folder,lang,name,arm):
    info = json.loads((folder/"result.json").read_text())
    assert info["build"]["code"]==0
    path = folder/arm
    log = (path/"log").read_text()
    hits = (path/"hits").read_text().splitlines()
    assert hits and all(x.split()[0]==info["tag"] for x in hits)
    rc = info[arm]["code"]
    reason = case = step = ""
    if arm in "SD":
        doc = json.loads((path/"cli.json").read_text())
        assert doc["schema"]=="xiryu-conformance/v1"
        results = doc["plan"]["results"]
        assert [r["id"] for r in results]==ids
        statuses = [r["status"] for r in results]
        if rc==0:
            assert doc["status"]=="CONFORMS" and statuses==["PASS"]*4
        else:
            assert doc["status"]=="CONFORMANCE_VIOLATED" and doc["exit_code"]==1
            v = doc["violation"]
            i = v["episode"]
            case, step, reason = ids[i], v["step"], v["reason_code"]
            assert case in log and reason in log and "CONFORMANCE_VIOLATED" in log
            assert statuses==["PASS"]*i+["CONFORMANCE_VIOLATED"]+["NOT_RUN"]*(3-i)
    elif rc:
        assert ("AssertionError:" in log if lang=="ts" else "\nassertion " in log and " failed" in log)
    if rc==0:
        count = 1 if lang=="rs" else 6 if arm=="U" else 4
        assert f"{count} passed" in log
    else:
        assert name in mutants and rc==(1 if lang=="ts" else 101)
    return dict(language=lang,edit=name,arm=arm,outcome="killed" if rc else "pass",
        method=info["method"],sha=info["tag"],case=case,step=step,reason=reason,
        exit=rc,seconds=info[arm]["seconds"])


for lang in ["ts","rs"]:
    repeated = 0
    for name in ["base",*[e[0] for e in edits],"restore"]:
        for k in "URSD":
            row = inspect(work/"final"/lang/name,lang,name,k)
            rows.append(row)
            prev = work/"main"/lang/name
            if (prev/"result.json").exists():
                old = inspect(prev,lang,name,k)
                assert all(row[f]==v for f,v in old.items() if f!="seconds")
                repeated += 1
    subset = [r for r in rows if r["language"]==lang and r["edit"] in mutants]
    assert len({r["sha"] for r in subset})==len(mutants)
    kills = {k:{r["edit"] for r in subset if r["arm"]==k and r["outcome"]=="killed"} for k in "URSD"}
    stats[lang] = dict(repeated_arms=repeated,n=len(mutants),
        arms={k:dict(kills=len(a),union_with_U=len(a|kills["U"]),extra=sorted(a-kills["U"]),
            median_s=median(r["seconds"] for r in subset if r["arm"]==k)) for k,a in kills.items()},
        U_only=sorted(kills["U"]-kills["D"]),D_vs_R=sorted(kills["D"]^kills["R"]),
        D_only_vs_S=sorted(kills["D"]-kills["S"]),survived=sorted(set(mutants)-kills["U"]-kills["D"]))
with open("runs.csv","w") as f:
    w = csv.DictWriter(f,fieldnames=list(rows[0]),lineterminator="\n")
    w.writeheader()
    w.writerows(rows)
Path("summary.json").write_text(json.dumps(stats,indent=2)+"\n")

if (work/"depth").is_dir():
    for lang in stats:
        for name in ["base","cap_two","restore"]:
            folder = work/"depth"/lang/name
            doc = json.loads((folder/"cli.json").read_text())
            result = json.loads((folder/"result.json").read_text())
            tag = json.loads((work/"final"/lang/name/"result.json").read_text())["tag"]
            hits = (folder/"hits").read_text().splitlines()
            assert len(hits)==3 and all(x.split()[0]==tag for x in hits)
            if name=="cap_two":
                assert result["code"]!=0 and doc["status"]=="CONFORMANCE_VIOLATED"
                assert doc["violation"]["step"]==3 and doc["violation"]["reason_code"]=="EFFECT_MISMATCH"
            else:
                assert result["code"]==0 and doc["status"]=="CONFORMS"
    print("depth OK")
