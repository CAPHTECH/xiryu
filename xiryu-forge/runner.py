import os
import shutil
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path
from bmc_compiler import CompiledCNF, XrySpecError, compile_sanity_check, compile_xry

KERNEL_BIN = Path(__file__).parent.parent / "xiryu-kernel/target/debug/xiryu-kernel"
TT_BIN = Path(__file__).parent.parent / "xiryu-kernel/target/debug/xiryu-tt"

CADICAL_INSTALL_HINT = (
    "install it (Debian/Ubuntu: `sudo apt install cadical`, macOS: `brew install cadical`) "
    "or set XIRYU_CADICAL to the cadical binary path"
)


class XiryuError(RuntimeError):
    """Setup/usage problem, not a verification result. The CLI prints
    `[xiryu] ERROR: <msg>` and exits 2."""


class ToolNotFoundError(XiryuError):
    """A required external binary (CaDiCaL or a kernel) is missing."""


class InputFileError(XiryuError):
    """The spec/proof file given on the command line cannot be read."""


class SolverError(XiryuError):
    """CaDiCaL ended with something other than SAT (10) or UNSAT (20)."""


# Status -> exit code of `check` (and `forge`). Documented in README "Results and exit codes".
#   VERIFIED      0  kernel accepted every UNSAT certificate (bounded for bmc / ltl)
#   VIOLATION     1  counterexample from `init` (SAT model; not kernel-checked)
#   SPEC ERROR    2  invalid .xry (XrySpecError; printed by the CLI, no Result line)
#   ERROR         2  missing tool / unreadable file / solver failure (XiryuError)
#   INCONCLUSIVE  3  k-induction step failed: no counterexample within `steps`, no proof either
#   VACUOUS       3  init + rule constraints are contradictory: any VERIFIED would be meaningless
#   REJECTED      4  the kernel refused the solver's UNSAT certificate: no conclusion
CHECK_EXIT_CODES = {"VERIFIED": 0, "VIOLATION": 1, "INCONCLUSIVE": 3, "VACUOUS": 3, "REJECTED": 4}


def find_cadical() -> str:
    env_path = os.environ.get("XIRYU_CADICAL")
    if env_path:
        if os.path.isfile(env_path) and os.access(env_path, os.X_OK):
            return env_path
        raise ToolNotFoundError(
            f"XIRYU_CADICAL={env_path} is not an executable file; {CADICAL_INSTALL_HINT}"
        )
    found = shutil.which("cadical")
    if found is None:
        raise ToolNotFoundError(f"CaDiCaL SAT solver not found on PATH; {CADICAL_INSTALL_HINT}")
    return found


def _require_kernel(bin_path: Path) -> str:
    if not (bin_path.is_file() and os.access(bin_path, os.X_OK)):
        raise ToolNotFoundError(
            f"kernel binary not built: {bin_path} (run `cd xiryu-kernel && cargo build`)"
        )
    return str(bin_path)


@dataclass
class VerifyResult:
    status: str  # "VERIFIED" | "VIOLATION" | "INCONCLUSIVE" | "VACUOUS" | "REJECTED"
    mode: str = "bmc"
    phase: str = ""
    trace: list[dict[str, bool]] | None = None
    loop_start: int | None = None
    detail: str = ""


def _write_cnf(path: Path, compiled: CompiledCNF) -> None:
    lines = [f"p cnf {compiled.num_vars} {len(compiled.clauses)}"]
    for c in compiled.clauses:
        lines.append(" ".join(map(str, c)) + " 0")
    path.write_text("\n".join(lines) + "\n")


def _parse_model(stdout: str, compiled: CompiledCNF) -> tuple[list[dict[str, bool]], int | None]:
    assignment: dict[int, bool] = {}
    for line in stdout.splitlines():
        if line.startswith("v "):
            for tok in line[2:].split():
                lit = int(tok)
                if lit != 0:
                    assignment[abs(lit)] = lit > 0

    trace = [
        {v: assignment.get(compiled.id_map[(t, v)], False) for v in compiled.vars_list}
        for t in range(compiled.steps + 1)
    ]
    loop_start = None
    for l, lv in compiled.loop_vars.items():
        if assignment.get(lv, False):
            loop_start = l
            break
    return trace, loop_start


def _solve_and_certify(
    compiled: CompiledCNF,
) -> tuple[str, list[dict[str, bool]] | None, int | None, str]:
    """("SAT", trace, loop_start, "") | ("UNSAT", None, None, kernel stdout) |
    ("REJECTED", None, None, kernel stderr). "UNSAT" is returned only after the kernel
    accepted CaDiCaL's DRAT proof."""
    with tempfile.TemporaryDirectory() as tmp:
        tmp_dir = Path(tmp)
        cnf_path = tmp_dir / "problem.cnf"
        drat_path = tmp_dir / "proof.drat"
        _write_cnf(cnf_path, compiled)

        solver_res = subprocess.run(
            [find_cadical(), "--no-binary", str(cnf_path), str(drat_path)],
            capture_output=True,
            text=True,
        )
        if solver_res.returncode == 10:
            trace, loop_start = _parse_model(solver_res.stdout, compiled)
            return "SAT", trace, loop_start, ""
        if solver_res.returncode != 20:
            msg = (solver_res.stderr or solver_res.stdout).strip().splitlines()
            raise SolverError(
                f"CaDiCaL exited with code {solver_res.returncode}"
                + (f": {msg[-1]}" if msg else "")
            )

        kernel_res = subprocess.run(
            [_require_kernel(KERNEL_BIN), str(cnf_path), str(drat_path)],
            capture_output=True,
            text=True,
        )
        if kernel_res.returncode == 0:
            return "UNSAT", None, None, kernel_res.stdout.strip()
        return "REJECTED", None, None, kernel_res.stderr.strip()


def _read_input(path: Path) -> str:
    try:
        return path.read_text()
    except OSError as e:
        raise InputFileError(f"cannot read {path}: {e.strerror or e}") from e
    except UnicodeDecodeError as e:
        raise InputFileError(f"cannot read {path}: not UTF-8 text ({e.reason})") from e


def _compile(text: str):
    """Compile; every parse failure becomes XrySpecError (never a traceback)."""
    try:
        mode, phases = compile_xry(text)
        sanity = compile_sanity_check(text)
    except XrySpecError:
        raise
    except (ValueError, IndexError, KeyError) as e:  # malformed input the parser did not anticipate
        raise XrySpecError(f"malformed spec ({type(e).__name__}: {e})") from e
    return mode, phases, sanity


def run_pipeline(xry_path: Path) -> VerifyResult:
    mode, phases, sanity = _compile(_read_input(xry_path))
    # `steps` as written in the spec (the inductive step uses steps + 1 transitions).
    steps = phases[-1][1].steps - 1 if mode == "induction" else phases[-1][1].steps

    # Vacuity check: init + rules at step 0 must be satisfiable. SAT is the good outcome
    # here; UNSAT means every verdict below would be vacuously VERIFIED. That UNSAT claim
    # is certified by the kernel like every other one.
    sanity_status, _, _, sanity_detail = _solve_and_certify(sanity)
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

    for phase_name, compiled in phases:
        status, trace, loop_start, detail = _solve_and_certify(compiled)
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
        return VerifyResult(
            status="VIOLATION", mode=mode, phase=phase_name, trace=trace, loop_start=loop_start
        )
    if mode == "induction":
        msg = "INFINITE-STEP VERIFIED (k-Induction)"
    elif mode == "ltl":
        msg = f"NO LASSO WITHIN {steps} STEPS (bounded LTL)"
    else:
        msg = f"VERIFIED UP TO {steps} STEPS (BMC)"
    return VerifyResult(status="VERIFIED", mode=mode, detail=msg)


def run_tt_proof(xrytt_path: Path) -> VerifyResult:
    _read_input(xrytt_path)  # unreadable file: ERROR (exit 2), not a REJECTED proof
    res = subprocess.run(
        [_require_kernel(TT_BIN), str(xrytt_path)],
        capture_output=True,
        text=True,
    )
    if res.returncode == 0:
        return VerifyResult(status="VERIFIED", mode="tt", detail=res.stdout.strip())
    return VerifyResult(status="REJECTED", mode="tt", detail=res.stderr.strip())


CTI_TITLE = "Counterexample-to-Induction (CTI) Trace (Step 0 may be unreachable):"


def format_trace(
    trace: list[dict[str, bool]],
    loop_start: int | None = None,
    title: str = "Counterexample Trace:",
) -> str:
    lines = [title]
    for t, state in enumerate(trace):
        active = [k.replace("__", "==") for k, v in state.items() if v]
        prefix = "  [LOOP START] " if loop_start == t else "               "
        lines.append(f"{prefix}Step {t}: {', '.join(active) if active else '(none)'}")
    if loop_start is not None:
        lines.append(f"  ---> Infinite loop back to Step {loop_start} (Liveness violated)")
    return "\n".join(lines)


def print_check_result(res: VerifyResult) -> int:
    """Print a `check` result in the CLI format; return its exit code."""
    print(f"[xiryu] Result: {res.status}")
    if res.trace:
        title = CTI_TITLE if res.status == "INCONCLUSIVE" else "Counterexample Trace:"
        print(format_trace(res.trace, res.loop_start, title))
    if res.detail:
        print(f"[xiryu] Detail: {res.detail}")
    return CHECK_EXIT_CODES[res.status]
