import os
import shutil
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path
from bmc_compiler import CompiledCNF, compile_xry

KERNEL_BIN = Path(__file__).parent.parent / "xiryu-kernel/target/debug/xiryu-kernel"
TT_BIN = Path(__file__).parent.parent / "xiryu-kernel/target/debug/xiryu-tt"

CADICAL_INSTALL_HINT = (
    "install it (Debian/Ubuntu: `sudo apt install cadical`, macOS: `brew install cadical`) "
    "or set XIRYU_CADICAL to the cadical binary path"
)


class ToolNotFoundError(RuntimeError):
    """A required external binary (CaDiCaL or a kernel) is missing."""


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
    status: str  # "VERIFIED" | "VIOLATION" | "REJECTED"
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


def _verify_single(compiled: CompiledCNF) -> tuple[str, list[dict[str, bool]] | None, int | None, str]:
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
            return "VIOLATION", trace, loop_start, ""
        if solver_res.returncode != 20:
            raise RuntimeError(f"CaDiCaL error: {solver_res.stderr}")

        kernel_res = subprocess.run(
            [_require_kernel(KERNEL_BIN), str(cnf_path), str(drat_path)],
            capture_output=True,
            text=True,
        )
        if kernel_res.returncode == 0:
            return "VERIFIED", None, None, kernel_res.stdout.strip()
        return "REJECTED", None, None, kernel_res.stderr.strip()


def run_pipeline(xry_path: Path) -> VerifyResult:
    mode, phases = compile_xry(xry_path.read_text())
    for phase_name, compiled in phases:
        status, trace, loop_start, detail = _verify_single(compiled)
        if status != "VERIFIED":
            return VerifyResult(
                status=status,
                mode=mode,
                phase=phase_name,
                trace=trace,
                loop_start=loop_start,
                detail=detail,
            )
    if mode == "induction":
        msg = "INFINITE-STEP VERIFIED (k-Induction)"
    elif mode == "ltl":
        msg = "LIVENESS VERIFIED (LTL Lasso-Free)"
    else:
        msg = "VERIFIED (BMC)"
    return VerifyResult(status="VERIFIED", mode=mode, detail=msg)


def run_tt_proof(xrytt_path: Path) -> VerifyResult:
    res = subprocess.run(
        [_require_kernel(TT_BIN), str(xrytt_path)],
        capture_output=True,
        text=True,
    )
    if res.returncode == 0:
        return VerifyResult(status="VERIFIED", mode="tt", detail=res.stdout.strip())
    return VerifyResult(status="REJECTED", mode="tt", detail=res.stderr.strip())


def format_trace(trace: list[dict[str, bool]], loop_start: int | None = None) -> str:
    lines = ["Counterexample Trace:"]
    for t, state in enumerate(trace):
        active = [k.replace("__", "==") for k, v in state.items() if v]
        prefix = "  [LOOP START] " if loop_start == t else "               "
        lines.append(f"{prefix}Step {t}: {', '.join(active) if active else '(none)'}")
    if loop_start is not None:
        lines.append(f"  ---> Infinite loop back to Step {loop_start} (Liveness violated)")
    return "\n".join(lines)
