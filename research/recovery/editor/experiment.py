"""M29 development controls. Run with Python 3.11+ after a release build."""
import hashlib
import itertools
import json
from pathlib import Path
import platform
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
import time

HERE = Path(__file__).resolve().parent
CLI = HERE.parents[2] / "xiryu-forge-rs/target/release/xiryu"
SOURCE = (HERE / "editor.py").read_text(encoding="utf8")
VERSION = " or self.requests[token] != self.version"
WRITE = 'self.events.append(("write", text))'
EDITS = {
    "M1": (VERSION, ""),
    "M2": (WRITE, "pass"),
    "M3": ("token != self.active", "True"),
    "M4": ("if self.active is None:", "if True:"),
    "M5": ("token != self.active", "self.active is None"),
    "M6": ("self.version += 1", "self.version += 0"),
    "M7": (VERSION + ":", VERSION + ':\n            ' + WRITE),
    "M8": ("or self.version:", "or self.version > 1:"),
    "M9": ("self.display = text", 'self.display = "old"'),
}
ALT = ("self.version += 1", "self.version = 1")
BASE = ["sf", "suf", "scf"]
EXTRA = ["ssfg", "susgf", "ssgf"]
# Cases and independent switches for extra paths, effects, and the freshness obligation.
ARMS = {"D0": (False, False, False), "inputs": (True, False, False),
        "effects": (False, True, False), "rule": (False, False, True),
        "D1": (True, True, True)}
NAMES = dict(s="job.start", c="job.cancel", u="dict.update", f="job.finish")


def digest(text):
    return hashlib.sha256(text.encode()).hexdigest()


def revision(edit):
    if edit is None:
        return SOURCE
    old, new = edit
    assert SOURCE.count(old) == 1, old
    return SOURCE.replace(old, new)


def graph(name):
    with TemporaryDirectory() as root:
        for file in HERE.glob("*.xry"):
            shutil.copy(file, root)
        # Inspect the original transition relation regardless of the cross-rule.
        spec = (HERE / name).read_text().split("[forbid]")[0]
        manifest = Path(root) / "relation.toml"
        manifest.write_text(spec)
        result = json.loads(subprocess.check_output(
            [CLI, "compose", "--json", "--graph", manifest], timeout=30))
    assert result["result"] == "SAFE"
    return result["model"]["graph"]


def reference(model, seq):
    """Use exported transitions. A replacement request starts a fresh local epoch."""
    initial, = model["initial"]
    state = initial
    current = -1
    shown, events = None, []
    updated = False
    output = []
    for op in seq:
        if op == "s":
            current += 1
            state = initial
        action = NAMES["f" if op == "g" else op]
        obsolete = op in "fg" and current != int(op == "g")
        destinations = [edge["to"] for edge in model["edges"]
                        if state == edge["from"] and action in edge["actions"] and not obsolete]
        if destinations:
            state, = destinations
            updated |= op == "u"
            if op in "fg":
                shown = "new" if op == "g" else "old"
                events.extend([("write", shown), ("display", shown)])
        output.append((bool(destinations), state["job.pending"], shown, updated, tuple(events)))
    return output


def run(cls, seq, payload="old"):
    service = cls()
    trace = []
    for op in seq:
        if op in "fg":
            ok = service.finish(0, payload) if op == "f" else service.finish(1, "new")
        else:
            ok = {"s": service.start, "u": service.update, "c": service.cancel}[op]()
        trace.append((ok, service.active is not None, service.display, bool(service.version), tuple(service.events)))
    return trace


def history(cls, left, right, payload="old"):
    # Review a fixed suffix and one later operation, not the whole unequal prefixes.
    def suffix(prefix, text):
        return [(ok, pending, display, events) for ok, pending, display, _, events
                in run(cls, prefix + "fc", text)[-2:]]
    a, b = suffix(left, "old"), suffix(right, payload)
    assert b == suffix(right, payload) and a == suffix(left, "old")
    return [a, b]


def history_study(classes):
    start = time.perf_counter_ns()
    fixed = classes["fixed"]
    pairs = list(itertools.combinations(["s", "su", "suu", "suuu"], 2))
    differences = []
    for pair in pairs:
        left, right = history(fixed, *pair)
        if left != right:
            differences.append(pair)
    # Search subsequences of the noisy witness, preserving pending and the suffix.
    candidates = [("s", "s" + "u" * n) for n in range(4)]
    minimal = next(p for p in candidates if p in differences)
    assert minimal == ("s", "su")
    controls = {"different": history(fixed, *minimal), "same": history(classes["M1"], *minimal),
                "both_wrong": history(classes["M2"], "s", "cs"),
                "environment": history(fixed, "s", "s", "other")}
    assert controls["same"][0] == controls["same"][1]
    assert controls["both_wrong"][0] == controls["both_wrong"][1]
    assert controls["both_wrong"][0][0][-1] == (("display", "old"),)
    assert controls["environment"][0] != controls["environment"][1]
    metrics = {}
    for feature in ("pending", "pending_version"):
        t = time.perf_counter_ns()
        keys = {}
        for prefix in ["s", "su", "suu", "suuu"]:
            obj = fixed()
            obj.start()
            for _ in prefix[1:]:
                obj.update()
            keys[prefix] = (obj.active is not None, feature == "pending_version" and obj.version)
        separated = {pair for pair in pairs if keys[pair[0]] != keys[pair[1]]}
        metrics[feature] = dict(states=len(set(keys.values())), separated=len(separated),
                                missed=len(set(differences)-separated), ns=time.perf_counter_ns()-t)
    assert [v["missed"] for v in metrics.values()] == [3, 0]
    return dict(pairs=len(pairs), differences=differences, shortest=minimal, controls=controls,
                metrics=metrics, elapsed_ns=time.perf_counter_ns()-start)


def score(ids, alerts):
    def rate(items):
        return dict(ids=sorted(items), count=len(items), n=len(ids),
                    fraction=len(items)/len(ids) if ids else None)
    groups = {arm: hits & ids for arm, hits in alerts.items()}
    for arm in ("D0", "D1"):
        groups["U+"+arm] = groups["U"] | groups[arm]
    old, new = groups["U+D0"], groups["U+D1"]
    return dict(scores={k: rate(v) for k, v in groups.items()}, gained=sorted(new-old),
                lost=sorted(old-new), additional=sorted(groups["D1"]-groups["U"]))


def calibration():
    sample = dict(U={1}, D0={1, 2}, D1={1, 3, 4})
    try:
        compile("def broken(", "invalid", "exec")
    except SyntaxError:
        valid = {1, 2, 3}  # 4 is invalid.
    else:
        raise AssertionError
    result = score(valid, sample)
    assert result["gained"] == [3] and result["lost"] == [2]
    assert result["scores"]["U+D1"]["count"] == 2
    assert not score({1}, sample)["additional"]
    assert score(set(), sample)["scores"]["U"]["fraction"] is None


def main():
    calibration()
    started = time.perf_counter_ns()
    old, fresh = graph("original.toml"), graph("accepted.toml")
    paths = BASE + EXTRA
    accepted = {seq: reference(fresh, seq) for seq in paths}
    original = {seq: reference(old, seq) for seq in paths}
    assert [seq for seq in paths if original[seq] != accepted[seq]] == ["suf"]
    versions = {"fixed": None, "alternate": ALT, **EDITS, "restored": None}
    classes, evidence, costs = {}, {}, {}
    for name, edit in versions.items():
        source = revision(edit)
        # M7 inserts a write under an existing guard. Executing the guard
        # alone does not establish that the write ran.
        line = None
        if edit:
            line = SOURCE[:SOURCE.index(edit[0])].count("\n") + 1 + edit[1].count("\n")
        filename = name + "/editor.py"
        namespace = {}
        exec(compile(source, filename, "exec"), namespace)
        cls = classes[name] = namespace["Editor"]
        reached_by = []

        def record(frame, event, arg):
            if event == "line" and frame.f_code.co_filename == filename and frame.f_lineno == line:
                reached_by.append(seq)
            return record

        traces = {}
        previous = sys.gettrace()
        sys.settrace(record)
        try:
            for seq in paths:
                traces[seq] = run(cls, seq)
        finally:
            sys.settrace(previous)
        failures = {}
        for arm in ("U", "exact", *ARMS):
            before = time.perf_counter_ns()
            extra, effects, rule = ARMS.get(arm, (False, False, False))
            cases = ["sf"] if arm == "U" else paths if extra else BASE
            failed = []
            for seq in cases:
                actual = run(cls, seq)
                assert actual == traces[seq]
                if arm == "U":
                    passed = actual[-1][2] == "old"
                else:
                    def project(trace):
                        return [step[:5 if effects else 4] for step in trace]

                    allowed = [original[seq]] if arm == "exact" else [accepted[seq]]
                    if not rule and arm != "exact":
                        allowed.append(original[seq])
                    passed = any(project(actual) == project(ref) for ref in allowed)
                if not passed:
                    failed.append(seq)
            costs[arm] = costs.get(arm, 0) + time.perf_counter_ns()-before
            failures[arm] = failed
        evidence[name] = dict(sha256=digest(source), line=line, reached=bool(reached_by) if edit else None,
                              reached_by=list(dict.fromkeys(reached_by)),
                              failures=failures)
    assert evidence["fixed"] == evidence["restored"]
    assert all(evidence[name]["reached"] for name in EDITS)
    alerts = {arm: {k for k, v in evidence.items() if v["failures"][arm]} for arm in costs}
    negative = {"fixed", "alternate"}
    alarms = {arm: sorted(hits & negative) for arm, hits in alerts.items()}
    assert alarms.pop("exact") == sorted(negative) and not any(alarms.values())
    del alerts["exact"]
    result = score(set(EDITS), alerts)
    assert result["scores"]["D1"]["ids"] == sorted(set(EDITS)-{"M8"})
    assert result["lost"] == [] and alerts["rule"]-alerts["D0"] == {"M1"}
    # Preserve the exploratory comparison before observing the dictionary change.
    coarse = {}
    for label, refs in (("D0", [accepted, original]), ("rule", [accepted])):
        coarse[label] = []
        for key in EDITS:
            for seq in BASE:
                actual = [s[:3] for s in run(classes[key], seq)]
                if not any(actual == [s[:3] for s in ref[seq]] for ref in refs):
                    coarse[label].append(key)
                    break
    result.update(before_version_observation=coarse, seed=7, python=sys.version.split()[0], platform=platform.system(),
                  alarms_per_two=alarms, evidence=evidence, history=history_study(classes),
                  arm_ns=costs, elapsed_ns=time.perf_counter_ns()-started)
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    if not __debug__:
        raise RuntimeError("evidence checks require Python assertions; disable -O")
    main()
