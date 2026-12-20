"""Post-opening depth probe. python -B reproduce.py 2 2 inside a pymitter snapshot."""
import json
from pathlib import Path
import sys

from pymitter import EventEmitter


def observe(ttl, depth):
    emitter = EventEmitter()
    calls = []

    def receive(level):
        calls.append(level)
        if level < depth:
            emitter.emit("job", level + 1)

    emitter.on("job", receive, ttl=ttl)
    emitter.emit("job", 0)
    return dict(calls=calls, registered=len(emitter.listeners("job")))


if __name__ == "__main__":
    if len(sys.argv) == 3:
        print(json.dumps(observe(int(sys.argv[1]), int(sys.argv[2]))))
    else:
        if not Path(sys.modules["pymitter"].__file__).resolve().is_relative_to(Path.cwd()):
            raise ValueError("wrong library")
        print(json.dumps({f"{ttl}/{depth}":observe(ttl, depth)
                          for ttl in range(1,5) for depth in range(5)}))
