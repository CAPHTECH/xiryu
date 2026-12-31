#!/usr/bin/env python3
"""Stdlib-only parallel unittest runner for xiryu.

Runs unittest cases across worker slots pinned to disjoint CPU slices (via
`os.sched_setaffinity` where supported) so internal fork pools never
oversubscribe the machine, while giving each test a clean `XIRYU_CACHE_DIR`
and default `SIGHUP` disposition.

Usage:
    python3 tests/run_tests.py                 # full suite in parallel (default -j)
    python3 tests/run_tests.py -j 8 -v         # 8 workers, stream each result
    python3 tests/run_tests.py --fast          # skip heavy live-gate / TV integration modules
    python3 tests/run_tests.py --smoke         # PR-tier subset only (SMOKE_TESTS; docs/ci.en.md)
    python3 tests/run_tests.py -k declarative  # filter test IDs by substring
"""
from __future__ import annotations

import argparse
from collections import deque
import contextlib
import io
import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

TESTS_DIR = Path(__file__).resolve().parent
REPO = TESTS_DIR.parent

HEAVY_MODULES = frozenset({"test_domain_dsl", "test_domain_tv"})
# PR-tier smoke subset (`--smoke`, docs/ci.en.md): CLI / skill / output-contract tests and unit tests that are
# cheap on a CI runner. Entries are module, class or method prefixes. Everything else runs only in the
# QA-tier jobs (`--fast`, the full suite; CI started by hand). Keep out: live DSFL gates and modules that trigger the
# sql_migration gate pre-warm (SQL_MIGRATION_PREWARM_MODULES), showcase end-to-end, differential / randomized
# tests. CI runs the expensive help matrix separately. Every entry must match at least one test.
SMOKE_TESTS = (
    # CLI, skill and output contracts
    "test_skill_contract",
    "test_design_debt.DesignDebt.test_frontend_contract",
    "test_site",
    "test_composition",
    "test_composition_strategy",
    "test_composition_incremental",
    "test_composition_refinement",
    "test_composition_partitions",
    "test_composition_impact",
    "test_composition_recheck",
    "test_composition_observation",
    "test_composition_refusals",
    "test_composition_witness_plan",
    "test_composition_summary",
    "test_composition_suggestion",
    "test_recovery",
    "test_interactions",
    "test_blind_interactions",
    "test_observation_relations",
    "test_relation_candidates",
    "test_auto_relations",
    "test_relation_signals",
    "test_selftest_relations",
    "test_selftest_reach",
    "test_reach_blind",
    "test_condition_detection",
    "test_model_oracle",
    "test_requirement_blind",
    "test_requirement_impl",
    "test_contract_gate_eval",
    "test_procedural_concurrency",
    "test_security_protocol",
    "test_security_code_logic",
    "test_security_multi_vendor",
    "test_security_governance",
    "test_security_eval",
    "test_openapi_guard",
    "test_rbac_iam_guard",
    "test_differential_example",
    "test_adapter_session",
    "test_adapter_audit",
    "test_adapter_record",
    "test_diff",
    "test_capability",
    "test_ambiguity",
    "test_judgment",
    "test_requirement_workflow_sugar",
    "test_distinguish",
    "test_dsfl_plan",
    "test_plan_continue",
    "test_plan_evidence",
    "test_review_evidence",
    "test_verification_adequacy",
    "test_stateful_pbt",
    "test_dsfl_diagnose",
    "test_dsfl_source",
    "test_api_coverage",
    "test_api_coverage_cli",
    "test_api_candidates",
    "test_api_candidates_cli",
    "test_dsfl_rank",
    "test_sdk_contract",
    "test_selftest.SelfConformance",
    "test_selftest_feedback",
    "test_selftest_mutation",
    "test_selftest_v014",
    "test_cli_coverage",
    "test_sql_guard_native",
    "test_import_closure",
    "test_agent_output",
    "test_check_evidence",
    "test_proof_bundle",
    "test_status_contract",
    "test_error_contract",
    "test_solver_output",
    "test_kernel_protocol",
    "test_tcb_budget",
    "test_tt_difftest_model.BoundedProgramsTest",
    "test_missing_tools",
    "test_cross_platform",
    "test_install",
    "test_release_packaging",
    # Unit tests
    "test_kernel",
    "test_spec_text",
    "test_snapshot",
    "test_lazy_phases",
    "test_trace",
    "test_trace_check_domain",
    "test_trace_check_map",
    "test_agent_ops_examples",
    "test_trace_recipes",
    "test_contract_gate",
    "test_prove",
    "test_annotations",
    "test_forge",
    "test_xry_unification",
    "test_declarative_macros",
    "test_declarative_ergonomics",
    "test_declarative_pools_containers",
    # Rust forge contracts and native-only tests (fast cases; were the Python/Rust parity tests)
    "test_forge_robustness",
    "test_native_extract",
    "test_golden.GoldenTest.test_extract",
    "test_golden.GoldenTest.test_spec_ir",
    "test_spec_ir",
    # Native formula size limits and memory cap (Issue #136)
    "test_native_property_limit",
    # Finite data structures Phase 1c + 1d, Phase 2 & Phase 3 (Issue #119)
    "test_xry_maps_phase1cd",
    "test_declarative_maps_structs",
    "test_xry_maps_phase3",
    "test_declarative_maps_structs_phase3",
    "test_trace_refine_maps",
)
HELP_TEST = "test_cli_coverage.CliArgumentAlignmentTest.test_help_detection_matches_argparse"
CPU0_PINNED_TESTS = frozenset({
    "test_domain_dsl.DomainSpeedAndMultiOutputTest.test_addr_b1_and_m2_regressions",
})
CLASS_PRIORITY = {
    "test_domain_dsl.DomainSpeedAndMultiOutputTest": 0,
    "test_domain_dsl.DomainGateIntegrationTest": 1,
    "test_domain_tv.TVLargeSpecTest": 2,
    "test_domain_tv.TVGateSemanticsTest": 3,
    "test_showcase_examples.SqlMigrationShowcaseEndToEndTest": 4,
    "test_sql_migration_domain.SqlMigrationLiveGateAndCliTest": 5,
    "test_sql_extract.SqlExtractCliAndSqlmCompatibilityTest": 6,
    "test_refine.DifferentialRefine": 7,
}
SQL_MIGRATION_PREWARM_MODULES = frozenset({
    "test_sql_migration_domain",
    "test_showcase_examples",
    "test_structure_audit",
    "test_sql_extract",
})
MODULE_PRIORITY = {
    "test_domain_dsl": 10,
    "test_domain_tv": 11,
    "test_structure_audit": 12,
    "test_declarative_dsfl": 13,
    "test_refine": 14,
    "test_examples": 15,
}


def _ensure_import_paths() -> None:
    """Match `python3 -m unittest discover -s tests` sys.path layout."""
    for p in (str(TESTS_DIR), str(REPO)):
        if p not in sys.path:
            sys.path.insert(0, p)


def _available_cpus() -> list[int]:
    if hasattr(os, "sched_getaffinity") and hasattr(os, "sched_setaffinity"):
        try:
            return sorted(os.sched_getaffinity(0))
        except OSError:
            return []
    return []


def _default_jobs() -> int:
    avail = _available_cpus()
    if len(avail) >= 8:
        return min(8, len(avail) // 4)
    n = len(avail) or (os.cpu_count() or 1)
    return min(4, max(1, n // 2))


def _partition_cpus(avail: list[int], jobs: int) -> list[list[int]]:
    """Split `avail` into `jobs` disjoint contiguous CPU slices (or empty if unsupported)."""
    if jobs <= 1 or len(avail) < jobs:
        return []
    q, r = divmod(len(avail), jobs)
    slices: list[list[int]] = []
    idx = 0
    for slot in range(jobs):
        size = q + (1 if slot < r else 0)
        slices.append(avail[idx : idx + size])
        idx += size
    return slices


def _iter_test_cases(suite: unittest.TestSuite):
    """Yield leaf TestCase objects from nested unittest TestSuites."""
    for item in suite:
        if isinstance(item, unittest.TestSuite):
            yield from _iter_test_cases(item)
        else:
            yield item


def _discover_test_ids(pattern: str) -> list[str]:
    """Discover all individual unittest IDs matching `pattern` under `tests/`."""
    _ensure_import_paths()
    loader = unittest.TestLoader()
    suite = loader.discover(start_dir=str(TESTS_DIR), pattern=pattern)
    if loader.errors:
        msg = "\n".join(loader.errors)
        raise RuntimeError(f"unittest discovery errors:\n{msg}")

    test_ids: list[str] = []
    for case in _iter_test_cases(suite):
        if case.__class__.__name__ == "_FailedTest":
            exc = getattr(case, "_exception", None)
            raise RuntimeError(f"Failed to load {case.id()}: {exc}")
        test_ids.append(case.id())
    return test_ids


def _smoke_part(selected: list[str], part: str) -> list[str]:
    if part == "help":
        return [tid for tid in selected if tid == HELP_TEST]
    others = sorted(tid for tid in selected if tid != HELP_TEST)
    return others[::2] if part == "a" else others[1::2]


def _sort_key(test_id: str) -> tuple[int, str]:
    parts = test_id.split(".")
    cls_key = ".".join(parts[:2]) if len(parts) >= 2 else parts[0]
    mod = parts[0]
    if cls_key in CLASS_PRIORITY:
        return (CLASS_PRIORITY[cls_key], test_id)
    return (MODULE_PRIORITY.get(mod, 100), test_id)


def _run_worker(test_id: str, result_path: Path, cpus_csv: str) -> int:
    """Execute one unittest case inside a clean subprocess worker."""
    if cpus_csv and hasattr(os, "sched_setaffinity"):
        try:
            os.sched_setaffinity(0, {int(x) for x in cpus_csv.split(",") if x})
        except OSError:
            pass
    _ensure_import_paths()
    if hasattr(signal, "SIGHUP"):
        signal.signal(signal.SIGHUP, signal.SIG_DFL)

    buf = io.StringIO()
    loader = unittest.TestLoader()
    try:
        suite = loader.loadTestsFromName(test_id)
    except Exception as exc:  # pragma: no cover - defensive worker guard
        payload = {
            "status": "error",
            "tests_run": 0,
            "skipped_reason": "",
            "runner_output": f"loadTestsFromName({test_id!r}) failed: {exc}",
        }
        result_path.write_text(json.dumps(payload), encoding="utf-8")
        return 1

    with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(buf):
        runner = unittest.TextTestRunner(stream=buf, verbosity=2)
        res = runner.run(suite)

    if res.errors:
        status = "error"
    elif res.failures or res.unexpectedSuccesses:
        status = "fail"
    elif res.skipped and res.wasSuccessful():
        status = "skipped"
    elif res.wasSuccessful():
        status = "ok"
    else:
        status = "error"

    skipped_reason = res.skipped[0][1] if res.skipped else ""
    payload = {
        "status": status,
        "tests_run": res.testsRun,
        "skipped_reason": skipped_reason,
        "runner_output": buf.getvalue(),
    }
    result_path.write_text(json.dumps(payload), encoding="utf-8")
    return 0 if status in ("ok", "skipped") else 1


def _copy_gate_cache(src_dir: Path, dst_dir: Path) -> None:
    """Copy HMAC key and gate cache records from `src_dir` into `dst_dir` with 0600 permissions."""
    key_src = src_dir / "hmac.key"
    if key_src.is_file():
        key_dst = dst_dir / "hmac.key"
        shutil.copy2(key_src, key_dst)
        os.chmod(key_dst, 0o600)
    for rec_src in src_dir.glob("gate_*.json"):
        if rec_src.is_file():
            rec_dst = dst_dir / rec_src.name
            shutil.copy2(rec_src, rec_dst)
            os.chmod(rec_dst, 0o600)


def _prewarm_sql_migration_cache(tmp_root: Path) -> Path | None:
    """Run one unpinned full-CPU `sql_migration` live gate to populate a reusable 0o700 cache."""
    spec = REPO / "domains" / "sql_migration" / "examples" / "pg_expand_contract_safe.sqlm"
    if not spec.is_file():
        print(
            f"[run_tests] warning: sql_migration gate pre-warm skipped (missing {spec.name}); workers will run live gate directly",
            file=sys.stderr,
        )
        return None
    prewarm_dir = tmp_root / "prewarm_cache"
    prewarm_dir.mkdir(parents=True, exist_ok=True)
    os.chmod(prewarm_dir, 0o700)
    env = os.environ.copy()
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env["PYTHONUNBUFFERED"] = "1"
    env["XIRYU_CACHE_DIR"] = str(prewarm_dir)
    try:
        proc = subprocess.run(
            [sys.executable, str(REPO / "xiryu-forge/delegate.py"), "check", "--domain", "sql_migration", str(spec)],
            cwd=REPO,
            env=env,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=600,
        )
    except subprocess.TimeoutExpired:
        print(
            "[run_tests] warning: sql_migration gate pre-warm timed out after 600s; workers will run live gate directly",
            file=sys.stderr,
        )
        return None
    except OSError as exc:
        print(
            f"[run_tests] warning: sql_migration gate pre-warm failed ({exc}); workers will run live gate directly",
            file=sys.stderr,
        )
        return None
    last_err = next((l.strip() for l in reversed((proc.stderr or "").splitlines()) if l.strip()), "")
    if proc.returncode != 0:
        detail = f" ({last_err})" if last_err else ""
        print(
            f"[run_tests] warning: sql_migration gate pre-warm exited rc={proc.returncode}{detail}; workers will run live gate directly",
            file=sys.stderr,
        )
        return None
    if not (prewarm_dir / "hmac.key").is_file() or not any(prewarm_dir.glob("gate_*.json")):
        # Name the reason the gate gave for not caching (issue #57); the last line is only its summary.
        skip_line = next(
            (l.strip() for l in (proc.stderr or "").splitlines() if l.startswith("[domain] Gate cache skipped:")), ""
        )
        detail = f" ({skip_line or last_err})" if (skip_line or last_err) else ""
        print(
            f"[run_tests] warning: sql_migration gate pre-warm produced no cache files{detail}; workers will run live gate directly",
            file=sys.stderr,
        )
        return None
    return prewarm_dir


def _run_one_subprocess(
    test_id: str,
    idx: int,
    cpus: list[int],
    tmp_root: Path,
    procs_lock: threading.Lock,
    active_procs: set[subprocess.Popen[str]],
    stop_event: threading.Event,
    prewarm_cache: Path | None = None,
) -> dict:
    """Spawn a subprocess for `test_id` and return its parsed result record."""
    if stop_event.is_set():
        return {"id": test_id, "status": "cancelled", "duration": 0.0, "tests_run": 0}

    case_dir = tmp_root / f"case_{idx}"
    cache_dir = case_dir / "cache"
    cache_dir.mkdir(parents=True, exist_ok=True)
    os.chmod(cache_dir, 0o700)
    if prewarm_cache is not None:
        _copy_gate_cache(prewarm_cache, cache_dir)
    result_path = case_dir / "result.json"

    env = os.environ.copy()
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env["PYTHONUNBUFFERED"] = "1"
    env["XIRYU_CACHE_DIR"] = str(cache_dir)

    cmd = [sys.executable, str(Path(__file__).resolve()), "--_worker", test_id, str(result_path)]
    if cpus:
        cmd.extend(["--_cpus", ",".join(str(c) for c in cpus)])

    t0 = time.monotonic()
    proc = subprocess.Popen(
        cmd,
        cwd=REPO,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    with procs_lock:
        active_procs.add(proc)
    try:
        stdout, stderr = proc.communicate()
    finally:
        with procs_lock:
            active_procs.discard(proc)
    dt = time.monotonic() - t0

    if result_path.is_file():
        data = json.loads(result_path.read_text(encoding="utf-8"))
    else:
        data = {
            "status": "error",
            "tests_run": 1,
            "skipped_reason": "",
            "runner_output": f"worker exited rc={proc.returncode} without writing result.json",
        }
    return {
        "id": test_id,
        "status": data["status"],
        "tests_run": int(data.get("tests_run", 1)),
        "skipped_reason": data.get("skipped_reason", ""),
        "runner_output": data.get("runner_output", ""),
        "stdout": stdout,
        "stderr": stderr,
        "returncode": proc.returncode,
        "duration": dt,
    }


def _parse_args(argv: list[str]) -> argparse.Namespace:
    default_jobs = _default_jobs()
    parser = argparse.ArgumentParser(description="Run xiryu unittest suite in parallel (stdlib only).")
    parser.add_argument("-j", "--jobs", type=int, default=default_jobs, help=f"parallel workers (default: {default_jobs})")
    parser.add_argument("-p", "--pattern", default="test_*.py", help="unittest discovery glob (default: test_*.py)")
    parser.add_argument(
        "-k",
        dest="filters",
        action="append",
        default=[],
        help="case-insensitive substring filter on test ID (repeatable)",
    )
    parser.add_argument(
        "--fast",
        action="store_true",
        help="skip heavy integration modules (test_domain_dsl, test_domain_tv)",
    )
    parser.add_argument(
        "--smoke",
        action="store_true",
        help="run only the PR-tier smoke subset (SMOKE_TESTS prefixes; see docs/ci.en.md)",
    )
    parser.add_argument("--smoke-part", choices=("help", "a", "b"), help="run one partition of --smoke")
    parser.add_argument("-v", "--verbose", action="store_true", help="print each test outcome and any failure details immediately")
    parser.add_argument("--failfast", action="store_true", help="stop scheduling new tests on first failure/error")
    parser.add_argument("--top-slow", type=int, default=10, help="show N slowest tests at the end (default: 10)")
    parser.add_argument("--_worker", nargs=2, metavar=("TEST_ID", "RESULT_JSON"), help=argparse.SUPPRESS)
    parser.add_argument("--_cpus", default="", help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    if args.smoke_part and not args.smoke:
        parser.error("--smoke-part requires --smoke")
    return args


def _print_failure(bad: dict) -> None:
    print("\n" + "=" * 72)
    print(f"{bad['status'].upper()}: {bad['id']} (rc={bad['returncode']}, {bad['duration']:.2f}s)")
    print("-" * 72)
    if bad["runner_output"]:
        print(bad["runner_output"].rstrip())
    if bad["stdout"]:
        print("--- captured stdout ---\n" + bad["stdout"].rstrip())
    if bad["stderr"]:
        print("--- captured stderr ---\n" + bad["stderr"].rstrip())


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(sys.argv[1:] if argv is None else argv)
    if args._worker:
        return _run_worker(args._worker[0], Path(args._worker[1]), args._cpus)

    if args.jobs < 1:
        print("[run_tests] error: --jobs must be >= 1", file=sys.stderr)
        return 2

    try:
        all_ids = _discover_test_ids(args.pattern)
    except Exception as exc:
        print(f"[run_tests] discovery failed: {exc}", file=sys.stderr)
        return 1

    def _in_smoke(tid: str, prefix: str) -> bool:
        return tid == prefix or tid.startswith(prefix + ".")

    if args.smoke and args.pattern == "test_*.py":
        unmatched = [p for p in SMOKE_TESTS if not any(_in_smoke(t, p) for t in all_ids)]
        if unmatched:
            print(f"[run_tests] error: SMOKE_TESTS entries match no test: {', '.join(unmatched)}", file=sys.stderr)
            return 1

    selected: list[str] = []
    filters = [f.lower() for f in args.filters]
    for tid in all_ids:
        mod = tid.split(".", 1)[0]
        if args.fast and mod in HEAVY_MODULES:
            continue
        if args.smoke and not any(_in_smoke(tid, p) for p in SMOKE_TESTS):
            continue
        if filters and not any(f in tid.lower() for f in filters):
            continue
        selected.append(tid)

    if args.smoke_part:
        selected = _smoke_part(selected, args.smoke_part)

    if not selected:
        print("[run_tests] no tests matched the selection filters", file=sys.stderr)
        return 1

    avail_cpus = _available_cpus()
    slot_cpus = _partition_cpus(avail_cpus, args.jobs)
    isolate_cpu0_in_slot0 = bool(slot_cpus and 0 in slot_cpus[0])

    pinned = sorted(t for t in selected if t in CPU0_PINNED_TESTS)
    shared = sorted((t for t in selected if t not in CPU0_PINNED_TESTS), key=_sort_key)
    exclusive_tail: list[str] = []
    slot0_private: deque[str] = deque()
    if pinned:
        if args.jobs == 1 or isolate_cpu0_in_slot0:
            slot0_private.extend(pinned)
        else:
            exclusive_tail = pinned

    affinity_note = f", {len(avail_cpus)} CPUs partitioned" if slot_cpus else ""
    print(f"[run_tests] Running {len(selected)} tests with -j {args.jobs}{affinity_note}...", flush=True)

    t_start = time.monotonic()
    results: list[dict] = []
    shared_q: deque[tuple[int, str]] = deque((i, tid) for i, tid in enumerate(shared))
    pinned_q_idx_base = len(shared)
    slot0_indexed = deque((pinned_q_idx_base + i, tid) for i, tid in enumerate(slot0_private))
    queue_lock = threading.Lock()
    procs_lock = threading.Lock()
    active_procs: set[subprocess.Popen[str]] = set()
    stop_event = threading.Event()
    done_counter = 0
    total_to_run = len(selected)

    def _record_result(rec: dict) -> None:
        nonlocal done_counter
        if rec["status"] == "cancelled":
            return
        with queue_lock:
            done_counter += 1
            idx_done = done_counter
            results.append(rec)
            if args.failfast and rec["status"] in ("fail", "error"):
                stop_event.set()
        if args.verbose or rec["status"] in ("fail", "error"):
            tag = rec["status"].upper()
            extra = f" ({rec['skipped_reason']})" if rec["status"] == "skipped" and rec["skipped_reason"] else ""
            with queue_lock:
                print(
                    f"[{idx_done}/{total_to_run}] {tag:7s} {rec['duration']:6.2f}s  {rec['id']}{extra}",
                    flush=True,
                )
                # Keep details in the CI log even if a later test times out.
                if args.verbose and rec["status"] in ("fail", "error"):
                    _print_failure(rec)
                    sys.stdout.flush()

    def _worker_loop(slot_idx: int, cpus: list[int], prewarm_cache: Path | None) -> None:
        while not stop_event.is_set():
            item: tuple[int, str] | None = None
            with queue_lock:
                if slot_idx == 0 and slot0_indexed:
                    item = slot0_indexed.popleft()
                elif shared_q:
                    item = shared_q.popleft()
            if item is None:
                return
            case_idx, tid = item
            rec = _run_one_subprocess(
                tid, case_idx, cpus, tmp_root, procs_lock, active_procs, stop_event, prewarm_cache=prewarm_cache
            )
            _record_result(rec)

    needs_prewarm = any(tid.split(".", 1)[0] in SQL_MIGRATION_PREWARM_MODULES for tid in selected)
    with tempfile.TemporaryDirectory(prefix="xiryu-run-tests-") as td:
        tmp_root = Path(td)
        prewarm_cache = _prewarm_sql_migration_cache(tmp_root) if needs_prewarm else None
        threads: list[threading.Thread] = []
        n_workers = min(args.jobs, max(len(shared) + (1 if slot0_indexed else 0), 1))
        try:
            for slot in range(n_workers):
                cpus = slot_cpus[slot] if slot_cpus else []
                th = threading.Thread(target=_worker_loop, args=(slot, cpus, prewarm_cache), daemon=True)
                th.start()
                threads.append(th)
            while any(th.is_alive() for th in threads):
                for th in threads:
                    th.join(timeout=0.2)

            for tail_i, tid in enumerate(exclusive_tail):
                if stop_event.is_set():
                    break
                rec = _run_one_subprocess(
                    tid,
                    pinned_q_idx_base + tail_i,
                    avail_cpus,
                    tmp_root,
                    procs_lock,
                    active_procs,
                    stop_event,
                    prewarm_cache=prewarm_cache,
                )
                _record_result(rec)
        except KeyboardInterrupt:
            stop_event.set()
            with procs_lock:
                for p in list(active_procs):
                    try:
                        p.terminate()
                    except OSError:
                        pass
            print("\n[run_tests] Interrupted; terminated active test workers.", file=sys.stderr)
            return 130

    wall_s = time.monotonic() - t_start
    passed = sum(1 for r in results if r["status"] == "ok")
    skipped = sum(1 for r in results if r["status"] == "skipped")
    failures = [r for r in results if r["status"] == "fail"]
    errors = [r for r in results if r["status"] == "error"]
    total_cases = sum(r["tests_run"] for r in results)

    if not args.verbose:
        for bad in failures + errors:
            _print_failure(bad)

    if args.top_slow > 0 and results:
        slowest = sorted(results, key=lambda r: r["duration"], reverse=True)[: args.top_slow]
        print("\n[run_tests] Slowest tests:")
        for r in slowest:
            print(f"  {r['duration']:6.2f}s  {r['id']} ({r['status']})")

    print(
        f"\n[run_tests] Ran {total_cases} tests ({len(results)} items) in {wall_s:.2f}s "
        f"[ok={passed}, skipped={skipped}, fail={len(failures)}, error={len(errors)}]"
    )
    if failures or errors or total_cases == 0:
        return 1
    if len(results) != total_to_run:
        missing = sorted(set(selected) - {r["id"] for r in results})
        print(f"[run_tests] incomplete run: {len(results)}/{total_to_run} results, missing: {', '.join(missing)}",
              file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
