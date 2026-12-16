"""Differential harness: pipeline (bmc_compiler + CaDiCaL + kernel) vs reference.

Categories
  match                      verdicts agree (and VIOLATION traces validate)
  OK-induction-inconclusive  pipeline INCONCLUSIVE from a valid inductive-step
                             counterexample, no bad state within N steps
                             (k-induction incompleteness or a deeper violation)
  (VACUOUS must coincide with "no state satisfies init + rules" in the reference, or, at
   phase fair_run of ltl / ltl_complete, with "no fair lasso of exactly `steps` transitions")
  OK-ltl-bound               exact liveness violation, no lasso within the bound,
                             pipeline VERIFIED (bounded-lasso incompleteness)
  OK-ltl-other-convention    pipeline VERIFIED; only a loop-edge T(s_N,s_l) lasso fits
                             the bound (the selected convention is s_N == s_l)
  MISMATCH-*                 unexplained -> compiler bug or reference bug; triage
"""
from __future__ import annotations

import contextlib
import copy
import hashlib
import importlib.util
import os
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO = HERE.parent.parent
FORGE = REPO / "xiryu-forge"
REPROS = HERE / "repros"

if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))
if str(FORGE) not in sys.path:
    sys.path.insert(0, str(FORGE))

import reference as ref  # noqa: E402

import runner
import cnf_runner

_NATIVE_VERIFY = runner.verify_spec


def setup_env(compiler_path: str | None = None):
    """Return the runner module, optionally with an alternative compiler module swapped in
    (fault-injection calibration). CaDiCaL is selected exactly as by the product
    (`runner.find_cadical`: XIRYU_CADICAL, then `cadical` on PATH); nothing here changes
    PATH or the environment."""

    if compiler_path:
        spec = importlib.util.spec_from_file_location("bmc_compiler_under_test", compiler_path)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        runner.compiler = mod
        runner.verify_spec = cnf_runner.verify_spec
    else:
        import bmc_compiler

        runner.compiler = bmc_compiler
        runner.verify_spec = _NATIVE_VERIFY
    return runner


def run_pipeline_text(runner, text: str):
    return runner.verify_text(text)


@contextlib.contextmanager
def materialize(files: dict):
    """Write a multi-file spec ({relative path: text}, entry `main.xry`) to a fresh
    temporary directory (under XIRYU_DIFF_TMP if set) and yield the path of main.xry."""
    with tempfile.TemporaryDirectory(prefix="xiryu-diff-", dir=os.environ.get("XIRYU_DIFF_TMP")) as tmp:
        root = Path(tmp)
        for rel, text in files.items():
            p = root / rel
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_bytes(text.encode("utf-8"))
        yield root / "main.xry"


class PublicNamesUnavailable(Exception):
    pass


def to_public(runner, spec, res, text: str, base_dir: Path | None = None):
    """For a spec with maps, return `res` with its trace rows re-keyed from the product's
    INTERNAL names to PUBLIC names via `compiler.parse_spec(text).public_names` (dict internal ->
    public; a name absent from it is already public). Specs without maps: `res` unchanged.
    Raises PublicNamesUnavailable when a map spec has a trace but the product Spec carries no
    `public_names`."""
    if not getattr(spec, "maps", None) or res is None or not getattr(res, "trace", None):
        return res
    comp = runner.compiler
    psp = comp.parse_spec(text, base_dir=base_dir) if base_dir is not None else comp.parse_spec(text)
    pn = getattr(psp, "public_names", None)
    if pn is None:
        raise PublicNamesUnavailable("product Spec has no `public_names`")
    out = copy.copy(res)
    out.trace = [{pn.get(k, k): v for k, v in row.items()} for row in res.trace]
    return out


def _judge(spec, rv: dict, res) -> tuple[str, str]:
    # VACUOUS (phase sanity) <=> no state satisfies init + rules (checked before any verdict).
    # VACUOUS (phase fair_run, ltl / ltl_complete only) <=> initial states exist but no fair
    # lasso with exactly `steps` transitions starts in one (property ignored).
    ltl = spec.mode in ("ltl", "ltl_complete")
    if res.status == "VACUOUS":
        if res.phase == "sanity":
            if rv["vacuous"]:
                return "match", "vacuous (no initial state)"
            return "MISMATCH-vacuous-spurious", "pipeline VACUOUS but the reference has an initial state"
        if res.phase == "fair_run" and ltl:
            if rv["vacuous"]:
                return "MISMATCH-vacuous-phase", "no initial state, but pipeline reported VACUOUS at fair_run"
            if not rv["fair_run"]:
                return "match", "vacuous (no fair run with `steps` transitions)"
            return "MISMATCH-fair-run-spurious", "pipeline VACUOUS (fair_run) but the reference has a fair lasso"
        return "MISMATCH-vacuous-phase", f"VACUOUS at phase {res.phase!r} in mode {spec.mode}"
    if rv["vacuous"]:
        return "MISMATCH-vacuous-missed", f"no initial state in the reference but pipeline={res.status}"
    if ltl and not rv["fair_run"]:
        return "MISMATCH-fair-run-missed", (f"no fair lasso with {spec.steps} transitions in the reference "
                                            f"but pipeline={res.status} (phase {res.phase})")
    if res.status == "INCONCLUSIVE":
        if spec.mode == "ltl_complete":
            if res.phase != "ltl_completeness":
                return "MISMATCH-inconclusive", f"mode={spec.mode} phase={res.phase}"
            ok, why = ref.validate_trace(spec, res.phase, res.trace, res.loop_start, rv)
            if not ok:
                return "MISMATCH-bad-trace", f"phase={res.phase}: {why}"
            if rv["bounded_eq"]:
                return "MISMATCH-ltl-missed-lasso", "bounded fair lasso exists within N steps but INCONCLUSIVE"
            return "OK-ltl-completeness-bound", f"exact={rv['exact']} {why}"
        # Only legal for a failed k-induction step after all base cases passed.
        if spec.mode != "induction" or res.phase != "inductive_step":
            return "MISMATCH-inconclusive", f"mode={spec.mode} phase={res.phase}"
        ok, why = ref.validate_trace(spec, res.phase, res.trace, res.loop_start, rv)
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
        ok, why = ref.validate_trace(spec, res.phase, res.trace, res.loop_start, rv)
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
    if mode == "ltl_complete":
        exact, be = rv["exact"], rv["bounded_eq"]
        if viol:
            if not (exact and be):
                return "MISMATCH-ltl-ref", f"valid lasso ({why}) but reference exact={exact} be={be}"
            return "match", why
        if be:
            return "MISMATCH-ltl-missed-lasso", f"VERIFIED but a bounded fair s_N==s_l lasso exists"
        if exact:
            return "MISMATCH-ltl-complete-unsound", "VERIFIED in ltl_complete although exact liveness violation exists"
        return "match", ""
    # ltl: the selected convention (s_N == s_l, one query at depth N = steps) is the
    # pass/fail oracle; the loop-edge convention T(s_N, s_l) is only a diagnostic.
    exact, bt, be = rv["exact"], rv["bounded_trans"], rv["bounded_eq"]
    if viol:
        if not (exact and be):
            return "MISMATCH-ltl-ref", f"valid lasso ({why}) but reference exact={exact} be={be}"
        return "match", why
    if be:
        return "MISMATCH-ltl-missed-lasso", f"VERIFIED but a bounded s_N==s_l lasso exists (bt={bt})"
    if bt:
        return "OK-ltl-other-convention", "only a loop-edge T(s_N,s_l) lasso fits the bound (diagnostic)"
    if exact:
        return "OK-ltl-bound", "liveness violated only by lassos longer than the bound"
    return "match", ""


def classify(text: str, runner, tags=(), files: dict | None = None) -> tuple[str, str, object]:
    """Category of one spec. With `files` (multi-file spec, `text` == files["main.xry"])
    the files are written to a temporary directory; the reference expands the includes
    relative to main.xry and the pipeline reads main.xry by path (runner.run_pipeline),
    so `include` is resolved exactly as for a spec given on the command line."""
    if files:
        with materialize(files) as main:
            return _classify(text, runner, tags, main)
    return _classify(text, runner, tags, None)


def _classify(text: str, runner, tags, path: Path | None) -> tuple[str, str, object]:
    base = dict(base_dir=path.parent, source_name=path.name) if path is not None else {}

    def pipeline():
        return runner.run_pipeline(path) if path is not None else run_pipeline_text(runner, text)

    try:
        spec = ref.parse_spec(text, **base)
    except ref.SpecError as e:
        if "invalid" not in tags:
            return "GEN-invalid", str(e), None
        try:
            res = pipeline()
        except ValueError as pe:
            return "OK-both-reject", f"ref: {e} | compiler: {pe}", None
        except Exception as pe:  # noqa: BLE001
            return "MISMATCH-reject-crash", f"{type(pe).__name__}: {pe}", None
        return "MISMATCH-accepts-invalid", f"ref: {e} | pipeline: {res.status}", res
    rv = ref.verdicts(spec)
    try:
        res = pipeline()
    except ValueError as e:
        if "undoc" in tags:
            return "OK-rejected-undoc", str(e), None
        return "MISMATCH-pipeline-exception", f"ValueError: {e}", None
    except Exception as e:  # noqa: BLE001
        return "MISMATCH-pipeline-exception", f"{type(e).__name__}: {e}", None
    if res.status == "REJECTED":
        return "MISMATCH-rejected", res.detail[:200], res
    try:
        res = to_public(runner, spec, res, text, path.parent if path is not None else None)
    except PublicNamesUnavailable as e:
        return "MISMATCH-no-public-names", str(e), res
    # Precedence and associativity are documented (not > and > or > -> > <->), so a
    # disagreement on unparenthesised operators is a MISMATCH, never an ambiguity.
    cat, why = _judge(spec, rv, res)
    return cat, why, res


# ---------------------------------------------------------------- shrinking
HEADER = ("mode", "steps", "var", "enum", "int", "map", "set")


def _still(text, runner, cat, tags):
    return classify(text, runner, tags)[0] == cat


def shrink(text: str, runner, cat: str, tags=()) -> str:
    lines = [l.rstrip("\r") for l in text.split("\n") if l.strip() and not l.strip().startswith("#")]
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
            if lines[i].split()[0] in ("var", "enum", "int", "map", "set"):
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
