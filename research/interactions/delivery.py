"""Separate transfer experiment using the existing service and its fault switches."""
from itertools import combinations
import json
from pathlib import Path
import runpy
import tempfile
from time import perf_counter_ns

HERE = Path(__file__).resolve().parent
Service = runpy.run_path(str(HERE.parent/"execution-conditions/service.py"))["Service"]
FAULTS = ("ok", "late", "lost", "duplicate")
ORIGINAL = {"before": 0, "after": 0, "redelivery": 9}


def triggers(reloaded, present, time):
    return tuple(name for name, on in (("reload", reloaded), ("duplicate", present), ("deadline", time >= 10))
                 if on)


def candidates():
    for kind, base in ORIGINAL.items():
        for t in sorted({base, 9, 10, 11}):
            yield kind, t, triggers(kind != "redelivery", kind != "before", t)


def select(arm):
    times = {}
    for kind, base in ORIGINAL.items():
        choices = [(len(list(combinations(flags, 2))), -t) for k, t, flags in candidates() if k == kind]
        times[kind] = dict(existing=base, single=9, pairs=-max(choices)[1])[arm]
    return [("first", t) for t in (9, 10, 11)] + list(times.items())


class Ledger:
    """Observe actual file writes including overwrites with identical content."""
    def __init__(self, path):
        self.path = path
        self.writes = []

    def exists(self):
        return self.path.exists()

    def read_bytes(self):
        return self.path.read_bytes()

    def write_text(self, text):
        size = self.path.write_text(text)
        self.writes.append(json.loads(self.read_bytes()))
        return size


def replay(kind, time, fault, path):
    file = Ledger(path)
    service = Service(file, fault)
    trace, failures = [], []
    expected = []

    def observe(reply):
        disk = json.loads(file.read_bytes()) if file.exists() else []
        trace.append([reply, service.ledger.copy(), disk, len(file.writes)])
        if disk != expected or service.ledger != expected:
            failures.append("ledger")

    def deliver(key, t, replies, write=False, interrupt=None):
        service.now = t
        before = len(file.writes)
        reply = service.deliver(key, interrupt)
        if reply not in replies:
            failures.append("reply")
        if write:
            expected.append(key)
        if len(file.writes) - before != int(write):
            failures.append("writes")
        observe(reply)

    restart = kind in ("before", "after")
    if restart:
        deliver("A", 0, {"interrupted"}, kind == "after", kind)
        if service.injected != [kind]:
            raise RuntimeError("interruption did not fire")
        service.reload()
        observe("reload")
    elif kind == "redelivery":
        deliver("B", 1, {"committed"}, True)
        deliver("A", 3, {"committed"}, True)
    key = "B" if kind == "redelivery" else "A"
    actual = triggers(restart, key in service.ledger, time)
    intended = triggers(restart, key in expected, time)
    replies = {"expired"} if time >= 10 else {"committed"}
    if key in expected:
        replies = {"duplicate", "expired"} if time >= 10 else {"duplicate"}
    deliver(key, time, replies, replies == {"committed"})
    return dict(scenario=[kind, time], observed=actual, intended=intended, trace=trace,
                attempts=service.attempts, failures=failures, allowed=sorted(replies))


def evaluate():
    results = {}
    for arm in ("existing", "single", "pairs"):
        plan = select(arm)
        trials = {}
        begin = perf_counter_ns()
        for fault in FAULTS:
            for _ in range(2):
                with tempfile.TemporaryDirectory() as tmp:
                    rows = [replay(kind, time, fault, Path(tmp)/str(i)) for i, (kind, time) in enumerate(plan)]
                if rows != trials.setdefault(fault, rows):
                    raise RuntimeError("unstable observations")
                if len(rows) != 6 or sum(r["attempts"] for r in rows) != 10:
                    raise RuntimeError("unequal budget")
        elapsed = perf_counter_ns() - begin
        results[arm] = dict(plan=plan, elapsed_ns=elapsed, trials=trials,
                            reached=sum(r["observed"] == r["intended"] for rows in trials.values() for r in rows),
                            pair_histories=sum(len(r["observed"]) >= 2 for r in trials["ok"]),
                            review=[r["scenario"] for r in trials["ok"] if len(r["allowed"]) > 1],
                            false_alarms=sum(bool(r["failures"]) for r in trials["ok"]),
                            detected=[f for f in FAULTS[1:] if any(r["failures"] for r in trials[f])])
    return results


if __name__ == "__main__":
    print(json.dumps(evaluate()))
