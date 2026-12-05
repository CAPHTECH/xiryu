"""Domain DSL runtime, differential acceptance gate, and receipt verification.

A domain DSL package under `domains/<name>/` lowers domain-specific specs into `.xry` IR,
then verifies them via the existing trusted pipeline (`bmc_compiler` -> CaDiCaL -> `xiryu-kernel`).
Every accepted domain must pass a differential + fault-injection acceptance gate backed by a
content-hashed `.gate.json` receipt before `domain verify` or `check --domain` will run specs
through it.
"""
from __future__ import annotations

import ast
import collections
import hashlib
import importlib.util
import json
import multiprocessing as mp
import os
import re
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
DEFAULT_GATE_COUNT = 200
DEFAULT_GATE_SEED = 2026
MIN_FAULTS = 3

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


def validate_domain_name(name: str) -> str:
    if not isinstance(name, str) or not DOMAIN_NAME_RE.fullmatch(name):
        raise XiryuError(
            f"invalid domain name {name!r}: must match ^[a-z][a-z0-9_-]{{0,63}}$"
        )
    return name


def resolve_domain_dir(name: str, domains_dir: Path = DOMAINS_DIR) -> Path:
    validate_domain_name(name)
    return domains_dir / name


def _iter_domain_files(domain_dir: Path) -> list[tuple[str, Path]]:
    """Deterministic list of (posix_rel_path, abs_path) hashed into `.gate.json`."""
    entries: dict[str, Path] = {}
    for rel in REQUIRED_FILES:
        p = domain_dir / rel
        if p.is_file():
            entries[rel] = p
    ex_dir = domain_dir / "examples"
    if ex_dir.is_dir():
        for p in sorted(ex_dir.rglob("*")):
            if not p.is_file():
                continue
            if "__pycache__" in p.parts or p.name == ".DS_Store":
                continue
            rel = p.relative_to(domain_dir).as_posix()
            entries[rel] = p
    return sorted(entries.items())


def compute_domain_hashes(domain_dir: Path) -> dict[str, str]:
    """Compute SHA-256 digests of all domain package files covered by `.gate.json`."""
    hashes: dict[str, str] = {}
    for rel, p in _iter_domain_files(domain_dir):
        hashes[rel] = hashlib.sha256(p.read_bytes()).hexdigest()
    return hashes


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


def check_independence(domain_dir: Path) -> list[str]:
    """Verify via AST inspection that `reference.py` and `translator.py` are independent."""
    errors: list[str] = []
    ref_path = domain_dir / "reference.py"
    trans_path = domain_dir / "translator.py"

    for label, path in (("reference.py", ref_path), ("translator.py", trans_path)):
        try:
            src = path.read_text(encoding="utf-8")
            tree = ast.parse(src, filename=str(path))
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
    return errors


def _validate_receipt_structure(receipt: Any, domain_dir: Path) -> tuple[str, str]:
    if not isinstance(receipt, dict):
        return "UNVERIFIED", ".gate.json must be a JSON object"
    if receipt.get("status") != "PASSED":
        return "UNVERIFIED", f".gate.json status is {receipt.get('status')!r}, expected 'PASSED'"
    count = receipt.get("count")
    if not isinstance(count, int) or count < MIN_GATE_COUNT:
        return "UNVERIFIED", f".gate.json count {count!r} is below minimum {MIN_GATE_COUNT}"
    verdict_counts = receipt.get("verdict_counts")
    if not isinstance(verdict_counts, dict):
        return "UNVERIFIED", ".gate.json missing verdict_counts"
    if verdict_counts.get("VERIFIED", 0) <= 0 or verdict_counts.get("VIOLATION", 0) <= 0:
        return (
            "UNVERIFIED",
            ".gate.json verdict_counts must include both VERIFIED (>0) and VIOLATION (>0)",
        )
    faults = receipt.get("faults")
    if not isinstance(faults, dict) or len(faults) < MIN_FAULTS:
        return "UNVERIFIED", f".gate.json requires at least {MIN_FAULTS} faults"
    for fname, fmeta in faults.items():
        if not isinstance(fmeta, dict) or not fmeta.get("detected") or fmeta.get("mismatches", 0) <= 0:
            return "UNVERIFIED", f".gate.json fault {fname!r} is not marked detected with mismatches > 0"
    recorded_hashes = receipt.get("files_sha256")
    if not isinstance(recorded_hashes, dict):
        return "UNVERIFIED", ".gate.json missing files_sha256"
    current_hashes = compute_domain_hashes(domain_dir)
    if recorded_hashes != current_hashes:
        changed = sorted(
            k for k in (set(recorded_hashes) | set(current_hashes))
            if recorded_hashes.get(k) != current_hashes.get(k)
        )
        preview = ", ".join(changed[:4]) + ("..." if len(changed) > 4 else "")
        return "STALE", f"files changed since gate passed ({preview})"
    return "ACCEPTED", f"gate PASSED (count={count}, faults={len(faults)})"


def check_gate_status(
    name: str, domains_dir: Path = DOMAINS_DIR
) -> tuple[str, str, dict | None]:
    """Inspect a domain package and its `.gate.json` receipt.

    Returns (status, reason, receipt) where status is one of:
    'ACCEPTED', 'UNVERIFIED', 'STALE', 'MISSING'.
    """
    domain_dir = resolve_domain_dir(name, domains_dir)
    if not domain_dir.is_dir():
        return "MISSING", f"domain directory does not exist: {domain_dir}", None
    missing = _missing_required_files(domain_dir)
    if missing:
        return "UNVERIFIED", f"missing required file(s): {', '.join(missing)}", None
    indep_errors = check_independence(domain_dir)
    if indep_errors:
        return "UNVERIFIED", f"independence check failed: {indep_errors[0]}", None
    gate_path = domain_dir / ".gate.json"
    if not gate_path.is_file():
        return "UNVERIFIED", "missing .gate.json (acceptance gate has not passed)", None
    try:
        receipt = json.loads(gate_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as e:
        return "UNVERIFIED", f"unreadable .gate.json ({e})", None
    status, reason = _validate_receipt_structure(receipt, domain_dir)
    return status, reason, receipt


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
        st, reason, _ = check_gate_status(p.name, domains_dir)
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
    """Validate `examples/manifest.json` against the files in `examples/`.
    Returns ({rel_name: (expected_status, text)}, error_messages)."""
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
    # ora_status == "VERIFIED"
    if pipe_status == "VERIFIED":
        return True, "match"
    if pipe_status == "INCONCLUSIVE" and oracle.get("allow_inconclusive"):
        return True, "match (inconclusive allowed by oracle)"
    return False, f"oracle=VERIFIED, pipeline={pipe_status}"


def _run_oracle(ref_mod, text: str) -> tuple[dict | None, str | None]:
    try:
        res = ref_mod.evaluate(text)
    except ValueError as e:
        return {"status": "SPEC ERROR", "detail": str(e)}, None
    except Exception as e:
        return None, f"reference.evaluate raised {type(e).__name__}: {e}"
    if not isinstance(res, dict) or res.get("status") not in VALID_ORACLE_STATUSES:
        return None, f"reference.evaluate returned invalid result: {res!r}"
    return res, None


def _run_pipeline_with_translator(trans_mod, text: str) -> tuple[str, str]:
    try:
        xry_text = trans_mod.translate(text)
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


def _init_worker(ref_path_str: str, gen_path_str: str):
    sys.dont_write_bytecode = True
    _WORKER_STATE.clear()
    _WORKER_STATE["ref"] = _load_module(Path(ref_path_str), "_domain_gate_ref")
    _WORKER_STATE["gen"] = _load_module(Path(gen_path_str), "_domain_gate_gen")
    _WORKER_STATE["trans_path"] = None
    _WORKER_STATE["trans"] = None


def _get_translator(trans_path_str: str):
    if _WORKER_STATE.get("trans_path") != trans_path_str:
        mod_id = abs(hash(trans_path_str))
        _WORKER_STATE["trans"] = _load_module(Path(trans_path_str), f"_domain_gate_trans_{mod_id}")
        _WORKER_STATE["trans_path"] = trans_path_str
    return _WORKER_STATE["trans"]


def _worker_eval_generated(task: tuple[str, int, int]) -> tuple[int, str, str, str]:
    trans_path_str, seed, index = task
    ref_mod = _WORKER_STATE["ref"]
    gen_mod = _WORKER_STATE["gen"]
    trans_mod = _get_translator(trans_path_str)

    try:
        out = gen_mod.generate(seed, index)
        text = out[0] if isinstance(out, tuple) else out
        if not isinstance(text, str):
            return index, "GEN_ERROR", "SPEC ERROR", f"generator returned {type(text).__name__}"
    except Exception as e:
        return index, "GEN_ERROR", "SPEC ERROR", f"generator raised {type(e).__name__}: {e}"

    oracle, ref_err = _run_oracle(ref_mod, text)
    if ref_err is not None:
        return index, "ORACLE_ERROR", "SPEC ERROR", ref_err

    pipe_status, pipe_detail = _run_pipeline_with_translator(trans_mod, text)
    ok, why = _judge_one(oracle, pipe_status)
    return index, ("match" if ok else "MISMATCH"), oracle["status"], (
        why if not ok else ""
    ) + (f" ({pipe_detail})" if not ok and pipe_detail else "")


def _worker_eval_fault(task: tuple[str, int, int, list[tuple[str, str]]]) -> dict[str, Any]:
    trans_path_str, seed, count, example_items = task
    ref_mod = _WORKER_STATE["ref"]
    gen_mod = _WORKER_STATE["gen"]
    trans_mod = _get_translator(trans_path_str)

    mismatches = 0
    first_detail = ""
    for ex_name, ex_text in example_items:
        oracle, ref_err = _run_oracle(ref_mod, ex_text)
        if ref_err is not None:
            mismatches += 1
            first_detail = first_detail or f"example {ex_name}: {ref_err}"
            continue
        pipe_status, _ = _run_pipeline_with_translator(trans_mod, ex_text)
        ok, why = _judge_one(oracle, pipe_status)
        if not ok:
            mismatches += 1
            first_detail = first_detail or f"example {ex_name}: {why}"

    for i in range(count):
        out = gen_mod.generate(seed, i)
        text = out[0] if isinstance(out, tuple) else out
        oracle, ref_err = _run_oracle(ref_mod, text)
        if ref_err is not None:
            mismatches += 1
            first_detail = first_detail or f"seed={seed} idx={i}: {ref_err}"
            continue
        pipe_status, _ = _run_pipeline_with_translator(trans_mod, text)
        ok, why = _judge_one(oracle, pipe_status)
        if not ok:
            mismatches += 1
            first_detail = first_detail or f"seed={seed} idx={i}: {why}"

    return {"mismatches": mismatches, "first_detail": first_detail}


def _fail_gate(
    domain_dir: Path, report: dict, reason: str, quiet: bool = False
) -> tuple[bool, dict]:
    gate_path = domain_dir / ".gate.json"
    if gate_path.exists():
        try:
            gate_path.unlink()
        except OSError:
            pass
    report["status"] = "FAILED"
    report["reason"] = reason
    if not quiet:
        print(f"[domain] FAIL ({report.get('domain', domain_dir.name)}): {reason}")
    return False, report


def run_domain_gate(
    name: str,
    count: int = DEFAULT_GATE_COUNT,
    seed: int = DEFAULT_GATE_SEED,
    workers: int | None = None,
    domains_dir: Path = DOMAINS_DIR,
    quiet: bool = False,
) -> tuple[bool, dict]:
    """Run the differential + fault-injection acceptance gate on `domains/<name>/`.

    Writes `<domain_dir>/.gate.json` on pass and deletes any stale receipt on failure.
    Raises XiryuError/ToolNotFoundError/ToolError on missing CaDiCaL/kernel or bad arguments.
    """
    domain_dir = resolve_domain_dir(name, domains_dir)
    if count < MIN_GATE_COUNT:
        raise XiryuError(f"gate --count ({count}) must be >= {MIN_GATE_COUNT}")
    if not domain_dir.is_dir():
        raise XiryuError(f"domain {name!r} does not exist: {domain_dir}")

    # Verify solver + trusted kernel availability/protocol upfront (exit 2 if missing/stale).
    runner.find_cadical()
    runner._require_kernel(runner.KERNEL_BIN, "xiryu-kernel")

    report: dict[str, Any] = {
        "domain": name,
        "count": count,
        "seed": seed,
        "examples": {},
        "verdict_counts": {},
        "faults": {},
    }

    missing = _missing_required_files(domain_dir)
    if missing:
        return _fail_gate(domain_dir, report, f"missing required file(s): {', '.join(missing)}", quiet)

    indep_errors = check_independence(domain_dir)
    if indep_errors:
        return _fail_gate(domain_dir, report, "; ".join(indep_errors), quiet)

    manifest_items, man_errors = _load_examples_manifest(domain_dir)
    if man_errors:
        return _fail_gate(domain_dir, report, "; ".join(man_errors), quiet)

    try:
        ref_mod = _load_module(domain_dir / "reference.py", f"_domain_ref_{name}")
        trans_mod = _load_module(domain_dir / "translator.py", f"_domain_trans_{name}")
        gen_mod = _load_module(domain_dir / "generator.py", f"_domain_gen_{name}")
        faults_mod = _load_module(domain_dir / "faults.py", f"_domain_faults_{name}")
    except Exception as e:
        return _fail_gate(domain_dir, report, f"failed to load domain module: {e}", quiet)

    for mod_label, fn_name, mod in (
        ("reference.py", "evaluate", ref_mod),
        ("translator.py", "translate", trans_mod),
        ("generator.py", "generate", gen_mod),
    ):
        if not callable(getattr(mod, fn_name, None)):
            return _fail_gate(domain_dir, report, f"{mod_label} must define callable {fn_name}()", quiet)

    faults_dict = getattr(faults_mod, "FAULTS", None)
    if not isinstance(faults_dict, dict) or len(faults_dict) < MIN_FAULTS:
        return _fail_gate(
            domain_dir,
            report,
            f"faults.py must define FAULTS dict with at least {MIN_FAULTS} entries",
            quiet,
        )

    # 1. Check shipped examples against both reference and translator pipeline.
    for ex_name, (expected, ex_text) in sorted(manifest_items.items()):
        oracle, ref_err = _run_oracle(ref_mod, ex_text)
        if ref_err is not None:
            return _fail_gate(domain_dir, report, f"example {ex_name}: {ref_err}", quiet)
        if oracle["status"] != expected:
            return _fail_gate(
                domain_dir,
                report,
                f"example {ex_name}: reference returned {oracle['status']}, expected {expected}",
                quiet,
            )
        pipe_status, pipe_detail = _run_pipeline_with_translator(trans_mod, ex_text)
        ok, why = _judge_one(oracle, pipe_status)
        if not ok:
            return _fail_gate(
                domain_dir,
                report,
                f"example {ex_name}: {why}" + (f" ({pipe_detail})" if pipe_detail else ""),
                quiet,
            )
        report["examples"][ex_name] = expected

    # 2. Validate fault patterns before launching parallel runs.
    trans_path = domain_dir / "translator.py"
    trans_src = trans_path.read_text(encoding="utf-8")
    fault_specs: list[tuple[str, str, str]] = []
    with tempfile.TemporaryDirectory(prefix="xiryu-domain-gate-") as tmpdir:
        tmp_path = Path(tmpdir)
        for fname, entry in faults_dict.items():
            if not isinstance(entry, tuple) or len(entry) != 2:
                return _fail_gate(
                    domain_dir, report, f"fault {fname!r} must be (description, [(old, new), ...])", quiet
                )
            desc, replacements = entry
            if not isinstance(replacements, (list, tuple)) or not replacements:
                return _fail_gate(domain_dir, report, f"fault {fname!r} has empty replacements", quiet)
            mutated_src = trans_src
            for pair in replacements:
                if not isinstance(pair, (list, tuple)) or len(pair) != 2:
                    return _fail_gate(
                        domain_dir, report, f"fault {fname!r} has malformed replacement {pair!r}", quiet
                    )
                old, new = pair
                if not isinstance(old, str) or not isinstance(new, str) or old == new:
                    return _fail_gate(
                        domain_dir, report, f"fault {fname!r} replacement must change code: {pair!r}", quiet
                    )
                occurrences = mutated_src.count(old)
                if occurrences != 1:
                    return _fail_gate(
                        domain_dir,
                        report,
                        f"fault {fname!r} pattern matched {occurrences} times in translator.py (expected 1): {old!r}",
                        quiet,
                    )
                mutated_src = mutated_src.replace(old, new, 1)
            safe_fname = re.sub(r"[^A-Za-z0-9_.-]+", "_", str(fname))
            mutated_path = tmp_path / f"translator_{safe_fname}.py"
            mutated_path.write_text(mutated_src, encoding="utf-8")
            fault_specs.append((str(fname), str(desc), str(mutated_path)))

        n_workers = workers if workers is not None else min(16, max(1, mp.cpu_count()))
        pool = (
            mp.Pool(
                n_workers,
                initializer=_init_worker,
                initargs=(str(domain_dir / "reference.py"), str(domain_dir / "generator.py")),
            )
            if n_workers > 1
            else None
        )
        try:
            if pool is None:
                _init_worker(str(domain_dir / "reference.py"), str(domain_dir / "generator.py"))
                gen_results = [
                    _worker_eval_generated((str(trans_path), seed, i)) for i in range(count)
                ]
            else:
                tasks = [(str(trans_path), seed, i) for i in range(count)]
                gen_results = list(pool.imap_unordered(_worker_eval_generated, tasks, chunksize=4))
                gen_results.sort(key=lambda r: r[0])

            verdict_counts: collections.Counter[str] = collections.Counter()
            for idx, cat, ora_status, detail in gen_results:
                if cat != "match":
                    return _fail_gate(
                        domain_dir,
                        report,
                        f"generated spec seed={seed} index={idx}: {cat} {detail}".strip(),
                        quiet,
                    )
                verdict_counts[ora_status] += 1

            report["verdict_counts"] = dict(sorted(verdict_counts.items()))
            if verdict_counts.get("VERIFIED", 0) <= 0 or verdict_counts.get("VIOLATION", 0) <= 0:
                return _fail_gate(
                    domain_dir,
                    report,
                    f"generator must produce both VERIFIED and VIOLATION cases; got {dict(verdict_counts)}",
                    quiet,
                )

            example_pairs = [(k, v[1]) for k, v in sorted(manifest_items.items())]
            fault_tasks = [(mpath, seed, count, example_pairs) for _, _, mpath in fault_specs]
            if pool is None:
                fault_outs = [_worker_eval_fault(t) for t in fault_tasks]
            else:
                fault_outs = pool.map(_worker_eval_fault, fault_tasks)
        finally:
            if pool is not None:
                pool.close()
                pool.join()

    missed_faults: list[str] = []
    for (fname, desc, _), fout in zip(fault_specs, fault_outs):
        mism = fout["mismatches"]
        detected = mism > 0
        report["faults"][fname] = {
            "description": desc,
            "detected": detected,
            "mismatches": mism,
        }
        if not detected:
            missed_faults.append(fname)

    if missed_faults:
        return _fail_gate(
            domain_dir,
            report,
            f"fault(s) NOT detected: {', '.join(missed_faults)}",
            quiet,
        )

    report["status"] = "PASSED"
    report["files_sha256"] = compute_domain_hashes(domain_dir)
    gate_path = domain_dir / ".gate.json"
    gate_path.write_text(json.dumps(report, indent=2, sort_keys=True) + "\n", encoding="utf-8")

    if not quiet:
        print(f"[domain] Gate PASSED: {name} (seed={seed}, count={count})")
        print(
            "[domain] Examples: "
            + ", ".join(f"{k}={v}" for k, v in sorted(report["examples"].items()))
        )
        print(
            "[domain] Generated verdicts (0 mismatches): "
            + ", ".join(f"{k}={v}" for k, v in sorted(report["verdict_counts"].items()))
        )
        for fname, fmeta in report["faults"].items():
            print(
                f"  [fault] {fname}: DETECTED (mismatches={fmeta['mismatches']}) - {fmeta['description']}"
            )
        print(f"[domain] Receipt written: {gate_path}")

    return True, report


def verify_domain_spec(
    name: str,
    spec_path: Path,
    domains_dir: Path = DOMAINS_DIR,
    emit_xry: Path | None = None,
    auto_steps: int | None = None,
) -> VerifyResult:
    """Lower a domain spec to `.xry` and verify it via the trusted pipeline.

    Refuses with XiryuError (CLI exit 2) unless the domain's acceptance gate status is 'ACCEPTED'.
    """
    status, reason, _ = check_gate_status(name, domains_dir)
    if status != "ACCEPTED":
        raise XiryuError(
            f"domain '{name}' is {status} ({reason}); run `python3 xiryu.py domain check {name}` first"
        )
    domain_dir = resolve_domain_dir(name, domains_dir)
    text = _read_input(spec_path)
    trans_mod = _load_module(domain_dir / "translator.py", f"_domain_verify_{name}")
    try:
        xry_text = trans_mod.translate(text)
    except ValueError as e:
        raise XrySpecError(str(e)) from e
    except Exception as e:
        raise XiryuError(f"domain translator '{name}' failed unexpectedly ({type(e).__name__}: {e})") from e
    if not isinstance(xry_text, str):
        raise XiryuError(f"domain translator '{name}' returned {type(xry_text).__name__}, expected str")
    if emit_xry is not None:
        try:
            emit_xry.write_bytes(xry_text.encode("utf-8"))
        except OSError as e:
            raise XiryuError(f"cannot write --emit-xry {emit_xry}: {e.strerror or e}") from e
    return runner.verify_text(xry_text, auto_steps=auto_steps)
