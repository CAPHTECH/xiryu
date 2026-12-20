"""Post-opening effect of stale registrations on a subsequent subscription."""
import json
from pathlib import Path
import sys
import tempfile


def observe(mode):
    import pymitter
    if not Path(pymitter.__file__).resolve().is_relative_to(Path.cwd()):
        raise ValueError("wrong snapshot")
    emitter = pymitter.EventEmitter(max_listeners=1)
    calls = []

    def original(value):
        calls.append(value)
        if mode == "nested" and value == 1:
            emitter.emit("job", 2)

    def replacement(value):
        calls.append(value)

    emitter.on("job", original, ttl=2)
    emitter.emit("job", 1)
    if mode == "sequential":
        emitter.emit("job", 2)
    count = len(emitter.listeners("job"))
    destination = "other" if mode == "other_event" else "job"
    result = emitter.on(destination, replacement)
    emitter.emit(destination, 3)
    return dict(before=count, returned_function=result is replacement,
                installed=replacement in emitter.listeners(destination), calls=calls)


if __name__ == "__main__":
    if len(sys.argv) == 1:
        print(json.dumps({mode:observe(mode) for mode in ("sequential", "nested", "other_event")}))
    else:
        from score import BASE, END, TREES, execute, unpack
        records = {}
        for rev in (BASE,END):
            with tempfile.TemporaryDirectory() as tmp:
                for tree in TREES:
                    unpack(sys.argv[1],rev,tmp,tree)
                records[rev] = execute(Path(tmp), str(Path(__file__).resolve()))
                if records[rev] != execute(Path(tmp), str(Path(__file__).resolve())):
                    raise ValueError(rev)
        print(json.dumps(records, indent=2))
