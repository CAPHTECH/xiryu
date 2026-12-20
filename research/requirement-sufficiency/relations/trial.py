"""Evaluate each endpoint on fresh data. Keep order and multiplicity."""
from pathlib import Path
import json
import sys

import multidict
from multidict import MultiDict, CIMultiDict, MultiDictProxy, CIMultiDictProxy, istr
from compare import compare

HERE = Path(__file__).resolve().parent
if not Path(multidict.__file__).resolve().is_relative_to(Path.cwd()) or not MultiDict.__module__.endswith("_py"):
    raise RuntimeError("expected snapshot's Python backend")


def observe(case, endpoint):
    folded = case["mode"] == "insensitive"
    cls, proxy = (CIMultiDict,CIMultiDictProxy) if folded else (MultiDict,MultiDictProxy)
    items = [tuple(x) for x in case["items"]]
    if endpoint == "reference":
        return [case["size"], case["hits"] > 0, case["hits"], case["first"], items]
    if endpoint in ("extend","steps","from_other"):
        obj = cls()
        if endpoint == "extend":
            obj.extend(iter(items))
        elif endpoint == "steps":
            for key,value in items:
                obj.add(key,value)
        else:
            obj.extend((MultiDict if folded else CIMultiDict)(items))
        return [list(obj.items()),obj.getall("a",[]),obj.getall("A",[])]

    obj = cls(items)
    absent = object()

    def tagged(value):
        return [] if value is absent else [value]

    if endpoint == "actual":
        return [len(obj), "a" in obj, len(obj.getall("a",[])), tagged(obj.get("a",absent)), list(obj.items())]
    if endpoint == "contains":
        return "a" in obj
    if endpoint == "nonempty":
        return bool(obj.getall("a",[]))
    if endpoint == "get":
        return tagged(obj.get("a",absent))
    if endpoint == "getone":
        return tagged(obj.getone("a",absent))
    if endpoint == "index":
        try:
            return [obj["a"]]
        except KeyError:
            return []
    if endpoint == "first":
        return obj.getall("a",[])[:1]
    if endpoint == "keys":
        return list(obj.keys())
    if endpoint == "iter":
        return list(obj)
    if endpoint == "items":
        return list(obj.items())
    if endpoint == "zipped":
        return list(zip(obj.keys(),obj.values(),strict=True))
    if endpoint == "getall":
        return obj.getall("a",[])
    if endpoint == "filtered":
        return [v for k,v in obj.items() if (k.lower() if folded else k)=="a"]
    if endpoint == "alternate":
        return obj.getall(istr("A"),[])
    if endpoint in ("bulk_set","single_set"):
        if endpoint == "bulk_set":
            obj.update([("a",42)])
        else:
            obj["a"] = 42
        # Relative position of a replaced item is not specified.
        return [obj.getall(k,[]) for k in ("a","A","b")]
    if endpoint in ("pop","popone"):
        value = tagged(getattr(obj,endpoint)("a",absent))
    elif endpoint == "popall":
        value = obj.popall("a",[])
    elif endpoint == "read_delete":
        value = obj.getall("a",[])
        if value:
            del obj["a"]
    elif endpoint == "setdefault":
        value = obj.setdefault("a",42)
    elif endpoint == "conditional_set":
        if "a" not in obj:
            obj["a"] = 42
        value = obj["a"]
    elif endpoint in ("live","fresh"):
        view = proxy(obj)
        obj.add("a",42)
        if endpoint == "fresh":
            view = proxy(obj)
        return [list(view.items()),view.getall("a",[]),len(view)]
    elif endpoint == "source_after_clear":
        obj.copy().clear()
        return list(obj.items())
    else:
        raise ValueError(endpoint)
    return [value,list(obj.items()),obj.getall("a",[])]


rules = json.loads((HERE/"relations.json").read_bytes())
failures = {}
for i,case in enumerate(json.loads((HERE/"plan.json").read_bytes())):
    diff = compare(rules,case["mode"],lambda name: observe(case,name))
    if diff:
        failures[i] = diff
print(json.dumps(failures))
