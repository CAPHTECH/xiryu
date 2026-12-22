"""Run a JSON array of planned histories against the supplied diskcache."""
import json
import sys
from tempfile import TemporaryDirectory
from unittest.mock import patch

from diskcache import Cache

START = 1_700_000_000.0


class Abort(Exception):
    pass


def probe(path):
    seed, begin, operation, end = path
    original = {"seed_large": "x" * 65536, "seed_small": "x"}[seed]
    if begin != "begin_and_mark" or end not in ("abort", "commit"):
        raise ValueError(path)
    failures = []
    trace = {}

    def show(value):
        if value == original:
            return {"original_length": len(original)}
        return value

    def check(label, actual, expected):
        trace[label] = show(actual)
        if type(actual) is not type(expected) or actual != expected:
            failures.append(label)

    def observe(cache, when, expected, marker):
        value, deadline, tag = cache.get("item", expire_time=True, tag=True)
        check(when + ".value", value, expected[0])
        check(when + ".deadline", deadline, expected[1])
        check(when + ".tag", tag, expected[2])
        check(when + ".marker", cache.get("marker"), marker)

    old = (original, START + 10, "old")
    absent = (None, None, None)
    changed = ("new", START + 20, "updated") if operation == "replace" else absent
    with TemporaryDirectory() as folder, patch("diskcache.core.time.time", return_value=START) as now:
        with Cache(folder) as cache:
            check("seed", cache.set("item", original, expire=10, tag="old"), True)
            observe(cache, "before", old, None)
            try:
                with cache.transact():
                    check("mark", cache.set("marker", 1), True)
                    actions = {
                        "replace": (lambda: cache.set("item", "new", expire=20, tag="updated"), True),
                        "delete": (lambda: cache.delete("item"), True),
                        "pop": (lambda: cache.pop("item"), original),
                        "evict": (lambda: cache.evict("old"), 1),
                    }
                    mutate, result = actions[operation]
                    check("mutation", mutate(), result)
                    observe(cache, "during", changed, 1)
                    if end == "abort":
                        raise Abort
            except Abort:
                trace["end"] = "abort"
            else:
                trace["end"] = "commit"
            if trace["end"] != end:
                failures.append("end")
        expected, marker = (old, None) if end == "abort" else (changed, 1)
        with Cache(folder) as reopened:
            observe(reopened, "reopened", expected, marker)
            now.return_value = START + 11
            observe(reopened, "later", absent if end == "abort" else changed, marker)
    return {"failures": failures, "trace": trace}


if __name__ == "__main__":
    print(json.dumps([probe(path) for path in json.load(sys.stdin)]))
