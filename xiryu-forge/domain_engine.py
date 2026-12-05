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
from pathlib import Path
from typing import Any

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

REQUIRED_FILES = (
    "spec.md",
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


def check_independence(domain_dir: Path) -> list[str]:
    """Check independence of `reference.py` and `translator.py`.

    Performs static AST import/call checks plus a heuristic check that `translator.py`
    and `reference.py` do not share regex pattern literals.
    """
    errors: list[str] = []
    ref_path = domain_dir / "reference.py"
    trans_path = domain_dir / "translator.py"
    parsed_trees: dict[str, ast.AST] = {}

    for label, path in (("reference.py", ref_path), ("translator.py", trans_path)):
        try:
            src = path.read_text(encoding="utf-8")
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
    except Exception as e:
        return None, f"reference.evaluate raised {type(e).__name__}: {e}"
    if not isinstance(res, dict) or res.get("status") not in VALID_ORACLE_STATUSES:
        return None, f"reference.evaluate returned invalid result: {res!r}"
    return res, None


def _run_pipeline_with_translator(
    trans_mod, text: str, output_transform=None
) -> tuple[str, str]:
    try:
        xry_text = trans_mod.translate(text)
        if output_transform is not None:
            xry_text = output_transform(xry_text)
    except ValueError as e:
        return "SPEC ERROR", str(e)
    except Exception as e:
        return "TRANSLATOR_CRASH", f"{type(e).__name__}: {e}"
    if not isinstance(xry_text, str):
        return "TRANSLATOR_CRASH", f"translate returned {type(xry_text).__name__}, expected str"
    try:
        res = runner.verify_text(xry_text)
        return res.status, res.detail or ""
    except XrySpecError as e:
        return "SPEC ERROR", str(e)
    except XiryuError as e:
        return "ERROR", str(e)


_WORKER_STATE: dict[str, Any] = {}


def _init_worker(ref_path_str: str, gen_path_str: str, faults_path_str: str | None = None):
    sys.dont_write_bytecode = True
    _WORKER_STATE.clear()
    _WORKER_STATE["ref"] = _load_module(Path(ref_path_str), "_domain_gate_ref")
    _WORKER_STATE["gen"] = _load_module(Path(gen_path_str), "_domain_gate_gen")
    _WORKER_STATE["faults"] = (
        _load_module(Path(faults_path_str), "_domain_gate_faults")
        if faults_path_str is not None
        else None
    )
    _WORKER_STATE["trans_path"] = None
    _WORKER_STATE["trans"] = None


def _get_translator(trans_path_str: str):
    if _WORKER_STATE.get("trans_path") != trans_path_str:
        mod_id = abs(hash(trans_path_str))
        _WORKER_STATE["trans"] = _load_module(Path(trans_path_str), f"_domain_gate_trans_{mod_id}")
        _WORKER_STATE["trans_path"] = trans_path_str
    return _WORKER_STATE["trans"]


def _worker_eval_generated(task: tuple[str, int, int]) -> tuple[int, int, str, str, str]:
    trans_path_str, seed, index = task
    ref_mod = _WORKER_STATE["ref"]
    gen_mod = _WORKER_STATE["gen"]
    trans_mod = _get_translator(trans_path_str)

    try:
        out = gen_mod.generate(seed, index)
        text = out[0] if isinstance(out, tuple) else out
        if not isinstance(text, str):
            return seed, index, "GEN_ERROR", "SPEC ERROR", f"generator returned {type(text).__name__}"
    except Exception as e:
        return seed, index, "GEN_ERROR", "SPEC ERROR", f"generator raised {type(e).__name__}: {e}"

    oracle, ref_err = _run_oracle(ref_mod, text)
    if ref_err is not None:
        return seed, index, "ORACLE_ERROR", "SPEC ERROR", ref_err

    pipe_status, pipe_detail = _run_pipeline_with_translator(trans_mod, text)
    ok, why = _judge_one(oracle, pipe_status)
    return (
        seed,
        index,
        ("match" if ok else "MISMATCH"),
        oracle["status"],
        ("" if ok else why + (f" ({pipe_detail})" if pipe_detail else "")),
    )


def _worker_eval_fault(task: tuple) -> dict[str, Any]:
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

    for seed, cnt in seed_batches:
        for i in range(cnt):
            out = gen_mod.generate(seed, i)
            text = out[0] if isinstance(out, tuple) else out
            oracle, ref_err = _run_oracle(ref_mod, text)
            if ref_err is not None:
                gen_mismatches += 1
                first_detail = first_detail or f"seed={seed} idx={i}: {ref_err}"
            else:
                pipe_status, _ = _run_pipeline_with_translator(trans_mod, text, out_transform)
                ok, why = _judge_one(oracle, pipe_status)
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
            pipe_status, _ = _run_pipeline_with_translator(trans_mod, ex_text, out_transform)
            ok, why = _judge_one(oracle, pipe_status)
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
    mname, seed_batches, example_items, baseline_statuses, fixed_seed = task
    ref_mod = _WORKER_STATE["ref"]
    gen_mod = _WORKER_STATE["gen"]

    fixed_hits = 0
    fresh_hits = 0
    ex_hits = 0
    error = ""

    for s, cnt in seed_batches:
        for i in range(cnt):
            base_st = baseline_statuses.get(("gen", s, i))
            if base_st is None:
                continue
            out = gen_mod.generate(s, i)
            text = out[0] if isinstance(out, tuple) else out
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


def _pick_fresh_seed(fixed_seed: int) -> int:
    while True:
        cand = secrets.randbits(31) | 1
        if cand != fixed_seed:
            return cand


def _run_domain_gate_with_snapshot(
    name: str,
    count: int = DEFAULT_GATE_COUNT,
    seed: int = DEFAULT_GATE_SEED,
    fresh_seed: int | None = None,
    fresh_count: int | None = None,
    workers: int | None = None,
    domains_dir: Path = DOMAINS_DIR,
    quiet: bool = False,
    stop_on_first_fault_hit: bool = False,
) -> tuple[bool, dict, str | None]:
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
    }

    missing = _missing_required_files(domain_dir)
    if missing:
        return _fail_gate(
            report,
            f"missing required file(s): {', '.join(missing)}",
            "structure_or_independence",
            quiet,
        )

    indep_errors = check_independence(domain_dir)
    if indep_errors:
        return _fail_gate(report, "; ".join(indep_errors), "structure_or_independence", quiet)

    manifest_items, man_errors = _load_examples_manifest(domain_dir)
    if man_errors:
        return _fail_gate(report, "; ".join(man_errors), "structure_or_independence", quiet)

    # Read translator.py bytes once so the gate and subsequent verification execute the exact same code.
    trans_orig_path = domain_dir / "translator.py"
    try:
        trans_src = trans_orig_path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as e:
        return _fail_gate(report, f"cannot read translator.py: {e}", "structure_or_independence", quiet)

    with tempfile.TemporaryDirectory(prefix="xiryu-domain-gate-") as tmpdir:
        tmp_path = Path(tmpdir)
        snap_trans_path = tmp_path / "translator_snapshot.py"
        snap_trans_path.write_text(trans_src, encoding="utf-8")
        snap_trans_path.chmod(0o444)

        try:
            ref_mod = _load_module(domain_dir / "reference.py", f"_domain_ref_{name}")
            trans_mod = _load_module(snap_trans_path, f"_domain_trans_{name}")
            gen_mod = _load_module(domain_dir / "generator.py", f"_domain_gen_{name}")
            faults_mod = _load_module(domain_dir / "faults.py", f"_domain_faults_{name}")
        except Exception as e:
            return _fail_gate(report, f"failed to load domain module: {e}", "structure_or_independence", quiet)

        for mod_label, fn_name, mod in (
            ("reference.py", "evaluate", ref_mod),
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
            pipe_status, pipe_detail = _run_pipeline_with_translator(trans_mod, ex_text)
            ok, why = _judge_one(oracle, pipe_status)
            if not ok:
                return _fail_gate(
                    report,
                    f"example {ex_name}: {why}" + (f" ({pipe_detail})" if pipe_detail else ""),
                    "verdict_mismatch",
                    quiet,
                )
            report["examples"][ex_name] = expected
            baseline_statuses[("ex", ex_name)] = oracle["status"]

        seed_batches = [(seed, count), (eff_fresh_seed, eff_fresh_count)]
        gen_tasks = [
            (str(snap_trans_path), s, i)
            for s, cnt in seed_batches
            for i in range(cnt)
        ]

        n_workers = workers if workers is not None else min(16, max(1, mp.cpu_count()))
        pool = (
            mp.Pool(
                n_workers,
                initializer=_init_worker,
                initargs=(
                    str(domain_dir / "reference.py"),
                    str(domain_dir / "generator.py"),
                    str(domain_dir / "faults.py"),
                ),
            )
            if n_workers > 1
            else None
        )
        try:
            if pool is None:
                _init_worker(
                    str(domain_dir / "reference.py"),
                    str(domain_dir / "generator.py"),
                    str(domain_dir / "faults.py"),
                )
                gen_results = [_worker_eval_generated(t) for t in gen_tasks]
            else:
                gen_results = list(pool.imap_unordered(_worker_eval_generated, gen_tasks, chunksize=4))
                gen_results.sort(key=lambda r: (0 if r[0] == seed else 1, r[1]))

            # 2. Baseline generated differential check (verdict_mismatch).
            verdict_counts: collections.Counter[str] = collections.Counter()
            for item_seed, idx, cat, ora_status, detail in gen_results:
                if cat != "match":
                    repro = f"repro: python3 xiryu.py domain check {name} --case {item_seed}:{idx}"
                    fkind = "structure_or_independence" if cat in ("GEN_ERROR", "ORACLE_ERROR") else "verdict_mismatch"
                    return _fail_gate(
                        report,
                        f"generated spec seed={item_seed} index={idx}: {cat} {detail} ({repro})".strip(),
                        fkind,
                        quiet,
                    )
                verdict_counts[ora_status] += 1
                baseline_statuses[("gen", item_seed, idx)] = ora_status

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
            if pool is None:
                suff_outs = [_worker_eval_sufficiency(t) for t in suff_tasks]
            else:
                suff_outs = pool.map(_worker_eval_sufficiency, suff_tasks)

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

            # 5. Execute fault injection across corpus + examples.
            fault_tasks = [
                (mpath, out_fn_name, seed_batches, example_pairs, stop_on_first_fault_hit)
                for _, _, mpath, out_fn_name in fault_specs
            ]
            if pool is None:
                fault_outs = [_worker_eval_fault(t) for t in fault_tasks]
            else:
                fault_outs = pool.map(_worker_eval_fault, fault_tasks)
        finally:
            if pool is not None:
                pool.close()
                pool.join()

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

    return True, report, trans_src


def run_domain_gate(
    name: str,
    count: int = DEFAULT_GATE_COUNT,
    seed: int = DEFAULT_GATE_SEED,
    fresh_seed: int | None = None,
    fresh_count: int | None = None,
    workers: int | None = None,
    domains_dir: Path = DOMAINS_DIR,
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
        domains_dir=domains_dir,
        quiet=quiet,
        stop_on_first_fault_hit=False,
    )
    return passed, report


def check_domain_case(
    name: str, seed: int, index: int, domains_dir: Path = DOMAINS_DIR
) -> bool:
    """Reproduce and compare a single generated `(seed, index)` case for `domains/<name>/`."""
    domain_dir = resolve_domain_dir(name, domains_dir)
    if not domain_dir.is_dir():
        raise XiryuError(f"domain {name!r} does not exist: {domain_dir}")
    missing = _missing_required_files(domain_dir)
    if missing:
        raise XiryuError(f"domain {name!r} missing file(s): {', '.join(missing)}")
    runner.find_cadical()
    runner._require_kernel(runner.KERNEL_BIN, "xiryu-kernel")

    ref_mod = _load_module(domain_dir / "reference.py", f"_domain_case_ref_{name}")
    trans_mod = _load_module(domain_dir / "translator.py", f"_domain_case_trans_{name}")
    gen_mod = _load_module(domain_dir / "generator.py", f"_domain_case_gen_{name}")

    out = gen_mod.generate(seed, index)
    text = out[0] if isinstance(out, tuple) else out
    oracle, ref_err = _run_oracle(ref_mod, text)
    if ref_err is not None:
        print(f"[domain] CASE MISMATCH seed={seed} index={index}: ORACLE ERROR: {ref_err}")
        return False
    pipe_status, pipe_detail = _run_pipeline_with_translator(trans_mod, text)
    ok, why = _judge_one(oracle, pipe_status)
    tag = "MATCH" if ok else "MISMATCH"
    print(f"[domain] Case {tag}: {name} seed={seed} index={index} oracle={oracle['status']} pipeline={pipe_status}")
    if not ok:
        print(f"[domain] Detail: {why}" + (f" ({pipe_detail})" if pipe_detail else ""))
    print(text.rstrip())
    return ok


def verify_domain_specs(
    name: str,
    spec_paths: list[Path],
    domains_dir: Path = DOMAINS_DIR,
    emit_xry: Path | None = None,
    auto_steps: int | None = None,
    live_count: int = LIVE_GATE_FIXED_COUNT,
    live_fresh_count: int = LIVE_GATE_FRESH_COUNT,
) -> list[tuple[Path, VerifyResult | None, Exception | None]]:
    """Run the live acceptance gate, then verify `spec_paths` using the validated snapshot.

    Refuses with XiryuError (CLI exit 2) if the live gate fails or any independence/manifest check fails.
    Never reads or trusts any cached `.gate.json`.
    """
    passed, report, trans_src = _run_domain_gate_with_snapshot(
        name,
        count=live_count,
        seed=DEFAULT_GATE_SEED,
        fresh_seed=None,
        fresh_count=live_fresh_count,
        domains_dir=domains_dir,
        quiet=True,
        stop_on_first_fault_hit=True,
    )
    if not passed or trans_src is None:
        raise XiryuError(
            f"domain '{name}' failed live acceptance gate: {report.get('reason', 'unknown failure')}"
        )

    print(
        f"[domain] Live gate PASSED: {name} "
        f"(fixed_seed={report['seed']} n={report['count']}, "
        f"fresh_seed={report['fresh_seed']} n={report['fresh_count']}, "
        f"sufficiency={len(report['sufficiency'])}/{len(report['sufficiency'])}, "
        f"faults={len(report['faults'])}/{len(report['faults'])})",
        file=sys.stderr,
    )

    with tempfile.TemporaryDirectory(prefix="xiryu-domain-verify-") as tmpdir:
        snap_path = Path(tmpdir) / "translator_verified.py"
        snap_path.write_text(trans_src, encoding="utf-8")
        snap_path.chmod(0o444)
        trans_mod = _load_module(snap_path, f"_domain_verified_{name}_{abs(hash(trans_src))}")

        results: list[tuple[Path, VerifyResult | None, Exception | None]] = []
        for spec_path in spec_paths:
            try:
                text = _read_input(spec_path)
                try:
                    xry_text = trans_mod.translate(text)
                except ValueError as e:
                    raise XrySpecError(str(e)) from e
                except Exception as e:
                    raise XiryuError(
                        f"domain translator '{name}' failed unexpectedly ({type(e).__name__}: {e})"
                    ) from e
                if not isinstance(xry_text, str):
                    raise XiryuError(
                        f"domain translator '{name}' returned {type(xry_text).__name__}, expected str"
                    )
                if emit_xry is not None:
                    try:
                        emit_xry.write_bytes(xry_text.encode("utf-8"))
                    except OSError as e:
                        raise XiryuError(
                            f"cannot write --emit-xry {emit_xry}: {e.strerror or e}"
                        ) from e
                res = runner.verify_text(xry_text, auto_steps=auto_steps)
                results.append((spec_path, res, None))
            except Exception as exc:
                results.append((spec_path, None, exc))
        return results


def verify_domain_spec(
    name: str,
    spec_path: Path,
    domains_dir: Path = DOMAINS_DIR,
    emit_xry: Path | None = None,
    auto_steps: int | None = None,
    live_count: int = LIVE_GATE_FIXED_COUNT,
    live_fresh_count: int = LIVE_GATE_FRESH_COUNT,
) -> VerifyResult:
    """Run live acceptance gate and verify a single domain spec."""
    items = verify_domain_specs(
        name,
        [spec_path],
        domains_dir=domains_dir,
        emit_xry=emit_xry,
        auto_steps=auto_steps,
        live_count=live_count,
        live_fresh_count=live_fresh_count,
    )
    _, res, err = items[0]
    if err is not None:
        raise err
    assert res is not None
    return res
