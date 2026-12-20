#!/usr/bin/env python3
import os
import signal
import sys

# xiryu-forge reads TOML with the standard-library `tomllib` (Python 3.11+). Fail with a clear message
# (exit 2) instead of a ModuleNotFoundError traceback on an older interpreter.
if sys.version_info < (3, 11):
    sys.stderr.write(
        f"[xiryu] ERROR: xiryu-forge/delegate.py needs Python 3.11+ (found Python {sys.version.split()[0]})\n"
    )
    raise SystemExit(2)


def _fail_closed_excepthook(exc_type, exc, tb) -> None:
    """Backstop for an exception that escapes everything (for example a broken module at import time,
    before `main()` runs): one `[xiryu] ERROR` line and exit 2, never Python's traceback and exit 1
    (Issue #137). `main()` handles everything it runs itself; Ctrl-C keeps Python's default handling."""
    try:
        interrupted = issubclass(exc_type, KeyboardInterrupt)
    except BaseException:  # noqa: BLE001 - not a class: treat as any other failure
        interrupted = False
    if interrupted:
        sys.__excepthook__(exc_type, exc, tb)
        return
    # Everything below, formatting included, runs under the `finally`: an exception whose `__str__` raises, or a
    # MemoryError while formatting, still ends the process with exit 2 (never Python's "Error in sys.excepthook"
    # and exit 1).
    try:
        try:
            name = str(exc_type.__name__)
        except BaseException:  # noqa: BLE001
            name = "exception"
        try:
            detail = " ".join(str(exc).split())
        except BaseException:  # noqa: BLE001
            detail = "(the exception could not be formatted)"
        sys.stderr.write(f"[xiryu] ERROR: aborted ({name}{': ' + detail if detail else ''}); no verdict\n")
        sys.stderr.flush()
    except BaseException:  # noqa: BLE001 - stderr itself unusable: the exit code still says it
        pass
    finally:
        os._exit(2)


if __name__ == "__main__":  # the CLI only: a module importing xiryu-forge/delegate.py keeps its own hook
    sys.excepthook = _fail_closed_excepthook


def _needs_fixed_hashseed(argv: list[str]) -> bool:
    # -E / -I ignore PYTHONHASHSEED, so a re-exec could not fix it (the cache is then skipped).
    if (
        sys.flags.hash_randomization == 0
        or sys.flags.ignore_environment
        or os.environ.get("_XIRYU_HASHSEED_REEXEC") == "1"
    ):
        return False
    first_pos = next((a for a in argv if not a.startswith("-")), "")
    # argparse accepts unambiguous prefixes (`--dom approval_flow`, `--doma=...`).
    # `guard` with a sql_migration pack runs the Python DSFL acceptance gate as well.
    return first_pos in ("domain", "guard") or any(
        len(a.split("=", 1)[0]) >= 3 and "--domain".startswith(a.split("=", 1)[0]) for a in argv
    )


if __name__ == "__main__" and _needs_fixed_hashseed(sys.argv[1:]):
    import subprocess as _subprocess

    os.environ["PYTHONHASHSEED"] = "0"
    os.environ["_XIRYU_HASHSEED_REEXEC"] = "1"
    # Keep the interpreter flags (-O, -X, -W, -s, ...) of the original invocation.
    cmd = [sys.executable, *_subprocess._args_from_interpreter_flags(), *sys.argv]
    if sys.platform == "win32":
        try:
            raise SystemExit(_subprocess.run(cmd).returncode)
        except KeyboardInterrupt:
            raise SystemExit(130)
    os.execv(sys.executable, cmd)

os.environ.pop("_XIRYU_HASHSEED_REEXEC", None)

import argparse
import math
import re
from pathlib import Path
from typing import NoReturn

VERSION = "0.7.0"

_forge = Path(__file__).resolve().parent
sys.path.insert(0, str(_forge))
# Python DSFL plugins could import checkout-local helpers when the entry script
# lived at the root. Preserve that search order unless Python disables it (-P).
if __name__ == "__main__" and not sys.flags.safe_path:
    sys.path.insert(1, str(_forge.parent))

from annotation_reader import AnnotationError
from bmc_compiler import XrySpecError
import declarative_domain
import domain_engine
import domain_tv
from domain_engine import (
    DEFAULT_FRESH_COUNT,
    DEFAULT_REFERENCE_MEMORY_MB,
    DEFAULT_REFERENCE_TIMEOUT_S,
    DEFAULT_GATE_COUNT,
    DEFAULT_GATE_SEED,
    DomainMismatchError,
    check_domain_case,
    list_domains,
    print_domain_check_result,
    run_domain_gate,
    verify_domain_specs,
)
from runner import XiryuError, print_check_result, run_pipeline

# Exit codes (README "Results and exit codes"):
#   check:       VERIFIED 0, VIOLATION 1, SPEC ERROR / ERROR 2, INCONCLUSIVE / VACUOUS 3, REJECTED 4
#   check --domain additionally: DOMAIN MISMATCH (1-step translation validation failed, or translator
#                pipeline vs independent reference disagree) 2; reference over its budget -> the
#                verdict only if translation validation passed (Result line suffixed "(2-implementation
#                agreement; explicit reference skipped)", `[xiryu] Assurance: translator+semantics`),
#                INCONCLUSIVE 3 under --require-reference or outside the gate's size envelope,
#                otherwise no verdict (ERROR 2). Every cross-checked domain result has an `[xiryu] Assurance:`
#                line; a kernel REJECTED (4) is passed through without one (domain_engine.print_domain_check_result).
#   trace check: CONFORMS 0 (1 with --expect-violation), PROPERTY_VIOLATED 1 (0 with --expect-violation),
#                SPEC ERROR / ANNOTATION ERROR / ERROR 2 (CLI/input/JSON/CEX/budget errors),
#                INVALID_TRACE 5 (trace violates init/assume/transition/lasso/fairness, always 5 even with --expect-violation)
#   trace refine: CONFORMS 0, REFINEMENT_VIOLATED 1 (step not explained by an abstract action/stutter, rank,
#                outcome error/rejection), PROPERTY_VIOLATED 1 (--check-properties: a forbid holds on the trace),
#                ERROR 2 (obs.toml/JSON/undefined path/type errors/budget), COVERAGE_INSUFFICIENT 3
#                (--require-action-coverage), INVALID_TRACE 5 (MAP_NOT_TOTAL / UNMAPPED_FIELD projection failure)
#                --concurrent: CONFORMS 0 (linearized), NON_LINEARIZABLE 1 (no real-time-respecting order of the
#                operations is admissible), ERROR 2 also for malformed histories and search budget overruns
#   trace attest: ATTESTED 0, REFINEMENT_VIOLATED 1, ERROR 2 (malformed LCOV, unresolvable `#: src:`, stale
#                coverage, ...), UNATTESTED_SOURCE_EXECUTION 4 (a fired action's `#: src:` location was not
#                executed per LCOV), INVALID_TRACE 5 (as `trace refine`)
#   conformance: CONFORMS 0, CONFORMANCE_VIOLATED 1 (driven step/parallel firing not explained, outcome error,
#                NEVER_APPLIED), ERROR 2 (spec/obs/protocol errors, implementation crash/timeout/unclean exit),
#                COVERAGE_INSUFFICIENT 3 (--require-action-coverage), INVALID_TRACE 5 (projection failure);
#                --export-contracts: 0 written, 2 error
#   guard:       maximum over every (unit, check) result: VERIFIED / WAIVED 0, VIOLATION / expired waiver 1,
#                SPEC ERROR / ERROR / DOMAIN MISMATCH and pack/waiver/argument errors 2, INCONCLUSIVE / VACUOUS 3,
#                REJECTED 4 (docs/guard.en.md)


AUTO_STEPS_DEFAULT_MAX = 32
_AUTO_STEPS_COMMANDS = (("check",), ("domain", "verify"))


def _is_int(tok: str) -> bool:
    """True if argparse's `type=int` accepts `tok`. This is wider than the native binary's Rust `i64` parse
    (it also takes `1_000`, surrounding spaces, non-ASCII digits, values beyond i64); such tokens keep
    working as MAX here, as before."""
    try:
        int(tok)
    except ValueError:
        return False
    return True


def _normalize_auto_steps(argv: list[str]) -> list[str]:
    """`--auto-steps [MAX]` (check / domain verify) reads the next token as MAX only if it is an
    integer, as the native binary does: `check --auto-steps spec.dsl` means `--auto-steps 32 spec.dsl`.
    argparse alone (`nargs="?"`, `type=int`) would take `spec.dsl` as MAX and exit 2 (Issue #39)."""
    for cmd in _AUTO_STEPS_COMMANDS:
        if tuple(argv[: len(cmd)]) == cmd:
            break
    else:
        return argv
    out = list(argv[: len(cmd)])
    rest = argv[len(cmd) :]
    for i, tok in enumerate(rest):
        if tok == "--":
            out.extend(rest[i:])
            break
        out.append(tok)
        # argparse also accepts an unambiguous prefix (`--auto`); no other option of these commands starts with `--a`.
        if len(tok) >= 3 and "--auto-steps".startswith(tok) and i + 1 < len(rest):
            nxt = rest[i + 1]
            if not nxt.startswith("-") and not _is_int(nxt):
                out.append(str(AUTO_STEPS_DEFAULT_MAX))
    return out


class _VerdictGate:
    """stdout of one run (Issue #137): an aborted run never leaves a verdict on stdout.

    Complete lines pass straight through (progress, `=== spec ===` headers) until the first verdict line
    (`_VERDICT_LINE`, built from `VERDICT_LINES`); from that line on, everything is held and written only
    when the run ends normally (`release`, also on `sys.exit(code)`) or, in a multi-spec run, when the next
    spec starts (`commit_unit`). An abort (`discard`: an exception that reached
    `main`, a domain-mode abort, a termination signal) drops the held part, so a later failure, for
    example while the counterexample or a JSON report is formatted or written, cannot leave
    `Result: VIOLATION` behind an `[xiryu] ERROR ...; no verdict` line."""

    def __init__(self, real) -> None:
        self._real = real
        self._partial = ""
        self._held: list[str] | None = None

    def commit_unit(self) -> None:
        """A multi-spec run moves to its next spec: the previous spec's outcome is final, so its output is
        written now (`release`) and the gate passes lines through again until the next verdict. This bounds
        what is held to one spec's output (plus the closing summary); an abort still drops the output of
        the spec in progress."""
        self.release()

    def abort_unit(self) -> None:
        """The spec in progress of a multi-spec run failed (its error line follows): drop what it held."""
        self.discard()

    def write(self, text: str) -> int:
        if self._held is not None:
            self._held.append(text)
            return len(text)
        buf = self._partial + text
        start = 0
        while True:
            nl = buf.find("\n", start)
            if nl < 0:
                break
            line = buf[start : nl + 1]
            if _VERDICT_LINE.match(line):
                self._held = [buf[start:]]
                self._partial = ""
                return len(text)
            self._real.write(line)
            start = nl + 1
        self._partial = buf[start:]
        if _VERDICT_LINE.match(self._partial) and self._partial.startswith("{"):
            # A JSON document without a newline yet: it is a verdict from its first byte.
            self._held = [self._partial]
            self._partial = ""
        return len(text)

    def flush(self) -> None:
        self._real.flush()

    def release(self) -> None:
        # Keep the verdict until commit, then avoid joining a large JSON report
        # into a second full-size string just to encode it again for stdout.
        partial, held = self._partial, self._held
        self._partial, self._held = "", None
        if partial:
            self._real.write(partial)
        if held:
            self._real.writelines(held)
        self._real.flush()

    def discard(self) -> None:
        self._partial, self._held = "", None
        try:
            self._real.flush()
        except (OSError, ValueError):
            pass

    def isatty(self) -> bool:
        return self._real.isatty()

    def fileno(self) -> int:
        return self._real.fileno()

    def __getattr__(self, name):  # encoding, errors, buffer, ...
        return getattr(self._real, name)


# Every line the Python commands write to stdout that states a verdict (Issue #137): (pattern, example, emitter).
# tests/test_error_contract.py (VerdictLineFamiliesTest) reads every string literal of xiryu-forge/delegate.py and xiryu-forge/ that
# starts with a `[tag]` and requires it to be exactly one of: a verdict (`_VERDICT_LINE`), a non-verdict
# (`NON_VERDICT_PREFIXES`), or a line whose text after the tag is computed (`DYNAMIC_LINE_SITES`, counted per file),
# so a new verdict line cannot be added without being classified here.
# trace / conformance / guard compose their whole report before printing it, so every line of theirs is part of the
# verdict block (`_REPORT_TAGS`). The native-only commands (meta, prove, refine, structure, the declarative gate;
# Issue #137 P2b/P2c) print nothing through xiryu-forge/delegate.py.
_REPORT_TAGS = ("trace", "conformance", "distinguish", "guard")
VERDICT_LINES = (
    (r"\[[A-Za-z][\w-]*\] (Result|Summary):", "[xiryu] Result: VIOLATION",
     "runner.print_check_result, domain_engine.print_domain_check_result, the multi-spec summaries, all reports"),
    (r"\[(" + "|".join(_REPORT_TAGS) + r")\] ", "[conformance] Roles: u; undriven: -", "the composed reports"),
    (r"\[domain\] Case (MATCH|MISMATCH):", "[domain] Case MATCH: approval_flow seed=1 index=0 oracle=VERIFIED "
     "pipeline=VERIFIED", "domain_engine.check_domain_case"),
    (r"\[domain\] CASE MISMATCH\b", "[domain] CASE MISMATCH seed=1 index=0: ORACLE ERROR: x",
     "domain_engine.check_domain_case"),
    (r"\[domain\] (Live )?[Gg]ate PASSED:", "[domain] Gate PASSED: approval_flow (fixed_seed=0 n=1)",
     "domain_engine.run_gate (`Live gate` goes to stderr)"),
    (r"\[domain\] +FAIL\b", "[domain] FAIL [verdict_mismatch] (approval_flow): x",
     "domain_engine._fail_gate"),
    (r"\{", '{"schema":"xiryu-check/v1"}', "every --json document"),
)
# `[tag]` lines that are not verdicts: errors (never a verdict; in a multi-spec run, that spec's outcome), lines
# printed only after a verdict line of their block, progress and notes.
NON_VERDICT_PREFIXES = (
    "[xiryu] ERROR", "[xiryu] SPEC ERROR", "[xiryu] ANNOTATION ERROR", "[xiryu] WARNING", "[xiryu] steps=",
    "[xiryu] Detail:", "[xiryu] Assurance:", "[xiryu] Scope:",
    "[domain] Detail:", "[domain] Examples:", "[domain] Generated verdicts", "[domain] semantics() vs evaluate()",
    "[domain] Size coverage:", "[domain] Size envelope", "[domain] Position mutants", "[domain] Corpus sufficiency:",
    "[domain] Gate cache", "[domain] Note:", "[extract] WARNING",
)
# Literals whose text after the tag is computed (`f"[trace]   {tag} (...)"`), per file. Each is printed only after
# the family's first verdict line (trace / guard: inside the composed report). A new one changes the count, and the
# test asks for it to be classified.
DYNAMIC_LINE_SITES = {"source_attest.py": 5, "trace_concurrent.py": 2, "trace_refine.py": 2, "guard.py": 1}
_VERDICT_LINE = re.compile("|".join(p for p, _e, _w in VERDICT_LINES))

_STDOUT_GATE: "_VerdictGate | None" = None


def _discard_held_stdout(error: BaseException | None = None) -> None:
    """Drop the output held since the first verdict line: the run ends in an error, so it has no verdict.
    Exception: an error whose own report is already complete on stdout (`check --json` with one spec writes
    the `xiryu-check/v1` document holding that SPEC ERROR / ERROR result, then re-raises it for the stderr
    line; agent_output marks it `report_on_stdout`). That document is the error report, not a verdict."""
    if _STDOUT_GATE is None:
        return
    if error is not None and getattr(error, "report_on_stdout", False):
        _STDOUT_GATE.release()
    else:
        _STDOUT_GATE.discard()


def _commit_stdout_unit() -> None:
    if _STDOUT_GATE is not None:
        _STDOUT_GATE.commit_unit()


def _abort_stdout_unit() -> None:
    if _STDOUT_GATE is not None:
        _STDOUT_GATE.abort_unit()


def _abort_line(e: BaseException) -> str:
    try:
        detail = _one_line(e)
    except BaseException:  # noqa: BLE001 - an exception whose __str__ raises is still reported, exit 2
        detail = "(the exception could not be formatted)"
    return f"[xiryu] ERROR: aborted ({type(e).__name__}{': ' + detail if detail else ''}); no verdict"


def _exit_by_sigint() -> NoReturn:
    """SIGINT (Ctrl-C): one ERROR line instead of a traceback, then end by SIGINT so the caller still
    sees 130 (Issue #75). The commands' own cleanup already ran on the way up."""
    sigint = int(signal.SIGINT)
    _discard_held_stdout()
    domain_engine._cleanup_active_children()
    print(f"[xiryu] ERROR: terminated by signal {sigint}", file=sys.stderr, flush=True)
    if sys.platform != "win32":
        signal.signal(signal.SIGINT, signal.SIG_DFL)
        os.kill(os.getpid(), signal.SIGINT)
    sys.exit(128 + sigint)


def main() -> None:
    """Fail closed (Issue #137): exit 0 / 1 only from a printed verdict. Every exception that is not
    turned into an exit code on the way up is one `[xiryu] ERROR ...; no verdict` line and exit 2;
    `sys.exit` passes through unchanged; Ctrl-C ends by SIGINT (130), as in `_main`."""
    global _STDOUT_GATE
    # Messages may echo non-ASCII spec text; on a console whose encoding cannot represent it
    # print an escape instead of failing with UnicodeEncodeError (a traceback, not exit 2).
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            if sys.platform == "win32" and not os.environ.get("PYTHONIOENCODING"):
                stream.reconfigure(encoding="utf-8", errors="backslashreplace")
            else:
                stream.reconfigure(errors="backslashreplace")
    real_stdout = sys.stdout
    gate = _STDOUT_GATE = _VerdictGate(real_stdout)
    sys.stdout = gate
    try:
        _main()
    except SystemExit:
        gate.release()
        raise
    except KeyboardInterrupt:
        _exit_by_sigint()
    except Exception as e:  # noqa: BLE001 - deliberately fail closed
        gate.discard()
        print(_abort_line(e), file=sys.stderr, flush=True)
        sys.exit(2)
    else:
        gate.release()
    finally:
        sys.stdout = real_stdout
        _STDOUT_GATE = None


def _main() -> None:
    parser = argparse.ArgumentParser(
        prog="xiryu",
        description="xiryu (犀龍): AI-forged DSFL + Minimal Trusted Proof Kernels (DRAT & Dependent Types)",
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {VERSION}")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_test = sub.add_parser("test", help="Generate or reduce plans, triage PBT failures, inspect source, diagnose gaps, rank observations or mutate an implementation")
    p_test.add_argument("tool", choices=("plan", "source", "diagnose", "rank", "mutate", "triage"))
    p_test.add_argument("tool_args", nargs=argparse.REMAINDER)

    p_check = sub.add_parser("check", help="Verify one or more .xry specs (BMC / k-Induction / LTL)")
    p_check.add_argument("specs", nargs="+", type=Path, metavar="spec")
    p_check.add_argument(
        "--auto-steps",
        nargs="?",
        const=AUTO_STEPS_DEFAULT_MAX,
        type=int,
        default=None,
        metavar="MAX",
        help="Automatically increase `steps` up to MAX (default: 32) on INCONCLUSIVE in `ltl_complete`/`induction`",
    )
    p_check.add_argument(
        "--domain",
        type=str,
        default=None,
        metavar="NAME",
        help="Verify spec(s) using an accepted DSFL under domains/NAME",
    )
    p_check.add_argument(
        "--emit-xry",
        type=Path,
        default=None,
        metavar="PATH",
        help="With --domain on a single spec, write the lowered .xry IR to PATH",
    )
    p_check.add_argument(
        "-v",
        "--verbose",
        action="store_true",
        help="DSFL only: print detailed gate summary and unconfirmed .xry trace on VIOLATION",
    )
    p_check.add_argument(
        "--no-cache",
        action="store_true",
        help="DSFL only: bypass the cached acceptance gate and re-run it live",
    )
    p_check.add_argument(
        "--full-trace",
        action="store_true",
        help="Print every trace / witness step in full (default: Step 0 full, later steps only changed variables or fields)",
    )
    p_check.add_argument(
        "--json",
        action="store_true",
        help=(
            "Print one compact single-line JSON document (schema xiryu-check/v1; with --domain "
            "xiryu-domain-check/v1) instead of the human output"
        ),
    )
    p_check.add_argument(
        "--json-out",
        dest="json_out",
        type=str,
        default=None,
        metavar="PATH",
        help="Also write the compact JSON to PATH ('-' = stdout, same as --json)",
    )
    p_check.add_argument(
        "--evidence",
        action="store_true",
        help="With --json or --json-out in native check (core .xry or declarative .toml), include per-stage trust assumptions and evidence (schema xiryu-evidence/v1)",
    )
    p_check.add_argument(
        "--proof-bundle",
        dest="proof_bundle",
        type=str,
        default=None,
        metavar="DIR",
        help="Export a solver-free BMC UNSAT proof bundle (manifest + inputs + CNF + DRAT proofs) to DIR when native core .xry BMC check returns VERIFIED",
    )
    p_check.add_argument(
        "--recheck-bundle",
        dest="recheck_bundle",
        action="store_true",
        help="Verify a saved BMC proof bundle in DIR with xiryu-kernel only (no SAT solver); requires --manifest-sha256",
    )
    p_check.add_argument(
        "--manifest-sha256",
        dest="manifest_sha256",
        type=str,
        default=None,
        metavar="HEX",
        help="Expected SHA-256 hex digest of BUNDLE_DIR/manifest.json for --recheck-bundle",
    )
    p_check.add_argument(
        "--kernel",
        dest="kernel",
        type=str,
        default=None,
        metavar="PATH",
        help="Explicit xiryu-kernel executable path for --recheck-bundle",
    )
    _add_reference_budget_args(p_check)

    p_domain = sub.add_parser("domain", help="Manage, gate-check, forge, and verify DSFLs")
    dom_sub = p_domain.add_subparsers(dest="domain_cmd", required=True)

    dom_sub.add_parser("list", help="List domains and acceptance gate status")

    p_dom_check = dom_sub.add_parser("check", help="Run the differential + fault-injection acceptance gate")
    p_dom_check.add_argument("name", type=str)
    p_dom_check.add_argument("--count", type=int, default=DEFAULT_GATE_COUNT)
    p_dom_check.add_argument("--seed", type=int, default=DEFAULT_GATE_SEED)
    p_dom_check.add_argument("--fresh-seed", type=int, default=None)
    p_dom_check.add_argument("--fresh-count", type=int, default=DEFAULT_FRESH_COUNT)
    p_dom_check.add_argument("--workers", type=int, default=None)
    p_dom_check.add_argument(
        "--case",
        type=str,
        default=None,
        metavar="SEED:INDEX",
        help="Reproduce a single generated case SEED:INDEX against reference and translator",
    )

    p_dom_verify = dom_sub.add_parser("verify", help="Verify domain spec(s) with a live or cached acceptance gate")
    p_dom_verify.add_argument("name", type=str)
    p_dom_verify.add_argument("specs", nargs="+", type=Path, metavar="spec")
    p_dom_verify.add_argument("--emit-xry", type=Path, default=None, metavar="PATH")
    p_dom_verify.add_argument("--auto-steps", nargs="?", const=AUTO_STEPS_DEFAULT_MAX, type=int, default=None, metavar="MAX")
    p_dom_verify.add_argument(
        "-v",
        "--verbose",
        action="store_true",
        help="Print detailed gate summary and unconfirmed .xry trace on VIOLATION",
    )
    p_dom_verify.add_argument(
        "--no-cache",
        action="store_true",
        help="Bypass the cached acceptance gate and re-run it live",
    )
    p_dom_verify.add_argument(
        "--full-trace",
        action="store_true",
        help="Print every witness / trace step in full (default: Step 0 full, later steps only changed fields)",
    )
    _add_reference_budget_args(p_dom_verify)

    p_trace = sub.add_parser(
        "trace",
        help="Check runtime traces against a `.xry` spec (check: exit 0/1/2/5; refine: exit 0/1/2/3/5; attest: exit 0/1/2/4/5)",
    )
    trace_sub = p_trace.add_subparsers(dest="trace_cmd", required=True)
    p_trace_check = trace_sub.add_parser(
        "check",
        help="Check a runtime trace against a `.xry` spec (runs in the native xiryu binary; exits 0 CONFORMS, 1 PROPERTY_VIOLATED, 2 SPEC ERROR/ANNOTATION ERROR/ERROR, 5 INVALID_TRACE)",
    )
    p_trace_check.add_argument("spec", type=str, metavar="SPEC", help="Path to `.xry` spec file")
    p_trace_check.add_argument("trace", type=str, metavar="TRACE", help="Path to trace file, or '-' for stdin")
    fmt_group = p_trace_check.add_mutually_exclusive_group()
    fmt_group.add_argument("--jsonl", action="store_true", help="Parse TRACE as JSON-lines instead of JSON")
    fmt_group.add_argument(
        "--from-cex",
        action="store_true",
        help="Parse TRACE as the counterexample that `xiryu check` prints for a `.xry` spec (rejects `[xiryu] Assurance:` and non-VIOLATION blocks)",
    )
    p_trace_check.add_argument(
        "--json-out",
        dest="json_out",
        type=str,
        default=None,
        metavar="PATH",
        help="Write JSON report (`xiryu-trace-check/v1`) to PATH, or '-' for stdout-only JSON",
    )
    p_trace_check.add_argument(
        "--json",
        dest="json_compact",
        action="store_true",
        help="Print the `xiryu-trace-check/v1` report as one compact single-line JSON on stdout (no text report)",
    )
    p_trace_check.add_argument(
        "--expect-violation",
        action="store_true",
        help="Flip property verdict exit codes (PROPERTY_VIOLATED -> 0, CONFORMS -> 1); INVALID_TRACE still exits 5",
    )
    p_trace_check.add_argument(
        "--no-check-init",
        action="store_true",
        help="Skip `init` validation at step 0 (`assume` constraints are still checked)",
    )

    p_trace_refine = trace_sub.add_parser(
        "refine",
        help=(
            "Check raw-JSON implementation traces refine a `.xry` spec through an obs.toml projection "
            "(Rust spec parser, Python replay; dynamic conformance, not a proof; exits 0 CONFORMS, 1 REFINEMENT_VIOLATED, "
            "2 ERROR, 3 COVERAGE_INSUFFICIENT, 5 INVALID_TRACE)"
        ),
    )
    p_trace_refine.add_argument("spec", type=str, metavar="SPEC", help="Path to the abstract `.xry` spec")
    p_trace_refine.add_argument("obs", type=str, metavar="OBS", help="Path to the observation projection (obs.toml)")
    p_trace_refine.add_argument(
        "traces", type=str, nargs="+", metavar="TRACE", help="Raw JSON trace file(s); '-' reads one trace from stdin"
    )
    p_trace_refine.add_argument("--jsonl", action="store_true", help="Parse TRACE files as JSON-lines step records")
    p_trace_refine.add_argument(
        "--json-out",
        dest="json_out",
        type=str,
        default=None,
        metavar="PATH",
        help="Write JSON report (`xiryu-trace-refine/v1`) to PATH, or '-' for stdout-only JSON",
    )
    p_trace_refine.add_argument(
        "--no-check-init",
        action="store_true",
        help="Do not require the first state to satisfy `init` (`assume` is still checked)",
    )
    p_trace_refine.add_argument(
        "--require-action-coverage",
        action="store_true",
        help="Exit 3 (COVERAGE_INSUFFICIENT) unless every spec action is the unique explanation of some step",
    )
    p_trace_refine.add_argument(
        "--domain",
        type=str,
        default=None,
        metavar="DOMAIN",
        help=(
            "SPEC is a declarative `.dsl` of this declarative domain (as in `refine --domain`; "
            "kernel-certified 1-step translation validation must pass, else exit 2)"
        ),
    )
    p_trace_refine.add_argument(
        "--emit-certificate",
        dest="emit_certificate",
        type=str,
        default=None,
        metavar="DIR",
        help=(
            "For each REFINEMENT_VIOLATED trace whose belief set became empty, write traceN.cnf and "
            "traceN.drat to DIR after xiryu-kernel accepted the DRAT proof (needs CaDiCaL; failure exits 2)"
        ),
    )
    p_trace_refine.add_argument(
        "--strict-obs",
        dest="strict_obs",
        action="store_true",
        help=(
            "Exit 2 if the obs.toml soundness audit has a warning (constant projection, more than half of the "
            "variables hidden, all-wildcard ignore, unmapped_fields = \"allow\", more JSON values ignored than read)"
        ),
    )
    p_trace_refine.add_argument(
        "--check-properties",
        dest="check_properties",
        action="store_true",
        help="Also evaluate the spec's forbid/invariant lines on every explained abstract state (exit 1 PROPERTY_VIOLATED)",
    )
    p_trace_refine.add_argument(
        "--concurrent",
        action="store_true",
        help=(
            "TRACE files are concurrent histories (operations with [start_seq, end_seq] intervals and quiescent "
            "snapshots): check linearizability against the spec (exit 1 NON_LINEARIZABLE); see docs/trace-concurrent.en.md"
        ),
    )
    p_trace_refine.add_argument(
        "--json",
        dest="json_compact",
        action="store_true",
        help="Print the `xiryu-trace-refine/v1` report as one compact single-line JSON on stdout (no text report)",
    )

    p_trace_attest = trace_sub.add_parser(
        "attest",
        help=(
            "Refine raw-JSON implementation traces like `trace refine`, then require every fired action's "
            "`#: src:` location to be executed in LCOV coverage (Rust spec parser, Python replay; dynamic evidence, not a proof; "
            "exits 0 ATTESTED, 1 REFINEMENT_VIOLATED, 2 ERROR, 4 UNATTESTED_SOURCE_EXECUTION, 5 INVALID_TRACE)"
        ),
    )
    p_trace_attest.add_argument("spec", type=str, metavar="SPEC", help="Path to the abstract `.xry` spec with `#: src:` annotations")
    p_trace_attest.add_argument("obs", type=str, metavar="OBS", help="Path to the observation projection (obs.toml)")
    p_trace_attest.add_argument(
        "traces", type=str, nargs="+", metavar="TRACE", help="Raw JSON trace file(s); '-' reads one trace from stdin"
    )
    p_trace_attest.add_argument(
        "--lcov",
        dest="lcov",
        action="append",
        required=True,
        metavar="PATH",
        help="LCOV tracefile of the run (repeatable; hits of all files are summed, e.g. test runner + server process)",
    )
    p_trace_attest.add_argument(
        "--src-root",
        dest="src_root",
        type=str,
        default=None,
        metavar="DIR",
        help="Directory that relative LCOV `SF:` paths are relative to (required if any is relative)",
    )
    p_trace_attest.add_argument(
        "--path-map",
        dest="path_map",
        action="append",
        default=None,
        metavar="FROM=TO",
        help="Rewrite the LCOV `SF:` path prefix FROM to TO (repeatable, first match wins; e.g. /app=. for a container)",
    )
    p_trace_attest.add_argument("--jsonl", action="store_true", help="Parse TRACE files as JSON-lines step records")
    p_trace_attest.add_argument(
        "--no-check-init",
        action="store_true",
        help="Do not require the first state to satisfy `init` (`assume` is still checked)",
    )
    p_trace_attest.add_argument(
        "--json-out",
        dest="json_out",
        type=str,
        default=None,
        metavar="PATH",
        help="Write JSON report (`xiryu-trace-attest/v1`) to PATH, or '-' for stdout-only JSON",
    )
    p_trace_attest.add_argument(
        "--json",
        dest="json_compact",
        action="store_true",
        help="Print the `xiryu-trace-attest/v1` report as one compact single-line JSON on stdout (no text report)",
    )

    p_conf = sub.add_parser(
        "conformance",
        help=(
            "Drive an implementation command over the xiryu-stdio/v1 JSON-lines protocol against a `.xry` spec "
            "through an obs.toml projection, or export the spec's action contracts as JSON "
            "(Rust spec parser, Python replay; dynamic conformance, not a proof; exits 0 CONFORMS, 1 CONFORMANCE_VIOLATED, 2 ERROR, "
            "3 COVERAGE_INSUFFICIENT, 5 INVALID_TRACE)"
        ),
    )
    p_conf.add_argument("spec", type=str, metavar="SPEC", help="Path to the abstract `.xry` spec (or declarative `.dsl` with --domain)")
    p_conf.add_argument("obs", type=str, nargs="?", default=None, metavar="OBS",
                        help="Path to the observation projection (obs.toml); required with --cmd")
    p_conf.add_argument(
        "--domain",
        dest="domain",
        type=str,
        default=None,
        metavar="DOMAIN_OR_TOML",
        help=(
            "SPEC is a declarative `.dsl` of this declarative domain (validates 1-step DRAT TV including "
            "transitions and maps domain action labels <-> emitted `.xry` names)"
        ),
    )
    conf_mode = p_conf.add_mutually_exclusive_group(required=True)
    conf_mode.add_argument(
        "--cmd",
        dest="impl_cmd",  # not `cmd`: that is the subcommand dest
        type=str,
        default=None,
        metavar="CMD",
        help="Implementation command line, split like --llm-cmd (POSIX shlex; no shell) and run as an argv list",
    )
    conf_mode.add_argument(
        "--export-contracts",
        dest="export_contracts",
        type=str,
        default=None,
        metavar="PATH",
        help="Write every action's pre/post-condition (`xiryu-contracts/v1`) to PATH ('-' = stdout) without running anything",
    )
    p_conf.add_argument("--plan", help="Run serial xiryu-test-plan/v1 cases with --domain and --cmd")
    p_conf.add_argument("--pbt", metavar="DIR",
                        help="Run serial stateful property tests and save the sampled plan in a new directory")
    p_conf.add_argument("--pbt-strategy", choices=("random", "coverage", "mutation"),
                        help="Serial exploration policy for --pbt (default random)")
    p_conf.add_argument("--mutation-action", metavar="ACTION",
                        help="Public action affected by the mutant running under --cmd")
    p_conf.add_argument("--reference-cmd", metavar="CMD",
                        help="Verify PBT detections against this original implementation (required for mutation)")
    p_conf.add_argument("--shrink-budget", type=int, metavar="N",
                        help="Maximum extra target launches during PBT reduction (default 30, 0 disables)")
    p_conf.add_argument("--check-properties", action="store_true",
                        help="Check forbid conditions at reset and after each planned request")
    p_conf.add_argument("--episodes", type=int, help="Number of reset-to-depth episodes (default 20)")
    p_conf.add_argument("--depth", type=int, help="Maximum requests per episode (default 8)")
    p_conf.add_argument("--seed", type=int, help="Seed of the deterministic action choice (default 0)")
    p_conf.add_argument("--timeout", type=float, default=10.0,
                        help="Seconds to wait for each answer and for the exit after stdin closes (default 10)")
    p_conf.add_argument("--parallel-rate", dest="parallel_rate", type=float,
                        help="Probability of a barrier-synchronised parallel pair per request when supported (default 0.25)")
    p_conf.add_argument("--require-enabled", action="store_true",
                        help="Run serially and fail if an action enabled in every possible state is rejected")
    p_conf.add_argument("--no-check-init", action="store_true",
                        help="Do not require the reset state to satisfy `init` (`assume` is still checked)")
    p_conf.add_argument("--require-action-coverage", action="store_true",
                        help="Exit 3 (COVERAGE_INSUFFICIENT) unless every drivable action was applied at least once")
    p_conf.add_argument("--json-out", dest="json_out", type=str, default=None, metavar="PATH",
                        help="Write the JSON report (`xiryu-conformance/v1`) to PATH, or '-' for stdout-only JSON")
    p_conf.add_argument("--json", dest="json_compact", action="store_true",
                        help="Print the `xiryu-conformance/v1` report as one compact single-line JSON on stdout")

    p_dist = sub.add_parser(
        "distinguish",
        help=(
            "Find a shortest input sequence observationally distinguishing two finite deterministic models "
            "(either --compare OTHER or an existing `#4` meta mutation via --mutant ID) under obs.toml, "
            "and optionally replay it against an implementation over xiryu-stdio/v1 "
            "(exits 0 DISTINGUISHED/MUTANTS_LISTED, 1 REPLAY_MISMATCH, 2 ERROR, 3 NO_DIFFERENCE/INCOMPLETE, 5 INVALID_TRACE)"
        ),
    )
    p_dist.add_argument("spec", type=str, metavar="SPEC", help="Path to the base/old `.xry` spec (or declarative `.dsl` with --domain)")
    p_dist.add_argument("obs", type=str, nargs="?", default=None, metavar="OBS",
                        help="Path to the observation projection (obs.toml); required unless --list-mutants")
    p_dist.add_argument(
        "--domain",
        dest="domain",
        type=str,
        default=None,
        metavar="DOMAIN_OR_TOML",
        help="Common declarative domain (built-in template or `.toml`) for SPEC (and --compare OTHER)",
    )
    dist_mode = p_dist.add_mutually_exclusive_group(required=True)
    dist_mode.add_argument(
        "--compare",
        dest="compare",
        type=str,
        default=None,
        metavar="OTHER",
        help="Compare SPEC against OTHER (old vs new specification)",
    )
    dist_mode.add_argument(
        "--mutant",
        dest="mutant",
        type=str,
        default=None,
        metavar="ID",
        help="Compare SPEC against the existing `#4` meta mutation with structured ID (e.g. M1, L1, P1)",
    )
    dist_mode.add_argument(
        "--list-mutants",
        dest="list_mutants",
        action="store_true",
        help="List existing `#4` meta mutations of SPEC with IDs, kinds, locations, and transition-change flags",
    )
    p_dist.add_argument("--depth", type=int, default=8, help="Maximum input-sequence length (horizon) to search (default 8)")
    p_dist.add_argument("--max-states", dest="max_states", type=int, default=50_000,
                        help="Maximum visited product states during BFS (default 50000)")
    p_dist.add_argument(
        "--env",
        dest="allow_env",
        type=str,
        default=None,
        metavar="ACTIONS",
        help="In model-only mode (without --cmd), comma-separated env-role actions to treat as drivable, or 'all'",
    )
    p_dist.add_argument(
        "--cmd",
        dest="impl_cmd",
        type=str,
        default=None,
        metavar="CMD",
        help="Replay the generated sequence against an implementation command over xiryu-stdio/v1",
    )
    p_dist.add_argument("--timeout", type=float, default=10.0,
                        help="Seconds to wait for each stdio answer and for clean exit after stdin closes (default 10)")
    p_dist.add_argument("--no-check-init", action="store_true",
                        help="Do not require the reset state to satisfy `init` in conformance semantics (`assume` still checked)")
    p_dist.add_argument("--trace-out", dest="trace_out", type=str, default=None, metavar="PATH",
                        help="With --cmd, write the measured replay trace as JSONL compatible with `trace refine --jsonl`")
    p_dist.add_argument("--json-out", dest="json_out", type=str, default=None, metavar="PATH",
                        help="Write the JSON report (`xiryu-distinguish/v1`) to PATH, or '-' for stdout-only JSON")
    p_dist.add_argument("--json", dest="json_compact", action="store_true",
                        help="Print the `xiryu-distinguish/v1` report as one compact single-line JSON on stdout")

    import guard

    p_guard = sub.add_parser(
        "guard",
        help="Extract + default policy + check in one command from a data-only pack (exit 0/1/2/3/4)",
    )
    guard.add_arguments(p_guard)

    # `guard --json-out PATH` with a command line argparse refuses: replace PATH with an error document, so that a
    # report of an earlier run is not left there (docs/guard.en.md). `check --json-out PATH`: remove a `check` report
    # at PATH, as `xiryu-check/v1` / `xiryu-domain-check/v1` have no run-level error document (docs/agent-output.en.md).
    # Other commands are not affected.
    parse_errors: list[str] = []

    def _recording(orig):
        def error(message):
            parse_errors.append(message)
            orig(message)

        return error

    parser.error = _recording(parser.error)
    p_guard.error = _recording(p_guard.error)
    p_check.error = _recording(p_check.error)
    try:
        args, rest = parser.parse_known_args(_normalize_auto_steps(sys.argv[1:]))
        if rest and (args.cmd == "check" or (args.cmd == "domain" and args.domain_cmd == "verify")):
            # argparse stops nargs="+" at the first option. Only specs can follow
            # that positional. Keep unknown options as errors up to the first --.
            end = rest.index("--") if "--" in rest else len(rest)
            if not any(s.startswith("-") and s != "-" for s in rest[:end]):
                args.specs.extend(map(Path, rest[:end] + rest[end + 1:]))
                rest = []
        if rest:
            parser.error("unrecognized arguments: " + " ".join(rest))
    except SystemExit as e:
        if e.code == 2 and parse_errors:
            guard.write_argv_error_document(sys.argv[1:], parse_errors[-1])
            _remove_stale_check_json_out(sys.argv[1:])
        raise
    _install_sigint_handler()
    try:
        _dispatch(args)
    except domain_engine._TerminationSignal as e:
        _discard_held_stdout()
        domain_engine._cleanup_active_children()
        print(f"[xiryu] ERROR: terminated by signal {e.signum}", file=sys.stderr, flush=True)
        if sys.platform != "win32":
            signal.signal(e.signum, signal.SIG_DFL)
            os.kill(os.getpid(), e.signum)
        sys.exit(128 + e.signum)
    except KeyboardInterrupt:
        # The same one ERROR line as SIGTERM / SIGHUP (above), then end by SIGINT.
        _exit_by_sigint()
    except XrySpecError as e:
        _discard_held_stdout(e)
        print(f"[xiryu] SPEC ERROR: {_one_line(e)}", file=sys.stderr)
        sys.exit(2)
    except AnnotationError as e:
        _discard_held_stdout(e)
        print(f"[xiryu] ANNOTATION ERROR: {_one_line(e)}", file=sys.stderr)
        sys.exit(2)
    except XiryuError as e:
        _discard_held_stdout(e)
        print(f"[xiryu] ERROR: {_one_line(e)}", file=sys.stderr)
        sys.exit(2)
    except Exception as e:  # noqa: BLE001 - fail closed (Issue #137): no exception is ever exit 1
        # MemoryError / RecursionError (#136) and any internal error of `check --json`, `trace`, `conformance`,
        # `guard`, ...: no verdict, so exit 2 with one line, never Python's traceback and exit 1.
        _discard_held_stdout()
        print(_abort_line(e), file=sys.stderr, flush=True)
        sys.exit(2)


# A second SIGINT this soon after the first is taken as the same interrupt delivered twice: Ctrl-C reaches the
# whole foreground process group, so a delegated `xiryu-forge/delegate.py` gets it from the terminal and again from the native
# `xiryu` that forwards it. Raising KeyboardInterrupt again would break off the cleanup of the first one
# (observed: a left-over implementation process of `conformance --cmd`, or an internal error, exit 2).
_SIGINT_DUPLICATE_WINDOW_S = 1.0


def _install_sigint_handler() -> None:
    """SIGINT raises KeyboardInterrupt once per interrupt (duplicates within `_SIGINT_DUPLICATE_WINDOW_S` are
    dropped); a later Ctrl-C interrupts again. An ignored SIGINT (background job) or another handler is kept."""
    try:
        if signal.getsignal(signal.SIGINT) is not signal.default_int_handler:
            return
    except (ValueError, AttributeError):
        return
    import time

    last: list[float] = []

    def _on_sigint(_signum, _frame) -> None:
        now = time.monotonic()
        if last and now - last[0] < _SIGINT_DUPLICATE_WINDOW_S:
            return
        last[:] = [now]
        raise KeyboardInterrupt

    try:
        signal.signal(signal.SIGINT, _on_sigint)
    except (ValueError, OSError):
        pass


def _remove_stale_check_json_out(argv: list[str]) -> None:
    """After argparse refused a `check` command line: remove its `--json-out PATH` if PATH holds a `check` JSON
    report (it starts like the compact `xiryu-check/v1` / `xiryu-domain-check/v1` document), so that a report of an
    earlier run is not read as the result of this one. Any other file (e.g. a spec given as PATH by mistake, as in
    `check --json-out spec.xry`) and a directory are left alone. Best effort; the argparse error (exit 2) is what
    is reported."""
    import json

    import agent_output
    import guard

    path = guard.json_out_from_argv(argv, command="check")
    if path is None:
        return
    prefixes = [
        f'{{"schema":{json.dumps(schema)},'.encode()
        for schema in (agent_output.CHECK_SCHEMA, agent_output.DOMAIN_CHECK_SCHEMA)
    ]
    try:
        p = Path(path)
        if not p.is_file():
            return
        with p.open("rb") as fh:
            head = fh.read(max(map(len, prefixes)))
        if any(head.startswith(pre) for pre in prefixes):
            p.unlink()
    except OSError:
        pass


def _add_reference_budget_args(p: argparse.ArgumentParser) -> None:
    p.add_argument(
        "--reference-timeout",
        type=float,
        default=None,
        metavar="SECONDS",
        help=(
            "DSFL only: wall-clock budget for the independent reference's explicit search "
            f"(evaluate) per spec (default: {DEFAULT_REFERENCE_TIMEOUT_S:g}); over budget -> a weaker, labelled "
            "2-implementation verdict if 1-step translation validation passed and the spec is inside the "
            "gate's size envelope (otherwise INCONCLUSIVE, exit 3), no verdict (exit 2) if translation "
            "validation did not pass. The reference's "
            f"semantics() for translation validation gets max(this, {DEFAULT_REFERENCE_TIMEOUT_S:g}) seconds"
        ),
    )
    p.add_argument(
        "--reference-memory",
        type=int,
        default=None,
        metavar="MiB",
        help=(
            "DSFL only: address-space limit for each reference process (evaluate and semantics) "
            f"(default: {DEFAULT_REFERENCE_MEMORY_MB}); over budget -> as for --reference-timeout"
        ),
    )
    p.add_argument(
        "--require-reference",
        action="store_true",
        help=(
            "DSFL only: never report a translation-validation-only verdict; a spec whose explicit "
            "reference (evaluate) is over budget is INCONCLUSIVE (exit 3) instead"
        ),
    )


def _reference_budget(args: argparse.Namespace) -> dict:
    timeout = args.reference_timeout if args.reference_timeout is not None else DEFAULT_REFERENCE_TIMEOUT_S
    if math.isnan(timeout) or timeout < 0:
        raise XiryuError("--reference-timeout must be a non-negative number (not NaN)")
    return {
        "require_reference": bool(getattr(args, "require_reference", False)),
        "reference_timeout": timeout,
        "reference_memory_mb": (
            args.reference_memory if args.reference_memory is not None else DEFAULT_REFERENCE_MEMORY_MB
        ),
    }


def _domain_guard(fn) -> int:
    """Run a domain-mode action and return its exit code.

    ROOT INVARIANT: in domain mode the CLI exits 0 or 1 ONLY from a printed, cross-checked
    verdict. Any exception -- or BaseException such as SystemExit / KeyboardInterrupt raised by
    untrusted domain code -- becomes a one-line message and exit 2 (never a traceback, never
    the untrusted code's own exit status).
    """
    try:
        return fn()
    except domain_engine._TerminationSignal:
        raise
    except XrySpecError as e:
        _discard_held_stdout(e)
        print(f"[xiryu] SPEC ERROR: {_one_line(e)}", file=sys.stderr)
        return 2
    except XiryuError as e:
        _discard_held_stdout(e)
        print(f"[xiryu] ERROR: {_one_line(e)}", file=sys.stderr)
        return 2
    except BaseException as e:
        _discard_held_stdout()
        msg = _one_line(e)
        print(
            f"[xiryu] ERROR: domain verification aborted ({type(e).__name__}"
            + (f": {msg}" if msg else "")
            + "); no verdict",
            file=sys.stderr,
        )
        return 2


def _check_domain_specs(args: argparse.Namespace, specs: list, multi: bool) -> int:
    verbose = bool(getattr(args, "verbose", False))
    use_cache = not bool(getattr(args, "no_cache", False))
    full_trace = bool(getattr(args, "full_trace", False))
    json_out = getattr(args, "json_out", None)
    to_stdout = bool(getattr(args, "json", False)) or json_out == "-"
    file_out = json_out if json_out not in (None, "-") else None
    if file_out is not None:
        # An unwritable PATH fails before anything is checked or printed (Issue #75).
        import agent_output

        agent_output.check_json_out_writable(file_out)
    if to_stdout:
        # `--json`: stdout carries only the JSON document; gate and progress lines go to stderr.
        import contextlib

        with contextlib.redirect_stdout(sys.stderr):
            items = _verify_domain_items(args, specs, verbose=verbose, use_cache=use_cache)
        return _domain_json_report(args, items, to_stdout=True, file_out=file_out)
    items = _verify_domain_items(args, specs, verbose=verbose, use_cache=use_cache)
    code = _print_domain_items(items, multi=multi, verbose=verbose, full_trace=full_trace)
    if file_out is not None:
        # `--json-out PATH`: the human output is kept; the JSON is written to PATH as well.
        _domain_json_report(args, items, to_stdout=False, file_out=file_out)
    return code


def _verify_domain_items(args: argparse.Namespace, specs: list, *, verbose: bool, use_cache: bool) -> list:
    decl_schema = declarative_domain.is_declarative_domain(args.domain)
    if decl_schema is not None:
        if getattr(args, "reference_memory", None) is not None:
            print(
                "[domain] Note: --reference-memory is ignored for in-process declarative explicit search",
                file=sys.stderr,
            )
        if getattr(args, "no_cache", False):
            print(
                "[domain] Note: --no-cache has no effect on declarative (.toml) domains",
                file=sys.stderr,
            )
        budget = _reference_budget(args)
        return declarative_domain.verify_declarative_specs(
            decl_schema,
            specs,
            emit_xry=args.emit_xry,
            auto_steps=args.auto_steps,
            verbose=verbose,
            require_reference=budget["require_reference"],
            reference_timeout=budget["reference_timeout"],
        )
    return verify_domain_specs(
        args.domain,
        specs,
        emit_xry=args.emit_xry,
        auto_steps=args.auto_steps,
        verbose=verbose,
        use_cache=use_cache,
        **_reference_budget(args),
    )


def _print_domain_items(items: list, *, multi: bool, verbose: bool, full_trace: bool) -> int:
    err_stream = sys.stdout if multi else sys.stderr
    worst = 0
    summary: list[tuple[str, str, int]] = []
    for spec_path, res, err in items:
        if multi:
            _commit_stdout_unit()  # the previous spec's outcome is final
        safe_path = domain_tv.printable(str(spec_path))
        if multi:
            print(f"=== {safe_path} ===")
        if isinstance(err, XrySpecError):
            print(f"[xiryu] SPEC ERROR: {_one_line(err)}", file=err_stream)
            status_label, code = "SPEC ERROR", 2
        elif err is not None:
            # XiryuError (incl. DOMAIN MISMATCH) or anything else: never a verdict
            print(f"[xiryu] ERROR: {_one_line(err)}", file=err_stream)
            status_label = "DOMAIN MISMATCH" if isinstance(err, DomainMismatchError) else "ERROR"
            code = 2
        elif res is None:
            print("[xiryu] ERROR: no result", file=err_stream)
            status_label, code = "ERROR", 2
        else:
            try:
                code = print_domain_check_result(res, verbose=verbose, full_trace=full_trace)
                status_label = res.status
            except XiryuError as e:
                if not multi:
                    raise
                # Formatting this spec's result failed (it printed nothing): an ERROR of this spec, as in `check`.
                _abort_stdout_unit()
                print(f"[xiryu] ERROR: {_one_line(e)}", file=err_stream)
                status_label, code = "ERROR", 2
        # Multi-spec: numeric maximum, as for plain `check` (so 3/4 can mask a 2). Exit 0 only if
        # every spec is VERIFIED; 1 only if every spec is VERIFIED or VIOLATION.
        worst = max(worst, code)
        summary.append((safe_path, status_label, code))
    if multi:
        for safe_path, status_label, code in summary:
            print(f"[xiryu] Summary: exit {code} {status_label}: {safe_path}")
    return worst


def _domain_json_report(args: argparse.Namespace, items: list, *, to_stdout: bool, file_out: str | None) -> int:
    """Compact `xiryu-domain-check/v1` JSON for `check --domain --json` / `--json-out` (Issue #36).

    Every spec becomes one record (errors included). With `--json` and a single spec that failed,
    the one-line stderr error of the plain CLI is kept (exit 2)."""
    import agent_output

    full_trace = bool(getattr(args, "full_trace", False))
    verbose = bool(getattr(args, "verbose", False))
    records: list[dict] = []
    errors: list[str] = []
    for spec_path, res, err in items:
        label = domain_tv.printable(str(spec_path))
        line: str | None = None
        if isinstance(err, XrySpecError):
            rec = agent_output.domain_error_record(label, "SPEC ERROR", _one_line(err))
            line = f"[xiryu] SPEC ERROR: {_one_line(err)}"
        elif err is not None:
            status = "DOMAIN MISMATCH" if isinstance(err, DomainMismatchError) else "ERROR"
            rec = agent_output.domain_error_record(label, status, _one_line(err))
            line = f"[xiryu] ERROR: {_one_line(err)}"
        elif res is None:
            rec = agent_output.domain_error_record(label, "ERROR", "no result")
            line = "[xiryu] ERROR: no result"
        else:
            try:
                rec = agent_output.domain_result_record(label, res, full=full_trace, verbose=verbose)
            except agent_output.DiffError as e:
                rec = agent_output.domain_error_record(label, "ERROR", _one_line(e))
                line = f"[xiryu] ERROR: {_one_line(e)}"
        if line is not None:
            errors.append(line)
        records.append(rec)
    doc = agent_output.domain_check_document(domain_tv.printable(str(args.domain)), records)
    agent_output.write_json_outputs(doc, to_stdout=to_stdout, file_out=file_out)
    if to_stdout and len(items) == 1 and errors:
        print(errors[0], file=sys.stderr)
    return doc["exit_code"]


def _one_line(e: BaseException) -> str:
    return domain_tv.printable(" ".join(str(e).split()))


def _dispatch(args: argparse.Namespace) -> None:
    if args.cmd == "check":
        if args.emit_xry is not None:
            if not args.domain:
                raise XiryuError("--emit-xry requires --domain")
            if len(args.specs) > 1:
                raise XiryuError("--emit-xry can only be used with a single spec")
        if not args.domain and (
            args.reference_timeout is not None
            or args.reference_memory is not None
            or args.require_reference
            or args.verbose
            or args.no_cache
        ):
            raise XiryuError(
                "--reference-timeout / --reference-memory / --require-reference / --no-cache / --verbose require --domain"
            )
        if args.evidence:
            if not (args.json or args.json_out is not None):
                raise XiryuError("--evidence requires --json or --json-out")
            raise XiryuError(
                "--evidence is only supported by native `xiryu check` for core .xry and declarative .toml DSFLs"
            )
        if args.proof_bundle is not None or args.recheck_bundle or args.manifest_sha256 is not None or args.kernel is not None:
            raise XiryuError(
                "--proof-bundle / --recheck-bundle are only supported by the native `xiryu` binary"
            )
        if args.domain:
            sys.exit(_domain_guard(lambda: _check_domain_specs(args, args.specs, multi=len(args.specs) > 1)))
        if args.json or args.json_out is not None:
            import agent_output

            sys.exit(
                agent_output.run_check_cli(
                    args.specs,
                    auto_steps=args.auto_steps,
                    full_trace=bool(args.full_trace),
                    json_stdout=bool(args.json),
                    json_out=args.json_out,
                    one_line=_one_line,
                )
            )
        if len(args.specs) == 1:
            sys.exit(
                print_check_result(run_pipeline(args.specs[0], auto_steps=args.auto_steps), full_trace=args.full_trace)
            )
        worst = 0
        summary: list[tuple[str, str, int]] = []
        for spec_path in args.specs:
            _commit_stdout_unit()  # the previous spec's outcome is final
            safe_path = domain_tv.printable(str(spec_path))
            print(f"=== {safe_path} ===")
            try:
                res = run_pipeline(spec_path, auto_steps=args.auto_steps)
                code = print_check_result(res, full_trace=args.full_trace)
                status_label = res.status
            except XrySpecError as e:
                _abort_stdout_unit()  # this spec has no verdict: nothing it printed stays
                print(f"[xiryu] SPEC ERROR: {_one_line(e)}", file=sys.stdout)
                status_label, code = "SPEC ERROR", 2
            except XiryuError as e:
                _abort_stdout_unit()
                print(f"[xiryu] ERROR: {_one_line(e)}", file=sys.stdout)
                status_label, code = "ERROR", 2
            worst = max(worst, code)
            summary.append((safe_path, status_label, code))
        for safe_path, status_label, code in summary:
            print(f"[xiryu] Summary: exit {code} {status_label}: {safe_path}")
        sys.exit(worst)

    elif args.cmd == "guard":
        import guard

        sys.exit(_domain_guard(lambda: guard.run_guard_cli(args, version=VERSION)))

    elif args.cmd == "trace":
        if args.trace_cmd == "check":
            # Native since Issue #137 P4b: the `xiryu` binary runs `trace check` itself (also as `trace -- check`)
            # and hands xiryu-forge/delegate.py only the `trace` lines argparse rejects or answers with help, so the parser above
            # keeps its usage text and this branch is reached only by running `python3 xiryu-forge/delegate.py trace check`.
            raise XiryuError("`trace check` runs in the native xiryu binary (xiryu-forge-rs); xiryu-forge/delegate.py no longer runs it")
        elif args.trace_cmd == "refine":
            import trace_refine

            sys.exit(
                trace_refine.run_trace_refine_cli(
                    args.spec,
                    args.obs,
                    list(args.traces),
                    jsonl=bool(args.jsonl),
                    json_out=args.json_out,
                    check_init=not bool(args.no_check_init),
                    require_action_coverage=bool(args.require_action_coverage),
                    domain=args.domain,
                    certificate_dir=args.emit_certificate,
                    strict_obs=bool(args.strict_obs),
                    check_properties=bool(args.check_properties),
                    json_compact=bool(args.json_compact),
                    concurrent=bool(args.concurrent),
                )
            )
        elif args.trace_cmd == "attest":
            import source_attest

            sys.exit(
                source_attest.run_trace_attest_cli(
                    args.spec,
                    args.obs,
                    list(args.traces),
                    list(args.lcov),
                    src_root=args.src_root,
                    path_maps=list(args.path_map or []),
                    jsonl=bool(args.jsonl),
                    check_init=not bool(args.no_check_init),
                    json_out=args.json_out,
                    json_compact=bool(args.json_compact),
                )
            )
        else:
            _unhandled_command(f"trace {args.trace_cmd}")

    elif args.cmd == "test":
        import runpy

        scripts = Path(__file__).resolve().parents[1] / "scripts"
        script = scripts / f"dsfl_{args.tool}.py"
        if not script.is_file():
            raise XiryuError(f"test {args.tool} requires a checkout with scripts/{script.name}")
        original = sys.argv
        sys.path.insert(0, str(scripts))
        try:
            sys.argv = [str(script), *args.tool_args]
            runpy.run_path(str(script), run_name="__main__")
        finally:
            sys.argv = original
            sys.path.remove(str(scripts))
    elif args.cmd == "conformance":
        import conformance

        sys.exit(
            conformance.run_conformance_cli(
                args.spec,
                args.obs,
                cmd=args.impl_cmd,
                export_contracts_to=args.export_contracts,
                plan_path=args.plan, version=VERSION, check_properties=args.check_properties,
                pbt_dir=args.pbt, shrink_budget=args.shrink_budget,
                pbt_strategy=args.pbt_strategy, mutation_action=args.mutation_action,
                reference_cmd=args.reference_cmd,
                domain=args.domain,
                episodes=args.episodes,
                depth=args.depth,
                seed=args.seed,
                timeout=args.timeout,
                parallel_rate=args.parallel_rate,
                require_enabled=args.require_enabled,
                check_init=not bool(args.no_check_init),
                require_action_coverage=bool(args.require_action_coverage),
                json_out=args.json_out,
                json_compact=bool(args.json_compact),
            )
        )

    elif args.cmd == "distinguish":
        import distinguish

        sys.exit(
            distinguish.run_distinguish_cli(
                args.spec,
                args.obs,
                compare_arg=args.compare,
                mutant_id=args.mutant,
                list_mutants=bool(args.list_mutants),
                domain=args.domain,
                depth=args.depth,
                max_states=args.max_states,
                allow_env=args.allow_env,
                cmd=args.impl_cmd,
                timeout=args.timeout,
                check_init=not bool(args.no_check_init),
                trace_out=args.trace_out,
                json_out=args.json_out,
                json_compact=bool(args.json_compact),
            )
        )

    elif args.cmd == "domain":
        if args.domain_cmd == "list":
            rows = list_domains()
            tmpls = declarative_domain.list_declarative_templates()
            if not rows and not tmpls:
                print("(no domains found)")
            else:
                for dname, st, reason in rows:
                    print(f"{dname}: {st} ({reason})")
                for tname, tpath in tmpls:
                    print(f"{tname}: READY (built-in declarative template: {tpath.name})")
            sys.exit(0)
        elif args.domain_cmd == "check":
            if declarative_domain.is_declarative_domain(args.name) is not None:
                # The declarative gate is native only (Issue #137 P2b); the native binary never hands it here.
                raise XiryuError(
                    f"the acceptance gate of declarative DSFL {domain_tv.printable(args.name)!r} runs in the native "
                    "`xiryu` binary (`xiryu domain check`), not in xiryu-forge/delegate.py"
                )
            if args.case is not None:
                if ":" not in args.case:
                    raise XiryuError("--case must have the form SEED:INDEX")
                s_str, i_str = args.case.split(":", 1)
                try:
                    c_seed, c_idx = int(s_str), int(i_str)
                except ValueError as e:
                    raise XiryuError(f"invalid --case {args.case!r}: expected SEED:INDEX integers") from e
                sys.exit(_domain_guard(lambda: 0 if check_domain_case(args.name, c_seed, c_idx) else 1))

            def _gate() -> int:
                passed, _ = run_domain_gate(
                    args.name,
                    count=args.count,
                    seed=args.seed,
                    fresh_seed=args.fresh_seed,
                    fresh_count=args.fresh_count,
                    workers=args.workers,
                )
                return 0 if passed else 1

            sys.exit(_domain_guard(_gate))
        elif args.domain_cmd == "verify":
            if args.emit_xry is not None and len(args.specs) > 1:
                raise XiryuError("--emit-xry can only be used with a single spec")
            args.domain = args.name
            sys.exit(_domain_guard(lambda: _check_domain_specs(args, args.specs, multi=len(args.specs) > 1)))
        else:
            _unhandled_command(f"domain {args.domain_cmd}")

    else:
        _unhandled_command(args.cmd)


def _unhandled_command(cmd) -> NoReturn:
    """A subcommand that argparse accepted but `_dispatch` has no branch for (e.g. a new subparser whose `dest`
    overwrote `cmd`, Issue #64). Fail closed: exit 2 through `main()`'s `[xiryu] ERROR:` line, never a silent 0."""
    raise XiryuError(f"internal error: no handler for command {domain_tv.printable(str(cmd))!r}; no verdict")


if __name__ == "__main__":
    main()
