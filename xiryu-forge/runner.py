import contextlib
import os
import shlex
import shutil
import subprocess
import sys
import tempfile
from dataclasses import dataclass, field, replace
from pathlib import Path

import bmc_compiler as compiler  # module attribute so tests can swap in a fault-injected copy
from bmc_compiler import CompiledCNF, XrySpecError

_REPO_ROOT = Path(__file__).resolve().parent.parent
_EXE = ".exe" if sys.platform == "win32" else ""


# `XIRYU_*` tool variables whose `~user` prefix could not be expanded: str(path) -> variable name. Resolved at
# import time (KERNEL_BIN / TT_BIN), before the error classes exist, so the error is raised where the path is
# used (`check_env_path`), never as a traceback and never by treating `~user/...` as a relative path.
_UNEXPANDABLE_ENV: dict[str, str] = {}


def env_path(value: str, var: str) -> Path:
    """The path the tool variable `var` names, `~` expanded and resolved where possible. A `~user` that cannot
    be expanded is recorded, and `check_env_path` refuses it (a configuration error naming `var`, exit 2); a
    path that cannot be resolved (a symlink loop) is kept as given for the missing-binary check."""
    p = Path(value)
    try:
        p = p.expanduser()
    except RuntimeError:
        _UNEXPANDABLE_ENV[str(p)] = var
        return p
    try:
        return p.resolve()
    except (OSError, RuntimeError):
        return p


def check_env_path(bin_path: Path) -> None:
    """Refuse a tool path whose `~user` prefix could not be expanded (`env_path`)."""
    var = _UNEXPANDABLE_ENV.get(str(bin_path))
    if var is not None:
        raise ToolError(
            f"{var}={str(bin_path)!r}: cannot expand its `~user` prefix (no such user or home directory); "
            f"set {var} to an absolute path"
        )


def _resolve_default_kernel(env_var: str, bin_name: str) -> Path:
    """Resolve kernel binary: explicit env override > newer executable of release/debug > debug."""
    env_val = os.environ.get(env_var, "").strip()
    if env_val:
        return env_path(env_val, env_var)
    exe_name = bin_name if (not _EXE or bin_name.endswith(_EXE)) else f"{bin_name}{_EXE}"
    release_bin = _REPO_ROOT / "xiryu-kernel/target/release" / exe_name
    debug_bin = _REPO_ROOT / "xiryu-kernel/target/debug" / exe_name
    rel_ok = release_bin.is_file() and os.access(release_bin, os.X_OK)
    dbg_ok = debug_bin.is_file() and os.access(debug_bin, os.X_OK)
    if rel_ok and dbg_ok:
        try:
            rel_mtime = release_bin.stat().st_mtime_ns
            dbg_mtime = debug_bin.stat().st_mtime_ns
            return debug_bin if dbg_mtime > rel_mtime else release_bin
        except OSError:
            return release_bin
    if rel_ok:
        return release_bin
    return debug_bin


KERNEL_BIN = _resolve_default_kernel("XIRYU_KERNEL", "xiryu-kernel")
TT_BIN = _resolve_default_kernel("XIRYU_TT", "xiryu-tt")

CADICAL_INSTALL_HINT = (
    "install it (Debian/Ubuntu: `sudo apt install cadical`, macOS: `brew install cadical`) "
    "or set XIRYU_CADICAL to the cadical binary path"
)


class XiryuError(RuntimeError):
    """Setup/usage/tool problem, not a verification result. The CLI prints
    `[xiryu] ERROR: <msg>` and exits 2."""


class ToolNotFoundError(XiryuError):
    """A required external binary (CaDiCaL or a kernel) is missing."""


class InputFileError(XiryuError):
    """An input file given on the command line cannot be read (or an output file cannot
    be written)."""


class SolverError(XiryuError):
    """CaDiCaL failed or broke its output protocol: it could not be started, ended with
    something other than SAT (10) / UNSAT (20), wrote undecodable output, answered SAT
    without a valid model, or answered UNSAT without a proof file."""


class ToolError(XiryuError):
    """A kernel could not be run, died abnormally (signal, unexpected exit code) or wrote
    undecodable output; or its input could not be prepared."""


# Status -> exit code of `check` (and `forge`). Documented in README "Results and exit codes".
#   VERIFIED      0  kernel accepted every UNSAT certificate (bounded for bmc / ltl)
#   VIOLATION     1  counterexample from `init` (SAT model checked against the CNF; not kernel-checked)
#   SPEC ERROR    2  invalid .xry (XrySpecError; printed by the CLI, no Result line)
#   ERROR         2  missing tool / unreadable file / solver or kernel failure (XiryuError)
#   INCONCLUSIVE  3  k-induction step failed: no counterexample within `steps`, no proof either
#   VACUOUS       3  init + rule constraints are contradictory: any VERIFIED would be meaningless
#   REJECTED      4  the kernel refused the solver's UNSAT certificate: no conclusion
CHECK_EXIT_CODES = {"VERIFIED": 0, "VIOLATION": 1, "INCONCLUSIVE": 3, "VACUOUS": 3, "REJECTED": 4}


def _sibling_cadical() -> str | None:
    """`cadical` next to the resolved `xiryu-kernel`: the single release archive (Issue #24)
    ships the solver in the same directory as the kernels and the native `xiryu`."""
    sib = Path(KERNEL_BIN).parent / f"cadical{_EXE}"
    if sib.is_file() and os.access(sib, os.X_OK):
        return os.path.abspath(sib)
    return None


def find_cadical() -> str:
    """XIRYU_CADICAL if set (returned as an absolute path, so the file that was checked
    is the file that runs, even for a bare relative name), else `cadical` next to the
    resolved `xiryu-kernel` binary, else `cadical` on PATH."""
    env_path = os.environ.get("XIRYU_CADICAL")
    if env_path:
        if os.path.isfile(env_path) and os.access(env_path, os.X_OK):
            return os.path.abspath(env_path)
        raise ToolNotFoundError(
            f"XIRYU_CADICAL={env_path} is not an executable file; {CADICAL_INSTALL_HINT}"
        )
    sibling = _sibling_cadical()
    if sibling is not None:
        return sibling
    found = shutil.which("cadical")
    if found is None:
        raise ToolNotFoundError(f"CaDiCaL SAT solver not found on PATH; {CADICAL_INSTALL_HINT}")
    return os.path.abspath(found)


# The exact line each kernel prints for `--protocol` (and exit 0). A binary that answers
# anything else does not speak the argv/stdin protocol this runner uses: e.g. the path-only
# xiryu-kernel before protocol 2 would open a *file* named `-` instead of reading the
# compiled CNF from stdin, so its verdict could be about a different formula.
KERNEL_PROTOCOL = {"xiryu-kernel": "xiryu-kernel protocol 2", "xiryu-tt": "xiryu-tt protocol 2"}
STALE_KERNEL_MSG = "kernel binary is stale or incompatible; run cd xiryu-kernel && cargo build"

# Binaries that passed the handshake in this run, keyed by path and file identity (a rebuilt
# or replaced binary is asked again).
_protocol_ok: set[tuple] = set()


def _require_kernel(bin_path: Path, tool: str) -> str:
    """The kernel's path, after it answered `--protocol` with the expected line (once per
    run). Raised before any certificate or proof is given to it, so no verdict is ever read
    from a binary that does not speak the current protocol."""
    check_env_path(bin_path)
    if not (bin_path.is_file() and os.access(bin_path, os.X_OK)):
        raise ToolNotFoundError(
            f"kernel binary not built: {bin_path} (run `cd xiryu-kernel && cargo build`)"
        )
    try:
        st = bin_path.stat()
    except OSError as e:
        raise ToolError(f"cannot run {tool} ({bin_path}): {e.strerror or e}") from e
    key = (str(bin_path), st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns)
    if key not in _protocol_ok:
        expected = KERNEL_PROTOCOL[tool]
        code, out, _ = _run_tool([str(bin_path), "--protocol"], tool)
        if code != 0 or out != expected + "\n":
            got = _last_line(out) or "no protocol line"
            raise ToolError(
                f"{STALE_KERNEL_MSG} ({bin_path}: `--protocol` gave exit {code} and {got!r}, "
                f"expected {expected!r})"
            )
        _protocol_ok.add(key)
    return str(bin_path)


@dataclass
class VerifyResult:
    status: str  # "VERIFIED" | "VIOLATION" | "INCONCLUSIVE" | "VACUOUS" | "REJECTED"
    mode: str = "bmc"
    phase: str = ""
    # per step {declared name: bool (var) | str (enum value) | int (int value)}
    trace: list[dict] | None = None
    loop_start: int | None = None
    detail: str = ""
    # effective `steps` bound of the checked spec (set by verify_text; drives the Scope line)
    steps: int | None = None
    # internal -> public names of map cells (Issue #119); `trace` keeps the internal names and
    # every output (text, --json) shows `public_trace()`.
    public_names: dict = field(default_factory=dict)

    def public_trace(self) -> list[dict] | None:
        if not self.trace or not self.public_names:
            return self.trace
        pub = self.public_names
        return [{pub.get(k, k): v for k, v in state.items()} for state in self.trace]


def _run_tool(
    argv: list[str], tool: str, error_cls=ToolError, input_bytes: bytes | None = None
) -> tuple[int, str, str]:
    """Run a tool, with `input_bytes` on its stdin (else no stdin); return (exit code,
    stdout, stderr). A spawn failure or non-UTF-8 output raises `error_cls` (an ERROR),
    never a verdict."""
    try:
        if input_bytes is None:
            res = subprocess.run(argv, capture_output=True, stdin=subprocess.DEVNULL)
        else:
            res = subprocess.run(argv, capture_output=True, input=input_bytes)
    except OSError as e:
        raise error_cls(f"cannot run {tool} ({argv[0]}): {e.strerror or e}") from e
    try:
        return res.returncode, res.stdout.decode("utf-8"), res.stderr.decode("utf-8")
    except UnicodeDecodeError as e:
        raise error_cls(f"{tool} wrote non-UTF-8 output (exit code {res.returncode})") from e


def _last_line(*texts: str) -> str:
    for text in texts:
        lines = text.strip().splitlines()
        if lines:
            return lines[-1]
    return ""


def _abnormal(tool: str, code: int, stderr: str) -> str:
    how = f"was killed by signal {-code}" if code < 0 else f"exited with unexpected code {code}"
    last = _last_line(stderr)
    return f"{tool} {how}" + (f": {last}" if last else "") + "; no verdict"


@contextlib.contextmanager
def _private_dir():
    """A private temporary directory; an OSError while creating, using or removing it
    (e.g. a full disk) becomes an ERROR instead of a traceback."""
    try:
        with tempfile.TemporaryDirectory(prefix="xiryu-") as tmp:
            yield Path(tmp)
    except OSError as e:
        raise ToolError(f"temporary file error: {e.strerror or e}") from e


def _dimacs(compiled: CompiledCNF) -> bytes:
    lines = [f"p cnf {compiled.num_vars} {len(compiled.clauses)}"]
    for c in compiled.clauses:
        lines.append(" ".join(map(str, c)) + " 0")
    return ("\n".join(lines) + "\n").encode("ascii")


def _validated_model(stdout: str, compiled: CompiledCNF) -> dict[int, bool]:
    """Parse the solver's SAT answer and check it against the in-memory CNF: exactly one
    `s SATISFIABLE` line; `v` lines assigning every variable 1..num_vars exactly once,
    ended by a single 0; and the assignment satisfies every clause (auxiliary selector
    variables included). Anything else raises SolverError."""

    def bad(why: str) -> SolverError:
        return SolverError(f"CaDiCaL answered SAT without a valid model ({why}); no verdict")

    lines = stdout.splitlines()
    statuses = [l.strip() for l in lines if l.split()[:1] == ["s"]]
    if statuses != ["s SATISFIABLE"]:
        raise bad(f"status lines {statuses!r}")
    assignment: dict[int, bool] = {}
    terminated = False
    for line in lines:
        toks = line.split()
        if toks[:1] != ["v"]:
            continue
        for tok in toks[1:]:
            if terminated:
                raise bad("literal after the terminating 0")
            try:
                lit = int(tok)
            except ValueError:
                raise bad(f"malformed literal {tok!r}") from None
            if lit == 0:
                terminated = True
                continue
            var = abs(lit)
            if var > compiled.num_vars:
                raise bad(f"variable {var} out of range 1..{compiled.num_vars}")
            if var in assignment:
                raise bad(f"variable {var} assigned twice"
                          + (" with opposite values" if assignment[var] != (lit > 0) else ""))
            assignment[var] = lit > 0
    if not terminated:
        raise bad("value lines are not terminated by 0")
    if len(assignment) != compiled.num_vars:
        missing = next(v for v in range(1, compiled.num_vars + 1) if v not in assignment)
        raise bad(f"{compiled.num_vars - len(assignment)} variables unassigned, e.g. {missing}")
    for i, clause in enumerate(compiled.clauses):
        if not any(assignment[abs(l)] == (l > 0) for l in clause):
            raise bad(f"model falsifies clause {i + 1} of {len(compiled.clauses)}")
    return assignment


def _decode_model(assignment: dict[int, bool], compiled: CompiledCNF) -> tuple[list[dict], int | None]:
    try:
        trace = [compiled.decode_state(assignment, t) for t in range(compiled.steps + 1)]
    except ValueError as e:  # not reachable after clause validation (exactly-one clauses)
        raise SolverError(f"CaDiCaL model cannot be decoded ({e}); no verdict") from e
    starts = [l for l, lv in compiled.loop_vars.items() if assignment[lv]]
    if compiled.loop_vars and len(starts) != 1:  # likewise excluded by the clauses
        raise SolverError(f"CaDiCaL model selects {len(starts)} loop starts; no verdict")
    return trace, (starts[0] if starts else None)


def _kernel_confirms_unsat(stdout: str) -> bool:
    """Match Rust solver.rs: require a complete confirmation line after a successful exit."""
    return any(line.strip() in ("VERIFIED", "VERIFIED (UNSAT)") for line in stdout.split("\n"))


def _solve_and_certify(compiled: CompiledCNF) -> tuple[str, list[dict] | None, int | None, str]:
    """("SAT", trace, loop_start, "") | ("UNSAT", None, None, kernel stdout) |
    ("REJECTED", None, None, rejection reason).

    "SAT" is returned only for a model that satisfies every clause of `compiled`.
    "UNSAT" is returned only after the kernel accepted CaDiCaL's DRAT proof for the
    compiled CNF itself: the kernel reads the compiled bytes held in memory from its stdin
    (`xiryu-kernel - <proof>`), never a CNF file, so nothing that rewrites a file (the
    solver's input or any other) can change what is certified. The DRAT proof is read from
    the file CaDiCaL wrote; it is untrusted input by definition."""
    data = _dimacs(compiled)
    with _private_dir() as tmp:
        cnf_path = tmp / "problem.cnf"
        drat_path = tmp / "proof.drat"
        cnf_path.write_bytes(data)

        code, out, err = _run_tool(
            [find_cadical(), "--no-binary", str(cnf_path), str(drat_path)], "CaDiCaL", SolverError
        )
        if code == 10:
            trace, loop_start = _decode_model(_validated_model(out, compiled), compiled)
            return "SAT", trace, loop_start, ""
        if code != 20:
            msg = _last_line(err, out)
            raise SolverError(f"CaDiCaL exited with code {code}" + (f": {msg}" if msg else ""))
        if not drat_path.is_file():
            raise SolverError("CaDiCaL answered UNSAT but wrote no proof file; no verdict")

        kernel = _require_kernel(KERNEL_BIN, "xiryu-kernel")
        code, out, err = _run_tool([kernel, "-", str(drat_path)], "xiryu-kernel", input_bytes=data)
        if code == 0:
            if _kernel_confirms_unsat(out):
                return "UNSAT", None, None, out.strip()
            return "REJECTED", None, None, "xiryu-kernel exited 0 without VERIFIED confirmation"
        # 1: the proof does not establish UNSAT. 2: the DRAT file cannot be read or does not
        # parse (the CNF is our own compiled bytes). Both are a refused certificate.
        if code in (1, 2):
            return "REJECTED", None, None, err.strip()
        raise ToolError(_abnormal("xiryu-kernel", code, err))


def _read_input_bytes(path: Path) -> bytes:
    """Read an input file exactly once; the bytes are checked to be UTF-8 text."""
    try:
        data = path.read_bytes()
    except OSError as e:
        raise InputFileError(f"cannot read {path}: {e.strerror or e}") from e
    try:
        data.decode("utf-8")
    except UnicodeDecodeError as e:
        raise InputFileError(f"cannot read {path}: not UTF-8 text ({e.reason})") from e
    return data


def _read_input(path: Path) -> str:
    """Read an input file exactly once and return its text."""
    return _read_input_bytes(path).decode("utf-8")


def _parse(text: str, base_dir: Path | None = None, source_name: str | None = None):
    """Parse + validate once; every parse failure becomes XrySpecError (never a traceback)."""
    try:
        return compiler.parse_spec(text, base_dir=base_dir, source_name=source_name)
    except XrySpecError:
        raise
    except (ValueError, IndexError, KeyError) as e:  # malformed input the parser did not anticipate
        raise XrySpecError(f"malformed spec ({type(e).__name__}: {e})") from e


_REAL_DIMACS = None
_REAL_RUN_TOOL = None
_REAL_SOLVE_AND_CERTIFY = None
_REAL_VALIDATED_MODEL = None
_REAL_FIND_CADICAL = None
_REAL_REQUIRE_KERNEL = None
_REAL_COMPILER = compiler
_REAL_BUILD_BASE_SYSTEM = compiler._build_base_system
_REAL_ITER_PHASES = compiler.iter_phases
_REAL_SANITY_CNF = compiler.sanity_cnf
_REAL_TEMPDIR_CLS = tempfile.TemporaryDirectory


def _forge_hooks_unpatched() -> bool:
    return (
        _solve_and_certify is _REAL_SOLVE_AND_CERTIFY
        and _run_tool is _REAL_RUN_TOOL
        and _dimacs is _REAL_DIMACS
        and _validated_model is _REAL_VALIDATED_MODEL
        and find_cadical is _REAL_FIND_CADICAL
        and _require_kernel is _REAL_REQUIRE_KERNEL
        and compiler is _REAL_COMPILER
        and compiler._build_base_system is _REAL_BUILD_BASE_SYSTEM
        and compiler.iter_phases is _REAL_ITER_PHASES
        and compiler.sanity_cnf is _REAL_SANITY_CNF
        and tempfile.TemporaryDirectory is _REAL_TEMPDIR_CLS
    )


def verify_spec(spec) -> VerifyResult:
    """Verify an already-parsed Spec."""
    if _forge_hooks_unpatched():
        import rust_bridge

        forge_bin = rust_bridge.active_forge_bin()
        if forge_bin is not None:
            cadical_path = find_cadical()
            kernel_path = _require_kernel(KERNEL_BIN, "xiryu-kernel")
            rust_res = rust_bridge.verify_spec_rust(
                spec, cadical_path, kernel_path, forge_bin_path=forge_bin
            )
            if rust_res is not None:
                return rust_res

    mode, steps = spec.mode, spec.steps

    # Vacuity check first: init + rules at step 0 must be satisfiable. SAT is the good
    # outcome here; UNSAT means every verdict below would be vacuously VERIFIED. That
    # UNSAT claim is certified by the kernel like every other one.
    sanity_status, _, _, sanity_detail = _solve_and_certify(compiler.sanity_cnf(spec))
    if sanity_status == "REJECTED":
        return VerifyResult(status="REJECTED", mode=mode, phase="sanity", detail=sanity_detail)
    if sanity_status == "UNSAT":
        return VerifyResult(
            status="VACUOUS",
            mode=mode,
            phase="sanity",
            detail=(
                "init + rule constraints are contradictory (no initial state exists; "
                f"kernel-certified: {sanity_detail}), so VERIFIED would be meaningless"
            ),
        )

    # ltl / ltl_complete: a fair infinite run must exist within the bound, otherwise "no
    # fair lasso violates the property" is vacuous (contradictory or unreachable fairness,
    # or every run deadlocks). SAT is the good outcome; UNSAT is kernel-certified.
    if mode in ("ltl", "ltl_complete"):
        fair_status, _, _, fair_detail = _solve_and_certify(compiler.fair_run_cnf(spec))
        if fair_status == "REJECTED":
            return VerifyResult(status="REJECTED", mode=mode, phase="fair_run", detail=fair_detail)
        if fair_status == "UNSAT":
            return VerifyResult(
                status="VACUOUS",
                mode=mode,
                phase="fair_run",
                detail=(
                    f"no fair infinite run (lasso) with {steps} transitions exists from init "
                    f"(kernel-certified: {fair_detail}), so nothing was checked against the property "
                    "and VERIFIED would be meaningless. Causes: fairness that cannot hold on any "
                    "loop, every run deadlocks, or `steps` too small for a fair loop. Check "
                    "fair/weak_fair/strong_fair, rule and deadlocks, or increase `steps`."
                ),
            )

    # Build, solve and discard one phase at a time; stop at the first terminal result
    # (iter_phases is lazy, so deeper phases are never constructed after it).
    for phase_name, compiled in compiler.iter_phases(spec):
        status, trace, loop_start, detail = _solve_and_certify(compiled)
        del compiled
        if status == "UNSAT":
            continue
        if status == "REJECTED":
            return VerifyResult(status="REJECTED", mode=mode, phase=phase_name, detail=detail)
        if phase_name == "inductive_step":
            # All base cases 0..steps were UNSAT (kernel-certified), so no forbidden state
            # is reachable within `steps`; the model is only a counterexample to induction.
            return VerifyResult(
                status="INCONCLUSIVE",
                mode=mode,
                phase=phase_name,
                trace=trace,
                detail=(
                    f"k-induction step failed (k={steps + 1}): no violation within {steps} steps "
                    "from init (kernel-certified), but no unbounded proof either. The trace above "
                    "is a counterexample to induction (CTI) and may start from an unreachable "
                    "state. Add a helper `forbid` that excludes its Step 0, or increase `steps`."
                ),
            )
        if phase_name == "ltl_completeness":
            return VerifyResult(
                status="INCONCLUSIVE",
                mode=mode,
                phase=phase_name,
                trace=trace,
                detail=(
                    f"no fair lasso within {steps} steps (kernel-certified), but a simple product "
                    f"path of length {steps} exists; increase `steps` (or pass `--auto-steps`) "
                    "for an unbounded LTL proof."
                ),
            )
        return VerifyResult(
            status="VIOLATION", mode=mode, phase=phase_name, trace=trace, loop_start=loop_start
        )
    if mode == "induction":
        msg = "INFINITE-STEP VERIFIED (k-Induction)"
    elif mode == "ltl_complete":
        msg = f"INFINITE-STEP VERIFIED (complete LTL, steps={steps})"
    elif mode == "ltl":
        msg = f"NO LASSO WITHIN {steps} STEPS (bounded LTL)"
    else:
        msg = f"VERIFIED UP TO {steps} STEPS (BMC)"
    return VerifyResult(status="VERIFIED", mode=mode, detail=msg)


def verify_text(
    text: str,
    base_dir: Path | None = None,
    source_name: str | None = None,
    auto_steps: int | None = None,
) -> VerifyResult:
    """Verify exactly this spec text (resolving `include`s relative to `base_dir` if given)."""
    spec = _parse(text, base_dir=base_dir, source_name=source_name)
    if auto_steps is None:
        return replace(verify_spec(spec), steps=spec.steps, public_names=spec.public_names)
    if auto_steps < 0:
        raise XiryuError("--auto-steps must be a non-negative integer")
    if spec.mode not in ("ltl_complete", "induction"):
        raise XiryuError("--auto-steps is only supported for `mode induction` and `mode ltl_complete`")
    start = max(spec.steps, 1 if spec.mode == "ltl_complete" else 0)
    if auto_steps < start:
        raise XiryuError(f"--auto-steps ({auto_steps}) must be >= starting steps ({start})")
    for cur in range(start, auto_steps + 1):
        res = replace(verify_spec(replace(spec, steps=cur)), steps=cur, public_names=spec.public_names)
        if res.status == "VERIFIED" and spec.mode == "induction":
            res = replace(res, detail=f"{res.detail} at steps={cur} (--auto-steps)")
        if (
            res.status == "INCONCLUSIVE"
            or (res.status == "VACUOUS" and res.phase == "fair_run")
        ) and cur < auto_steps:
            print(
                f"[xiryu] steps={cur}: {res.status} ({res.phase}), trying steps={cur + 1}...",
                file=sys.stderr,
            )
            continue
        return res
    return res  # unreachable


def include_base(xry_path: Path) -> tuple[Path | None, str | None]:
    """(base_dir, source_name) for resolving `include`, or (None, None) when the spec does
    not come from an ordinary file. Decided from the path as typed: /dev/stdin, /dev/fd/N
    and /proc/.../fd/N count as streams even when they are redirected from a regular file
    (`is_file()` follows them to that file, and `include` would then resolve against /dev)."""
    typed = Path(os.path.abspath(xry_path))
    if typed.parts[:2] in (("/", "dev"), ("/", "proc")) or not xry_path.is_file():
        return None, None
    return xry_path.parent, xry_path.name


def run_pipeline(xry_path: Path, auto_steps: int | None = None) -> VerifyResult:
    """Read the spec once and verify exactly the text that was read."""
    text = _read_input(xry_path)
    base_dir, source_name = include_base(xry_path)
    return verify_text(text, base_dir=base_dir, source_name=source_name, auto_steps=auto_steps)


def run_tt_proof(xrytt_path: Path) -> VerifyResult:
    """Read the proof once and give xiryu-tt a private read-only snapshot of exactly those
    bytes. (xiryu-tt opening the path itself would re-read it: a pipe such as /dev/stdin
    would then be at EOF, and a file replaced in between would be checked instead.)"""
    data = _read_input_bytes(xrytt_path)  # unreadable file: ERROR (exit 2), not a REJECTED proof
    tt = _require_kernel(TT_BIN, "xiryu-tt")
    with _private_dir() as tmp:
        snap = tmp / "proof.xrytt"
        snap.write_bytes(data)
        snap.chmod(0o444)
        try:
            code, out, err = _run_tool([tt, str(snap)], "xiryu-tt")
        finally:
            try:
                snap.chmod(0o600)
            except OSError:
                pass
    if code == 0:
        return VerifyResult(status="VERIFIED", mode="tt", detail=out.strip())
    if code == 1:  # parse error, ill-typed or duplicate definition
        parts = [p for p in (out.strip(), err.strip()) if p]
        return VerifyResult(status="REJECTED", mode="tt", detail="\n".join(parts))
    if code == 2:  # usage / IO / internal error (e.g. fresh-name counter overflow): no verdict
        last = _last_line(err)
        raise ToolError("xiryu-tt stopped without a verdict (exit 2)" + (f": {last}" if last else ""))
    raise ToolError(_abnormal("xiryu-tt", code, err))


CTI_TITLE = "Counterexample-to-Induction (CTI) Trace (Step 0 may be unreachable):"
COMPLETENESS_TITLE = "Simple Product Path Witness (completeness bound not yet reached):"


def _format_state(state: dict) -> str:
    shown = []
    for name, value in state.items():
        if isinstance(value, bool):
            if value:
                shown.append(name)
        else:
            shown.append(f"{name}=={value}")
    return ", ".join(shown) if shown else "(none)"


def split_llm_cmd(raw: str) -> list[str]:
    """Split an `--llm-cmd` command string cleanly across POSIX and Windows."""
    if sys.platform != "win32":
        return shlex.split(raw)
    # Windows splitting: preserve backslashes unless escaping `"`, matching CommandLineToArgvW,
    # while still accepting `'...'` and raising ValueError on unclosed quotes.
    out: list[str] = []
    i = 0
    n = len(raw)
    while i < n:
        while i < n and raw[i].isspace():
            i += 1
        if i >= n:
            break
        buf: list[str] = []
        quote: str | None = None
        while i < n:
            ch = raw[i]
            if quote is None and ch.isspace():
                break
            if ch == "\\" and quote != "'":
                bs = 0
                while i < n and raw[i] == "\\":
                    bs += 1
                    i += 1
                if i < n and raw[i] == '"':
                    buf.append("\\" * (bs // 2))
                    if bs % 2 == 1:
                        buf.append('"')
                        i += 1
                        continue
                    continue
                buf.append("\\" * bs)
                continue
            if quote is None and ch in ('"', "'"):
                quote = ch
                i += 1
                continue
            if ch == quote:
                if quote == '"' and i + 1 < n and raw[i + 1] == '"':
                    buf.append('"')
                    i += 2
                    continue
                quote = None
                i += 1
                continue
            buf.append(ch)
            i += 1
        if quote is not None:
            raise ValueError("No closing quotation")
        out.append("".join(buf))
    return out


def format_trace(
    trace: list[dict],
    loop_start: int | None = None,
    title: str = "Counterexample Trace:",
) -> str:
    lines = [title]
    for t, state in enumerate(trace):
        prefix = "  [LOOP START] " if loop_start == t else "               "
        lines.append(f"{prefix}Step {t}: {_format_state(state)}")
    if loop_start is not None:
        last = len(trace) - 1
        # The lasso is closed by state equality, not by an extra transition: the final
        # state *is* the loop-start state, so Steps loop_start..last-1 repeat forever.
        lines.append(
            f"  ---> Step {last} equals Step {loop_start}: Steps {loop_start}..{last - 1} "
            "repeat forever (Liveness violated)"
        )
    return "\n".join(lines)


def print_check_result(res: VerifyResult, full_trace: bool = False) -> int:
    """Print a `check` result in the CLI format; return its exit code.

    Traces are diff-compressed (Step 0 full, then changed variables only) unless `full_trace`;
    the last line is always the one-line scope contract (`[xiryu] Scope: ...; unmodeled: ...`)."""
    import agent_output

    # Everything is formatted before anything is printed (Issue #137): a trace that cannot be formatted is an
    # error of this spec, and no `[xiryu] Result:` line may precede it (a multi-spec run goes on with the next).
    lines = [f"[xiryu] Result: {res.status}"]
    if res.trace:
        if res.status == "INCONCLUSIVE":
            title = COMPLETENESS_TITLE if res.phase == "ltl_completeness" else CTI_TITLE
        else:
            title = "Counterexample Trace:"
        try:
            lines.append(agent_output.format_trace(res.public_trace(), res.loop_start, title, full=full_trace))
        except agent_output.DiffError as e:
            raise XiryuError(str(e)) from e
    if res.detail:
        lines.append(f"[xiryu] Detail: {res.detail}")
    scope, unmodeled = agent_output.scope_contract(
        res.status, res.mode, res.steps, res.phase, len(res.trace) if res.trace else None
    )
    lines.append(agent_output.scope_line(scope, unmodeled))
    code = CHECK_EXIT_CODES[res.status]
    print("\n".join(lines))
    return code


_REAL_DIMACS = _dimacs
_REAL_RUN_TOOL = _run_tool
_REAL_SOLVE_AND_CERTIFY = _solve_and_certify
_REAL_VALIDATED_MODEL = _validated_model
_REAL_FIND_CADICAL = find_cadical
_REAL_REQUIRE_KERNEL = _require_kernel
