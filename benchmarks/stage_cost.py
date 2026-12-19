#!/usr/bin/env python3
"""Measure one process tree per declarative BMC trial. See benchmarks/README.md."""
import argparse
import hashlib
import json
import math
import os
from pathlib import Path
import platform
import random
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import tomllib

ROOT = Path(__file__).resolve().parents[1]
KERNEL = ROOT / "xiryu-kernel/target/release/xiryu-kernel"


def generate(size, depth, seed, unsafe):
    # Each action sets exactly one bit. Only the mutual exclusion guard differs.
    indices = list(range(size))
    random.Random(seed).shuffle(indices)
    lines = [f"var x{i}" for i in range(size)]
    lines += ["init " + " and ".join(f"not x{i}" for i in range(size))]
    for i in indices:
        guard = f"not x{1-i}" if i < 2 and not (unsafe and i == 1) else "true"
        lines.append(f"action put{i}: {guard} => next.x{i}")
    return "\n".join(lines + ["forbid x0 and x1", "mode bmc", f"steps {depth}", ""])


def tree_rss(pid):
    """Linux sample including children spawned by non-leader worker threads."""
    pending, seen, pages = [pid], set(), 0
    while pending:
        current = pending.pop()
        if current in seen:
            continue
        seen.add(current)
        base = Path("/proc") / str(current)
        try:
            pages += int((base / "statm").read_text().split()[1])
            for task in (base / "task").iterdir():
                try:
                    pending.extend(map(int, (task / "children").read_text().split()))
                except FileNotFoundError:
                    continue
        except (FileNotFoundError, ProcessLookupError):
            continue
        except OSError:
            return None
    return pages * os.sysconf("SC_PAGE_SIZE") or None


def summarize(events):
    stages = {}
    for line in events.splitlines():
        event = json.loads(line)
        if "begin" in event:
            stage = {"status": "INCOMPLETE", "elapsed_ns": None}
            stages[event["begin"]] = stage
            if event["begin"] in ("tv", "bmc"):
                stage.update(sat_ns=0, proof_ns=0, cnf_bytes=0, drat_bytes=0,
                             sat_calls=0, proof_calls=0, sat_attempts=None, proof_attempts=None)
        elif "failed_depth" in event:
            stage.setdefault("phase_errors", []).append(event)
        elif "attempt" in event:
            # Older workers only emit completions. Never invent zero attempts
            # when the event stream has no attempt accounting.
            if stage["sat_attempts"] is None:
                stage["sat_attempts"] = stage["proof_attempts"] = 0
            stage[event["attempt"] + "_attempts"] += 1
        elif "tool" in event:
            tool = event["tool"]
            # A shallow witness can decide BMC while deeper jobs still finish.
            # Their costs count, so their abnormal exits must remain visible too.
            accepted = (10, 20) if tool == "sat" else (0,)
            if event["exit"] not in accepted:
                stage.setdefault("tool_errors", []).append({"tool": tool, "exit": event["exit"]})
            stage[tool + "_ns"] += event["ns"]
            stage[tool + "_calls"] += 1
            stage["cnf_bytes" if tool == "sat" else "drat_bytes"] += event["bytes"]
        else:
            stage.update(event)
    for stage in stages.values():
        # A cutoff before the first completed call is missing data, not a
        # measurement of a zero-cost invocation.
        for tool, size in (("sat", "cnf_bytes"), ("proof", "drat_bytes")):
            if stage.get(tool + "_calls") == 0:
                stage[tool + "_ns"] = stage[size] = None
    return stages


def classify(stages, expected, code, timeout):
    # Preserve completed verdicts if a later stage hits the deadline.
    for name in ("tv", "bmc", "explore"):
        result = stages.get(name, {})
        if result.get("tool_errors") or result.get("phase_errors"):
            return "ERROR"
        status = result.get("status")
        if status in (None, "INCOMPLETE"):
            return "TIMEOUT" if timeout else "ERROR"
        if name == "tv":
            if status != "PASS":
                return "ERROR"
            continue
        if name == "explore" and status == "LIMIT":
            break
        if status not in ("VERIFIED", "VIOLATION"):
            return "ERROR"
        if (status, result["depth"]) != expected:
            return "MISMATCH"
    if timeout:
        return "TIMEOUT"
    if code:
        return "ERROR"
    return "LIMIT" if stages["explore"]["status"] == "LIMIT" else "OK"


def accounting_error(row):
    """Check completed measurements against the generated family, without time thresholds."""
    size, depth = row["size"], row["depth"]
    tv, bmc, bfs = (row["stages"][name] for name in ("tv", "bmc", "explore"))
    for stage in (tv, bmc):
        for tool in ("sat", "proof"):
            attempts = stage[tool + "_attempts"]
            if attempts is not None and attempts != stage[tool + "_calls"]:
                return f"inconsistent {tool} attempt and completion counts"
    # At horizon zero the native bounded TV skips all transition obligations.
    expected = {"Init", "Assume", "Bad"}
    if depth:
        expected.update(f"Trans(put{i})" for i in range(size))
    obligations = tv.get("obligations", [])
    if (len(obligations) != len(expected)
            or {o["name"] for o in obligations if o["status"] == "UNSAT"} != expected
            or tv["sat_calls"] != len(expected) or tv["proof_calls"] != len(expected)):
        return "inconsistent TV obligations or call counts"

    # One SAT sanity probe precedes queries for depths 0..k. Parallel
    # workers may finish deeper queries after the witness at depth 2.
    bad = row["expected_depth"] is not None
    minimum = 4 if bad else depth + 2
    maximum = minimum if row["options"]["jobs"] == 1 else depth + 2
    if not minimum <= bmc["sat_calls"] <= maximum or bmc["proof_calls"] != (2 if bad else depth + 1):
        return "inconsistent BMC solver or proof counts"

    if bad:
        # BFS finishes layer one before finding the forbidden pair in layer two.
        lower, upper = size + 2, 1 + size + math.comb(size, 2)
    else:
        # Count sets of at most depth bits, excluding sets containing both x0 and x1.
        reachable = sum(math.comb(size, k) for k in range(depth + 1))
        forbidden = sum(math.comb(size - 2, k) for k in range(depth - 1))
        lower = upper = reachable - forbidden
    budget = row["options"]["max_states"]
    if bfs["status"] == "LIMIT":
        return "unexpected BFS cutoff within budget" if upper <= budget else None
    if bfs["states"] is not None and bfs["states"] > budget:
        return "explored state count exceeds the configured budget"
    if bfs["states"] is None or not lower <= bfs["states"] <= upper:
        return f"expected {lower}..{upper} explored states, got {bfs['states']}"
    return None


def trial(worker, source, env, timeout):
    with tempfile.TemporaryDirectory(prefix="xiryu-cost-") as tmp:
        folder = Path(tmp)
        events = folder / "events"
        events.touch()
        model = folder / "model.dsl"
        model.write_text(source)
        peak, samples, expired = None, 0, False
        with model.open() as stdin, (folder / "stderr").open("w") as stderr:
            start = time.monotonic_ns()
            proc = subprocess.Popen([worker], stdin=stdin, stderr=stderr, start_new_session=True,
                                    env=dict(env, COST_EVENTS=str(events), TMPDIR=tmp))
            try:
                while proc.poll() is None:
                    rss = tree_rss(proc.pid)
                    if rss:
                        samples += 1
                        peak = max(peak or 0, rss)
                    remaining = timeout - (time.monotonic_ns() - start) / 1e9
                    if remaining <= 0:
                        expired = True
                        break
                    time.sleep(min(remaining, 0.002))
            finally:
                if proc.poll() is None:
                    os.killpg(proc.pid, signal.SIGKILL)
                    proc.wait()
            elapsed = time.monotonic_ns() - start
        return dict(stages=summarize(events.read_text()), worker_exit=proc.returncode,
                    timeout=expired, wall_ns=elapsed, peak_tree_rss_bytes=peak, samples=samples,
                    diagnostic=(folder / "stderr").read_text(errors="replace")[-2000:] or None)


def output(*args):
    return subprocess.check_output(args, cwd=ROOT, text=True).strip()


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--sizes", type=int, nargs="+", default=[3])
    p.add_argument("--depths", type=int, nargs="+", default=[2])
    p.add_argument("--seed", type=int, default=197)
    p.add_argument("--trials", type=int, default=1)
    p.add_argument("--jobs", type=int, default=1)
    p.add_argument("--max-states", type=int, default=100000)
    p.add_argument("--timeout", type=float, default=60)
    p.add_argument("--debug-worker", action="store_true", help="use the debug example for CI smoke only")
    args = p.parse_args()
    profile = "debug" if args.debug_worker else "release"
    worker = ROOT / "xiryu-forge-rs/target" / profile / "examples/stage_cost"
    if not sys.platform.startswith("linux"):
        p.error("requires Linux /proc for process tree sampling")
    if not all(2 <= n <= 32 for n in args.sizes) or not all(0 <= d <= 64 for d in args.depths):
        p.error("sizes must be 2..32 and depths 0..64")
    if min(args.trials, args.jobs, args.max_states) < 1 or not math.isfinite(args.timeout) or args.timeout <= 0:
        p.error("trials, jobs, max-states and timeout must be positive and finite")
    if max(args.jobs, args.max_states) > 2 * sys.maxsize + 1:
        p.error("--jobs and --max-states must fit the native unsigned pointer width")
    cadical = shutil.which(os.environ.get("XIRYU_CADICAL") or "cadical")
    if not cadical or not worker.is_file() or not KERNEL.is_file():
        p.error("build the worker and release kernel and set XIRYU_CADICAL (see benchmarks/README.md)")
    cadical = os.path.abspath(cadical)
    env = dict(os.environ, COST_CADICAL=cadical, COST_KERNEL=str(KERNEL),
               COST_JOBS=str(args.jobs), COST_STATES=str(args.max_states))
    binaries = {}
    for name, path, flag in [("worker", worker, "--version"), ("kernel", KERNEL, "--protocol"),
                             ("cadical", Path(cadical), "--version")]:
        try:
            version = subprocess.check_output([path, flag], text=True, timeout=30,
                                              stderr=subprocess.STDOUT).strip()
            binaries[name] = dict(version=version, sha256=hashlib.sha256(path.read_bytes()).hexdigest())
        except (OSError, subprocess.SubprocessError, UnicodeError) as exc:
            p.error(f"{name} setup failed ({path}): {exc}")
    try:
        package = tomllib.loads((ROOT / "xiryu-kernel/Cargo.toml").read_text())["package"]
        binaries["kernel"]["manifest_version"] = package["version"]
        git_dir = output("git", "rev-parse", "--absolute-git-dir")
        local_dir = output("git", "rev-parse", "--resolve-git-dir", ROOT / ".git")
        worktree = output("git", "rev-parse", "--show-toplevel")
        if not Path(git_dir).samefile(local_dir) or not ROOT.samefile(worktree):
            raise ValueError("Git points to a different checkout")
        commit = output("git", "rev-parse", "HEAD")
        dirty = bool(output("git", "status", "--porcelain"))
    except (OSError, subprocess.SubprocessError, ValueError, KeyError) as exc:
        p.error(f"cannot read checkout metadata: {exc}")
    common = dict(schema="xiryu-stage-cost/v1", commit=commit, dirty=dirty, binaries=binaries,
                  platform=platform.platform(), python=platform.python_version(),
                  cpus=len(os.sched_getaffinity(0)), options=vars(args),
                  timing="child wall sums overlap within parent stage; completed calls only",
                  rss="sampled tree RSS, shared pages counted per process")
    sequence = 0
    failed = False
    for size in args.sizes:
        for depth in args.depths:
            for index in range(1, args.trials + 1):
                for unsafe in ((False, True) if index % 2 else (True, False)):
                    source = generate(size, depth, args.seed, unsafe)
                    expected = ("VIOLATION", 2) if unsafe and depth >= 2 else ("VERIFIED", None)
                    sequence += 1
                    row = dict(common, sequence=sequence, size=size, depth=depth, trial=index,
                               case="unsafe" if unsafe else "safe", expected_status=expected[0],
                               expected_depth=expected[1], model_sha256=hashlib.sha256(source.encode()).hexdigest())
                    try:
                        row.update(trial(worker, source, env, args.timeout))
                    except OSError as exc:
                        row.update(stages={}, worker_exit=None, timeout=False, wall_ns=None,
                                   peak_tree_rss_bytes=None, samples=0, diagnostic=str(exc),
                                   result="ERROR")
                    else:
                        row["result"] = classify(row["stages"], expected, row["worker_exit"], row["timeout"])
                    if row["result"] in ("OK", "LIMIT"):
                        error = accounting_error(row)
                        if error:
                            row.update(result="ERROR", accounting_error=error)
                    failed |= row["result"] in ("ERROR", "MISMATCH")
                    print(json.dumps(row, allow_nan=False), flush=True)
    return int(failed)


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    sys.exit(main())
