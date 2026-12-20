"""Check supplemental observations saved alongside the primary logs."""
import json, sys
from pathlib import Path

root=Path(sys.argv[1])
def check(folder,name,step=None):
    data=json.loads((folder/(name+".json")).read_bytes())
    assert data["status"]==("CONFORMANCE_VIOLATED" if step else "CONFORMS")
    if step:
        v=data["violation"]
        assert v["reason_code"]=="EFFECT_MISMATCH" and v["step"]==step
    hits=(folder/(name+".hits")).read_text().splitlines()
    assert len([h for h in hits if h.startswith("loaded ")]) >= (1 if folder.name=="search" else 2)
    return hits[0].split()[2]

assert "203 passed" in (root/"old.log").read_text()
for m in ["base","t19","t22","t31","restore"]:
    folder=root/"post"/m
    change=m.startswith("t")
    check(folder,"D",2 if change else None)
    assert ("1 failed, 1 passed" if change else "2 passed") in (folder/"direct").read_text()
    if change:
        for arm in ["D","direct"]:
            assert "hit " in (folder/(arm+".hits")).read_text()
for m in ["old","fixed","fixed_again"]:
    folder=root/"post"/m
    digest=check(folder,"D",3 if m=="old" else None)
    assert digest==check(folder,"CRUD") and digest in (folder/"regression.hits").read_text()
    assert ("assert 1 == 2" if m=="old" else "1 passed") in (folder/"regression").read_text()
    if m=="old":
        assert digest in (root/"old.hits").read_text()
folder=root/"search"
assert check(folder,"base")==check(folder,"restore")!=check(folder,"c28",4)
a,b=[(folder/x).read_text().splitlines() for x in "AB"]
assert len(a)==len(b)==2800 and a[:399]==b[:399]
for file,n in [(folder/"min.json",4),(root/"min.json",3)]:
    assert len(json.loads(file.read_bytes())["cases"][0]["steps"])==n
print("Supplemental checks passed")
