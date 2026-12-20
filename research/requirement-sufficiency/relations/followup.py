"""Post-opening controls. Keep separate from the frozen score."""
import json
from pathlib import Path
import sys
import tempfile

from compare import compare, same

HERE = Path(__file__).resolve().parent


def converted():
    from multidict import MultiDict, CIMultiDict
    if not MultiDict.__module__.endswith("_py"):
        raise ValueError("wrong backend")
    failures = {}
    for i, case in enumerate(json.loads((HERE / "plan.json").read_bytes())):
        target, source = MultiDict, CIMultiDict
        if case["mode"] == "insensitive":
            target, source = source, target
        obj = target()
        obj.extend(source([tuple(x) for x in case["items"]]))
        absent = object()
        first = obj.get("a", absent)
        actual = [len(obj), "a" in obj, len(obj.getall("a", [])),
                  [] if first is absent else [first], list(obj.items())]
        expected = [case["size"], case["hits"] > 0, case["hits"], case["first"], case["items"]]
        if not same(actual, expected):
            failures[str(i)] = actual
    return failures


def cacheout():
    folder = HERE.parent / "adaptive"
    data = json.loads((folder / "alternate.json").read_bytes())
    changes = json.loads((folder / "results.json").read_bytes())["changes"]
    rules = [["read", key, "in_" + key, "has_" + key, "membership"] for key in "ab"]
    rules.append(["read", "bulk", "many", "present", "non-null writes only"])

    def observe(row, endpoint):
        if endpoint == "many":
            if "error" in row["many"]:
                raise RuntimeError(row["many"]["error"])
            return sorted(k for k, v in row["many"].items() if v is not None)
        if endpoint == "present":
            return [k for k in "ab" if row["has_" + k]]
        return row[endpoint]

    groups = []
    for group in data["observations"]:
        diff = {}
        for name, rows in group.items():
            for i, row in enumerate(rows):
                result = compare(rules, "", lambda endpoint: observe(row, endpoint))
                if result:
                    diff[f"{name}/{i}"] = result
        groups.append(diff)
    ids = data["revisions"]
    return {r[:7]: [groups[ids[p]], groups[ids[r]]] for p, r, *_ in changes if groups[ids[p]] != groups[ids[r]]}


def ablation(repo):
    from score import execute, unpack
    changes = json.loads((HERE / "results.json").read_bytes())["changes"]
    out = {}
    for parent, rev, before, after in changes:
        if before[0] == after[0]:
            continue
        for ref in (parent, rev):
            with tempfile.TemporaryDirectory() as tmp:
                folder = Path(tmp)
                unpack(repo, ref, folder, "multidict")
                args = (folder, str(HERE / "followup.py"), "--converted")
                result = execute(*args)
                if result != execute(*args):
                    raise ValueError(ref)
                out[ref] = list(result)
    return out


def releases(repo):
    from score import execute, git, unpack
    out = {}
    for tag in ("v6.3.0", "v6.3.1"):
        ref = git(repo, "rev-parse", tag + "^{commit}").decode().strip()
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            unpack(repo, ref, folder, "multidict")
            args = (folder, str(HERE / "trial.py"))
            result = execute(*args)
            if result != execute(*args):
                raise ValueError(ref)
            out[tag] = dict(commit=ref, cases=list(result))
    return out


if __name__ == "__main__":
    if sys.argv[1] == "--converted":
        print(json.dumps(converted()))
    else:
        print(json.dumps(dict(cacheout=cacheout(), converted=ablation(sys.argv[1]),
                              releases=releases(sys.argv[1])), indent=2))
