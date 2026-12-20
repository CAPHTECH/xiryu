"""Post-opening ablation: vary the read surface instead of extending writes."""
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import json
import sys
import tempfile

HERE = Path(__file__).resolve().parent


def read(path, surface):
    from cacheout import Cache
    now = 100
    cache = Cache(maxsize=2, ttl=0, timer=lambda: now)
    for action in path:
        if action == "tick":
            now += 2
        else:
            op,key = action.split("_")
            if op not in ("lease","put"):
                raise ValueError(action)
            cache.set(key,key.upper(),ttl=1 if op == "lease" else 0)
    if surface == "many":
        try:
            return cache.get_many("*")
        except RuntimeError as exc:
            return {"error":str(exc)}
    key = surface[-1]
    if surface.startswith("in_"):
        return key in cache
    return cache.has(key)


def observe(paths):
    import cacheout
    if not Path(cacheout.__file__).resolve().is_relative_to(Path.cwd()):
        raise ValueError("wrong snapshot")
    return [{surface: read(p,surface) for surface in ("in_a","in_b","has_a","has_b","many")}
            for p in paths]


def experiment(repo):
    from score import execute,unpack
    history = json.loads((HERE/"results.json").read_bytes())
    seeds = json.loads((HERE/"plans.json").read_bytes())["cache"]["seeds"]
    initial = history["trials"][history["outcomes"][history["baseline"]]["trial"]]
    chosen = [k for k,mark in initial["marks"].items() if mark=="excess"]
    paths = [path for k in chosen for path in seeds[k]["paths"]]
    refs = dict.fromkeys(ref for p,r,_,_ in history["changes"] for ref in (p,r))

    def probe(ref):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            for tree in ("src/cacheout","cacheout"):
                unpack(repo,ref,folder,tree)
            args = (folder,str(Path(__file__).resolve()),"--observe",json.dumps(paths))
            rows = execute(*args)
            if rows != execute(*args):
                raise ValueError(ref)
            return {k:rows[i*2:i*2+2] for i,k in enumerate(chosen)}

    unique, ids = [], {}
    with ThreadPoolExecutor(4) as pool:
        for rev, row in zip(refs,pool.map(probe,refs)):
            if row not in unique:
                unique.append(row)
            ids[rev] = unique.index(row)
    return dict(observations=unique,revisions=ids)


if __name__ == "__main__":
    if sys.argv[1] == "--observe":
        print(json.dumps(observe(json.loads(sys.argv[2]))))
    else:
        print(json.dumps(experiment(sys.argv[1]),indent=2))
