"""Differential harness: pipeline (bmc_compiler + CaDiCaL + kernel) vs reference.

Categories
  match                      verdicts agree (and VIOLATION traces validate)
  OK-induction-inconclusive  pipeline INCONCLUSIVE from a valid inductive-step
                             counterexample, no bad state within N steps
                             (k-induction incompleteness or a deeper violation)
  (VACUOUS must coincide with "no state satisfies init + rules" in the reference)
  OK-ltl-bound               exact liveness violation, no lasso within the bound,
                             pipeline VERIFIED (bounded-lasso incompleteness)
  AMBIG-*                    disagreement explained by an undocumented choice
  MISMATCH-*                 unexplained -> compiler bug or reference bug; triage
"""
from __future__ import annotations

import hashlib
import importlib.util
import os
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO = HERE.parent.parent
FORGE = REPO / "xiryu-forge"
DEFAULT_CADICAL_DIR = "/tmp/claude-1000/s/239836389636/scratchpad/cadical/root/usr/bin"
REPROS = HERE / "repros"

if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))
if str(FORGE) not in sys.path:
    sys.path.insert(0, str(FORGE))

import reference as ref  # noqa: E402

ALT_PARSES = [("flat", "right"), ("or", "right"), ("std", "left"), ("flat", "left"), ("or", "left")]


def setup_env(compiler_path: str | None = None, cadical_dir: str | None = None):
    """Prepare PATH for cadical and optionally swap in an alternative compiler module
    (used for fault-injection calibration). Returns the runner module."""
    cdir = cadical_dir or os.environ.get("XIRYU_CADICAL_DIR", DEFAULT_CADICAL_DIR)
    if cdir and cdir not in os.environ.get("PATH", "").split(os.pathsep):
        os.environ["PATH"] = cdir + os.pathsep + os.environ.get("PATH", "")
    import runner  # noqa: WPS433

    if compiler_path:
        spec = importlib.util.spec_from_file_location("bmc_compiler_under_test", compiler_path)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        runner.compile_xry = mod.compile_xry
    else:
        import bmc_compiler

        runner.compile_xry = bmc_compiler.compile_xry
    return runner


def run_pipeline_text(runner, text: str):
    with tempfile.NamedTemporaryFile("w", suffix=".xry", delete=False,
                                     dir=os.environ.get("XIRYU_DIFF_TMP")) as fh:
        fh.write(text)
        p = Path(fh.name)
    try:
        return runner.run_pipeline(p)
    finally:
        p.unlink(missing_ok=True)


def _judge(spec, rv: dict, res) -> tuple[str, str]:
    # VACUOUS <=> no state satisfies init + rules (checked before any verdict).
    if res.status == "VACUOUS":
        if rv["vacuous"]:
            return "match", "vacuous"
        return "MISMATCH-vacuous-spurious", "pipeline VACUOUS but the reference has an initial state"
    if rv["vacuous"]:
        return "MISMATCH-vacuous-missed", f"no initial state in the reference but pipeline={res.status}"
    if res.status == "INCONCLUSIVE":
        # Only legal for a failed k-induction step after all base cases passed.
        if spec.mode != "induction" or res.phase != "inductive_step":
            return "MISMATCH-inconclusive", f"mode={spec.mode} phase={res.phase}"
        ok, why = ref.validate_trace(spec, res.phase, res.trace, res.loop_start)
        if not ok:
            return "MISMATCH-bad-trace", f"phase={res.phase}: {why}"
        if rv["bmc_prefix"]:
            return "MISMATCH-inconclusive-missed-base", "bad state reachable within N steps but INCONCLUSIVE"
        if not rv[f"step_fail_k{spec.steps + 1}"]:
            return "MISMATCH-induction-step-spurious", "INCONCLUSIVE but the reference induction step holds"
        # Safe system (k-induction incompleteness) or a violation deeper than N steps.
        return "OK-induction-inconclusive", f"exact={rv['exact']} {why}"
    viol = res.status == "VIOLATION"
    if viol:
        ok, why = ref.validate_trace(spec, res.phase, res.trace, res.loop_start)
        if not ok:
            return "MISMATCH-bad-trace", f"phase={res.phase}: {why}"
    else:
        why = ""
    mode = spec.mode
    if mode == "bmc":
        exp = rv["bmc_prefix"]
        if viol == exp:
            return "match", why
        if not viol and exp and not rv["bmc_fullpath"]:
            # README: "safety up to K steps" -> a bad state reached at depth <= K counts even if
            # the run cannot be extended to K transitions.
            return "MISMATCH-bmc-deadlock-unsound", "VERIFIED but bad state reachable within N steps on a run that cannot be extended to N"
        return "MISMATCH-bmc", f"pipeline={res.status} prefix={exp} fullpath={rv['bmc_fullpath']}"
    if mode == "induction":
        exact = rv["exact"]
        step_fail = rv[f"step_fail_k{spec.steps + 1}"]
        if viol and res.phase != "base_case":
            # an inductive-step counterexample must be reported INCONCLUSIVE, not VIOLATION
            return "MISMATCH-induction-step-as-violation", f"phase={res.phase}: {why}"
        if viol and not exact:
            return "MISMATCH-induction", f"phase={res.phase} VIOLATION on safe system (step_fail={step_fail}): {why}"
        if viol:
            return "match", f"phase={res.phase} {why}".strip()
        if exact:
            return "MISMATCH-induction-unsound", (f"VERIFIED but bad reachable (bmc_prefix={rv['bmc_prefix']} "
                                                  f"bmc_fullpath={rv['bmc_fullpath']})")
        if step_fail:
            return "MISMATCH-induction-step", "VERIFIED although the (k=steps+1)-induction step fails in the reference"
        return "match", ""
    # ltl
    exact, bt, be = rv["exact"], rv["bounded_trans"], rv["bounded_eq"]
    if viol:
        if not exact or ("s_N==s_l" in why and not be) or ("T(s_N,s_l)" in why and not bt):
            return "MISMATCH-ltl-ref", f"valid lasso ({why}) but reference exact={exact} bt={bt} be={be}"
        return "match", why
    if bt and not be:
        return "AMBIG-ltl-loop-convention", "lasso exists with loop edge T(s_N,s_l) but not with s_N==s_l"
    if bt:
        return "MISMATCH-ltl-missed-lasso", f"VERIFIED but bounded lasso exists (bt={bt} be={be})"
    if exact:
        return "OK-ltl-bound", "liveness violated only by lassos longer than the bound"
    return "match", ""


def classify(text: str, runner, tags=()) -> tuple[str, str, object]:
    try:
        spec = ref.parse_spec(text)
    except ref.SpecError as e:
        if "invalid" not in tags:
            return "GEN-invalid", str(e), None
        try:
            res = run_pipeline_text(runner, text)
        except ValueError as pe:
            return "OK-both-reject", f"ref: {e} | compiler: {pe}", None
        except Exception as pe:  # noqa: BLE001
            return "MISMATCH-reject-crash", f"{type(pe).__name__}: {pe}", None
        return "MISMATCH-accepts-invalid", f"ref: {e} | pipeline: {res.status}", res
    rv = ref.verdicts(spec)
    try:
        res = run_pipeline_text(runner, text)
    except ValueError as e:
        if "undoc" in tags:
            return "OK-rejected-undoc", str(e), None
        return "MISMATCH-pipeline-exception", f"ValueError: {e}", None
    except Exception as e:  # noqa: BLE001
        return "MISMATCH-pipeline-exception", f"{type(e).__name__}: {e}", None
    if res.status == "REJECTED":
        return "MISMATCH-rejected", res.detail[:200], res
    cat, why = _judge(spec, rv, res)
    if cat.startswith("MISMATCH") and "probe" in tags:
        for prec, imp in ALT_PARSES:
            try:
                alt = ref.parse_spec(text, prec, imp)
            except ref.SpecError:
                continue
            acat, _ = _judge(alt, ref.verdicts(alt), res)
            if not acat.startswith("MISMATCH"):
                return f"AMBIG-precedence", f"pipeline agrees with parse prec={prec} imp={imp}; {cat}: {why}", res
    return cat, why, res


# ---------------------------------------------------------------- shrinking
HEADER = ("mode", "steps", "var", "enum", "int")


def _still(text, runner, cat, tags):
    return classify(text, runner, tags)[0] == cat


def shrink(text: str, runner, cat: str, tags=()) -> str:
    lines = [l for l in text.splitlines() if l.strip() and not l.strip().startswith("#")]
    changed = True
    while changed:
        changed = False
        # 1. drop whole constraint/property lines
        for i in range(len(lines)):
            if lines[i].split()[0] in HEADER:
                continue
            cand = lines[:i] + lines[i + 1:]
            if _still("\n".join(cand) + "\n", runner, cat, tags):
                lines, changed = cand, True
                break
        if changed:
            continue
        # 2. lower steps
        for i, l in enumerate(lines):
            if l.startswith("steps "):
                n = int(l.split()[1])
                for m in range(0, n):
                    cand = lines[:i] + [f"steps {m}"] + lines[i + 1:]
                    if _still("\n".join(cand) + "\n", runner, cat, tags):
                        lines, changed = cand, True
                        break
        if changed:
            continue
        # 3. drop declarations / enum values
        for i in range(len(lines)):
            if lines[i].split()[0] in ("var", "enum", "int"):
                cand = lines[:i] + lines[i + 1:]
                if _still("\n".join(cand) + "\n", runner, cat, tags):
                    lines, changed = cand, True
                    break
        if changed:
            continue
        # 4. delete one literal plus an adjacent binary operator inside an expression
        for i, l in enumerate(lines):
            toks = l.split()
            if toks[0] in HEADER:
                continue
            for j in range(1, len(toks)):
                for lo, hi in ((j, j + 2), (j - 1, j + 1)):
                    if lo < 1 or hi > len(toks):
                        continue
                    seg = toks[lo:hi]
                    if not any(t in ("and", "or", "->") for t in seg):
                        continue
                    cand_l = " ".join(toks[:lo] + toks[hi:])
                    cand = lines[:i] + [cand_l] + lines[i + 1:]
                    if _still("\n".join(cand) + "\n", runner, cat, tags):
                        lines, changed = cand, True
                        break
                if changed:
                    break
                if toks[j] == "not":  # drop a negation
                    cand = lines[:i] + [" ".join(toks[:j] + toks[j + 1:])] + lines[i + 1:]
                    if _still("\n".join(cand) + "\n", runner, cat, tags):
                        lines, changed = cand, True
                        break
            if changed:
                break
    return "\n".join(lines) + "\n"


def save_repro(text: str, cat: str, why: str, origin: str, tags=()) -> Path:
    REPROS.mkdir(exist_ok=True)
    h = hashlib.sha1(text.encode()).hexdigest()[:10]
    p = REPROS / f"{cat}_{h}.xry"
    p.write_text(f"# category-when-found: {cat}\n# detail: {why}\n# origin: {origin}\n"
                 f"# tags: {' '.join(tags)}\n" + text)
    return p


def load_repro(p: Path) -> tuple[str, tuple]:
    text = p.read_text()
    tags = ()
    for line in text.splitlines():
        if line.startswith("# tags:"):
            tags = tuple(line[len("# tags:"):].split())
    return text, tags
