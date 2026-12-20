"""Replay each frozen scenario on a fresh synchronous emitter."""
import json
from pathlib import Path
import sys

from pymitter import EventEmitter

if not Path(sys.modules["pymitter"].__file__).resolve().is_relative_to(Path.cwd()):
    raise ValueError("unexpected source")


class Interrupt(Exception):
    pass


def observe(life, op, phase):
    emitter = EventEmitter()
    log, counts, inserted = [], [], []
    marker = Interrupt()

    def listener(tag):
        log.append("+"+tag)
        if phase == "during" and tag == "outer":
            insert()
        log.append("-"+tag)

    def insert():
        inserted.append(op)
        if op == "repeat":
            emitter.emit("job", "nested")
        elif op == "cancel":
            emitter.off("job", listener)
        elif op == "replace":
            emitter.off("job", listener)
            emitter.on("job", listener)
        elif op == "clear_all":
            emitter.off_all()
        elif op == "interrupt":
            log.append("!outer")
            raise marker
        else:
            raise ValueError(op)

    if life == "once":
        emitter.once("job", listener)
    else:
        emitter.on("job", listener, ttl={"twice":2, "persistent":-1}[life])
    if phase == "before":
        insert()
    interrupted = False
    try:
        emitter.emit("job", "outer")
    except Interrupt as exc:
        if exc is not marker:
            raise
        interrupted = True
    if phase == "after":
        insert()
    counts.append(len(emitter.listeners("job")))
    for tag in ("probe1", "probe2"):
        emitter.emit("job", tag)
        counts.append(len(emitter.listeners("job")))
    if inserted != [op]:
        raise ValueError("insertion was not executed exactly once")
    return dict(log=log, registered=counts, interrupted=interrupted)


if __name__ == "__main__":
    cases = json.loads(Path(__file__).with_name("plan.json").read_bytes())["cases"]
    deviations = {}
    for key, case in cases.items():
        try:
            observed = observe(*case["inputs"])
        except Exception as exc:
            deviations[key] = dict(execution_error=type(exc).__name__)
            continue
        if observed != case["expected"]:
            deviations[key] = observed
    print(json.dumps(deviations))
