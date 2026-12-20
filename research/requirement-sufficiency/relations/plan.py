"""Generate base histories and guard facts independently of the library."""
from itertools import product
import json
from pathlib import Path
import sys
import tempfile

HERE = Path(__file__).resolve().parent
sys.path.insert(0,str(HERE.parent))
from probe import run


def generate():
    model = HERE/"multimap.dsl"
    if run("check",model)["status"] != "VERIFIED":
        raise ValueError("invalid reference")
    keys = {"lower":"a", "upper":"A", "other":"b"}
    paths = [[mode, *word, "observe"] for mode in ("regular","insensitive")
             for size in range(4) for word in product(keys, repeat=size)]
    with tempfile.TemporaryDirectory() as tmp:
        req = Path(tmp)/"base.txt"
        req.write_text("".join(f"capability p{i}: {' -> '.join(path)}\n" for i,path in enumerate(paths)))
        result = run("capability",model,"--req",req)
    if result["status"] != "SATISFIED" or len(result["checks"]) != len(paths):
        raise ValueError("incomplete plan")
    rows = []
    for path, check in zip(paths,result["checks"]):
        witness = check["witness"]
        if [step["action"] for step in witness[1:]] != path:
            raise ValueError("path mismatch")
        state = witness[-1]["state"]
        values = [None, 0, "last"]
        items = [[keys[action],values[i]] for i,action in enumerate(path[1:-1])]
        matches = [v for k,v in items if k=="a" or (path[0]=="insensitive" and k=="A")]
        if (len(items),len(matches),path[0]=="insensitive") != (state["size"],state["hits"],state["folded"]):
            raise ValueError("independent reference disagrees")
        rows.append(dict(mode=path[0], items=items, hits=state["hits"], size=state["size"],
                         first=matches[:1]))
    return rows


if __name__ == "__main__":
    print(json.dumps(generate(),separators=(",",":")))
