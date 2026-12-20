"""Generate tests before enumerating any results."""
import json
import sys
import subprocess
from pathlib import Path

here = Path(__file__).resolve().parent
sys.path.insert(0, str(here.parent))
import cohort

for key, methods in {
    "tinydb": {"Table": "insert insert_multiple update_multiple get contains count all __len__".split()},
    "cachetools": {"FIFOCache": "__setitem__ __delitem__ popitem".split()},
}.items():
    folder, file, previous = cohort.projects[key]
    assert all(not set(names).intersection(previous.get(cls, [])) for cls,names in methods.items())
    cohort.projects[key] = (folder, file, methods)

if __name__ == "__main__":
    for name, model, obs, req in [
        ("S","batch","state","batch"), ("F","batch","batch","batch"),
        ("B","fifo","fifo","basic"), ("H","fifo","fifo","fifo")
    ]:
        data = subprocess.check_output([sys.executable,"-B",here.parents[3]/"scripts/dsfl_plan.py",
            "generate","--domain","protocol","--req",req+".txt",model+".dsl",obs+".toml"])
        Path(name+".json").write_bytes(data)
        Path(name+"-suite.json").write_text(json.dumps(dict(domain="protocol",spec=model+".dsl",
            obs=obs+".toml",plan=name+".json",whole_plan=True,check_properties=True),indent=2)+"\n")
    new = cohort.build(Path(sys.argv[1]))
    old = json.loads((here.parent/"cohort.json").read_bytes())
    for key, group in new.items():
        assert old[key]["source"] == group["source"]
        assert not {e["sha"] for e in group["edits"]}.intersection(e["sha"] for e in old[key]["edits"])
        for e in group["edits"]:
            e["id"] = "v"+e["id"]
        print(key,len(group["edits"]))
    Path("edits.json").write_text(json.dumps(new,indent=2)+"\n")
