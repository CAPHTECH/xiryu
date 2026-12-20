"""Run a trusted reset/step/snapshot driver with one extra observation (Python 3.9+)."""
import io
import json
from pathlib import Path
import runpy
import sys

from probe import digest


def main(path, driver):
    rule = json.loads(path.read_bytes())
    sys.path.insert(0, str(driver.parent))
    sys.argv = [str(driver)]
    stream, sys.stdin = sys.stdin, io.StringIO("")
    hooks = runpy.run_path(str(driver), run_name="__main__")
    sys.stdin = stream
    history = []

    def observe():
        raw = hooks["snapshot"]()
        if not rule:
            return raw
        field = rule["field"]
        if field in raw:
            raise ValueError(f"existing driver field: {field}")
        if rule["kind"] == "count":
            return {**raw, field: len(list(hooks["step"].__globals__[rule["watch"]]))}
        value = False
        if rule["kind"] == "parity":
            value = bool(len(list(hooks["step"].__globals__[rule["watch"]])) % 2)
        elif history in rule["paths"]:
            if rule["kind"] == "snapshot":
                value = digest(raw) == rule["equals"]
            else:
                items = list(hooks["step"].__globals__[rule["watch"]])
                if rule["kind"] == "length":
                    value = len(items) >= rule["minimum"]
                else:
                    value = digest(items) == rule["equals"]
        return {**raw, field: value}

    for line in stream:
        request = json.loads(line)
        if request["op"] == "handshake":
            reply = dict(protocol="xiryu-stdio/v1", env=[], parallel=False)
        elif request["op"] == "reset":
            history.clear()
            hooks["reset"]()
            reply = dict(state=observe())
        elif request["op"] == "step":
            action = request["action"]
            outcome, detail = hooks["step"](action)
            if outcome == "applied":
                history.append(action)
            reply = dict(outcome=outcome, state=observe())
            if detail is not None:
                reply["detail"] = detail
        else:
            raise ValueError(request["op"])
        print(json.dumps(reply), flush=True)


if __name__ == "__main__":
    main(Path(sys.argv[1]), Path(sys.argv[2]).resolve())
