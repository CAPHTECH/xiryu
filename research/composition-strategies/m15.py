"""Run M15-PROTOCOL.md on Linux. Pass the old release binary as --baseline PATH."""

import argparse
from copy import deepcopy
import csv
import hashlib
import json
import os
from pathlib import Path
import sys
import tempfile
import time

from check import CLI, FULL
from m14 import stages


def candidates(cold, models):
    yield "identical", cold, "MATCH"
    withdrawn = deepcopy(cold)
    del withdrawn["forbid"]["paid_without_stock_0"]
    yield "drop_forbid", withdrawn, "CHANGED"
    added = deepcopy(cold)
    added["forbid"]["paid_0"] = {"p0.paid": True}
    yield "add_forbid", added, "CHANGED"
    reduced = deepcopy(cold)
    reduced["require"].remove("p0.refund")
    yield "drop_require", reduced, "CHANGED"
    for name in ("local", "broad", "violation"):
        yield name, models[name], "CHANGED" if name == "violation" else "MATCH"


def run(cli, args, timed):
    command = [cli, "compose", *args]
    with tempfile.TemporaryFile() as out, tempfile.TemporaryFile() as err:
        redirect = [(os.POSIX_SPAWN_DUP2, out.fileno(), 1),
                    (os.POSIX_SPAWN_DUP2, err.fileno(), 2)]
        if timed:
            start = time.perf_counter_ns()
        pid = os.posix_spawn(cli, command, os.environ, file_actions=redirect)
        _, status, usage = os.wait4(pid, 0)
        elapsed = time.perf_counter_ns() - start if timed else None
        out.seek(0)
        err.seek(0)
        return (os.waitstatus_to_exitcode(status), out.read(), err.read()), elapsed, usage.ru_maxrss


def verify(case, expected, as_json, output):
    code = {"MATCH": 0, "CHANGED": 1, "ERROR": 2, "INCOMPLETE": 3}[expected]
    actual, out, err = output
    assert actual == code, (case, actual, err)
    if code == 2:
        assert not out and b"ERROR" in err
    elif not as_json:
        assert f"[xiryu] Result: {expected}".encode() in out.splitlines()
    else:
        doc = json.loads(out)
        assert (doc["schema"], doc["result"], doc["exit_code"]) == (FULL, expected, code)
        if case in ("add_forbid", "violation"):
            assert not doc["old"]["violations"]
            lost = {"paid_without_stock_0"} if case == "violation" else set()
            assert set(doc["model"]["violations"]) == (lost or {"paid_0"})
            assert set(doc["delta"]["regressions"]["violations"]) == lost


def compare(binaries, paths, case, expected, flags=(), writer=None, pairs=None):
    for as_json in (True, False):
        timed = as_json and writer is not None
        args = (["--json"] if as_json else []) + [*flags, *paths]
        first = None
        for rep in range(1, 4 if timed else 2):
            for version, cli in binaries if rep % 2 else reversed(binaries):
                output, elapsed, rss = run(cli, args, timed)
                assert not (paths[0].parent / ".xiryu-cache").exists()
                if first is None:
                    verify(case, expected, as_json, output)
                    first = output
                assert output == first, (pairs, case, rep, version, args)
                if timed:
                    code, out, _ = output
                    writer.writerow((pairs, case, rep, version, expected, code,
                                     elapsed, rss, hashlib.sha256(out).hexdigest()))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--baseline", required=True, type=Path)
    args = parser.parse_args()
    if not sys.platform.startswith("linux") or not __debug__:
        parser.error("use Linux Python without -O (checks require assertions)")
    binaries = [("before", str(args.baseline.resolve())), ("after", CLI)]
    writer = csv.writer(sys.stdout, lineterminator="\n")
    writer.writerow(("pairs", "case", "rep", "version", "result", "exit_code",
                     "elapsed_ns", "maxrss_kib", "sha256"))
    for pairs in (2, 6):
        # stages mutates a single manifest between yields.
        models = {name: deepcopy(data) for name, data in stages(pairs)}
        cold = models["cold"]
        with tempfile.TemporaryDirectory() as directory:
            old, new = Path(directory) / "old.json", Path(directory) / "model.json"
            old.write_text(json.dumps(cold))
            for case, data, expected in candidates(cold, models):
                new.write_text(json.dumps(data))
                compare(binaries, (old, new), case, expected, writer=writer, pairs=pairs)
            for flag in ("--depth=1", "--max-tuples=1"):
                compare(binaries, (old, new), flag, "INCOMPLETE", (flag,))
            new.write_text(json.dumps({**cold, "require": ["s0.missing"]}))
            compare(binaries, (old, new), "invalid", "ERROR")


if __name__ == "__main__":
    main()
