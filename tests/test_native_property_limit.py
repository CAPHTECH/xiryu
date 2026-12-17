"""Issue #136: the memory limits of the native frontend, driving the native `xiryu` binary.

Two layers. The parse-time limits of xiryu-forge-rs/src/xry_parser.rs give early, precise SPEC ERRORs: the clause
limit for one property (`MAX_PROPERTY_CLAUSES`), the node budget of one specification (`MAX_SPEC_NODES`), and the
transition estimate (#128) checked as each rule and `trans` is parsed. Behind them, the process-wide memory cap
(xiryu-forge-rs/src/mem_cap.rs, `XIRYU_MAX_MEMORY_MB`) ends any other oversized run with exit 2 and
`[xiryu] ERROR: memory limit of N MiB exceeded; no verdict` instead of an abort (exit 134).

Every run sets the cap through the environment, so the tests behave the same on Linux, macOS and Windows, and none
is skipped. The one exception is the system-refusal test, which adds an address-space limit (RLIMIT_AS) on Linux and
runs a reduced form elsewhere.
"""
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

from helpers import make_python_exe
from test_cli_coverage import find_native_xiryu

LIMIT = "needs more than 4000000 CNF clauses with every quantifier expanded, the limit for one property"
NODES = ("takes the expressions over 8000000 expression nodes (formulas before it included; quantifier copies, "
         "`count` terms and lowered comparisons counted as built), the limit for one specification")
ESTIMATE = ("the spec needs more than 250000 CNF clauses per transition, the limit for specs with maps (counted before "
            "stopping: S=249502 value exclusivity, F=0 frames, A=0 action exclusivity, B=499 guards/effects/trans/rules)")
# The cap for the parse-time limit tests (their specs stop at a SPEC ERROR far below it) and the low cap of the
# memory-cap tests.
SPEC_CAP_MB = 1024
LOW_CAP_MB = 512
TOTAL = "takes the total over 16000000 estimated CNF clauses"
OPTIONS = "takes the total over 8000000 estimated CNF clauses"
GENERATED = "one-hot constraints and automatic frames exceed 8000000 estimated CNF clauses"


def cap_env(cap_mb: int | None, **extra: str) -> dict[str, str]:
    """`cap_mb=None` leaves the default cap (the variable unset)."""
    env = dict(os.environ, **extra)
    env.pop("XIRYU_MAX_MEMORY_MB", None)
    if cap_mb is not None:
        env["XIRYU_MAX_MEMORY_MB"] = str(cap_mb)
    return env


def run_native(args: list[str], cwd: Path, cap_mb: int | None = SPEC_CAP_MB, **kw) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [str(find_native_xiryu()), *args], cwd=str(cwd), env=cap_env(cap_mb), capture_output=True, text=True,
        encoding="utf-8", timeout=600, **kw,
    )


def spec(keys: int, top: int, line: str) -> str:
    return f"mode bmc\nsteps 1\nmap m : 1..{keys} -> 0..{top}\nint n 0..{top}\n{line}\n"


def run_in(args: list[str], files: dict[str, str], cap_mb: int | None = SPEC_CAP_MB) -> subprocess.CompletedProcess[str]:
    with tempfile.TemporaryDirectory() as td:
        for name, text in files.items():
            (Path(td) / name).write_text(text, encoding="utf-8")
        return run_native(args, Path(td), cap_mb)


class NativePropertyLimitTest(unittest.TestCase):
    def check(self, args: list[str], files: dict[str, str]) -> subprocess.CompletedProcess[str]:
        return run_in(args, files)

    def assert_spec_error(self, r: subprocess.CompletedProcess[str], where: str, limit: str = LIMIT) -> None:
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        self.assertIn(f"[xiryu] SPEC ERROR: {where} {limit}", r.stdout + r.stderr)

    def test_quantifier_copies_are_bounded_as_they_are_built(self):
        # Codex review of eec40df: 4,096 nested copies of lowered `int` equalities (500 implications each) used to
        # be built before the property estimate ran (an abort under 2 GiB), also when `>= 0` folds them away.
        for eqs, threshold in ((4, 1), (8, 0)):
            eq = " and ".join(["n == p"] * eqs)
            text = (f"mode bmc\nsteps 1\nset s : 1..64\nint n 0..499\nint p 0..499\n"
                    f"forbid count(i in s: forall(j in s: {eq})) >= {threshold}\n")
            with self.subTest(eqs=eqs, threshold=threshold):
                self.assert_spec_error(self.check(["check", "s.xry"], {"s.xry": text}), "s.xry:6: `forbid`", NODES)

    def test_one_lowering_stops_part_way(self):
        # Codex re-review of 57e66da, finding 1: the first quantifier copy alone builds 14,417,920 implications
        # (`unchanged(m)` is 22,528 of them); it used to abort before it was counted.
        unchanged = " and ".join(["unchanged(m)"] * 640)
        trans = f"mode bmc\nsteps 1\nmap m : 1..1024 -> 0..21\ntrans count(i in m: {unchanged}) >= 0\nforbid false\n"
        eqs = " and ".join(["n == p"] * 40_000)
        cases = [
            (trans, "s.xry:4: `trans`"),
            (trans.replace("trans count", "action a: true => count"), "s.xry:4: `action a effect`"),
            (f"mode bmc\nsteps 1\nset s : 1..64\nint n 0..499\nint p 0..499\nforbid exists(i in s: {eqs})\n",
             "s.xry:6: `forbid`"),
        ]
        for text, where in cases:
            with self.subTest(where=where):
                self.assert_spec_error(self.check(["check", "s.xry"], {"s.xry": text}), where, NODES)

    def test_rules_and_trans_are_estimated_as_parsed(self):
        # Codex re-review of 57e66da, finding 2: 24 formulas, each one over the transition estimate on its own, used
        # to be kept until all were parsed (an abort). The first one now stops the parse.
        for kw in ("rule", "trans"):
            text = ("mode bmc\nsteps 1\nset s : 1..64\nint n 0..499\nint p 0..499\n"
                    + f"{kw} forall(i in s: forall(j in t: n == p))\n" * 24 + "set t : 1..24\nforbid false\n")
            with self.subTest(kw=kw):
                r = self.check(["check", "s.xry"], {"s.xry": text})
                self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
                self.assertIn(f"[xiryu] SPEC ERROR: {ESTIMATE}", r.stdout + r.stderr)

    def test_count_terms_are_in_the_node_budget(self):
        # Codex re-review of 57e66da, finding 3: the terms of a nested `count` and their references to the shared
        # copies are charged. One formula is 3,435,201 nodes (checked: `forbid true`, a violation at step 0); the
        # budget is for the whole spec, so the third one is over it.
        line = "forbid count(i in s: count(j in t: n == p) >= 6) >= 0\n"
        head = "mode bmc\nsteps 1\nset s : 1..160\nset t : 1..12\nint n 0..415\nint p 0..415\n"
        r = self.check(["check", "s.xry"], {"s.xry": head + line})
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn("[xiryu] Result: VIOLATION", r.stdout)
        self.assert_spec_error(self.check(["check", "s.xry"], {"s.xry": head + line * 3}), "s.xry:9: `forbid`", NODES)

    def test_issue_report_is_a_spec_error(self):
        report = spec(18, 159, "forbid count(k in m: m[k] == n) >= 9")
        self.assert_spec_error(self.check(["check", "s.xry"], {"s.xry": report}), "s.xry:5: `forbid`")

    def test_both_sides_of_the_limit(self):
        # 14 keys of 0..54: 3,991,417 clauses, checked (a violation at step 0); 0..55: 4,063,489, rejected.
        line = "forbid count(k in m: m[k] == n) >= 7"
        r = self.check(["check", "s.xry"], {"s.xry": spec(14, 54, line)})
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn("[xiryu] Result: VIOLATION", r.stdout)
        self.assert_spec_error(self.check(["check", "s.xry"], {"s.xry": spec(14, 55, line)}), "s.xry:5: `forbid`")

    def test_structure_and_refine_expressions(self):
        big = "count(k in m: m[k] == n) >= 9"
        design = spec(18, 159, "action a: true => next.n == n\nforbid false")
        r = self.check(["structure", "d.xry", "--checks", "none", "--terminal", big], {"d.xry": design})
        self.assert_spec_error(r, "line 1: `--terminal`")
        r = self.check(["structure", "d.xry", "--checks", "none", "--monotone", big], {"d.xry": design})
        self.assert_spec_error(r, "line 1: `--monotone`")
        # `+` / `-` makes `--monotone` prefer the integer reading's error, but not over the size limit.
        r = self.check(["structure", "d.xry", "--checks", "none", "--monotone", big.replace("== n", "== n + 0")],
                       {"d.xry": design})
        self.assert_spec_error(r, "line 1: `--monotone`")
        files = {"d.xry": design, "q.xry": "mode bmc\nsteps 1\nvar flag\naction b: true => next.flag == flag\n"
                 "forbid false\n", "map.txt": f"flag := {big}\n"}
        self.assert_spec_error(self.check(["refine", "d.xry", "q.xry", "map.txt"], files), "map.txt:1: `mapping`")
        files["map.txt"] = "flag := n == 0\n"
        r = self.check(["refine", "d.xry", "q.xry", "map.txt", "--check-enabledness", "--terminal", big], files)
        self.assert_spec_error(r, "line 1: `--terminal`")



EXPR = "count(k in m: m[k] == n) >= 7"  # 3,991,417 clauses over 14 keys of 0..54: just under the property limit
SMALL_DESIGN = "mode bmc\nsteps 1\nmap m : 1..14 -> 0..54\nint n 0..54\naction a: true => true\nforbid false\n"


class NativeMemoryCapTest(unittest.TestCase):
    """The #141 reproducers must hit a located SPEC ERROR before the 512 MiB backstop."""

    def capped(self, args: list[str], files: dict[str, str], expected: str = "") -> None:
        r = run_in(args, files, LOW_CAP_MB)
        self.assertEqual((r.returncode, r.stdout), (2, ""), r.stderr[-2000:])
        self.assertIn("[xiryu] SPEC ERROR: " + expected, r.stderr)

    def test_aggregate_expansion_of_properties(self):
        # Finding 1: twelve properties, each under the 4M-clause estimate, expanded together; also through `meta`
        # and `structure`.
        text = "mode bmc\nsteps 1\nmap m : 1..14 -> 0..54\nint n 0..54\n" + f"forbid {EXPR}\n" * 12
        for args in (["check", "s.xry"], ["meta", "s.xry"]):
            with self.subTest(args=args[0]):
                self.capped(args, {"s.xry": text}, f"s.xry:7: `forbid` {TOTAL}")
        design = text.replace("int n 0..54\n", "int n 0..54\naction a: true => true\n")
        self.capped(["structure", "s.xry", "--checks", "none", "--terminal", "missing"], {"s.xry": design},
                    f"s.xry:8: `forbid` {TOTAL}")

    def test_cnf_of_several_inits(self):
        # Finding 2: eight `init` lines of 3,991,417 clauses each, emitted into one CNF.
        text = "mode bmc\nsteps 1\nmap m : 1..14 -> 0..54\nint n 0..54\n" + f"init {EXPR}\n" * 8 + "forbid false\n"
        self.capped(["check", "s.xry"], {"s.xry": text}, f"s.xry:9: `init` {TOTAL}")

    def test_repeated_structure_and_refine_expressions(self):
        # Finding 3: twelve `--terminal` expressions, twelve mapping right sides, twelve `refine --terminal`.
        for opt in ("--terminal", "--monotone"):
            self.capped(["structure", "d.xry", "--checks", "none", *[opt, EXPR] * 12], {"d.xry": SMALL_DESIGN},
                        f"line 1: `{opt}` {OPTIONS}")
        req = lambda n: ("mode bmc\nsteps 1\n" + "".join(f"var f{i}\n" for i in range(n))
                         + "action a: true => true\nforbid false\n")
        mapping = "".join(f"f{i} := {EXPR}\n" for i in range(12)) + "bad := missing\n"
        self.capped(["refine", "d.xry", "q.xry", "map.txt"], {"d.xry": SMALL_DESIGN, "q.xry": req(12), "map.txt": mapping},
                    f"map.txt:2: `mapping` {OPTIONS}")
        files = {"d.xry": SMALL_DESIGN, "q.xry": req(1), "map.txt": "f0 := n == 0\n"}
        self.capped(["refine", "d.xry", "q.xry", "map.txt", "--check-enabledness", *["--terminal", EXPR] * 12], files,
                    f"line 1: `--terminal` {OPTIONS}")

    def test_one_hot_and_frames_without_maps(self):
        # Finding 4: 35 integers of 1,024 values (18 million one-hot clauses); 4,200 booleans framed by 1,900 actions.
        ints = "mode bmc\nsteps 1\n" + "".join(f"int n{i} 0..1023\n" for i in range(35))
        self.capped(["check", "s.xry"], {"s.xry": ints + "forbid missing\n"}, f"s.xry:18: {GENERATED}")
        self.capped(["check", "s.xry"], {"s.xry": ints + "forbid false\n"}, f"s.xry:18: {GENERATED}")
        frames = ("mode ltl\nsteps 1\n" + "".join(f"var x{i}\n" for i in range(4200))
                  + "".join(f"action a{i}: true => true\n" for i in range(1900)) + "weak_fair nonexistent\neventually true\n")
        self.capped(["check", "s.xry"], {"s.xry": frames}, f"s.xry:5155: {GENERATED}")

    def test_many_map_declarations_and_defaults(self):
        # Finding 5: 3,400 maps of 1,024 cells; 3,000 sets of 1,024 cells with a default.
        maps = "mode bmc\nsteps 1\n" + "".join(f"map m{i}:1..1024 -> 0..30\n" for i in range(3400)) + "forbid false\n"
        self.capped(["check", "s.xry"], {"s.xry": maps}, f"s.xry:19: {GENERATED}")
        sets = "mode bmc\nsteps 1\n" + "".join(f"set s{i}:1..1024={{}}\n" for i in range(3000)) + "forbid missing\n"
        self.capped(["check", "s.xry"], {"s.xry": sets}, "s.xry:247: maps and sets exceed 250000 cells in total")

    def test_earlier_reviews_under_the_low_cap(self):
        # Codex reviews of eec40df and 57e66da: stopped by the parse-time limits before the cap.
        unchanged = " and ".join(["unchanged(m)"] * 640)
        eqs = " and ".join(["n == p"] * 40_000)
        texts = [
            f"mode bmc\nsteps 1\nmap m : 1..1024 -> 0..21\ntrans count(i in m: {unchanged}) >= 0\nforbid false\n",
            f"mode bmc\nsteps 1\nset s : 1..64\nint n 0..499\nint p 0..499\nforbid exists(i in s: {eqs})\n",
            "mode bmc\nsteps 1\nset s : 1..64\nint n 0..499\nint p 0..499\n"
            + "rule forall(i in s: forall(j in t: n == p))\n" * 24 + "set t : 1..24\nforbid false\n",
            "mode bmc\nsteps 1\nset s : 1..160\nset t : 1..12\nint n 0..415\nint p 0..415\n"
            + "forbid count(i in s: count(j in t: n == p) >= 6) >= 0\n" * 3,
            "mode bmc\nsteps 1\nmap m : 1..18 -> 0..159\nint n 0..159\nforbid count(k in m: m[k] == n) >= 9\n",
        ]
        for i, text in enumerate(texts):
            with self.subTest(case=i):
                self.capped(["check", "s.xry"], {"s.xry": text})

    def test_python_bridge_reports_a_capped_worker(self):
        # `xiryu-forge/delegate.py check` hands the compiled spec to a `xiryu-forge serve` worker; a worker over the cap ends with
        # exit 2 mid-request, which the bridge reports as an ERROR (exit 2), never a verdict.
        text = "mode bmc\nsteps 1\nint n 0..299\nint p 0..299\n" + "forbid n == p and p == n\n" * 3
        repo = Path(__file__).resolve().parent.parent
        with tempfile.TemporaryDirectory() as td:
            (Path(td) / "s.xry").write_text(text, encoding="utf-8")
            env = dict(os.environ, XIRYU_MAX_MEMORY_MB="32")
            r = subprocess.run([sys.executable, str(repo / "xiryu-forge/delegate.py"), "check", "s.xry"], cwd=td, env=env,
                               capture_output=True, text=True, encoding="utf-8", timeout=600)
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        self.assertIn("[xiryu] ERROR: xiryu-forge exited with unexpected code 2: persistent worker EOF (exit 2: over "
                      "the native memory limit XIRYU_MAX_MEMORY_MB", r.stderr)
        self.assertNotIn("Result:", r.stdout)

    def test_default_cap_fits_the_largest_property(self):
        # The default cap (4096 MiB) does not trip on the largest accepted property (3,991,417 clauses), and an
        # invalid cap is an ERROR.
        r = run_in(["check", "s.xry"], {"s.xry": spec(14, 54, f"forbid {EXPR}")}, None)
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn("[xiryu] Result: VIOLATION", r.stdout)
        with tempfile.TemporaryDirectory() as td:
            env = dict(os.environ, XIRYU_MAX_MEMORY_MB="lots")
            r = subprocess.run([str(find_native_xiryu()), "--version"], cwd=td, env=env, capture_output=True, text=True)
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        self.assertIn("[xiryu] ERROR: XIRYU_MAX_MEMORY_MB must be a whole number of MiB", r.stderr)

def over_cap(cap_mb: int) -> str:
    return f"[xiryu] ERROR: memory limit of {cap_mb} MiB exceeded; no verdict"


# A 30-step counterexample over 1,000 booleans with 200-character names: verification stays under 6 MiB, and
# formatting the trace (6 MB of text) needs about 14 MiB, so a cap of 10 MiB is reached while the trace is
# formatted (measured on Linux).
NAMES = [f"x{i}_{'a' * 200}" for i in range(1000)]
LONG_TRACE = ("mode bmc\nsteps 30\nint c 0..30\n" + "".join(f"var {v}\n" for v in NAMES)
              + "init c == 0\ntrans next.c == c + 1\n" + "".join(f"trans next.{v} != {v}\n" for v in NAMES)
              + "forbid c == 29\n")
FORMAT_CAP_MB = 10

# A fake CaDiCaL: records the pid of the process xiryu started (on Windows the `.cmd` wrapper's cmd.exe) and its own,
# writes 64 MiB to stdout (more than the reader may buffer under a 32 MiB cap), then sleeps; it never exits by itself
# within the test.
SLOW_SOLVER = """
import os, sys, time
direct = os.getppid() if sys.platform == "win32" else os.getpid()
with open(os.environ["FAKE_SOLVER_PIDS"], "a", encoding="utf-8") as f:
    f.write(f"{direct} {os.getpid()}\\n")
chunk = b"c " * (1 << 19)
try:
    for _ in range(64):
        sys.stdout.buffer.write(chunk)
        sys.stdout.buffer.flush()
except OSError:
    pass
time.sleep(60)
os._exit(0)
"""


def process_alive(pid: int) -> bool:
    """True while `pid` runs (a zombie, or on Linux a dead task being reaped, counts as ended)."""
    if sys.platform == "win32":
        import ctypes
        k32 = ctypes.windll.kernel32
        h = k32.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
        if not h:
            return False
        try:
            code = ctypes.c_ulong()
            return bool(k32.GetExitCodeProcess(h, ctypes.byref(code))) and code.value == 259  # STILL_ACTIVE
        finally:
            k32.CloseHandle(h)
    if sys.platform.startswith("linux"):
        try:
            stat = Path(f"/proc/{pid}/stat").read_text()
        except OSError:
            return False
        # Z: a zombie; X (x on old kernels): dead, between its reaper's wait and the removal of /proc/<pid>.
        return stat.rsplit(")", 1)[1].split()[0] not in ("Z", "X", "x")
    r = subprocess.run(["ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True)
    state = r.stdout.strip()
    return bool(state) and not state.startswith("Z")


class NativeMemoryCapExitTest(unittest.TestCase):
    """Codex review of f1ac24a: what the cap exit leaves behind. No verdict line before the memory error (finding 1),
    no solver child still running (2), a readable startup error through the Python bridge (5), no hang on a full
    stderr pipe (6), and a distinct message when the system allocator refuses memory below the cap (7)."""

    def test_trace_formatting_over_the_cap_prints_no_verdict(self):
        r = run_in(["check", "t.xry"], {"t.xry": LONG_TRACE}, 64)
        self.assertEqual(r.returncode, 1, r.stderr[-2000:])
        self.assertTrue(r.stdout.startswith("[xiryu] Result: VIOLATION\nCounterexample Trace:"), r.stdout[:200])
        # The verdict is known before the trace is formatted, but it is written only with the whole output.
        r = run_in(["check", "t.xry"], {"t.xry": LONG_TRACE}, FORMAT_CAP_MB)
        self.assertEqual(r.returncode, 2, r.stderr[-2000:])
        self.assertEqual(r.stderr, over_cap(FORMAT_CAP_MB) + "\n")
        self.assertEqual(r.stdout, "")
        # Several specs: the results of the specs before the one over the cap stay; that one has only its header.
        small = "mode bmc\nsteps 1\nvar b\nforbid b\n"
        r = run_in(["check", "a.xry", "t.xry", "z.xry"], {"a.xry": small, "t.xry": LONG_TRACE, "z.xry": small},
                   FORMAT_CAP_MB)
        self.assertEqual(r.returncode, 2, r.stderr[-2000:])
        self.assertEqual(r.stderr, over_cap(FORMAT_CAP_MB) + "\n")
        self.assertTrue(r.stdout.startswith("=== a.xry ===\n[xiryu] Result: VIOLATION\n"), r.stdout[:500])
        self.assertTrue(r.stdout.endswith("\n=== t.xry ===\n"), r.stdout[-500:])
        self.assertEqual(r.stdout.count("Result:"), 1, r.stdout[:500])

    def assert_solver_children_ended(self, pid_file: Path) -> None:
        pids = [tuple(map(int, line.split())) for line in pid_file.read_text(encoding="utf-8").splitlines()]
        self.assertTrue(pids, "the fake solver never ran")
        try:
            # Assert on the last look of the wait, not on a second one: once a pid has ended, a later look can
            # only see it again through pid reuse (Windows reuses pids soon).
            deadline = time.monotonic() + 10
            while (running := [d for d, _ in pids if process_alive(d)]) and time.monotonic() < deadline:
                time.sleep(0.05)
            self.assertEqual(running, [], "solver child still running after exit 2")
        finally:
            for _, own in pids:  # on Windows, the Python process behind the killed cmd.exe
                if process_alive(own):
                    try:
                        os.kill(own, 9 if sys.platform != "win32" else 15)
                    except OSError:
                        pass

    def test_solver_child_is_killed_on_cap_exit(self):
        # The cap trips while the reader buffers the solver's output; the solver child is killed before the exit.
        with tempfile.TemporaryDirectory() as td:
            tdp = Path(td)
            solver = make_python_exe(tdp, "slow_cadical", SLOW_SOLVER)
            pid_file = tdp / "pids.txt"
            (tdp / "s.xry").write_text("mode bmc\nsteps 1\nvar b\nforbid b\n", encoding="utf-8")
            env = cap_env(32, XIRYU_CADICAL=str(solver), FAKE_SOLVER_PIDS=str(pid_file))
            r = subprocess.run([str(find_native_xiryu()), "check", "s.xry"], cwd=td, env=env, capture_output=True,
                               text=True, encoding="utf-8", timeout=120)
            self.assertEqual(r.returncode, 2, r.stdout + r.stderr[-2000:])
            self.assertEqual(r.stderr, over_cap(32) + "\n")
            self.assertEqual(r.stdout, "")
            self.assert_solver_children_ended(pid_file)

    def test_python_bridge_needs_no_tree_kill_for_solver_children(self):
        # Through `xiryu-forge/delegate.py` the solver runs under the `xiryu-forge serve` worker. The bridge reaps the worker and
        # sweeps its temp dirs, but skips the process-group kill for a worker that has already exited; the worker
        # killed its solver child itself.
        repo = Path(__file__).resolve().parent.parent
        with tempfile.TemporaryDirectory() as td:
            tdp = Path(td)
            solver = make_python_exe(tdp, "slow_cadical", SLOW_SOLVER)
            pid_file = tdp / "pids.txt"
            (tdp / "s.xry").write_text("mode bmc\nsteps 1\nvar b\nforbid b\n", encoding="utf-8")
            env = cap_env(32, XIRYU_CADICAL=str(solver), FAKE_SOLVER_PIDS=str(pid_file))
            r = subprocess.run([sys.executable, str(repo / "xiryu-forge/delegate.py"), "check", "s.xry"], cwd=td, env=env,
                               capture_output=True, text=True, encoding="utf-8", timeout=120)
            self.assertEqual(r.returncode, 2, r.stdout + r.stderr[-2000:])
            self.assertIn("[xiryu] ERROR: xiryu-forge exited with unexpected code 2: persistent worker EOF", r.stderr)
            self.assertNotIn("Result:", r.stdout)
            self.assert_solver_children_ended(pid_file)

    def test_invalid_cap_through_the_python_bridge(self):
        # Finding 5: the bridge shows why the worker did not start, not the stale-binary advice.
        repo = Path(__file__).resolve().parent.parent
        with tempfile.TemporaryDirectory() as td:
            (Path(td) / "s.xry").write_text("mode bmc\nsteps 1\nvar b\nforbid b\n", encoding="utf-8")
            env = dict(os.environ, XIRYU_MAX_MEMORY_MB="lots")
            r = subprocess.run([sys.executable, str(repo / "xiryu-forge/delegate.py"), "check", "s.xry"], cwd=td, env=env,
                               capture_output=True, text=True, encoding="utf-8", timeout=120)
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        self.assertRegex(r.stderr, r"\[xiryu\] ERROR: xiryu-forge \(.+\) did not start: XIRYU_MAX_MEMORY_MB must be a "
                                   r"whole number of MiB \(0 for no limit\), got \"lots\"\n")
        self.assertNotIn("stale", r.stderr)
        self.assertEqual(r.stdout, "")

    def test_full_stderr_pipe_does_not_hold_the_exit(self):
        # Finding 6: a parent that stopped reading a full stderr pipe. The message is written in one non-blocking
        # attempt (it is lost here) and the process still exits 2. Building a full pipe needs a non-blocking write
        # end (`os.set_blocking` on a pipe: POSIX, and Windows from Python 3.12); elsewhere the reduced form checks
        # the message on a pipe that is read.
        r_fd, w_fd = os.pipe()
        try:
            try:
                os.set_blocking(w_fd, False)
            except OSError:
                full = False
            else:
                full = True
                filler = b"x" * 4096
                try:
                    while True:
                        os.write(w_fd, filler)
                except (BlockingIOError, OSError):
                    pass
                os.set_blocking(w_fd, True)
            with tempfile.TemporaryDirectory() as td:
                (Path(td) / "t.xry").write_text(LONG_TRACE, encoding="utf-8")
                if full:
                    p = subprocess.Popen([str(find_native_xiryu()), "check", "t.xry"], cwd=td, env=cap_env(1),
                                         stdout=subprocess.PIPE, stderr=w_fd, stdin=subprocess.DEVNULL)
                    try:
                        out, _ = p.communicate(timeout=30)
                    except subprocess.TimeoutExpired:
                        p.kill()
                        p.communicate()
                        self.fail("the cap exit blocked on the full stderr pipe")
                    self.assertEqual(p.returncode, 2)
                    self.assertEqual(out, b"")
                else:
                    r = run_native(["check", "t.xry"], Path(td), 1)
                    self.assertEqual(r.returncode, 2, r.stdout)
                    self.assertEqual(r.stderr, over_cap(1) + "\n")
        finally:
            os.close(r_fd)
            os.close(w_fd)

    def test_system_refusal_is_not_reported_as_the_cap(self):
        # Finding 7: under an address-space limit (Linux RLIMIT_AS) the system allocator refuses memory far below
        # the cap; the message says so. RLIMIT_AS is enforced only on Linux; elsewhere the reduced form runs the same
        # spec with the cap off (`0`) to its verdict, and the message text is covered by the Rust unit test
        # `mem_cap::tests::messages_name_the_cause` on every platform.
        text = "mode bmc\nsteps 1\nvar b\nforbid b\n" + ("# " + "x" * 98 + "\n") * 400_000
        refused = r"\[xiryu\] ERROR: out of memory \(system allocator refused [0-9]+ bytes\); no verdict\n"
        with tempfile.TemporaryDirectory() as td:
            (Path(td) / "p.xry").write_text(text, encoding="utf-8")
            if sys.platform.startswith("linux"):
                import resource

                def limit_address_space() -> None:
                    resource.setrlimit(resource.RLIMIT_AS, (128 << 20, 128 << 20))

                for cap in (None, 0):
                    with self.subTest(cap=cap):
                        r = run_native(["check", "p.xry"], Path(td), cap, preexec_fn=limit_address_space)
                        self.assertEqual(r.returncode, 2, r.stdout + r.stderr[-2000:])
                        self.assertRegex(r.stderr, "^" + refused + "$")
                        self.assertEqual(r.stdout, "")
            r = run_native(["check", "p.xry"], Path(td), 0)
            self.assertEqual(r.returncode, 1, r.stderr[-2000:])
            self.assertIn("[xiryu] Result: VIOLATION", r.stdout)


if __name__ == "__main__":
    unittest.main()
