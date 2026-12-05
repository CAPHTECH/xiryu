"""Domain DSL runtime, live differential acceptance gate, and independence checks.

A domain DSL package under `domains/<name>/` lowers domain-specific specs into `.xry` IR,
then verifies them via the existing trusted pipeline (`bmc_compiler` -> CaDiCaL -> `xiryu-kernel`).

Security & trust boundary:
- There is NO trusted persisted receipt (`.gate.json` is not used or trusted for authorization).
  `domain verify` and `check --domain` run the acceptance gate live in the same invocation and
  execute only the exact in-memory `translator.py` bytes validated by that gate run.
- `run_domain_gate` always tests BOTH a fixed deterministic seed and a fresh random seed per
  invocation, printing both seeds and reproducing instructions on any mismatch.
- `check_independence` performs static AST import/call checks plus a heuristic check that
  `translator.py` and `reference.py` do not share regex pattern literals.
"""
from __future__ import annotations

import ast
import collections
import importlib.util
import inspect
import json
import multiprocessing as mp
import re
import secrets
import sys
import tempfile
import time
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

import domain_tv
import runner
from bmc_compiler import XrySpecError
from runner import VerifyResult, XiryuError, _read_input

DOMAINS_DIR = Path(__file__).resolve().parent.parent / "domains"
DOMAIN_NAME_RE = re.compile(r"^[a-z][a-z0-9_-]{0,63}$")

MIN_GATE_COUNT = 50
MIN_FRESH_COUNT = 25
DEFAULT_GATE_COUNT = 150
DEFAULT_FRESH_COUNT = 100
DEFAULT_GATE_SEED = 2026

LIVE_GATE_FIXED_COUNT = 100
LIVE_GATE_FRESH_COUNT = 50

MIN_FAULTS = 3
MIN_SEMANTIC_MUTANTS = 3
MIN_SUFFICIENCY_HITS = 3

_SNAPSHOT_FILES = ("translator.py", "reference.py", "generator.py", "faults.py")

REQUIRED_FILES = (
    "spec.md",
    "domain.json",
    "translator.py",
    "reference.py",
    "generator.py",
    "faults.py",
    "examples/manifest.json",
)
VALID_ORACLE_STATUSES = frozenset({"VERIFIED", "VIOLATION", "VACUOUS", "SPEC ERROR"})

_FORBIDDEN_REF_IMPORTS = frozenset(
    {
        "translator",
        "faults",
        "bmc_compiler",
        "runner",
        "mutator",
        "forge",
        "domain_engine",
        "domain_forge",
        "domain_tv",
    }
)
_FORBIDDEN_TRANS_IMPORTS = frozenset({"reference", "faults", "generator"})
_FORBIDDEN_CALLS = frozenset({"exec", "eval", "__import__"})
_RE_PATTERN_FUNCS = frozenset(
    {
        "re.compile",
        "re.match",
        "re.fullmatch",
        "re.search",
        "re.split",
        "re.findall",
        "re.finditer",
        "re.sub",
        "re.subn",
    }
)


class UntrustedCodeError(RuntimeError):
    """Untrusted domain code (translator/reference/generator/faults) raised a BaseException
    that is not an Exception (SystemExit, KeyboardInterrupt, GeneratorExit, ...).

    It is converted to this ordinary exception so it can never escape as the CLI's exit status.
    """


def _describe_exc(e: BaseException) -> str:
    msg = " ".join(str(e).split())
    return f"{type(e).__name__}" + (f": {msg[:300]}" if msg else "")


def validate_domain_name(name: str) -> str:
    if not isinstance(name, str) or not DOMAIN_NAME_RE.fullmatch(name):
        raise XiryuError(
            f"invalid domain name {name!r}: must match ^[a-z][a-z0-9_-]{{0,63}}$"
        )
    return name


def resolve_domain_dir(name: str, domains_dir: Path = DOMAINS_DIR) -> Path:
    validate_domain_name(name)
    return domains_dir / name


def _missing_required_files(domain_dir: Path) -> list[str]:
    return [rel for rel in REQUIRED_FILES if not (domain_dir / rel).is_file()]


def _imported_roots(tree: ast.AST) -> set[str]:
    roots: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                roots.add(alias.name.split(".")[0])
                roots.add(alias.name)
        elif isinstance(node, ast.ImportFrom):
            if node.module:
                roots.add(node.module.split(".")[0])
                roots.add(node.module)
            if node.level > 0 and node.module is None:
                for alias in node.names:
                    roots.add(alias.name)
    return roots


def _call_name(node: ast.Call) -> str:
    fn = node.func
    if isinstance(fn, ast.Name):
        return fn.id
    if isinstance(fn, ast.Attribute):
        parts = [fn.attr]
        cur = fn.value
        while isinstance(cur, ast.Attribute):
            parts.append(cur.attr)
            cur = cur.value
        if isinstance(cur, ast.Name):
            parts.append(cur.id)
        return ".".join(reversed(parts))
    return ""


def _extract_regex_literals(tree: ast.AST) -> set[str]:
    """Heuristic extraction of regex pattern strings passed to `re.*` calls."""
    str_bindings: dict[str, str] = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.Assign) and len(node.targets) == 1:
            tgt = node.targets[0]
            if (
                isinstance(tgt, ast.Name)
                and isinstance(node.value, ast.Constant)
                and isinstance(node.value.value, str)
            ):
                str_bindings[tgt.id] = node.value.value

    patterns: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            cname = _call_name(node)
            if cname in _RE_PATTERN_FUNCS and node.args:
                arg0 = node.args[0]
                if isinstance(arg0, ast.Constant) and isinstance(arg0.value, str):
                    patterns.add(arg0.value)
                elif isinstance(arg0, ast.Name) and arg0.id in str_bindings:
                    patterns.add(str_bindings[arg0.id])
    return patterns


def check_independence(domain_dir: Path, sources: dict[str, str] | None = None) -> list[str]:
    """Check independence of `reference.py` and `translator.py`.

    Performs static AST import/call checks plus a heuristic check that `translator.py`
    and `reference.py` do not share regex pattern literals.
    If `sources` maps "reference.py"/"translator.py" to source text, that exact text is
    checked instead of re-reading the files (the live gate passes its in-memory snapshot).
    """
    errors: list[str] = []
    ref_path = domain_dir / "reference.py"
    trans_path = domain_dir / "translator.py"
    parsed_trees: dict[str, ast.AST] = {}

    for label, path in (("reference.py", ref_path), ("translator.py", trans_path)):
        try:
            src = sources[label] if sources is not None else path.read_text(encoding="utf-8")
            tree = ast.parse(src, filename=str(path))
            parsed_trees[label] = tree
        except (OSError, UnicodeDecodeError, SyntaxError) as e:
            errors.append(f"{label} could not be parsed: {e}")
            continue

        roots = _imported_roots(tree)
        forbidden = _FORBIDDEN_REF_IMPORTS if label == "reference.py" else _FORBIDDEN_TRANS_IMPORTS
        for mod in sorted(roots):
            base = mod.split(".")[0]
            if base in forbidden or mod in forbidden or mod.startswith("domains."):
                errors.append(f"{label} must not import {mod!r}")
            if label == "reference.py" and base == "importlib":
                errors.append("reference.py must not import 'importlib'")

        if label == "reference.py":
            for node in ast.walk(tree):
                if isinstance(node, ast.Call):
                    cname = _call_name(node)
                    if cname in _FORBIDDEN_CALLS or cname.startswith("importlib."):
                        errors.append(f"reference.py must not call {cname!r}")
                elif isinstance(node, ast.Constant) and isinstance(node.value, str):
                    if "translator.py" in node.value:
                        errors.append("reference.py must not reference 'translator.py'")

    if "reference.py" in parsed_trees and "translator.py" in parsed_trees:
        ref_res = _extract_regex_literals(parsed_trees["reference.py"])
        trans_res = _extract_regex_literals(parsed_trees["translator.py"])
        shared = sorted(ref_res & trans_res)
        if shared:
            preview = ", ".join(repr(s) for s in shared[:3])
            errors.append(
                f"heuristic check failed: translator.py and reference.py share regex literal(s): {preview}"
            )

    return errors


def check_domain_structure(name: str, domains_dir: Path = DOMAINS_DIR) -> tuple[str, str]:
    """Static readiness check only (no trust in any cached `.gate.json`).

    Returns ('READY' | 'INVALID' | 'MISSING', reason).
    """
    domain_dir = resolve_domain_dir(name, domains_dir)
    if not domain_dir.is_dir():
        return "MISSING", f"domain directory does not exist: {domain_dir}"
    missing = _missing_required_files(domain_dir)
    if missing:
        return "INVALID", f"missing required file(s): {', '.join(missing)}"
    indep_errors = check_independence(domain_dir)
    if indep_errors:
        return "INVALID", indep_errors[0]
    _, man_errors = _load_examples_manifest(domain_dir)
    if man_errors:
        return "INVALID", man_errors[0]
    return "READY", "static checks passed; acceptance gate runs live on domain check / verify"


def list_domains(domains_dir: Path = DOMAINS_DIR) -> list[tuple[str, str, str]]:
    """Return sorted [(name, status, reason)] for every domain under `domains_dir`."""
    if not domains_dir.is_dir():
        return []
    out: list[tuple[str, str, str]] = []
    for p in sorted(domains_dir.iterdir()):
        if not p.is_dir() or p.name.startswith(".") or p.name == "__pycache__":
            continue
        if not DOMAIN_NAME_RE.fullmatch(p.name):
            out.append((p.name, "INVALID", "directory name does not match ^[a-z][a-z0-9_-]{0,63}$"))
            continue
        st, reason = check_domain_structure(p.name, domains_dir)
        out.append((p.name, st, reason))
    return out


def _load_module(path: Path, mod_name: str):
    sys.dont_write_bytecode = True
    spec = importlib.util.spec_from_file_location(mod_name, str(path))
    if spec is None or spec.loader is None:
        raise ImportError(f"cannot create module spec for {path}")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[mod_name] = mod
    try:
        spec.loader.exec_module(mod)
    except Exception:
        sys.modules.pop(mod_name, None)
        raise
    except BaseException as e:  # SystemExit / KeyboardInterrupt raised by untrusted module code
        sys.modules.pop(mod_name, None)
        raise UntrustedCodeError(f"{path.name}: module code raised {_describe_exc(e)}") from None
    return mod


def _load_examples_manifest(domain_dir: Path) -> tuple[dict[str, tuple[str, str]], list[str]]:
    """Validate `examples/manifest.json` against the files in `examples/`."""
    errors: list[str] = []
    ex_dir = domain_dir / "examples"
    manifest_path = ex_dir / "manifest.json"
    try:
        raw = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as e:
        return {}, [f"cannot parse examples/manifest.json: {e}"]
    if not isinstance(raw, dict) or not raw:
        return {}, ["examples/manifest.json must be a non-empty JSON object"]

    actual_files = {
        p.relative_to(ex_dir).as_posix()
        for p in ex_dir.rglob("*")
        if p.is_file() and p.name != "manifest.json" and "__pycache__" not in p.parts and p.name != ".DS_Store"
    }
    manifest_files: dict[str, tuple[str, str]] = {}
    for key, val in raw.items():
        expected = val.get("expected") if isinstance(val, dict) else val
        if not isinstance(expected, str) or expected not in VALID_ORACLE_STATUSES:
            errors.append(
                f"examples/manifest.json entry {key!r} has invalid expected status {expected!r}"
            )
            continue
        target = (ex_dir / key).resolve()
        try:
            rel = target.relative_to(ex_dir.resolve()).as_posix()
        except ValueError:
            errors.append(f"examples/manifest.json entry {key!r} escapes examples/")
            continue
        if rel == "manifest.json" or not target.is_file():
            errors.append(f"examples/manifest.json references missing file {key!r}")
            continue
        manifest_files[rel] = (expected, target.read_text(encoding="utf-8"))

    unlisted = sorted(actual_files - set(manifest_files))
    if unlisted:
        errors.append(f"examples/ contains files missing from manifest.json: {', '.join(unlisted)}")

    expected_set = {exp for exp, _ in manifest_files.values()}
    if "VERIFIED" not in expected_set or "VIOLATION" not in expected_set:
        errors.append("examples/manifest.json must include at least one VERIFIED and one VIOLATION example")

    return manifest_files, errors


TV_REQUIRED = "required"
TV_OPTIONAL = "optional"
_MAX_COVERAGE_TARGET = 10_000
# Largest number of domain states the gate's Side B interpreter may visit for one corpus program
# (baseline) or one position mutant of it (mutants exceeding it count as "not distinguished").
GATE_EXPLORE_MAX_STATES = 200_000
# Largest JSON text accepted from reference.semantics(). Together with domain_tv.MAX_EXPR_NODES it
# bounds the parent-side work of decoding and validating it (docs/domain-dsl.en.md section 3.1).
_MAX_SEMANTICS_JSON = 64 * 1024 * 1024
GATE_MUTANT_MAX_STATES = 20_000
# Engine-side floor of domain.json `coverage` when translation validation is required: every key's
# target must be >= min(ENGINE_COVERAGE_MIN[key], the largest value of that metric among the
# corpus programs the gate accepted). The declared targets are also the size envelope inside which
# a spec may get a translation-validation-only verdict (docs/domain-dsl.en.md section 3.1).
ENGINE_COVERAGE_MIN = {
    "bool_vars": 8,
    "int_vars": 2,
    "int_max": 4,
    "enum_vars": 2,
    "enum_values": 8,
    "horizon": 8,
    "transitions": 8,
}
# Wall-clock limit for all pool work of one gate run; past it the gate fails (exit 2). A pool worker
# killed by untrusted code (e.g. os._exit) loses its task; that is detected directly (worker set
# changed) and also fails the gate.
GATE_POOL_TIMEOUT_S = 900.0


@dataclass(frozen=True)
class DomainConfig:
    """`domains/<name>/domain.json`: the domain's declarations for the engine."""

    tv_required: bool
    coverage: dict


def _load_domain_config(domain_dir: Path) -> tuple[DomainConfig | None, list[str]]:
    """Validate `domain.json`:
    {"translation_validation": "required" | "optional",
     "coverage": {"bool_vars": N, "int_vars": N, "int_max": N, "enum_values": N, "horizon": N, "transitions": N}}
    (coverage keys optional, default 0 = no requirement)."""
    path = domain_dir / "domain.json"
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as e:
        return None, [f"cannot parse domain.json: {e}"]
    if not isinstance(raw, dict):
        return None, ["domain.json must be a JSON object"]
    errors: list[str] = []
    extra = sorted(set(raw) - {"translation_validation", "coverage"})
    if extra:
        errors.append(f"domain.json has unknown key(s): {', '.join(map(str, extra))}")
    tv = raw.get("translation_validation")
    if tv not in (TV_REQUIRED, TV_OPTIONAL):
        errors.append('domain.json `translation_validation` must be "required" or "optional"')
    cov = raw.get("coverage", {})
    if not isinstance(cov, dict):
        errors.append("domain.json `coverage` must be an object")
        cov = {}
    clean: dict[str, int] = {}
    for k, v in cov.items():
        if k not in domain_tv.COVERAGE_KEYS:
            errors.append(f"domain.json coverage key {k!r} is unknown (known: {', '.join(domain_tv.COVERAGE_KEYS)})")
        elif not isinstance(v, int) or isinstance(v, bool) or not 0 <= v <= _MAX_COVERAGE_TARGET:
            errors.append(f"domain.json coverage {k!r} must be an integer in 0..{_MAX_COVERAGE_TARGET}")
        else:
            clean[k] = v
    if errors:
        return None, errors
    return DomainConfig(tv == TV_REQUIRED, {k: clean.get(k, 0) for k in domain_tv.COVERAGE_KEYS}), []


def _judge_depth(oracle: dict, pipe_status: str, pipe_depth: int | None) -> tuple[bool, str]:
    """`_judge_one`, and for an agreed VIOLATION the pipeline's shallowest violating step (when the
    pipeline gives one, see `_trace_depth`) must equal the oracle's integer `violation_depth`."""
    ok, why = _judge_one(oracle, pipe_status)
    if not ok or pipe_status != "VIOLATION" or pipe_depth is None:
        return ok, why
    ora_depth = oracle.get("violation_depth")
    if isinstance(ora_depth, int) and not isinstance(ora_depth, bool) and ora_depth != pipe_depth:
        return False, f"oracle=VIOLATION at step {ora_depth}, pipeline=VIOLATION at step {pipe_depth}"
    return ok, why


def _judge_one(oracle: dict, pipe_status: str) -> tuple[bool, str]:
    ora_status = oracle.get("status")
    if ora_status not in VALID_ORACLE_STATUSES:
        return False, f"invalid oracle status {ora_status!r}"
    if pipe_status in ("ERROR", "REJECTED", "TRANSLATOR_CRASH"):
        return False, f"pipeline={pipe_status} (oracle={ora_status})"
    if ora_status == "SPEC ERROR":
        return (pipe_status == "SPEC ERROR"), f"oracle=SPEC ERROR, pipeline={pipe_status}"
    if pipe_status == "SPEC ERROR":
        return False, f"oracle={ora_status}, pipeline=SPEC ERROR"
    if ora_status == "VACUOUS":
        return (pipe_status == "VACUOUS"), f"oracle=VACUOUS, pipeline={pipe_status}"
    if ora_status == "VIOLATION":
        return (pipe_status == "VIOLATION"), f"oracle=VIOLATION, pipeline={pipe_status}"
    if pipe_status == "VERIFIED":
        return True, "match"
    if pipe_status == "INCONCLUSIVE" and oracle.get("allow_inconclusive"):
        return True, "match (inconclusive allowed by oracle)"
    return False, f"oracle=VERIFIED, pipeline={pipe_status}"


def _run_oracle(ref_mod, text: str, mutant: str | None = None) -> tuple[dict | None, str | None]:
    try:
        res = ref_mod.evaluate(text) if mutant is None else ref_mod.evaluate(text, mutant=mutant)
    except ValueError as e:
        return {"status": "SPEC ERROR", "detail": str(e)}, None
    except BaseException as e:  # incl. SystemExit / KeyboardInterrupt from untrusted code
        return None, f"reference.evaluate raised {_describe_exc(e)}"
    if not isinstance(res, dict) or res.get("status") not in VALID_ORACLE_STATUSES:
        return None, f"reference.evaluate returned invalid result: {res!r}"
    return res, None


def _run_pipeline_with_translator(
    trans_mod, text: str, output_transform=None
) -> tuple[str, str]:
    status, detail, _xry, _depth = _run_pipeline_full(trans_mod, text, output_transform)
    return status, detail


def _run_pipeline_with_xry(
    trans_mod, text: str, output_transform=None
) -> tuple[str, str, str | None]:
    """(pipeline status, detail, the .xry text if the pipeline verified it, else None)."""
    status, detail, xry, _depth = _run_pipeline_full(trans_mod, text, output_transform)
    return status, detail, xry


def _run_pipeline_full(
    trans_mod, text: str, output_transform=None
) -> tuple[str, str, str | None, int | None]:
    """(pipeline status, detail, .xry text or None, shallowest violating step or None)."""
    try:
        xry_text = trans_mod.translate(text)
        if output_transform is not None:
            xry_text = output_transform(xry_text)
    except ValueError as e:
        return "SPEC ERROR", str(e), None, None
    except BaseException as e:  # incl. SystemExit / KeyboardInterrupt from untrusted code
        return "TRANSLATOR_CRASH", _describe_exc(e), None, None
    if not isinstance(xry_text, str):
        return "TRANSLATOR_CRASH", f"translate returned {type(xry_text).__name__}, expected str", None, None
    try:
        res = runner.verify_text(xry_text)
        return res.status, res.detail or "", xry_text, _trace_depth(res)
    except XrySpecError as e:
        return "SPEC ERROR", str(e), None, None
    except XiryuError as e:
        return "ERROR", str(e), None, None


def _semantics_of(ref_mod, text: str) -> tuple[str, Any]:
    """Run `reference.semantics(text)` in-process (gate only) and validate it like the per-spec
    path does (JSON round trip, size limit, `domain_tv.parse_semantics`).
    Returns ("ok", BSemantics) | ("spec_error", message) | ("error", message)."""
    try:
        raw = ref_mod.semantics(text)
    except ValueError as e:
        return "spec_error", str(e)
    except BaseException as e:  # untrusted code
        return "error", f"reference.semantics raised {_describe_exc(e)}"
    try:
        payload = json.dumps(raw, allow_nan=False)
    except (TypeError, ValueError, RecursionError) as e:
        return "error", f"reference.semantics returned data that is not plain JSON ({_describe_exc(e)})"
    if len(payload) > _MAX_SEMANTICS_JSON:
        return "error", f"reference.semantics returned more than {_MAX_SEMANTICS_JSON // (1024 * 1024)} MiB of data"
    try:
        return "ok", domain_tv.parse_semantics(json.loads(payload))
    except (domain_tv.SemanticsError, ValueError, TypeError, RecursionError) as e:
        return "error", f"reference.semantics returned invalid semantics ({_describe_exc(e)})"


def _check_program_semantics(
    ref_mod, text: str, oracle: dict, pipe_status: str, xry_text: str | None, tv_required: bool
) -> tuple[str, str, dict | None]:
    """Gate check of one corpus program beyond the verdict comparison:
    (1) `semantics()` must accept exactly the programs `evaluate()` accepts, and the engine's
        generic explicit-state reading of it (`domain_tv.explore`) must give `evaluate()`'s verdict
        and shallowest violating depth;
    (2) the translator's `.xry` must pass translation validation against it (NOT_APPLICABLE is
        accepted only if the domain declares translation validation optional).
    Returns (category, detail, info) with category "ok" | "SEMANTICS_MISMATCH" | "SEMANTICS_ERROR"
    | "TV_FAIL"; info = {"metrics", "states", "status", "depth"} for accepted programs."""
    kind, val = _semantics_of(ref_mod, text)
    ora = oracle["status"]
    if kind == "error":
        return "SEMANTICS_ERROR", val, None
    if kind == "spec_error":
        if ora == "SPEC ERROR":
            return "ok", "", None
        return "SEMANTICS_MISMATCH", f"semantics() rejects the program (ValueError: {val}) but evaluate() says {ora}", None
    sem = val
    if ora == "SPEC ERROR":
        return "SEMANTICS_MISMATCH", "semantics() accepts the program but evaluate() says SPEC ERROR", None
    try:
        x = domain_tv.explore(sem, GATE_EXPLORE_MAX_STATES)
    except domain_tv.ExploreBudget as e:
        return "SEMANTICS_ERROR", f"the engine's interpreter of semantics() exceeded its budget ({e}); keep corpus programs small", None
    ora_depth = oracle.get("violation_depth") if ora == "VIOLATION" else None
    if ora == "VIOLATION" and (not isinstance(ora_depth, int) or isinstance(ora_depth, bool)):
        return (
            "SEMANTICS_ERROR",
            "evaluate() returned VIOLATION without an integer violation_depth (needed to compare the "
            "shallowest violating step with semantics())",
            None,
        )
    if x.status != ora or (ora == "VIOLATION" and x.depth != ora_depth):
        def desc(st, d):
            return f"{st} at step {d}" if st == "VIOLATION" else st
        return (
            "SEMANTICS_MISMATCH",
            f"semantics() read by the engine's explicit-state interpreter gives {desc(x.status, x.depth)} "
            f"but evaluate() gives {desc(ora, ora_depth)}",
            None,
        )
    info = {"metrics": domain_tv.size_metrics(sem), "states": x.states, "status": x.status, "depth": x.depth}
    if xry_text is not None and pipe_status != "SPEC ERROR":
        try:
            spec = runner._parse(xry_text)
            tv = domain_tv.validate_translation(sem, spec)
        except (XiryuError, XrySpecError, ValueError, KeyError, RecursionError) as e:
            return "TV_FAIL", f"translation validation could not run ({_describe_exc(e)})", info
        if tv.status == domain_tv.TV_NOT_APPLICABLE and not tv_required:
            info["tv"] = tv.status
        elif tv.status != domain_tv.TV_PASS:
            req = " (domain.json: translation_validation required)" if tv.status == domain_tv.TV_NOT_APPLICABLE else ""
            return "TV_FAIL", f"translation validation {tv.status}{req}: {tv.reason}", info
        else:
            info["tv"] = tv.status
    return "ok", "", info


_WORKER_STATE: dict[str, Any] = {}


def _init_worker(ref_path_str: str, gen_path_str: str, faults_path_str: str | None = None):
    sys.dont_write_bytecode = True
    _WORKER_STATE.clear()
    _WORKER_STATE["trans_path"] = None
    _WORKER_STATE["trans"] = None
    try:
        _WORKER_STATE["ref"] = _load_module(Path(ref_path_str), "_domain_gate_ref")
        _WORKER_STATE["gen"] = _load_module(Path(gen_path_str), "_domain_gate_gen")
        _WORKER_STATE["faults"] = (
            _load_module(Path(faults_path_str), "_domain_gate_faults")
            if faults_path_str is not None
            else None
        )
    except BaseException as e:  # never let untrusted module code kill/abort a pool worker
        _WORKER_STATE["init_error"] = f"loading domain modules in gate worker raised {_describe_exc(e)}"


def _worker_error(e: BaseException) -> str:
    init_err = _WORKER_STATE.get("init_error")
    return init_err or f"gate worker: untrusted domain code raised {_describe_exc(e)}"


def _get_translator(trans_path_str: str):
    if _WORKER_STATE.get("trans_path") != trans_path_str:
        mod_id = abs(hash(trans_path_str))
        _WORKER_STATE["trans"] = _load_module(Path(trans_path_str), f"_domain_gate_trans_{mod_id}")
        _WORKER_STATE["trans_path"] = trans_path_str
    return _WORKER_STATE["trans"]


def _worker_eval_generated(task: tuple) -> tuple[int, int, str, str, str, dict | None]:
    try:
        return _worker_eval_generated_impl(task)
    except BaseException as e:  # SystemExit/KeyboardInterrupt from untrusted code must not kill the worker
        return task[1], task[2], "WORKER_ERROR", "SPEC ERROR", _worker_error(e), None


def _worker_eval_generated_impl(task: tuple) -> tuple[int, int, str, str, str, dict | None]:
    trans_path_str, seed, index = task[:3]
    tv_required = bool(task[3]) if len(task) > 3 else False
    ref_mod = _WORKER_STATE["ref"]
    gen_mod = _WORKER_STATE["gen"]
    trans_mod = _get_translator(trans_path_str)

    try:
        out = gen_mod.generate(seed, index)
        text = out[0] if isinstance(out, tuple) else out
        if not isinstance(text, str):
            return seed, index, "GEN_ERROR", "SPEC ERROR", f"generator returned {type(text).__name__}", None
    except BaseException as e:
        return seed, index, "GEN_ERROR", "SPEC ERROR", f"generator raised {_describe_exc(e)}", None

    oracle, ref_err = _run_oracle(ref_mod, text)
    if ref_err is not None:
        return seed, index, "ORACLE_ERROR", "SPEC ERROR", ref_err, None

    pipe_status, pipe_detail, xry_text, pipe_depth = _run_pipeline_full(trans_mod, text)
    ok, why = _judge_depth(oracle, pipe_status, pipe_depth)
    if not ok:
        return seed, index, "MISMATCH", oracle["status"], why + (f" ({pipe_detail})" if pipe_detail else ""), None
    cat, detail, info = _check_program_semantics(ref_mod, text, oracle, pipe_status, xry_text, tv_required)
    return seed, index, ("match" if cat == "ok" else cat), oracle["status"], detail, info


def _worker_eval_example_semantics(task: tuple) -> tuple[str, str, dict | None]:
    """`_check_program_semantics` of one shipped example, in a pool worker (so untrusted
    semantics() code does not run in the gate's main process)."""
    try:
        ex_text, oracle, pipe_status, ex_xry, tv_required = task
        return _check_program_semantics(_WORKER_STATE["ref"], ex_text, oracle, pipe_status, ex_xry, tv_required)
    except BaseException as e:
        return "SEMANTICS_ERROR", _worker_error(e), None


def _worker_eval_fault(task: tuple) -> dict[str, Any]:
    try:
        return _worker_eval_fault_impl(task)
    except BaseException as e:
        return {"mismatches": 0, "gen_mismatches": 0, "ex_mismatches": 0, "first_detail": "", "error": _worker_error(e)}


def _worker_eval_fault_impl(task: tuple) -> dict[str, Any]:
    out_transform = None
    if len(task) == 4 and isinstance(task[1], int):
        trans_path_str, seed_i, count_i, example_items = task
        seed_batches = [(seed_i, count_i)]
        stop_early = False
    else:
        trans_path_str, fault_name, seed_batches, example_items, stop_early = task
        if fault_name is not None:
            faults_mod = _WORKER_STATE.get("faults")
            if faults_mod is not None:
                entry = faults_mod.FAULTS.get(fault_name)
                if entry is not None and callable(entry[1]):
                    out_transform = entry[1]
    ref_mod = _WORKER_STATE["ref"]
    gen_mod = _WORKER_STATE["gen"]
    trans_mod = _get_translator(trans_path_str)

    gen_mismatches = 0
    ex_mismatches = 0
    first_detail = ""

    for batch in seed_batches:
        seed, start, stop = batch if len(batch) == 3 else (batch[0], 0, batch[1])
        for i in range(start, stop):
            out = gen_mod.generate(seed, i)
            text = out[0] if isinstance(out, tuple) else out
            oracle, ref_err = _run_oracle(ref_mod, text)
            if ref_err is not None:
                gen_mismatches += 1
                first_detail = first_detail or f"seed={seed} idx={i}: {ref_err}"
            else:
                pipe_status, _d, _x, pipe_depth = _run_pipeline_full(trans_mod, text, out_transform)
                ok, why = _judge_depth(oracle, pipe_status, pipe_depth)
                if not ok:
                    gen_mismatches += 1
                    first_detail = first_detail or f"seed={seed} idx={i}: {why}"
            if stop_early and gen_mismatches > 0:
                return {
                    "mismatches": gen_mismatches + ex_mismatches,
                    "gen_mismatches": gen_mismatches,
                    "ex_mismatches": ex_mismatches,
                    "first_detail": first_detail,
                }

    for ex_name, ex_text in example_items:
        oracle, ref_err = _run_oracle(ref_mod, ex_text)
        if ref_err is not None:
            ex_mismatches += 1
            first_detail = first_detail or f"example {ex_name}: {ref_err}"
        else:
            pipe_status, _d, _x, pipe_depth = _run_pipeline_full(trans_mod, ex_text, out_transform)
            ok, why = _judge_depth(oracle, pipe_status, pipe_depth)
            if not ok:
                ex_mismatches += 1
                first_detail = first_detail or f"example {ex_name}: {why}"
        if stop_early and ex_mismatches > 0:
            break

    return {
        "mismatches": gen_mismatches + ex_mismatches,
        "gen_mismatches": gen_mismatches,
        "ex_mismatches": ex_mismatches,
        "first_detail": first_detail,
    }


def _worker_eval_sufficiency(
    task: tuple[str, list[tuple[int, int]], list[tuple[str, str]], dict[tuple, str], int],
) -> dict[str, Any]:
    try:
        return _worker_eval_sufficiency_impl(task)
    except BaseException as e:
        return {"hits": 0, "fixed_hits": 0, "fresh_hits": 0, "ex_hits": 0, "error": _worker_error(e)}


def _worker_eval_sufficiency_impl(
    task: tuple[str, list[tuple[int, int]], list[tuple[str, str]], dict[tuple, str], int],
) -> dict[str, Any]:
    mname, seed_batches, example_items, baseline_statuses, fixed_seed = task
    ref_mod = _WORKER_STATE["ref"]
    gen_mod = _WORKER_STATE["gen"]

    fixed_hits = 0
    fresh_hits = 0
    ex_hits = 0
    error = ""
    seen_texts: set[str] = set()

    for s, cnt in seed_batches:
        for i in range(cnt):
            base_st = baseline_statuses.get(("gen", s, i))
            if base_st is None:
                continue
            out = gen_mod.generate(s, i)
            text = out[0] if isinstance(out, tuple) else out
            if text in seen_texts:
                continue
            seen_texts.add(text)
            oracle, err = _run_oracle(ref_mod, text, mutant=mname)
            if err is not None:
                error = error or f"{mname} on seed={s} index={i}: {err}"
                continue
            if oracle["status"] != base_st:
                if s == fixed_seed:
                    fixed_hits += 1
                else:
                    fresh_hits += 1

    for ex_name, ex_text in example_items:
        base_st = baseline_statuses.get(("ex", ex_name))
        if base_st is None:
            continue
        if ex_text in seen_texts:
            continue
        seen_texts.add(ex_text)
        oracle, err = _run_oracle(ref_mod, ex_text, mutant=mname)
        if err is not None:
            error = error or f"{mname} on example {ex_name}: {err}"
            continue
        if oracle["status"] != base_st:
            ex_hits += 1

    total = fixed_hits + fresh_hits + ex_hits
    return {
        "hits": total,
        "fixed_hits": fixed_hits,
        "fresh_hits": fresh_hits,
        "ex_hits": ex_hits,
        "error": error,
    }


def _worker_eval_position_mutant(task: tuple) -> dict[str, Any]:
    try:
        return _worker_eval_position_mutant_impl(task)
    except BaseException as e:
        return {"hits": 0, "error": _worker_error(e)}


def _worker_eval_position_mutant_impl(task: tuple) -> dict[str, Any]:
    """Count corpus programs on which the position mutant (kind, pos) of semantics() changes the
    interpreted verdict or shallowest depth; stop at `need` hits. `candidates` are
    (program_id, text_or_None, baseline (status, depth)); generated programs are regenerated."""
    kind, pos, candidates, need = task
    ref_mod = _WORKER_STATE["ref"]
    gen_mod = _WORKER_STATE["gen"]
    cache = _WORKER_STATE.setdefault("sem_cache", {})
    hits = 0
    for pid, text, baseline in candidates:
        sem = cache.get(pid)
        if sem is None:
            if text is None:
                out = gen_mod.generate(pid[1], pid[2])
                text = out[0] if isinstance(out, tuple) else out
            kind_s, sem = _semantics_of(ref_mod, text)
            if kind_s != "ok":
                return {"hits": hits, "error": f"semantics() of {pid}: {sem}"}
            cache[pid] = sem
        mutated = domain_tv.mutate_semantics(sem, kind, pos)
        if mutated is None:
            continue
        try:
            x = domain_tv.explore(mutated, GATE_MUTANT_MAX_STATES)
        except domain_tv.ExploreBudget:
            continue
        if (x.status, x.depth) != tuple(baseline):
            hits += 1
            if hits >= need:
                break
    return {"hits": hits, "error": ""}


def _fail_gate(
    report: dict,
    reason: str,
    failure_kind: str = "error",
    quiet: bool = False,
) -> tuple[bool, dict, None]:
    report["status"] = "FAILED"
    report["failure_kind"] = failure_kind
    report["reason"] = reason
    if not quiet:
        print(f"[domain] FAIL [{failure_kind}] ({report.get('domain', '?')}): {reason}")
    return False, report, None


_SEM_FAILURE_KIND = {
    "SEMANTICS_MISMATCH": "semantics_mismatch",
    "SEMANTICS_ERROR": "semantics_mismatch",
    "TV_FAIL": "translation_validation",
}


def _check_size_coverage(report: dict, config: DomainConfig, program_info: dict, run_map) -> str:
    """Size coverage (domain.json `coverage`): (0) if translation validation is required, every
    target is at least the engine floor min(ENGINE_COVERAGE_MIN[key], largest value exercised by
    the accepted corpus); (a) for every target, at least MIN_SUFFICIENCY_HITS accepted corpus
    programs reach it; (b) for every position below the target, the generic position mutant of
    semantics() at that position (`domain_tv.POSITION_MUTANT_KINDS`) changes the interpreted
    verdict or shallowest depth on at least MIN_SUFFICIENCY_HITS programs (transition-relation
    mutants only if the horizon target is >= 1).
    Returns "" or the failure reason; fills report["coverage"] ("exercised": the largest size of
    each metric among accepted programs; "envelope": the declared targets, i.e. the sizes inside
    which a translation-validation-only verdict may be given)."""
    cov = config.coverage
    exercised = {
        key: max((inf["metrics"][key] for _t, inf in program_info.values()), default=0)
        for key in domain_tv.COVERAGE_KEYS
    }
    report["coverage"]["exercised"] = exercised
    report["coverage"]["envelope"] = dict(cov)
    if config.tv_required:
        low = []
        for key in domain_tv.COVERAGE_KEYS:
            floor = min(ENGINE_COVERAGE_MIN[key], exercised[key])
            if cov.get(key, 0) < floor:
                low.append(f"{key} {cov.get(key, 0)} < {floor}")
        if low:
            return (
                "domain.json coverage is below the engine floor (translation_validation required; floor = "
                "min(engine minimum, largest size the corpus exercises)): " + ", ".join(low)
            )
    sizes: dict[str, dict] = {}
    short: list[str] = []
    for key in domain_tv.COVERAGE_KEYS:
        target = cov.get(key, 0)
        if target <= 0:
            continue
        n = sum(1 for _t, inf in program_info.values() if inf["metrics"][key] >= target)
        sizes[key] = {"target": target, "programs": n}
        if n < MIN_SUFFICIENCY_HITS:
            short.append(f"{key} >= {target} ({n}/{MIN_SUFFICIENCY_HITS} programs)")
    report["coverage"]["sizes"] = sizes
    if short:
        return "size coverage failed (corpus programs at the sizes declared in domain.json): " + ", ".join(short)
    tasks = []
    labels = []
    ordered = sorted(program_info.items(), key=lambda kv: kv[1][1]["states"])
    for kind, key, _desc in domain_tv.POSITION_MUTANT_KINDS:
        if kind in domain_tv.TRANSITION_MUTANT_KINDS and cov.get("horizon", 0) < 1:
            continue
        for pos in range(cov.get(key, 0)):
            cands = [
                (pid, text, (inf["status"], inf["depth"]))
                for pid, (text, inf) in ordered
                if inf["metrics"][key] > pos
            ]
            tasks.append((kind, pos, cands, MIN_SUFFICIENCY_HITS))
            labels.append(f"{kind}#{pos}")
    outs = run_map(_worker_eval_position_mutant, tasks)
    positions: dict[str, int] = {}
    missed: list[str] = []
    for label, out in zip(labels, outs):
        if out.get("error"):
            return f"position mutant {label}: {out['error']}"
        positions[label] = out["hits"]
        if out["hits"] < MIN_SUFFICIENCY_HITS:
            missed.append(f"{label} ({out['hits']}/{MIN_SUFFICIENCY_HITS})")
    report["coverage"]["positions"] = positions
    if missed:
        return (
            "size coverage failed (position mutants of semantics() not distinguished by the corpus): "
            + ", ".join(missed)
        )
    return ""


_FAULT_CHUNK = 25


class _GatePoolTimeout(Exception):
    """The gate's pool work exceeded GATE_POOL_TIMEOUT_S, or a pool worker died."""


def _pick_fresh_seed(fixed_seed: int) -> int:
    while True:
        cand = secrets.randbits(31) | 1
        if cand != fixed_seed:
            return cand


@dataclass(frozen=True)
class DomainSnapshot:
    """The exact translator/reference that passed one live gate run (in memory).

    `trans_mod` / `ref_mod` are the module objects the gate's main process loaded from the
    snapshot bytes `trans_src` / `ref_src`. The per-instance cross-check runs `trans_mod` (the
    gate's own translator object) and creates a FRESH reference module from `ref_src` inside the
    budgeted child process, so translator code that ran in the parent cannot have patched the
    reference object. `ref_mod` is not used by the cross-check.
    """

    name: str
    trans_src: str
    ref_src: str
    trans_mod: Any
    ref_mod: Any
    # domain.json `translation_validation: required`: every verdict needs a passing TV.
    tv_required: bool = False
    # domain.json `coverage` targets the gate verified (the size envelope): a spec whose size
    # metrics exceed any of them gets no translation-validation-only verdict. None: no envelope
    # is known, so no translation-validation-only verdict at all.
    size_envelope: dict | None = None


def _run_domain_gate_with_snapshot(name: str, *args, quiet: bool = False, **kwargs) -> tuple[bool, dict, DomainSnapshot | None]:
    """Run the live gate; any non-XiryuError exception or BaseException (e.g. SystemExit raised by
    untrusted domain code) becomes a FAILED gate (CLI exit 2), never an escaping exit status."""
    try:
        return _run_domain_gate_with_snapshot_impl(name, *args, quiet=quiet, **kwargs)
    except XiryuError:
        raise
    except BaseException as e:
        report: dict[str, Any] = {"domain": name}
        return _fail_gate(
            report,
            f"gate aborted: {_describe_exc(e)} (raised by untrusted domain code or an internal error)",
            "structure_or_independence",
            quiet,
        )


def _run_domain_gate_with_snapshot_impl(
    name: str,
    count: int = DEFAULT_GATE_COUNT,
    seed: int = DEFAULT_GATE_SEED,
    fresh_seed: int | None = None,
    fresh_count: int | None = None,
    workers: int | None = None,
    domains_dir: Path = DOMAINS_DIR,
    quiet: bool = False,
    stop_on_first_fault_hit: bool = False,
) -> tuple[bool, dict, DomainSnapshot | None]:
    domain_dir = resolve_domain_dir(name, domains_dir)
    if count < MIN_GATE_COUNT:
        raise XiryuError(f"gate --count ({count}) must be >= {MIN_GATE_COUNT}")
    eff_fresh_count = (
        fresh_count
        if fresh_count is not None
        else (DEFAULT_FRESH_COUNT if count == DEFAULT_GATE_COUNT else max(MIN_FRESH_COUNT, count // 2))
    )
    if eff_fresh_count < MIN_FRESH_COUNT:
        raise XiryuError(f"gate --fresh-count ({eff_fresh_count}) must be >= {MIN_FRESH_COUNT}")
    eff_fresh_seed = _pick_fresh_seed(seed) if fresh_seed is None else fresh_seed
    if not domain_dir.is_dir():
        raise XiryuError(f"domain {name!r} does not exist: {domain_dir}")

    runner.find_cadical()
    runner._require_kernel(runner.KERNEL_BIN, "xiryu-kernel")

    report: dict[str, Any] = {
        "domain": name,
        "count": count,
        "seed": seed,
        "fresh_seed": eff_fresh_seed,
        "fresh_count": eff_fresh_count,
        "total_generated": count + eff_fresh_count,
        "examples": {},
        "verdict_counts": {},
        "sufficiency": {},
        "faults": {},
        "semantics_checked": 0,
        "tv_passed": 0,
        "coverage": {},
    }

    missing = _missing_required_files(domain_dir)
    if missing:
        return _fail_gate(
            report,
            f"missing required file(s): {', '.join(missing)}",
            "structure_or_independence",
            quiet,
        )

    # Read every executable domain file ONCE. The gate (main process and pool workers) and the
    # per-instance cross-check that follows execute exactly these in-memory bytes; nothing is
    # re-read from domains/<name>/ after this point.
    sources: dict[str, str] = {}
    for fname in _SNAPSHOT_FILES:
        try:
            sources[fname] = (domain_dir / fname).read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as e:
            return _fail_gate(report, f"cannot read {fname}: {e}", "structure_or_independence", quiet)

    indep_errors = check_independence(domain_dir, sources)
    if indep_errors:
        return _fail_gate(report, "; ".join(indep_errors), "structure_or_independence", quiet)

    manifest_items, man_errors = _load_examples_manifest(domain_dir)
    if man_errors:
        return _fail_gate(report, "; ".join(man_errors), "structure_or_independence", quiet)
    config, cfg_errors = _load_domain_config(domain_dir)
    if cfg_errors or config is None:
        return _fail_gate(report, "; ".join(cfg_errors), "structure_or_independence", quiet)
    report["translation_validation"] = TV_REQUIRED if config.tv_required else TV_OPTIONAL

    trans_src = sources["translator.py"]

    with tempfile.TemporaryDirectory(prefix="xiryu-domain-gate-") as tmpdir:
        tmp_path = Path(tmpdir)
        snap_paths: dict[str, Path] = {}
        for fname, src in sources.items():
            sp = tmp_path / f"{fname[:-3]}_snapshot.py"
            sp.write_text(src, encoding="utf-8")
            sp.chmod(0o444)
            snap_paths[fname] = sp
        snap_trans_path = snap_paths["translator.py"]
        worker_initargs = (
            str(snap_paths["reference.py"]),
            str(snap_paths["generator.py"]),
            str(snap_paths["faults.py"]),
        )

        try:
            ref_mod = _load_module(snap_paths["reference.py"], f"_domain_ref_{name}")
            trans_mod = _load_module(snap_trans_path, f"_domain_trans_{name}")
            gen_mod = _load_module(snap_paths["generator.py"], f"_domain_gen_{name}")
            faults_mod = _load_module(snap_paths["faults.py"], f"_domain_faults_{name}")
        except Exception as e:
            return _fail_gate(report, f"failed to load domain module: {e}", "structure_or_independence", quiet)

        for mod_label, fn_name, mod in (
            ("reference.py", "evaluate", ref_mod),
            ("reference.py", "semantics", ref_mod),
            ("translator.py", "translate", trans_mod),
            ("generator.py", "generate", gen_mod),
        ):
            if not callable(getattr(mod, fn_name, None)):
                return _fail_gate(
                    report,
                    f"{mod_label} must define callable {fn_name}()",
                    "structure_or_independence",
                    quiet,
                )

        sig = inspect.signature(ref_mod.evaluate)
        accepts_mutant = (
            "mutant" in sig.parameters
            or any(p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values())
        )
        if not accepts_mutant:
            return _fail_gate(
                report,
                "reference.py evaluate() must accept optional keyword argument `mutant: str | None = None`",
                "structure_or_independence",
                quiet,
            )
        sem_mutants = getattr(ref_mod, "SEMANTIC_MUTANTS", None)
        if not isinstance(sem_mutants, dict) or len(sem_mutants) < MIN_SEMANTIC_MUTANTS:
            return _fail_gate(
                report,
                f"reference.py must define SEMANTIC_MUTANTS dict with at least {MIN_SEMANTIC_MUTANTS} entries",
                "structure_or_independence",
                quiet,
            )

        faults_dict = getattr(faults_mod, "FAULTS", None)
        if not isinstance(faults_dict, dict) or len(faults_dict) < MIN_FAULTS:
            return _fail_gate(
                report,
                f"faults.py must define FAULTS dict with at least {MIN_FAULTS} entries",
                "fault_maintenance",
                quiet,
            )

        # 1. Baseline shipped examples differential check (BEFORE fault pattern matching).
        baseline_statuses: dict[tuple, str] = {}
        # Accepted programs: id -> (text or None for generated ones, semantics-check info).
        program_info: dict[tuple, tuple[str | None, dict]] = {}
        # semantics()/TV checks of the examples run after every verdict comparison (so a verdict
        # mismatch is always reported as such, before any semantics or TV finding).
        example_sem_inputs: list[tuple] = []
        for ex_name, (expected, ex_text) in sorted(manifest_items.items()):
            oracle, ref_err = _run_oracle(ref_mod, ex_text)
            if ref_err is not None:
                return _fail_gate(
                    report, f"example {ex_name}: {ref_err}", "structure_or_independence", quiet
                )
            if oracle["status"] != expected:
                return _fail_gate(
                    report,
                    f"example {ex_name}: reference returned {oracle['status']}, expected {expected}",
                    "verdict_mismatch",
                    quiet,
                )
            pipe_status, pipe_detail, ex_xry, ex_depth = _run_pipeline_full(trans_mod, ex_text)
            ok, why = _judge_depth(oracle, pipe_status, ex_depth)
            if not ok:
                return _fail_gate(
                    report,
                    f"example {ex_name}: {why}" + (f" ({pipe_detail})" if pipe_detail else ""),
                    "verdict_mismatch",
                    quiet,
                )
            example_sem_inputs.append((ex_name, ex_text, oracle, pipe_status, ex_xry))
            report["examples"][ex_name] = expected
            baseline_statuses[("ex", ex_name)] = oracle["status"]

        seed_batches = [(seed, count), (eff_fresh_seed, eff_fresh_count)]
        gen_tasks = [
            (str(snap_trans_path), s, i, config.tv_required)
            for s, cnt in seed_batches
            for i in range(cnt)
        ]

        n_workers = workers if workers is not None else min(16, max(1, mp.cpu_count()))
        pool = (
            mp.Pool(
                n_workers,
                initializer=_init_worker,
                initargs=worker_initargs,
            )
            if n_workers > 1
            else None
        )
        deadline = time.monotonic() + GATE_POOL_TIMEOUT_S
        pool_timed_out = False
        # mp.Pool silently replaces a worker that died (e.g. os._exit in domain code) and its task
        # is lost: a changed set of worker processes means a worker died.
        initial_workers = {w.pid for w in getattr(pool, "_pool", ())} if pool is not None else set()

        def run_map(fn, tasks, chunksize=None):
            # All pool work shares one wall-clock deadline; a dead worker fails the gate at once.
            if pool is None:
                return [fn(t) for t in tasks]
            async_res = pool.map_async(fn, tasks, chunksize=chunksize)
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise _GatePoolTimeout(f"gate worker pool did not finish within {GATE_POOL_TIMEOUT_S:g}s")
                async_res.wait(min(remaining, 0.5))
                if async_res.ready():
                    return async_res.get()
                workers_now = getattr(pool, "_pool", None)
                if workers_now is not None and (
                    {w.pid for w in workers_now} != initial_workers
                    or any(w.exitcode is not None for w in workers_now)
                ):
                    raise _GatePoolTimeout("a gate worker process died without a result")

        try:
            if pool is None:
                _init_worker(*worker_initargs)
            gen_results = run_map(_worker_eval_generated, gen_tasks, chunksize=4)
            gen_results.sort(key=lambda r: (0 if r[0] == seed else 1, r[1]))

            # 2. Baseline generated differential check (verdict_mismatch).
            verdict_counts: collections.Counter[str] = collections.Counter()
            # Verdict-level failures first (examples were checked above), then semantics()/TV.
            gen_results.sort(key=lambda r: 1 if r[2] in _SEM_FAILURE_KIND else 0)
            verdicts_ok = all(
                r[2] not in ("MISMATCH", "GEN_ERROR", "ORACLE_ERROR", "WORKER_ERROR") for r in gen_results
            )
            ex_sem_outs = run_map(
                _worker_eval_example_semantics,
                [(t, o, ps, x, config.tv_required) for _n, t, o, ps, x in example_sem_inputs] if verdicts_ok else [],
            )
            for (ex_name, ex_text, _o, _ps, _x), (cat, sdetail, sinfo) in zip(example_sem_inputs, ex_sem_outs):
                if cat != "ok":
                    return _fail_gate(report, f"example {ex_name}: {cat} {sdetail}", _SEM_FAILURE_KIND[cat], quiet)
                if sinfo is not None:
                    program_info[("ex", ex_name)] = (ex_text, sinfo)
            for item_seed, idx, cat, ora_status, detail, sinfo in gen_results:
                if cat != "match":
                    repro = f"repro: python3 xiryu.py domain check {name} --case {item_seed}:{idx}"
                    fkind = _SEM_FAILURE_KIND.get(cat) or (
                        "structure_or_independence"
                        if cat in ("GEN_ERROR", "ORACLE_ERROR", "WORKER_ERROR")
                        else "verdict_mismatch"
                    )
                    return _fail_gate(
                        report,
                        f"generated spec seed={item_seed} index={idx}: {cat} {detail} ({repro})".strip(),
                        fkind,
                        quiet,
                    )
                verdict_counts[ora_status] += 1
                baseline_statuses[("gen", item_seed, idx)] = ora_status
                if sinfo is not None:
                    program_info[("gen", item_seed, idx)] = (None, sinfo)
            report["semantics_checked"] = len(program_info)
            report["tv_passed"] = sum(1 for _t, inf in program_info.values() if inf.get("tv") == domain_tv.TV_PASS)

            report["verdict_counts"] = dict(sorted(verdict_counts.items()))
            if verdict_counts.get("VERIFIED", 0) <= 0 or verdict_counts.get("VIOLATION", 0) <= 0:
                return _fail_gate(
                    report,
                    f"generator must produce both VERIFIED and VIOLATION cases; got {dict(verdict_counts)}",
                    "corpus_insufficient",
                    quiet,
                )

            example_pairs = [(k, v[1]) for k, v in sorted(manifest_items.items())]
            # 3. Translator-independent corpus sufficiency check via semantic mutants on reference.py.
            sem_items = [(str(mn), str(md)) for mn, md in sem_mutants.items()]
            suff_tasks = [
                (mn, seed_batches, example_pairs, baseline_statuses, seed)
                for mn, _ in sem_items
            ]
            suff_outs = run_map(_worker_eval_sufficiency, suff_tasks)

            insufficient: list[str] = []
            for (mn, desc), sout in zip(sem_items, suff_outs):
                if sout["error"]:
                    return _fail_gate(
                        report, f"semantic mutant {mn}: {sout['error']}", "structure_or_independence", quiet
                    )
                hits = sout["hits"]
                ok_suff = hits >= MIN_SUFFICIENCY_HITS
                report["sufficiency"][mn] = {
                    "description": desc,
                    "hits": hits,
                    "fixed_hits": sout["fixed_hits"],
                    "fresh_hits": sout["fresh_hits"],
                    "ex_hits": sout["ex_hits"],
                    "sufficient": ok_suff,
                }
                if not ok_suff:
                    insufficient.append(f"{mn} ({hits}/{MIN_SUFFICIENCY_HITS})")
            if insufficient:
                return _fail_gate(
                    report,
                    f"corpus sufficiency check failed (need >= {MIN_SUFFICIENCY_HITS} verdict-changing programs per semantic mutant): "
                    + ", ".join(insufficient),
                    "corpus_insufficient",
                    quiet,
                )

            # 3b. Size coverage of semantics() / the translator (generic, from domain.json).
            cov_fail = _check_size_coverage(report, config, program_info, run_map)
            if cov_fail:
                return _fail_gate(report, cov_fail, "corpus_insufficient", quiet)

            # 4. Validate faults.py patterns / output-transforms AFTER baseline differential + sufficiency.
            # Failures here indicate faults.py maintenance issues, NEVER semantic fault detection.
            fault_specs: list[tuple[str, str, str, str | None]] = []
            for fname, entry in faults_dict.items():
                if not isinstance(entry, tuple) or len(entry) != 2:
                    return _fail_gate(
                        report,
                        f"fault {fname!r} must be (description, [(old, new), ...] | transform_fn)",
                        "fault_maintenance",
                        quiet,
                    )
                desc, injector = entry
                if callable(injector):
                    fault_specs.append((str(fname), str(desc), str(snap_trans_path), str(fname)))
                    continue
                if not isinstance(injector, (list, tuple)) or not injector:
                    return _fail_gate(
                        report, f"fault {fname!r} has empty replacements", "fault_maintenance", quiet
                    )
                mutated_src = trans_src
                for pair in injector:
                    if not isinstance(pair, (list, tuple)) or len(pair) != 2:
                        return _fail_gate(
                            report,
                            f"fault {fname!r} has malformed replacement {pair!r}",
                            "fault_maintenance",
                            quiet,
                        )
                    old, new = pair
                    if not isinstance(old, str) or not isinstance(new, str) or old == new:
                        return _fail_gate(
                            report,
                            f"fault {fname!r} replacement must change code: {pair!r}",
                            "fault_maintenance",
                            quiet,
                        )
                    occurrences = mutated_src.count(old)
                    if occurrences != 1:
                        return _fail_gate(
                            report,
                            f"fault {fname!r} pattern matched {occurrences} times in translator.py (expected 1; update faults.py or use an output-transform fault): {old!r}",
                            "fault_maintenance",
                            quiet,
                        )
                    mutated_src = mutated_src.replace(old, new, 1)
                safe_fname = re.sub(r"[^A-Za-z0-9_.-]+", "_", str(fname))
                mutated_path = tmp_path / f"translator_{safe_fname}.py"
                mutated_path.write_text(mutated_src, encoding="utf-8")
                fault_specs.append((str(fname), str(desc), str(mutated_path), None))

            # 5. Execute fault injection across corpus + examples. Without early stopping each
            # fault's corpus is split into chunks (examples in the first) to use all workers.
            if stop_on_first_fault_hit:
                chunks = [(list(seed_batches), example_pairs)]
            else:
                step = _FAULT_CHUNK
                chunks = [
                    ([(s_, lo, min(lo + step, cnt_))], [])
                    for s_, cnt_ in seed_batches
                    for lo in range(0, cnt_, step)
                ]
                chunks[0] = (chunks[0][0], example_pairs)
            fault_tasks = [
                (mpath, out_fn_name, batches, ex_items, stop_on_first_fault_hit)
                for _, _, mpath, out_fn_name in fault_specs
                for batches, ex_items in chunks
            ]
            flat_outs = run_map(_worker_eval_fault, fault_tasks)
            fault_outs = []
            for fi in range(len(fault_specs)):
                parts = flat_outs[fi * len(chunks):(fi + 1) * len(chunks)]
                agg: dict[str, Any] = {
                    "mismatches": sum(o.get("mismatches", 0) for o in parts),
                    "gen_mismatches": sum(o.get("gen_mismatches", 0) for o in parts),
                    "ex_mismatches": sum(o.get("ex_mismatches", 0) for o in parts),
                    "first_detail": next((o["first_detail"] for o in parts if o.get("first_detail")), ""),
                }
                err = next((o["error"] for o in parts if o.get("error")), "")
                if err:
                    agg["error"] = err
                fault_outs.append(agg)
        except _GatePoolTimeout as e:
            pool_timed_out = True
            return _fail_gate(
                report,
                f"{e} (e.g. domain code called os._exit or never returned); no verdict",
                "structure_or_independence",
                quiet,
            )
        finally:
            if pool is not None:
                if pool_timed_out:
                    pool.terminate()
                else:
                    pool.close()
                pool.join()

    for (fname, _, _, _), fout in zip(fault_specs, fault_outs):
        if fout.get("error"):
            return _fail_gate(
                report, f"fault {fname}: {fout['error']}", "structure_or_independence", quiet
            )

    missed_faults: list[str] = []
    for (fname, desc, _, _), fout in zip(fault_specs, fault_outs):
        mism = fout["mismatches"]
        gen_mism = fout["gen_mismatches"]
        ex_mism = fout["ex_mismatches"]
        detected = mism > 0
        report["faults"][fname] = {
            "description": desc,
            "detected": detected,
            "mismatches": mism,
            "gen_mismatches": gen_mism,
            "ex_mismatches": ex_mism,
        }
        if not detected:
            missed_faults.append(fname)

    if missed_faults:
        return _fail_gate(
            report,
            f"fault(s) NOT detected: {', '.join(missed_faults)}",
            "fault_missed",
            quiet,
        )

    report["status"] = "PASSED"
    if not quiet:
        print(
            f"[domain] Gate PASSED: {name} "
            f"(fixed_seed={seed} n={count}, fresh_seed={eff_fresh_seed} n={eff_fresh_count}, "
            f"total_generated={count + eff_fresh_count})"
        )
        print(
            "[domain] Examples: "
            + ", ".join(f"{k}={v}" for k, v in sorted(report["examples"].items()))
        )
        print(
            "[domain] Generated verdicts (0 mismatches): "
            + ", ".join(f"{k}={v}" for k, v in sorted(report["verdict_counts"].items()))
        )
        print(
            f"[domain] semantics() vs evaluate(): {report['semantics_checked']} accepted programs agree "
            f"(verdict + shallowest depth); translation validation ({report['translation_validation']}): "
            f"{report['tv_passed']} PASS"
        )
        sizes = report["coverage"].get("sizes", {})
        if sizes:
            print(
                "[domain] Size coverage: "
                + ", ".join(f"{k}>={m['target']}: {m['programs']} programs" for k, m in sizes.items())
            )
        if "envelope" in report["coverage"]:
            print(
                "[domain] Size envelope for translation-validation-only verdicts (domain.json coverage): "
                + ", ".join(f"{k}<={v}" for k, v in report["coverage"]["envelope"].items())
                + "; largest sizes exercised: "
                + ", ".join(f"{k}={v}" for k, v in report["coverage"]["exercised"].items())
            )
        positions = report["coverage"].get("positions", {})
        if positions:
            print(
                f"[domain] Position mutants of semantics(): {len(positions)}/{len(positions)} distinguished "
                f"(>= {MIN_SUFFICIENCY_HITS} programs each)"
            )
        min_hits = min((m["hits"] for m in report["sufficiency"].values()), default=0)
        print(
            f"[domain] Corpus sufficiency: {len(report['sufficiency'])}/{len(report['sufficiency'])} "
            f"semantic mutants >= {MIN_SUFFICIENCY_HITS} hits (min_hits={min_hits})"
        )
        for mn, smeta in report["sufficiency"].items():
            print(
                f"  [sufficiency] {mn}: hits={smeta['hits']} "
                f"(fixed={smeta['fixed_hits']} fresh={smeta['fresh_hits']} ex={smeta['ex_hits']}) - {smeta['description']}"
            )
        for fname, fmeta in report["faults"].items():
            print(
                f"  [fault] {fname}: DETECTED (mismatches={fmeta['mismatches']} "
                f"gen={fmeta['gen_mismatches']} ex={fmeta['ex_mismatches']}) - {fmeta['description']}"
            )

    return True, report, DomainSnapshot(
        name, trans_src, sources["reference.py"], trans_mod, ref_mod, tv_required=config.tv_required,
        size_envelope=dict(config.coverage),
    )


def run_domain_gate(
    name: str,
    count: int = DEFAULT_GATE_COUNT,
    seed: int = DEFAULT_GATE_SEED,
    fresh_seed: int | None = None,
    fresh_count: int | None = None,
    workers: int | None = None,
    domains_dir: Path | None = None,
    quiet: bool = False,
) -> tuple[bool, dict]:
    """Run the differential + fault-injection acceptance gate on `domains/<name>/`.

    Always tests both a fixed seed and a fresh random seed per run.
    Raises XiryuError/ToolNotFoundError/ToolError on missing CaDiCaL/kernel or bad arguments.
    """
    passed, report, _ = _run_domain_gate_with_snapshot(
        name,
        count=count,
        seed=seed,
        fresh_seed=fresh_seed,
        fresh_count=fresh_count,
        workers=workers,
        domains_dir=domains_dir if domains_dir is not None else DOMAINS_DIR,
        quiet=quiet,
        stop_on_first_fault_hit=False,
    )
    return passed, report


def check_domain_case(
    name: str, seed: int, index: int, domains_dir: Path | None = None
) -> bool:
    """Reproduce and compare a single generated `(seed, index)` case for `domains/<name>/`."""
    domain_dir = resolve_domain_dir(name, domains_dir if domains_dir is not None else DOMAINS_DIR)
    if not domain_dir.is_dir():
        raise XiryuError(f"domain {name!r} does not exist: {domain_dir}")
    missing = _missing_required_files(domain_dir)
    if missing:
        raise XiryuError(f"domain {name!r} missing file(s): {', '.join(missing)}")
    runner.find_cadical()
    runner._require_kernel(runner.KERNEL_BIN, "xiryu-kernel")

    try:
        ref_mod = _load_module(domain_dir / "reference.py", f"_domain_case_ref_{name}")
        trans_mod = _load_module(domain_dir / "translator.py", f"_domain_case_trans_{name}")
        gen_mod = _load_module(domain_dir / "generator.py", f"_domain_case_gen_{name}")
        out = gen_mod.generate(seed, index)
        text = out[0] if isinstance(out, tuple) else out
        if not isinstance(text, str):
            raise TypeError(f"generator returned {type(text).__name__}")
    except BaseException as e:  # untrusted module code / generator: never an escaping exit status
        raise XiryuError(f"domain '{name}' case {seed}:{index}: {_describe_exc(e)}") from None
    oracle, ref_err = _run_oracle(ref_mod, text)
    if ref_err is not None:
        print(f"[domain] CASE MISMATCH seed={seed} index={index}: ORACLE ERROR: {ref_err}")
        return False
    pipe_status, pipe_detail, xry_text, pipe_depth = _run_pipeline_full(trans_mod, text)
    ok, why = _judge_depth(oracle, pipe_status, pipe_depth)
    if ok:
        config, _cfg_err = _load_domain_config(domain_dir)
        try:
            cat, why, _info = _check_program_semantics(
                ref_mod, text, oracle, pipe_status, xry_text, bool(config and config.tv_required)
            )
        except BaseException as e:  # untrusted code
            cat, why = "SEMANTICS_ERROR", _describe_exc(e)
        ok = cat == "ok"
        pipe_detail = "" if ok else cat
    tag = "MATCH" if ok else "MISMATCH"
    print(f"[domain] Case {tag}: {name} seed={seed} index={index} oracle={oracle['status']} pipeline={pipe_status}")
    if not ok:
        print(f"[domain] Detail: {why}" + (f" ({pipe_detail})" if pipe_detail else ""))
    print(text.rstrip())
    return ok


# ---------------------------------------------------------------------------
# Per-instance dual verification ("N-version on the actual input").
#
# For every spec checked by `check --domain` / `domain verify`, verdict A comes from the
# translator pipeline (translator.py -> .xry -> bmc_compiler -> CaDiCaL -> xiryu-kernel) and
# verdict B from reference.py's independent explicit-state semantics on the SAME text. A
# result is printed only if A and B agree under `_judge_one` (the gate's agreement rule) and,
# for VIOLATION in `bmc`/`induction` mode, on the shallowest violating step.
# Disagreement -> DomainMismatchError (exit 2). In addition, the translator's .xry is validated
# against reference.py's symbolic 1-step semantics (domain_tv.py, kernel-certified); see the TV
# policy below `run_translation_validation` for how the two checks combine (incl. budget).
#
# ROOT INVARIANT (domain mode): the CLI exits 0 or 1 ONLY from a printed, checked verdict (cross-
# checked by the reference and/or backed by a passing translation validation). Every other path --
# any Exception or BaseException from translator/reference/gate/engine -- ends in a non-verdict
# exit (2; 3 for an agreed VACUOUS/INCONCLUSIVE or an over-budget spec refused a
# translation-validation-only verdict) with a one-line message. Out of scope: untrusted domain code
# that ends the main process itself (e.g. os._exit) while it runs there (translator.translate,
# the gate's evaluate() of the examples).
# ---------------------------------------------------------------------------

DEFAULT_REFERENCE_TIMEOUT_S = 60.0
DEFAULT_REFERENCE_MEMORY_MB = 2048
_CHILD_MEMORY_RESERVE_BYTES = 16 * 1024 * 1024
_MAX_WITNESS_STEPS = 10_000


class DomainMismatchError(XiryuError):
    """Translator pipeline and independent reference disagree on one spec (CLI exit 2)."""


@dataclass
class DomainVerifyResult(VerifyResult):
    """A cross-checked domain verdict.

    `trace` is always None here so that no caller prints the translator's `.xry` trace as a
    confirmed counterexample; it is kept in `translator_trace` (NOT independently confirmed).
    `reference_witness` is the reference's own path to the violation, in domain terms.
    """

    translator_trace: list[dict] | None = None
    translator_loop_start: int | None = None
    reference_witness: list[dict] | None = None
    # Title printed above `reference_witness` (None: REFERENCE_WITNESS_TITLE).
    witness_title: str | None = None
    # Which independent assurance backs this result: "tv+reference", "tv", "reference", or "none"
    # (a non-verdict INCONCLUSIVE); printed as the mandatory `[xiryu] Assurance:` line.
    assurance: str = "reference"
    # Outcome of the per-instance 1-step translation validation (domain_tv.TV_*), if it ran.
    tv_status: str | None = None


def _printable_value(v: Any) -> Any:
    """Strings from untrusted domain code are printed with control characters escaped."""
    return domain_tv.printable(v) if isinstance(v, str) else v


def _sanitize_witness(w: Any, depth: Any) -> list[dict] | None | str:
    """Return a plain-data copy of a reference witness, None if absent, or an error string."""
    if w is None:
        return None
    if not isinstance(w, list) or not w or len(w) > _MAX_WITNESS_STEPS:
        return "witness must be a non-empty list"
    out: list[dict] = []
    for step in w:
        if not isinstance(step, dict):
            return "witness steps must be dicts"
        clean: dict[str, Any] = {}
        pr = _printable_value
        for k, v in step.items():
            if not isinstance(k, str):
                return "witness keys must be strings"
            if isinstance(v, (str, int, bool)) or v is None:
                clean[pr(k)] = pr(v)
            elif isinstance(v, (list, tuple)) and all(isinstance(x, (str, int, bool)) for x in v):
                clean[pr(k)] = [pr(x) for x in v]
            elif isinstance(v, dict) and all(
                isinstance(a, str) and isinstance(b, (str, int, bool)) for a, b in v.items()
            ):
                clean[pr(k)] = {pr(a): pr(b) for a, b in v.items()}
            else:
                return f"witness value for {k!r} is not plain data"
        out.append(clean)
    if isinstance(depth, int) and len(out) != depth + 1:
        return f"witness has {len(out)} steps but violation_depth={depth}"
    return out


def _reference_child(conn, ref_src: str, text: str, memory_mb: int | None, func: str = "evaluate") -> None:
    """Run `reference.evaluate(text)` (or `reference.semantics(text)`) in a child process and
    send one outcome tuple.

    For `func="semantics"` the outcomes are ("semantics", <JSON text>), ("absent", reason) if the
    reference defines no `semantics`, or ("status", {"status": "SPEC ERROR", ...}) on ValueError;
    the semantics is serialised to JSON in the child so only plain data reaches the parent.

    The reference module is created FRESH in this child from the gate-validated snapshot bytes
    (`ref_src`), so code that ran earlier in the parent (e.g. translator.py) cannot have patched
    the module object the gate used.
    """
    reserve = None
    try:
        # A small reserve freed on MemoryError, so the budget outcome can still be reported.
        reserve = bytearray(_CHILD_MEMORY_RESERVE_BYTES)
        if memory_mb is not None and memory_mb > 0:
            try:
                import resource

                limit = int(memory_mb) * 1024 * 1024
                _, hard = resource.getrlimit(resource.RLIMIT_AS)
                if hard != resource.RLIM_INFINITY:
                    limit = min(limit, hard)
                resource.setrlimit(resource.RLIMIT_AS, (limit, hard))
            except (ImportError, ValueError, OSError):
                pass  # no address-space limit on this platform; the wall-clock limit still applies
        ref_mod = _load_module_from_source(ref_src, "_domain_crosscheck_ref")
        if func == "semantics":
            sem_fn = getattr(ref_mod, "semantics", None)
            if not callable(sem_fn):
                conn.send(("absent", "reference.py defines no semantics(text)"))
                return
            try:
                sem = sem_fn(text)
            except ValueError as e:
                conn.send(("status", {"status": "SPEC ERROR", "detail": domain_tv.printable(str(e)[:500])}))
                return
            try:
                payload = json.dumps(sem, allow_nan=False)
            except (TypeError, ValueError, RecursionError) as e:
                conn.send(("crash", f"reference.semantics returned data that is not plain JSON ({_describe_exc(e)})"[:500]))
                return
            if len(payload) > _MAX_SEMANTICS_JSON:
                conn.send(("crash", f"reference.semantics returned more than {_MAX_SEMANTICS_JSON // (1024 * 1024)} MiB of data"))
                return
            conn.send(("semantics", payload))
            return
        try:
            res = ref_mod.evaluate(text)
        except ValueError as e:
            conn.send(("status", {"status": "SPEC ERROR", "detail": domain_tv.printable(str(e)[:500])}))
            return
        if not isinstance(res, dict) or res.get("status") not in VALID_ORACLE_STATUSES:
            conn.send(("crash", f"reference.evaluate returned invalid result: {res!r}"[:500]))
            return
        out: dict[str, Any] = {"status": res["status"]}
        if res.get("allow_inconclusive"):
            out["allow_inconclusive"] = True
        for key in ("states_explored", "violation_depth"):
            if isinstance(res.get(key), int) and not isinstance(res.get(key), bool):
                out[key] = res[key]
        if isinstance(res.get("detail"), str):
            out["detail"] = domain_tv.printable(res["detail"][:500])
        if res["status"] == "VIOLATION":
            w = _sanitize_witness(res.get("witness"), out.get("violation_depth"))
            if isinstance(w, str):
                conn.send(("crash", f"reference.evaluate returned an invalid witness: {w}"))
                return
            if w is not None:
                out["witness"] = w
        conn.send(("status", out))
    except MemoryError:
        reserve = None
        try:
            conn.send(("budget", f"memory limit {memory_mb} MiB exceeded"))
        except BaseException:
            pass
    except BaseException as e:  # reference.py is untrusted code: report, never propagate
        reserve = None
        try:
            conn.send(("crash", f"reference raised {_describe_exc(e)}"[:500]))
        except BaseException:
            pass
    finally:
        del reserve
        try:
            conn.close()
        except BaseException:
            pass


def _load_module_from_source(src: str, mod_name: str):
    with tempfile.TemporaryDirectory(prefix="xiryu-domain-ref-") as td:
        sp = Path(td) / "reference_snapshot.py"
        sp.write_text(src, encoding="utf-8")
        sp.chmod(0o444)
        return _load_module(sp, mod_name)


def run_reference_budgeted(
    snapshot: DomainSnapshot,
    text: str,
    timeout_s: float = DEFAULT_REFERENCE_TIMEOUT_S,
    memory_mb: int | None = DEFAULT_REFERENCE_MEMORY_MB,
    func: str = "evaluate",
) -> tuple[str, Any, float]:
    """Evaluate `text` with the snapshot's reference under a wall-clock + memory budget.

    The budget is enforced by the engine on a child process (it does not depend on
    reference.py cooperating). Returns (kind, payload, seconds) where kind is
    "status" (payload: oracle dict, incl. SPEC ERROR), "budget" (payload: reason) or
    "crash" (payload: message); for `func="semantics"` also "semantics" (payload: JSON text)
    and "absent". Never raises for anything the child does; failures to start the child
    (e.g. OSError: EAGAIN) raise XiryuError.
    """
    if func not in ("evaluate", "semantics"):
        raise XiryuError(f"unknown reference entry point {func!r}")
    if timeout_s is None or timeout_s <= 0:
        raise XiryuError("--reference-timeout must be a positive number of seconds")
    if memory_mb is not None and memory_mb <= 0:
        raise XiryuError("--reference-memory must be a positive number of MiB")
    ctx = mp.get_context("fork" if "fork" in mp.get_all_start_methods() else "spawn")
    t0 = time.monotonic()
    proc = None
    parent_conn = None
    try:
        parent_conn, child_conn = ctx.Pipe(duplex=False)
        proc = ctx.Process(
            target=_reference_child,
            args=(child_conn, snapshot.ref_src, text, memory_mb, func),
            daemon=True,
        )
        proc.start()
        child_conn.close()
        if not parent_conn.poll(timeout_s):
            return "budget", f"wall-clock limit {timeout_s:g}s exceeded", time.monotonic() - t0
        try:
            kind, payload = parent_conn.recv()
        except (EOFError, OSError):
            proc.join(5)
            code = proc.exitcode
            if code not in (0, None) and memory_mb:
                return (
                    "budget",
                    f"reference process died without a result under the {memory_mb} MiB memory limit "
                    f"(exit code {code}; presumed memory exhaustion)",
                    time.monotonic() - t0,
                )
            return "crash", f"reference process died without a result (exit code {code})", time.monotonic() - t0
        allowed = ("status", "budget", "crash") + (("semantics", "absent") if func == "semantics" else ())
        if kind not in allowed:
            return "crash", f"reference process sent an unexpected message {kind!r}", time.monotonic() - t0
        proc.join(5)
        if kind in ("crash", "budget", "absent") and isinstance(payload, str):
            payload = domain_tv.printable(payload)
        return kind, payload, time.monotonic() - t0
    except XiryuError:
        raise
    except Exception as e:  # OSError on fork/pipe, UnpicklingError on recv, ...
        raise XiryuError(f"cannot run the independent reference cross-check: {_describe_exc(e)}") from None
    finally:
        try:
            if proc is not None and proc.is_alive():
                proc.kill()
                proc.join(5)
        except Exception:
            pass
        if parent_conn is not None:
            parent_conn.close()


def _trace_depth(res: VerifyResult) -> int | None:
    """Depth of the pipeline's counterexample when it is the shallowest one (bmc / induction)."""
    if res.trace and res.mode in ("bmc", "induction") and res.loop_start is None:
        return len(res.trace) - 1
    return None


def _cross_check(
    name: str,
    spec_path: Path,
    pipe_status: str,
    pipe_res: VerifyResult | None,
    pipe_err: XrySpecError | None,
    ref_outcome: tuple[str, Any, float],
) -> DomainVerifyResult:
    """Combine verdict A (pipeline) and verdict B (reference) for one spec.

    Rules (documented in docs/domain-dsl.en.md "Per-instance cross-check"):
    - reference crash / invalid result      -> XiryuError (exit 2), translator verdict NOT shown
    - reference over budget                 -> not decided here. `_verify_one_spec` never passes a
      budget outcome to this function: it calls `_tv_only_result` instead (the verdict only with a
      passing TV, otherwise no verdict, exit 2). A budget outcome given directly (unit tests only)
      yields a non-verdict INCONCLUSIVE placeholder (phase "reference_budget"), never a verdict.
    - `_judge_one(reference, pipeline)` ok  -> the pipeline's verdict, detail notes the agreement
      (both SPEC ERROR -> XrySpecError, exit 2); for VIOLATION in bmc/induction mode the pipeline's
      shallowest violating step must equal the reference's `violation_depth`
    - otherwise                             -> DomainMismatchError (exit 2)
    """
    kind, payload, _secs = ref_outcome
    pipe_desc = pipe_status
    if pipe_res is not None and pipe_res.detail:
        pipe_desc += f" ({pipe_res.detail})"
    elif pipe_err is not None:
        pipe_desc += f" ({' '.join(str(pipe_err).split())})"
    if kind == "crash":
        raise XiryuError(
            f"domain '{name}': independent reference failed on {domain_tv.printable(str(spec_path))} ({payload}); "
            f"refusing to report the translator pipeline verdict ({pipe_status}) unconfirmed"
        )
    if kind == "budget":
        return DomainVerifyResult(
            status="INCONCLUSIVE",
            mode=pipe_res.mode if pipe_res is not None else "bmc",
            phase="reference_budget",
            detail=(
                f"independent reference could not confirm within its budget ({payload}); "
                f"translator pipeline said {pipe_desc}; not reported as a verdict "
                f"(raise --reference-timeout / --reference-memory to retry)"
            ),
        )
    oracle = payload
    ok, why = _judge_one(oracle, pipe_status)
    ref_status = oracle["status"]
    ref_desc = ref_status
    if oracle.get("detail"):
        ref_desc += f" ({' '.join(str(oracle['detail']).split())})"
    elif "violation_depth" in oracle:
        ref_desc += f" (at step {oracle['violation_depth']})"
    if not ok:
        raise DomainMismatchError(
            f"DOMAIN MISMATCH: translator pipeline={pipe_desc}, reference={ref_desc} "
            f"on {domain_tv.printable(str(spec_path))} (domain '{name}'); no verdict is reported because the two independent "
            f"implementations of spec.md disagree on this input (translator.py and/or reference.py is wrong)"
        )
    note = f"cross-checked by independent reference: {ref_status}"
    if pipe_status == "VIOLATION":
        assert pipe_res is not None
        pipe_depth = _trace_depth(pipe_res)
        ref_depth = oracle.get("violation_depth")
        if pipe_depth is not None and isinstance(ref_depth, int):
            if pipe_depth != ref_depth:
                raise DomainMismatchError(
                    f"DOMAIN MISMATCH: translator pipeline=VIOLATION at step {pipe_depth}, "
                    f"reference=VIOLATION at step {ref_depth} (shallowest violating step differs) "
                    f"on {domain_tv.printable(str(spec_path))} (domain '{name}'); no verdict is reported because the two "
                    f"independent implementations of spec.md disagree on this input"
                )
            note += f" at step {ref_depth} (shallowest violating step agrees)"
        elif pipe_depth is None:
            note += " (violation step not compared: the pipeline trace is not a shortest trace in this mode)"
        else:
            note += " (violation step not compared: reference returned no violation_depth)"
    if "states_explored" in oracle:
        note += f" ({oracle['states_explored']} states explored)"
    if pipe_status == "INCONCLUSIVE":
        note += ", INCONCLUSIVE allowed by reference"
    if pipe_status == "SPEC ERROR":
        assert pipe_err is not None
        ref_msg = " ".join(str(oracle.get("detail", "")).split())
        raise XrySpecError(f"{pipe_err}; {note}" + (f" ({ref_msg})" if ref_msg else ""))
    assert pipe_res is not None
    return DomainVerifyResult(
        status=pipe_res.status,
        mode=pipe_res.mode,
        phase=pipe_res.phase,
        trace=None,
        loop_start=None,
        detail=(f"{pipe_res.detail}; {note}" if pipe_res.detail else note),
        translator_trace=pipe_res.trace,
        translator_loop_start=pipe_res.loop_start,
        reference_witness=oracle.get("witness") if pipe_status == "VIOLATION" else None,
    )


REFERENCE_WITNESS_TITLE = "Counterexample from the independent reference (domain terms):"
TRANSLATOR_TRACE_TITLE = "Translator-level .xry trace (NOT independently confirmed):"


TV_REPLAY_TITLE = (
    "Counterexample (translator .xry trace, replayed step by step against the independent "
    "semantics; domain terms):"
)


def _format_domain_spec_error(spec_path: Path, msg: str) -> str:
    """Attach `<spec_path>:<line>:` to domain parse/validation errors when line info is present."""
    clean = domain_tv.printable(" ".join(str(msg).split()))
    safe_path = domain_tv.printable(str(spec_path))
    m = re.match(r"^(?:[A-Za-z_][A-Za-z0-9_-]*\s+)?line\s+(\d+)\s*:\s*(.*)$", clean)
    if m:
        return f"{safe_path}:{m.group(1)}: {m.group(2)}"
    return f"{safe_path}: {clean}"


def format_reference_witness(witness: list[dict], title: str = REFERENCE_WITNESS_TITLE) -> str:
    lines = [title]
    for i, step in enumerate(witness):
        n = step.get("step", i)
        parts: list[str] = []
        if step.get("transition") is not None:
            via = f"--{step['transition']}"
            if step.get("user") is not None and step.get("role") is not None:
                via += f" by {step['user']} ({step['role']})"
            elif step.get("user") is not None:
                via += f" by {step['user']}"
            elif step.get("role") is not None:
                via += f" by {step['role']}"
            parts.append(via + "-->")
        for k, v in step.items():
            if k in ("step", "transition", "role", "user"):
                continue
            if isinstance(v, list):
                v = "{" + ", ".join(str(x) for x in v) + "}"
            elif isinstance(v, dict):
                v = "{" + ", ".join(f"{a}={b}" for a, b in v.items()) + "}"
            parts.append(f"{k}={v}")
        lines.append(f"  Step {n}: " + " ".join(parts))
    return "\n".join(lines)


# `[xiryu] Assurance: <level> (<explanation>)`, printed for every domain result right after the
# Result line. <level> is machine-greppable; exit codes do not depend on it.
ASSURANCE_LINES = {
    "tv+reference": "translator+semantics+evaluate (translator, semantics() and evaluate() agree on this spec)",
    "reference": (
        "translator+evaluate (translator pipeline and evaluate() agree on this spec; "
        "translation validation not applied)"
    ),
    "tv": (
        "translator+semantics (translator and semantics() only: 2 independent implementations agree on this "
        "spec; the explicit reference evaluate() was not run to completion on it, so a mistake shared by "
        "translator.py and semantics() would not be caught)"
    ),
    "none": "none (not a verdict)",
}
# Suffix of the Result line of a translation-validation-only verdict.
TV_ONLY_RESULT_SUFFIX = " (2-implementation agreement; explicit reference skipped)"


def print_domain_check_result(res: VerifyResult, verbose: bool = False) -> int:
    """Print a cross-checked domain result; return its exit code.

    By default prints only the Result, Assurance, confirmed reference witness (domain terms),
    and Detail lines. The unconfirmed translator `.xry` trace is shown only when `verbose=True`.
    """
    is_domain = isinstance(res, DomainVerifyResult)
    suffix = TV_ONLY_RESULT_SUFFIX if is_domain and res.assurance == "tv" else ""
    print(f"[xiryu] Result: {res.status}{suffix}")
    if is_domain:
        print(f"[xiryu] Assurance: {ASSURANCE_LINES.get(res.assurance, res.assurance)}")
    if isinstance(res, DomainVerifyResult):
        if res.reference_witness:
            print(format_reference_witness(res.reference_witness, res.witness_title or REFERENCE_WITNESS_TITLE))
        if verbose and res.translator_trace:
            print(runner.format_trace(res.translator_trace, res.translator_loop_start, TRANSLATOR_TRACE_TITLE))
    elif verbose and res.trace:  # not produced by the cross-check (e.g. REJECTED passthrough has no trace)
        print(runner.format_trace(res.trace, res.loop_start, TRANSLATOR_TRACE_TITLE))
    if res.detail:
        print(f"[xiryu] Detail: {res.detail}")
    return runner.CHECK_EXIT_CODES[res.status]


# ---------------------------------------------------------------------------
# Per-instance 1-step translation validation (TV), see domain_tv.py.
#
# Policy (docs/domain-dsl.en.md section 3):
# - TV FAIL (a SAT obligation or a broken correspondence) -> DOMAIN MISMATCH (exit 2), whatever
#   the explicit reference says (its outcome is appended to the message for diagnosis).
# - TV PASS -> the explicit reference still runs under its budget; if it answers, both must agree
#   (`_cross_check`); if it is over budget, the pipeline verdict is reported on the strength of TV
#   (Result line suffix TV_ONLY_RESULT_SUFFIX, `[xiryu] Assurance: translator+semantics`), unless
#   --require-reference is given or the spec is outside the gate's size envelope (then a
#   non-verdict INCONCLUSIVE, exit 3).
# - TV NOT_APPLICABLE / ERROR -> a verdict only if the explicit reference agrees within its
#   budget; over budget -> no verdict (exit 2).
# ---------------------------------------------------------------------------


def run_translation_validation(
    snapshot: DomainSnapshot,
    text: str,
    xry_text: str,
    timeout_s: float = DEFAULT_REFERENCE_TIMEOUT_S,
    memory_mb: int | None = DEFAULT_REFERENCE_MEMORY_MB,
) -> domain_tv.TVResult:
    """Obtain the reference's symbolic semantics (budgeted child process, plain JSON data) and
    validate the translator's `.xry` against it, obligation by obligation (kernel-certified).

    Never returns PASS unless every obligation's UNSAT was accepted by xiryu-kernel. Failures to
    start the child raise XiryuError (as for the explicit reference)."""
    t0 = time.monotonic()
    try:
        spec = runner._parse(xry_text)
    except XrySpecError as e:
        return domain_tv.TVResult(domain_tv.TV_NOT_APPLICABLE, f"the .xry does not parse ({e})")
    kind, payload, _secs = run_reference_budgeted(
        snapshot, text, timeout_s=timeout_s, memory_mb=memory_mb, func="semantics"
    )
    if kind == "absent":
        return domain_tv.TVResult(domain_tv.TV_NOT_APPLICABLE, f"TV not applicable: {payload}")
    if kind in ("budget", "crash"):
        return domain_tv.TVResult(domain_tv.TV_ERROR, f"reference.semantics failed ({payload})")
    if kind == "status":
        detail = " ".join(str(payload.get("detail", "")).split()) if isinstance(payload, dict) else ""
        return domain_tv.TVResult(
            domain_tv.TV_FAIL,
            "the independent semantics rejects the spec (SPEC ERROR"
            + (f": {detail}" if detail else "")
            + ") but the translator lowered it to a valid .xry",
        )
    try:
        sem = domain_tv.parse_semantics(json.loads(payload))
    except (domain_tv.SemanticsError, ValueError, TypeError, RecursionError) as e:
        return domain_tv.TVResult(domain_tv.TV_ERROR, f"reference.semantics returned invalid semantics ({_describe_exc(e)})")
    try:
        res = domain_tv.validate_translation(sem, spec)
    except (XiryuError, ValueError, KeyError, RecursionError) as e:
        return domain_tv.TVResult(domain_tv.TV_ERROR, f"translation validation could not run ({_describe_exc(e)})", semantics=sem)
    res.seconds = time.monotonic() - t0
    return res


def _tv_note(tv: domain_tv.TVResult) -> str:
    if tv.status == domain_tv.TV_PASS:
        return f"1-step translation validated (DRAT-certified; {tv.summary()})"
    label = "not applicable" if tv.status == domain_tv.TV_NOT_APPLICABLE else "error"
    return f"translation validation not applied ({label}: {tv.reason}); assurance: explicit reference cross-check only"


def _reference_summary_for_mismatch(
    name: str,
    spec_path: Path,
    pipe_status: str,
    pipe_res: VerifyResult | None,
    pipe_err: XrySpecError | None,
    ref_outcome: tuple[str, Any, float],
) -> str:
    """What the explicit reference said, for the message of a TV DOMAIN MISMATCH."""
    kind, payload, _ = ref_outcome
    if kind == "budget":
        return f"explicit reference: over budget ({payload})"
    if kind == "crash":
        return f"explicit reference: failed ({payload})"
    try:
        _cross_check(name, spec_path, pipe_status, pipe_res, pipe_err, ref_outcome)
    except DomainMismatchError as e:
        return f"explicit reference cross-check also disagrees: {e}"
    except (XiryuError, XrySpecError) as e:
        return f"explicit reference cross-check: {' '.join(str(e).split())}"
    return (
        f"the explicit reference happens to agree with the translator pipeline's verdict on this spec "
        f"({pipe_status}), but the lowered transition system is not the spec's"
    )


def _verify_one_spec(
    snapshot: DomainSnapshot,
    spec_path: Path,
    emit_xry: Path | None,
    auto_steps: int | None,
    reference_timeout: float,
    reference_memory_mb: int | None,
    require_reference: bool = False,
) -> VerifyResult:
    name = snapshot.name
    trans_mod = snapshot.trans_mod
    text = _read_input(spec_path)
    pipe_res: VerifyResult | None = None
    pipe_err: XrySpecError | None = None
    xry_text: Any = None
    try:
        xry_text = trans_mod.translate(text)
    except ValueError as e:
        pipe_err = XrySpecError(_format_domain_spec_error(spec_path, str(e)))
    except BaseException as e:  # incl. SystemExit / KeyboardInterrupt raised by translator.py
        raise XiryuError(
            f"domain translator '{name}' failed unexpectedly ({_describe_exc(e)})"
        ) from None
    if pipe_err is None:
        if not isinstance(xry_text, str):
            raise XiryuError(
                f"domain translator '{name}' returned {type(xry_text).__name__}, expected str"
            )
        try:
            pipe_res = runner.verify_text(xry_text, auto_steps=auto_steps)
        except XrySpecError as e:
            pipe_err = e
    if pipe_res is not None and pipe_res.status == "REJECTED":
        # The kernel rejected the solver's certificate: an infrastructure failure, never a
        # verdict (exit 4). Nothing to cross-check; --emit-xry is not written.
        return pipe_res
    pipe_status = pipe_res.status if pipe_res is not None else "SPEC ERROR"
    if pipe_res is not None:
        # semantics() is a cheap 1-step construction: it gets at least the default budget, so a
        # small --reference-timeout (meant for the explicit BFS) does not starve it.
        tv = run_translation_validation(
            snapshot,
            text,
            xry_text,
            timeout_s=max(reference_timeout, DEFAULT_REFERENCE_TIMEOUT_S),
            memory_mb=reference_memory_mb,
        )
    else:
        tv = domain_tv.TVResult(domain_tv.TV_NOT_APPLICABLE, "the translator produced no valid .xry")
    ref_outcome = run_reference_budgeted(
        snapshot, text, timeout_s=reference_timeout, memory_mb=reference_memory_mb
    )
    if snapshot.tv_required and pipe_res is not None and tv.status == domain_tv.TV_NOT_APPLICABLE:
        # domain.json declares TV required: a translation that escapes it (e.g. by declaring an
        # auxiliary state variable) is refused, never silently cross-checked by the BFS alone.
        raise DomainMismatchError(
            f"DOMAIN MISMATCH: translation validation is required for domain '{name}' (domain.json) but "
            f"is not applicable on {domain_tv.printable(str(spec_path))} ({tv.reason}); no verdict is reported"
        )
    if snapshot.tv_required and pipe_res is not None and tv.status == domain_tv.TV_ERROR:
        raise XiryuError(
            f"domain '{name}': no verdict for {domain_tv.printable(str(spec_path))}: translation validation is required (domain.json) "
            f"but did not run to completion ({tv.reason}); translator pipeline said {pipe_status}"
        )
    if tv.status == domain_tv.TV_FAIL:
        ref_note = _reference_summary_for_mismatch(name, spec_path, pipe_status, pipe_res, pipe_err, ref_outcome)
        raise DomainMismatchError(
            f"DOMAIN MISMATCH: 1-step translation validation failed on {domain_tv.printable(str(spec_path))} (domain '{name}'): "
            f"{tv.reason}; no verdict is reported because the translator's .xry does not mean the spec "
            f"(per the independently parsed semantics); {ref_note}"
        )
    if ref_outcome[0] == "budget":
        res = _tv_only_result(name, spec_path, pipe_res, pipe_status, tv, ref_outcome, snapshot, require_reference)
    else:
        res = _cross_check(name, spec_path, pipe_status, pipe_res, pipe_err, ref_outcome)
        res.detail = f"{res.detail}; {_tv_note(tv)}"
        res.tv_status = tv.status
        res.assurance = "tv+reference" if tv.status == domain_tv.TV_PASS else "reference"
    if emit_xry is not None and res.phase != "reference_budget" and isinstance(xry_text, str):
        # Written only after the two implementations agreed. The file carries only the
        # translator's word: the kernel certifies this .xry, not that it means the .aflow.
        try:
            emit_xry.write_bytes(xry_text.encode("utf-8"))
        except OSError as e:
            raise XiryuError(f"cannot write --emit-xry {emit_xry}: {e.strerror or e}") from e
    return res


def _tv_only_result(
    name: str,
    spec_path: Path,
    pipe_res: VerifyResult | None,
    pipe_status: str,
    tv: domain_tv.TVResult,
    ref_outcome: tuple[str, Any, float],
    snapshot: DomainSnapshot | None = None,
    require_reference: bool = False,
) -> DomainVerifyResult:
    """The explicit reference is over budget: report the pipeline verdict only if TV passed, the
    spec is inside the gate's size envelope and --require-reference was not given (those two give
    a non-verdict INCONCLUSIVE, exit 3)."""
    budget_msg = ref_outcome[1]
    if tv.status != domain_tv.TV_PASS or pipe_res is None:
        what = "not applicable" if tv.status == domain_tv.TV_NOT_APPLICABLE else "did not run to completion"
        raise XiryuError(
            f"domain '{name}': no verdict for {domain_tv.printable(str(spec_path))}: translation validation {what} ({tv.reason}) "
            f"and the independent reference could not confirm within its budget ({budget_msg}); "
            f"translator pipeline said {pipe_status} (raise --reference-timeout / --reference-memory to retry)"
        )

    def no_verdict(why: str) -> DomainVerifyResult:
        return DomainVerifyResult(
            status="INCONCLUSIVE",
            mode=pipe_res.mode,
            phase="reference_budget",
            detail=(
                f"{why}; the explicit reference evaluate() could not confirm within its budget ({budget_msg}); "
                f"translator pipeline said {pipe_status} and 1-step translation validation passed ({tv.summary()}), "
                f"but that is not reported as a verdict (raise --reference-timeout / --reference-memory to retry)"
            ),
            assurance="none",
            tv_status=tv.status,
        )

    if require_reference:
        return no_verdict("--require-reference: a verdict needs the explicit reference")
    envelope = snapshot.size_envelope if snapshot is not None else None
    if envelope is None:
        return no_verdict("no size envelope from the acceptance gate")
    metrics = domain_tv.size_metrics(tv.semantics)
    beyond = [f"{k} {metrics[k]} > {envelope.get(k, 0)}" for k in domain_tv.COVERAGE_KEYS if metrics[k] > envelope.get(k, 0)]
    if beyond:
        return no_verdict(
            "the spec is larger than the sizes the acceptance gate exercised (domain.json coverage: "
            + ", ".join(beyond) + ")"
        )
    note = (
        "1-step translation validated (DRAT-certified); explicit reference skipped (over budget)"
        f" [{tv.summary()}; reference budget: {budget_msg}]"
    )
    witness = None
    if pipe_res.status == "VIOLATION":
        if not pipe_res.trace or pipe_res.loop_start is not None or pipe_res.mode != "bmc":
            raise XiryuError(f"domain '{name}': no verdict for {domain_tv.printable(str(spec_path))}: the pipeline gave no bmc trace to confirm")
        try:
            witness = domain_tv.replay_trace(tv.semantics, pipe_res.trace)
        except (ValueError, KeyError) as e:
            raise XiryuError(
                f"domain '{name}': no verdict for {domain_tv.printable(str(spec_path))}: the translator's counterexample does not replay "
                f"against the independent semantics ({e}) although translation validation passed; refusing"
            ) from None
        note += f"; counterexample replayed against the independent semantics (violation at step {len(witness) - 1})"
    return DomainVerifyResult(
        status=pipe_res.status,
        mode=pipe_res.mode,
        phase=pipe_res.phase,
        trace=None,
        loop_start=None,
        detail=(f"{pipe_res.detail}; {note}" if pipe_res.detail else note),
        translator_trace=None,
        translator_loop_start=None,
        reference_witness=witness,
        witness_title=TV_REPLAY_TITLE if witness is not None else None,
        assurance="tv",
        tv_status=tv.status,
    )


def _verify_specs_with_snapshot(
    snapshot: DomainSnapshot,
    spec_paths: list[Path],
    emit_xry: Path | None = None,
    auto_steps: int | None = None,
    reference_timeout: float = DEFAULT_REFERENCE_TIMEOUT_S,
    reference_memory_mb: int | None = DEFAULT_REFERENCE_MEMORY_MB,
    require_reference: bool = False,
) -> list[tuple[Path, VerifyResult | None, Exception | None]]:
    """Verify `spec_paths` with the translator AND the reference of `snapshot`, cross-checked.

    INTERNAL: `snapshot` MUST come from a live gate run that PASSED in the same invocation
    (`verify_domain_specs` is the only production caller). The unit tests call this directly
    with an injected faulty translator to exercise the cross-check in isolation (test-only
    gate bypass); no CLI path reaches it without the live gate.

    Every error is returned as an XiryuError or XrySpecError (never another exception type and
    never a BaseException such as SystemExit raised by untrusted code).
    """
    results: list[tuple[Path, VerifyResult | None, Exception | None]] = []
    for spec_path in spec_paths:
        try:
            res = _verify_one_spec(
                snapshot, spec_path, emit_xry, auto_steps, reference_timeout, reference_memory_mb,
                require_reference,
            )
            results.append((spec_path, res, None))
        except (XiryuError, XrySpecError) as exc:
            results.append((spec_path, None, exc))
        except BaseException as exc:
            results.append(
                (
                    spec_path,
                    None,
                    XiryuError(f"domain '{snapshot.name}' verification of {domain_tv.printable(str(spec_path))} failed: {_describe_exc(exc)}"),
                )
            )
    return results


def verify_domain_specs(
    name: str,
    spec_paths: list[Path],
    domains_dir: Path | None = None,
    emit_xry: Path | None = None,
    auto_steps: int | None = None,
    live_count: int = LIVE_GATE_FIXED_COUNT,
    live_fresh_count: int = LIVE_GATE_FRESH_COUNT,
    reference_timeout: float = DEFAULT_REFERENCE_TIMEOUT_S,
    reference_memory_mb: int | None = DEFAULT_REFERENCE_MEMORY_MB,
    require_reference: bool = False,
    verbose: bool = False,
) -> list[tuple[Path, VerifyResult | None, Exception | None]]:
    """Run the live acceptance gate, then verify AND cross-check `spec_paths` on its snapshot.

    Refuses with XiryuError (CLI exit 2) if the live gate fails or any independence/manifest check
    fails. Each spec's result is reported only if the translator pipeline and the independent
    reference agree on that spec (see `_cross_check`). Never reads or trusts any cached `.gate.json`.
    """
    if reference_timeout is None or reference_timeout <= 0:
        raise XiryuError("--reference-timeout must be a positive number of seconds")
    if reference_memory_mb is not None and reference_memory_mb <= 0:
        raise XiryuError("--reference-memory must be a positive number of MiB")
    passed, report, snapshot = _run_domain_gate_with_snapshot(
        name,
        count=live_count,
        seed=DEFAULT_GATE_SEED,
        fresh_seed=None,
        fresh_count=live_fresh_count,
        domains_dir=domains_dir if domains_dir is not None else DOMAINS_DIR,
        quiet=True,
        stop_on_first_fault_hit=True,
    )
    if not passed or snapshot is None:
        raise XiryuError(
            f"domain '{name}' failed live acceptance gate: {report.get('reason', 'unknown failure')}"
        )

    if verbose:
        print(
            f"[domain] Live gate PASSED: {name} "
            f"(fixed_seed={report['seed']} n={report['count']}, "
            f"fresh_seed={report['fresh_seed']} n={report['fresh_count']}, "
            f"sufficiency={len(report['sufficiency'])}/{len(report['sufficiency'])}, "
            f"semantics={report.get('semantics_checked', 0)} programs, tv_pass={report.get('tv_passed', 0)}, "
            f"positions={len(report.get('coverage', {}).get('positions', {}))}, "
            f"faults={len(report['faults'])}/{len(report['faults'])})",
            file=sys.stderr,
        )
    else:
        total_gen = report.get("total_generated", report.get("count", 0) + report.get("fresh_count", 0))
        sem_n = report.get("semantics_checked", 0)
        tv_n = report.get("tv_passed", 0)
        tv_str = f"tv={tv_n}/{sem_n}" if sem_n else "tv=none"
        print(
            f"[domain] Live gate PASSED: {name} "
            f"(fresh_seed={report.get('fresh_seed', '?')}, {total_gen} gen, "
            f"{len(report.get('examples', {}))} ex, {len(report.get('faults', {}))} faults, {tv_str})",
            file=sys.stderr,
        )
    return _verify_specs_with_snapshot(
        snapshot,
        spec_paths,
        emit_xry=emit_xry,
        auto_steps=auto_steps,
        reference_timeout=reference_timeout,
        reference_memory_mb=reference_memory_mb,
        require_reference=require_reference,
    )


def verify_domain_spec(
    name: str,
    spec_path: Path,
    domains_dir: Path | None = None,
    emit_xry: Path | None = None,
    auto_steps: int | None = None,
    live_count: int = LIVE_GATE_FIXED_COUNT,
    live_fresh_count: int = LIVE_GATE_FRESH_COUNT,
    reference_timeout: float = DEFAULT_REFERENCE_TIMEOUT_S,
    reference_memory_mb: int | None = DEFAULT_REFERENCE_MEMORY_MB,
    require_reference: bool = False,
    verbose: bool = False,
) -> VerifyResult:
    """Run live acceptance gate and verify (with per-instance cross-check) a single domain spec."""
    items = verify_domain_specs(
        name,
        [spec_path],
        domains_dir=domains_dir,
        emit_xry=emit_xry,
        auto_steps=auto_steps,
        live_count=live_count,
        live_fresh_count=live_fresh_count,
        reference_timeout=reference_timeout,
        reference_memory_mb=reference_memory_mb,
        require_reference=require_reference,
        verbose=verbose,
    )
    _, res, err = items[0]
    if err is not None:
        raise err
    assert res is not None
    return res
