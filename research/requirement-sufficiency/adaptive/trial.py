"""Fresh objects for telemetry and for each read. No real-time delays."""
from pathlib import Path
import json
import sys

from select_probes import select, assess

HERE = Path(__file__).resolve().parent


def cache(path, field):
    from cacheout import Cache
    now = 100
    service = Cache(maxsize=2, ttl=0, timer=lambda:now)
    for step in path:
        if step == "tick":
            now += 2
        elif step == "flush":
            service.clear()
        else:
            op, key = step.split("_")
            if op == "lease":
                service.set(key,key.upper(),ttl=1)
            elif op == "put":
                service.set(key,key.upper())
            elif op == "drop":
                service.delete(key)
            elif op == "add":
                service.add(key,key.upper())
            else:
                raise ValueError(step)
    if field == "slots":
        return service.size()
    value = service.get(field,default=None)
    if value is None:
        return False
    return True if value == field.upper() else "wrong_value"


def listener(path, field):
    from pymitter import EventEmitter
    service = EventEmitter(max_listeners=1)
    calls = []

    def original(n):
        calls.append(n)
        if n == 1 and "nested" in path:
            service.emit("job",2)

    def replacement(n):
        calls.append(n)

    for step in path:
        if step == "bind":
            service.on("job",original,ttl=2)
        elif step == "sequential":
            service.emit("job",1)
            service.emit("job",2)
        elif step == "nested":
            service.emit("job",1)
        elif step == "subscribe":
            service.on("job",replacement)
        elif step == "notify":
            service.emit("job",3)
        else:
            raise ValueError(step)
    if field == "slots":
        return len(service.listeners("job"))
    if calls[:2] != [1,2]:
        raise ValueError("initial calls not reproduced")
    return calls == [1,2,3]


def read(adapter, path, expected, telemetry):
    try:
        result = dict(effects={field:adapter(path,field) for field in expected})
        if telemetry:
            result["slots"] = adapter(path,"slots")
        return result
    except Exception as exc:
        return dict(error=type(exc).__name__)


def campaign(plan, adapter):
    initial = {k:[read(adapter,path,row["expected"],True) for path in row["paths"]]
               for k,row in plan["seeds"].items()}
    marks = {k:assess(row,initial[k]) for k,row in plan["seeds"].items()}
    selections = {str(seed):select(plan, initial, seed, 4) for seed in (7,19,31)}
    # Only after fixing choices, run the whole pool for comparison.
    failures = {}
    for k,c in plan["candidates"].items():
        paths = plan["seeds"][c["seed"]]["paths"]
        outcomes = [read(adapter,p+c["suffix"],c["expected"],False) for p in paths]
        if outcomes != [dict(effects=c["expected"])]*2:
            failures[k] = outcomes
    return dict(initial=initial, marks=marks, selections=selections, failures=failures)


if __name__ == "__main__":
    domain = sys.argv[1]
    package = {"listener":"pymitter","cache":"cacheout"}[domain]
    plan = json.loads((HERE/"plans.json").read_bytes())[domain]
    doc = campaign(plan, {"listener":listener,"cache":cache}[domain])
    if not Path(sys.modules[package].__file__).resolve().is_relative_to(Path.cwd()):
        raise ValueError("wrong snapshot")
    print(json.dumps(doc))
