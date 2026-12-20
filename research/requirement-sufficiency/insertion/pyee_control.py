"""Complete the prior known replacement control with a post-dispatch registration."""
import json
from pathlib import Path
import sys
import tempfile

from score import execute, unpack

HERE = Path(__file__).resolve().parent


def after():
    from pyee.base import EventEmitter
    if not Path(sys.modules["pyee.base"].__file__).resolve().is_relative_to(Path.cwd()):
        raise ValueError("wrong source")
    rows = {}
    for method in ("once","on"):
        emitter = EventEmitter()
        calls = []

        def receive(value):
            calls.append(value)

        emitter.once("job", receive)
        effects = []
        for i in (1,2,3):
            delivered = emitter.emit("job", i)
            effects.append([delivered, calls.copy(), len(emitter.listeners("job"))])
            if i == 1:
                if emitter.listeners("job"):
                    raise ValueError("original listener not consumed")
                getattr(emitter, method)("job", receive)
        rows["after_"+method] = effects
    return rows


if __name__ == "__main__":
    if len(sys.argv) == 1:
        print(json.dumps(after()))
    else:
        rows = json.loads((HERE.parent/"pairs/replacement.json").read_bytes())
        for rev, row in rows.items():
            with tempfile.TemporaryDirectory() as tmp:
                unpack(sys.argv[1],rev,tmp,"pyee")
                result = execute(Path(tmp), str(Path(__file__).resolve()))
                if result != execute(Path(tmp), str(Path(__file__).resolve())):
                    raise ValueError("inconsistent results")
                row.update(result)
        print(json.dumps(rows))
