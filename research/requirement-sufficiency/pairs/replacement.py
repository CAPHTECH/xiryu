"""Open-history follow-up only. Contrast registration before and during an emission."""
import json
from pathlib import Path
import sys
import tempfile

from score import git, unpack, execute


def observe():
    from pyee.base import EventEmitter
    if not Path(sys.modules["pyee.base"].__file__).resolve().is_relative_to(Path.cwd()):
        raise ValueError("wrong snapshot")
    rows = {}
    for timing in ("before", "during"):
        for method in ("once", "on"):
            emitter = EventEmitter()
            calls = []

            def handle(index):
                calls.append(index)

            def replace(index):
                emitter.remove_listener("job", handle)
                getattr(emitter, method)("job", handle)

            if timing == "during":
                emitter.once("job", replace)
            emitter.once("job", handle)
            if timing == "before":
                replace(0)
            effects = []
            for n in (1, 2, 3):
                delivered = emitter.emit("job", n)
                effects.append([delivered, calls.copy(), len(emitter.listeners("job"))])
            rows[timing+"_"+method] = effects
    return rows


def replay(repo):
    results = {}
    for ref in ("345aff3^1", "345aff3"):
        rev = git(repo,"rev-parse",ref).decode().strip()
        with tempfile.TemporaryDirectory() as tmp:
            unpack(repo, rev, tmp, "pyee")
            results[rev] = execute(Path(tmp), str(Path(__file__).resolve()))
            if results[rev] != execute(Path(tmp), str(Path(__file__).resolve())):
                raise ValueError("unstable " + rev)
    return results


if __name__ == "__main__":
    if len(sys.argv) == 1:
        sys.path.insert(0, str(Path.cwd()))
        print(json.dumps(observe()))
    else:
        print(json.dumps(replay(sys.argv[1])))
