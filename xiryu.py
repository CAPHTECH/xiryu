#!/usr/bin/env python3
import os
import signal
import sys

# xiryu-forge reads TOML with the standard-library `tomllib` (Python 3.11+). Fail with a clear message
# (exit 2) instead of a ModuleNotFoundError traceback on an older interpreter.
if sys.version_info < (3, 11):
    sys.stderr.write(
        f"[xiryu] ERROR: xiryu.py needs Python 3.11+ (found Python {sys.version.split()[0]})\n"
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


if __name__ == "__main__":  # the CLI only: a module importing xiryu.py keeps its own hook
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

VERSION = "0.3.5"

sys.path.insert(0, str(Path(__file__).resolve().parent / "xiryu-forge"))

from annotation_reader import AnnotationError
from bmc_compiler import XrySpecError
import config_extract
import declarative_domain
import declarative_meta
import domain_engine
import domain_tv
import sql_extract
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
from domain_forge import forge_domain
from forge import forge_from_requirements
from mutator import run_meta_verification
from runner import XiryuError, _read_input, print_check_result, run_pipeline, run_tt_proof, split_llm_cmd

# Exit codes (README "Results and exit codes"):
#   check/forge: VERIFIED 0, VIOLATION 1, SPEC ERROR / ERROR 2, INCONCLUSIVE / VACUOUS 3, REJECTED 4
#   check --domain additionally: DOMAIN MISMATCH (1-step translation validation failed, or translator
#                pipeline vs independent reference disagree) 2; reference over its budget -> the
#                verdict only if translation validation passed (Result line suffixed "(2-implementation
#                agreement; explicit reference skipped)", `[xiryu] Assurance: translator+semantics`),
#                INCONCLUSIVE 3 under --require-reference or outside the gate's size envelope,
#                otherwise no verdict (ERROR 2). Every cross-checked domain result has an `[xiryu] Assurance:`
#                line; a kernel REJECTED (4) is passed through without one (domain_engine.print_domain_check_result).
#   meta:        0 every mutant caught (with --domain: base VERIFIED, at least one check executed and no
#                SURVIVED without # meta:allow-redundant),
#                1 otherwise (base VIOLATION, WARN/UNDECIDED in .xry mode, any SURVIVED without
#                # meta:allow-redundant under --domain even without --strict, or under --domain --strict
#                any DEAD STATE/ACTION, VACUOUS, or INCONCLUSIVE),
#                2 errors (SPEC ERROR, ERROR, DOMAIN MISMATCH, Python domain given to meta --domain),
#                3 base VACUOUS/INCONCLUSIVE under meta --domain, 4 base REJECTED under meta --domain
#   prove:       VERIFIED 0, REJECTED 1 (the proof term does not type-check), ERROR 2
#                (including xiryu-tt killed by a signal or exiting with another code)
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
_AUTO_STEPS_COMMANDS = (("check",), ("meta",), ("domain", "verify"))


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
    """`--auto-steps [MAX]` (check / meta / domain verify) reads the next token as MAX only if it is an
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
        tail = self._partial + "".join(self._held or ())
        self._partial, self._held = "", None
        if tail:
            self._real.write(tail)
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
# tests/test_error_contract.py (VerdictLineFamiliesTest) reads every string literal of xiryu.py and xiryu-forge/ that
# starts with a `[tag]` and requires it to be exactly one of: a verdict (`_VERDICT_LINE`), a non-verdict
# (`NON_VERDICT_PREFIXES`), or a line whose text after the tag is computed (`DYNAMIC_LINE_SITES`, counted per file),
# so a new verdict line cannot be added without being classified here.
# structure / trace / conformance / guard / xiryu-tt compose their whole report before printing it, so every line
# of theirs is part of the verdict block (`_REPORT_TAGS`). meta streams: `[meta] Base spec:` comes first, and
# every per-mutant classification after it.
_REPORT_TAGS = ("structure", "trace", "conformance", "guard", "xiryu-tt")
VERDICT_LINES = (
    (r"\[[A-Za-z][\w-]*\] (Result|Summary):", "[xiryu] Result: VIOLATION",
     "runner.print_check_result, domain_engine.print_domain_check_result, the multi-spec summaries, all reports"),
    (r"\[(" + "|".join(_REPORT_TAGS) + r")\] ", "[structure] monotone: VIOLATION (monotone): x", "the composed reports"),
    (r"(QED|VERIFIED|REJECTED)\b", "QED [t]", "xiryu-tt detail lines (after `[xiryu-tt] Result:`)"),
    (r"\[meta\] +(Base spec:|(PASS|FAIL|WARN|UNDECIDED|REDUNDANT|STRONGER|INCONCLUSIVE|VACUOUS|ASSUME-REQUIRED)\b)",
     "[meta]   STRONGER (allowed): 'x'", "mutator / declarative_meta per-mutant lines"),
    (r"\[domain\] Case (MATCH|MISMATCH):", "[domain] Case MATCH: approval_flow seed=1 index=0 oracle=VERIFIED "
     "pipeline=VERIFIED", "domain_engine.check_domain_case"),
    (r"\[domain\] CASE MISMATCH\b", "[domain] CASE MISMATCH seed=1 index=0: ORACLE ERROR: x",
     "domain_engine.check_domain_case"),
    (r"\[domain\] (Live )?[Gg]ate PASSED:", "[domain] Gate PASSED: approval_flow (fixed_seed=0 n=1)",
     "domain_engine.run_gate (`Live gate` goes to stderr)"),
    (r"\[domain\] Declarative gate (PASSED|FAILED):", "[domain] Declarative gate FAILED: wf (1 failure(s))",
     "declarative_gate.check_declarative_domain"),
    (r"\[domain\] +FAIL\b", "[domain] FAIL [verdict_mismatch] (approval_flow): x",
     "domain_engine._fail_gate, declarative_gate (per example: `[domain]   FAIL: ...`)"),
    (r"REFINES$|REFINEMENT VIOLATION\b", "REFINEMENT VIOLATION: Init", "refine.run"),
    (r"\{", '{"schema":"xiryu-check/v1"}', "every --json document"),
)
# `[tag]` lines that are not verdicts: errors (never a verdict; in a multi-spec run, that spec's outcome), lines
# printed only after a verdict line of their block, progress and notes.
NON_VERDICT_PREFIXES = (
    "[xiryu] ERROR", "[xiryu] SPEC ERROR", "[xiryu] ANNOTATION ERROR", "[xiryu] WARNING", "[xiryu] steps=",
    "[xiryu] Detail:", "[xiryu] Assurance:", "[xiryu] Scope:",
    "[domain] Detail:", "[domain] Examples:", "[domain] Generated verdicts", "[domain] semantics() vs evaluate()",
    "[domain] Size coverage:", "[domain] Size envelope", "[domain] Position mutants", "[domain] Corpus sufficiency:",
    "[domain] Gate cache", "[domain] Checking declarative", "[domain]   example ", "[domain] Note:",
    "[meta] Domain:", "[meta] Reachability", "[meta] Liveness support:", "[meta] Property strengthening:",
    "[meta] Traceability", "[meta] (no ", "[meta]   (no ",
    "[forge] ", "[domain-init] ", "[domain-forge] ", "[domain-extract] ", "[domain-sql-extract] ", "[extract] WARNING",
)
# Literals whose text after the tag is computed (`f"[meta]   {tag} (...)"`), per file. Each is printed only after
# the family's first verdict line (meta: `Base spec`; trace / guard: inside the composed report). A new one changes
# the count, and the test asks for it to be classified.
DYNAMIC_LINE_SITES = {"declarative_meta.py": 12, "mutator.py": 2, "source_attest.py": 5, "trace_concurrent.py": 2,
                      "trace_refine.py": 2, "guard.py": 1}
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
    _add_reference_budget_args(p_check)

    p_meta = sub.add_parser(
        "meta",
        help="Run mutation meta-verification on a .xry spec (or a .dsl spec with --domain)",
    )
    p_meta.add_argument("spec", type=Path)
    p_meta.add_argument(
        "--domain",
        type=str,
        default=None,
        metavar="NAME",
        help="Run domain-level reachability & mutation testing against a declarative .toml DSFL",
    )
    p_meta.add_argument(
        "--depth",
        type=int,
        default=None,
        metavar="N",
        help="Escalate depth/steps up to N when an `induction` (or `ltl_complete` with --domain) mutant returns INCONCLUSIVE",
    )
    p_meta.add_argument(
        "--auto-steps",
        nargs="?",
        const=AUTO_STEPS_DEFAULT_MAX,
        type=int,
        default=None,
        metavar="MAX",
        help="With --domain, automatically increase `steps` up to MAX (default: 32) on INCONCLUSIVE in `ltl_complete`/`induction`",
    )
    p_meta.add_argument(
        "--jobs",
        type=int,
        default=None,
        metavar="N",
        help="With --domain, parallel worker threads for mutant verification",
    )
    p_meta.add_argument(
        "--strict",
        action="store_true",
        help="With --domain, exit 1 on any DEAD STATE/ACTION, SURVIVED (unless # meta:allow-redundant), VACUOUS, or INCONCLUSIVE",
    )
    p_meta.add_argument(
        "--verify-mutants-tv",
        action="store_true",
        help="With --domain, enforce full 1-step DRAT translation validation on every mutant as well as base",
    )
    p_meta.add_argument(
        "--no-reachability",
        action="store_true",
        help="With --domain, skip the pre-mutation reachability sanity pass",
    )
    p_meta.add_argument(
        "--check-properties",
        "--strengthen-properties",
        dest="check_properties",
        action="store_true",
        help="Check property non-triviality via property strengthening and antecedent reachability",
    )
    p_meta.add_argument(
        "--traceability",
        action="store_true",
        help="Print bidirectional Constraint <-> Requirement traceability tables",
    )
    p_meta.add_argument(
        "--json-out",
        "--traceability-json",
        dest="json_out",
        type=Path,
        default=None,
        metavar="PATH",
        help="Write structured meta & traceability JSON report to PATH",
    )
    p_meta.add_argument(
        "--check-liveness-support",
        action="store_true",
        help="In LTL modes, verify actions/transitions actively support liveness by disabling each guard",
    )
    p_meta.add_argument(
        "--check-reachability",
        action="store_true",
        help="Run DRAT-certified bounded action reachability check in raw .xry mode (default in --domain mode)",
    )

    p_forge = sub.add_parser("forge", help="Generate .xry from requirements.md and verify")
    p_forge.add_argument("requirements", type=Path)
    p_forge.add_argument("-o", "--out", type=Path, default=Path("generated.xry"))
    p_forge.add_argument(
        "--llm-cmd",
        type=str,
        default="claude -p",
        help="CLI command accepting prompt via stdin (default: 'claude -p')",
    )

    p_prove = sub.add_parser("prove", help="Check a dependent-type theorem proof (.xrytt) via xiryu-tt")
    p_prove.add_argument("proof", nargs="?", type=Path, default=None)
    prove_grp = p_prove.add_mutually_exclusive_group()
    prove_grp.add_argument(
        "--equiv",
        nargs=2,
        metavar=("LHS_EXPR", "RHS_EXPR"),
        default=None,
        help="Synthesize and verify a dependent-type proof for LHS_EXPR <-> RHS_EXPR via xiryu-tt",
    )
    prove_grp.add_argument(
        "--implies",
        nargs=2,
        metavar=("LHS_EXPR", "RHS_EXPR"),
        default=None,
        help="Synthesize and verify a dependent-type proof for LHS_EXPR -> RHS_EXPR via xiryu-tt",
    )
    p_prove.add_argument(
        "--domain",
        type=str,
        default=None,
        metavar="DOMAIN_OR_TOML",
        help="With --equiv / --implies, expand declarative .toml DSFL [exprs.*] and [properties.*] macros",
    )
    p_prove.add_argument(
        "--name",
        type=str,
        default=None,
        metavar="THEOREM_NAME",
        help="With --equiv / --implies, theorem name for the synthesized .xrytt definition",
    )
    p_prove.add_argument(
        "--nat-var",
        action="append",
        dest="nat_vars",
        default=None,
        metavar="NAME=LO..HI",
        help="With --equiv / --implies, declare a bounded Nat variable NAME in LO..HI (repeatable, 0 <= LO <= HI <= 16)",
    )
    p_prove.add_argument(
        "-o",
        "--out",
        dest="out",
        type=Path,
        default=None,
        metavar="OUT.xrytt",
        help="With --equiv / --implies, write verified standalone .xrytt file to OUT.xrytt",
    )

    p_refine = sub.add_parser("refine", help="Check stuttering safety, enabledness, and liveness refinement between .xry or declarative .dsl specs")
    p_refine.add_argument(
        "--domain",
        type=str,
        default=None,
        metavar="DOMAIN_OR_TOML",
        help="Declarative .toml DSFL for both <design> and <requirement>",
    )
    p_refine.add_argument(
        "--design-domain",
        type=str,
        default=None,
        metavar="DOMAIN_OR_TOML",
        help="Declarative .toml DSFL for <design> (overrides --domain)",
    )
    p_refine.add_argument(
        "--req-domain",
        type=str,
        default=None,
        metavar="DOMAIN_OR_TOML",
        help="Declarative .toml DSFL for <requirement> (overrides --domain)",
    )
    p_refine.add_argument(
        "--check-deadlock-free",
        "--check-enabledness",
        dest="check_deadlock_free",
        action="store_true",
        help="Verify every legal non-terminal design state has a valid successor (DRAT-certified CEGAR)",
    )
    p_refine.add_argument(
        "--terminal",
        action="append",
        dest="terminals",
        default=None,
        metavar="EXPR",
        help="With --check-deadlock-free, predicate of intentional terminal design states (repeatable, disjoined)",
    )
    p_refine.add_argument(
        "--max-states",
        type=int,
        default=50000,
        metavar="N",
        help="Maximum CEGAR blocking iterations for --check-deadlock-free (default: 50000)",
    )
    p_refine.add_argument(
        "--check-liveness",
        action="store_true",
        help="Verify pullback LTL (eventually / always_eventually) liveness via ltl_complete",
    )
    p_refine.add_argument(
        "--liveness-steps",
        type=int,
        default=None,
        metavar="N",
        help="Maximum unrolling steps for --check-liveness pullback LTL check",
    )
    p_refine.add_argument("design", type=Path)
    p_refine.add_argument("requirements", type=Path)
    p_refine.add_argument("mapping", type=Path)

    p_structure = sub.add_parser(
        "structure",
        help="Audit mathematical structural properties (coverage, determinism, idempotence, commutativity, SCCs, conservation/monotonicity/symmetry)",
    )
    p_structure.add_argument("spec", type=Path)
    p_structure.add_argument(
        "--domain",
        type=str,
        default=None,
        metavar="DOMAIN_OR_TOML",
        help="Accepted Python DSFL under domains/NAME or declarative .toml DSFL for <spec>",
    )
    p_structure.add_argument(
        "--checks",
        type=str,
        default=None,
        metavar="CHECKS",
        help="Comma-separated structural checks (default: coverage,determinism,idempotence,commutativity,scc; or `none`)",
    )
    p_structure.add_argument(
        "--terminal",
        action="append",
        dest="terminals",
        default=None,
        metavar="EXPR",
        help="Terminal state predicate (repeatable, disjoined; default: false)",
    )
    p_structure.add_argument(
        "--conserve",
        action="append",
        dest="conserves",
        default=None,
        metavar="INT_EXPR",
        help="1-step inductive integer conservation obligation Phi(s') == Phi(s) (repeatable, DRAT-certified)",
    )
    p_structure.add_argument(
        "--monotone",
        action="append",
        dest="monotones",
        default=None,
        metavar="EXPR",
        help="1-step inductive monotonicity obligation (int `>=` or bool `true -> true` latch; repeatable, DRAT-certified)",
    )
    p_structure.add_argument(
        "--symmetry",
        action="append",
        dest="symmetries",
        default=None,
        metavar="V1:W1,...",
        help="1-step DRAT equivariance obligation under variable involution V1<->W1,... (repeatable)",
    )
    p_structure.add_argument(
        "--actions",
        action="append",
        dest="actions",
        default=None,
        metavar="ACT1,ACT2,...",
        help="Filter actions inspected by determinism, idempotence, and commutativity",
    )
    p_structure.add_argument(
        "--max-states",
        type=int,
        default=50000,
        metavar="N",
        help="Maximum reachable states for explicit BFS / Tarjan SCC analysis (default: 50000)",
    )
    p_structure.add_argument(
        "--strict",
        action="store_true",
        help="Exit 1 on any structural defect (coverage hole/deadlock, conflict/non-determinism, non-idempotent/non-commutative, trap SCC, or SCC truncation)",
    )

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

    p_dom_new = dom_sub.add_parser("new", help="Generate a DSFL via LLM and run the acceptance gate")
    p_dom_new.add_argument("name", type=str)
    p_dom_new.add_argument("requirements", type=Path)
    p_dom_new.add_argument("--llm-cmd", type=str, default="claude -p")
    p_dom_new.add_argument("--count", type=int, default=None)
    p_dom_new.add_argument("--seed", type=int, default=None)
    p_dom_new.add_argument("--fresh-seed", type=int, default=None)
    p_dom_new.add_argument("--fresh-count", type=int, default=None)
    p_dom_new.add_argument("--force", action="store_true")
    p_dom_new.add_argument(
        "--declarative",
        action="store_true",
        help="Generate a single pure-TOML declarative DSFL instead of Python modules",
    )
    p_dom_new.add_argument(
        "-o",
        "--out",
        type=Path,
        default=None,
        metavar="PATH",
        help="With --declarative, write schema to PATH (default: domains/NAME/domain.toml)",
    )

    p_dom_init = dom_sub.add_parser("init", help="Scaffold a starter declarative DSFL (.toml) file")
    p_dom_init.add_argument("out", type=Path, help="Output .toml schema path")
    p_dom_init.add_argument(
        "--template",
        type=str,
        default="workflow",
        choices=["workflow", "state_machine", "protocol", "db_migration"],
        help="Built-in declarative base template (default: workflow)",
    )
    p_dom_init.add_argument("--name", type=str, default=None, help="Domain identifier (default: derived from path)")
    p_dom_init.add_argument("--force", action="store_true", help="Overwrite existing file")

    p_dom_extract = dom_sub.add_parser(
        "extract",
        help="Extract Docker Compose, Kubernetes, or Terraform config into a .dsl snippet",
    )
    p_dom_extract.add_argument(
        "format",
        type=str,
        choices=list(config_extract.SUPPORTED_FORMATS),
        help="Config format (auto, compose, k8s, terraform)",
    )
    p_dom_extract.add_argument(
        "input",
        type=str,
        help="Config file path (YAML or JSON), or '-' for stdin",
    )
    p_dom_extract.add_argument(
        "-o",
        "--output",
        dest="output",
        type=Path,
        default=None,
        metavar="PATH",
        help="Write generated .dsl snippet to PATH instead of stdout",
    )
    p_dom_extract.add_argument(
        "--max-replicas",
        type=int,
        default=4,
        metavar="N",
        help="Maximum replica/count bound for emitted int ranges (default: 4, must be >= 1)",
    )
    p_dom_extract.add_argument(
        "--emit-pools",
        action="store_true",
        help="Also emit a bounded `pool` declaration summarizing extracted items",
    )
    p_dom_extract.add_argument(
        "--ignore-kind",
        action="append",
        dest="ignore_kinds",
        default=[],
        metavar="KIND",
        help="Opt in to ignoring an unmodeled Kubernetes kind (repeatable or comma-separated; refuses modeled kinds)",
    )

    p_dom_sql_extract = dom_sub.add_parser(
        "sql-extract",
        help="Extract PostgreSQL or MySQL migration scripts (+ optional releases manifest) into a .sqlm spec",
    )
    p_dom_sql_extract.add_argument(
        "inputs",
        nargs="+",
        type=str,
        metavar="input",
        help="One or more .sql migration files, directories of *.sql files, or '-' for stdin",
    )
    p_dom_sql_extract.add_argument(
        "--dialect",
        type=str,
        choices=list(sql_extract.SUPPORTED_DIALECTS),
        default=None,
        help="Target SQL engine lock/DDL dialect (postgres or mysql; default: manifest dialect or postgres)",
    )
    p_dom_sql_extract.add_argument(
        "--releases",
        type=Path,
        default=None,
        metavar="PATH",
        help="Optional TOML or JSON releases & baseline-schema manifest",
    )
    p_dom_sql_extract.add_argument(
        "--allow-rollback",
        action="store_true",
        help="Enable concurrent rollback_release (`migration allow_rollback`) in emitted .sqlm",
    )
    p_dom_sql_extract.add_argument(
        "--horizon",
        type=int,
        default=None,
        metavar="N",
        help="Bounded verification step horizon 0..32 (default: manifest horizon or auto)",
    )
    p_dom_sql_extract.add_argument(
        "--checks",
        action="append",
        dest="checks",
        default=None,
        metavar="CHECK1,CHECK2",
        help="Comma-separated safety policy subset to emit in `check ...` (default: all 5 policies)",
    )
    p_dom_sql_extract.add_argument(
        "-o",
        "--output",
        dest="output",
        type=Path,
        default=None,
        metavar="PATH",
        help="Write extracted .sqlm spec to PATH instead of stdout",
    )

    p_trace = sub.add_parser(
        "trace",
        help="Check runtime traces against a `.xry` spec (check: exit 0/1/2/5; refine: exit 0/1/2/3/5; attest: exit 0/1/2/4/5)",
    )
    trace_sub = p_trace.add_subparsers(dest="trace_cmd", required=True)
    p_trace_check = trace_sub.add_parser(
        "check",
        help="Check a runtime trace against a `.xry` spec (pure Python; exits 0 CONFORMS, 1 PROPERTY_VIOLATED, 2 SPEC ERROR/ANNOTATION ERROR/ERROR, 5 INVALID_TRACE)",
    )
    p_trace_check.add_argument("spec", type=str, metavar="SPEC", help="Path to `.xry` spec file")
    p_trace_check.add_argument("trace", type=str, metavar="TRACE", help="Path to trace file, or '-' for stdin")
    fmt_group = p_trace_check.add_mutually_exclusive_group()
    fmt_group.add_argument("--jsonl", action="store_true", help="Parse TRACE as JSON-lines instead of JSON")
    fmt_group.add_argument(
        "--from-cex",
        action="store_true",
        help="Parse TRACE as pure `.xry` `xiryu.py check` counterexample text (rejects `[xiryu] Assurance:` and non-VIOLATION blocks)",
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
            "(pure Python; dynamic conformance, not a proof; exits 0 CONFORMS, 1 REFINEMENT_VIOLATED, "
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
            "`#: src:` location to be executed in LCOV coverage (pure Python; dynamic evidence, not a proof; "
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
            "(pure Python; dynamic conformance, not a proof; exits 0 CONFORMS, 1 CONFORMANCE_VIOLATED, 2 ERROR, "
            "3 COVERAGE_INSUFFICIENT, 5 INVALID_TRACE)"
        ),
    )
    p_conf.add_argument("spec", type=str, metavar="SPEC", help="Path to the abstract `.xry` spec")
    p_conf.add_argument("obs", type=str, nargs="?", default=None, metavar="OBS",
                        help="Path to the observation projection (obs.toml); required with --cmd")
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
    p_conf.add_argument("--episodes", type=int, default=20, help="Number of reset-to-depth episodes (default 20)")
    p_conf.add_argument("--depth", type=int, default=8, help="Maximum requests per episode (default 8)")
    p_conf.add_argument("--seed", type=int, default=0, help="Seed of the deterministic action choice (default 0)")
    p_conf.add_argument("--timeout", type=float, default=10.0,
                        help="Seconds to wait for each answer and for the exit after stdin closes (default 10)")
    p_conf.add_argument("--parallel-rate", dest="parallel_rate", type=float, default=0.25,
                        help="Probability of a barrier-synchronised parallel pair per request when supported (default 0.25)")
    p_conf.add_argument("--no-check-init", action="store_true",
                        help="Do not require the reset state to satisfy `init` (`assume` is still checked)")
    p_conf.add_argument("--require-action-coverage", action="store_true",
                        help="Exit 3 (COVERAGE_INSUFFICIENT) unless every drivable action was applied at least once")
    p_conf.add_argument("--json-out", dest="json_out", type=str, default=None, metavar="PATH",
                        help="Write the JSON report (`xiryu-conformance/v1`) to PATH, or '-' for stdout-only JSON")
    p_conf.add_argument("--json", dest="json_compact", action="store_true",
                        help="Print the `xiryu-conformance/v1` report as one compact single-line JSON on stdout")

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
        args = parser.parse_args(_normalize_auto_steps(sys.argv[1:]))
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
# whole foreground process group, so a delegated `xiryu.py` gets it from the terminal and again from the native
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

    elif args.cmd == "meta":
        if not args.domain:
            bad_flags = [
                flag
                for flag, active in (
                    ("--auto-steps", args.auto_steps is not None),
                    ("--jobs", args.jobs is not None),
                    ("--strict", bool(args.strict)),
                    ("--verify-mutants-tv", bool(args.verify_mutants_tv)),
                    ("--no-reachability", bool(args.no_reachability)),
                )
                if active
            ]
            if bad_flags:
                raise XiryuError(f"{' / '.join(bad_flags)} require --domain")
            ok = run_meta_verification(
                args.spec,
                depth=args.depth,
                check_properties=bool(args.check_properties),
                traceability=bool(args.traceability),
                json_out=args.json_out,
                check_liveness_support=bool(args.check_liveness_support),
                check_reachability=bool(args.check_reachability),
            )
            sys.exit(0 if ok else 1)
        sys.exit(
            _domain_guard(
                lambda: declarative_meta.run_declarative_meta(
                    args.spec,
                    args.domain,
                    depth=args.depth,
                    auto_steps=args.auto_steps,
                    jobs=args.jobs,
                    strict=bool(args.strict),
                    verify_mutants_tv=bool(args.verify_mutants_tv),
                    no_reachability=bool(args.no_reachability),
                    check_properties=bool(args.check_properties),
                    traceability=bool(args.traceability),
                    json_out=args.json_out,
                    check_liveness_support=bool(args.check_liveness_support),
                    check_reachability=bool(args.check_reachability),
                )
            )
        )

    elif args.cmd == "forge":
        try:
            llm_cmd = split_llm_cmd(args.llm_cmd)
        except ValueError as e:
            raise XiryuError(f"--llm-cmd cannot be split into a command line ({e}): {args.llm_cmd!r}") from e
        sys.exit(forge_from_requirements(args.requirements, args.out, llm_cmd))

    elif args.cmd == "guard":
        import guard

        sys.exit(_domain_guard(lambda: guard.run_guard_cli(args, version=VERSION)))

    elif args.cmd == "trace":
        if args.trace_cmd == "check":
            import trace_check

            fmt = "jsonl" if args.jsonl else ("cex" if args.from_cex else "json")
            sys.exit(
                trace_check.run_trace_check_cli(
                    args.spec,
                    args.trace,
                    fmt=fmt,
                    json_out=args.json_out,
                    expect_violation=bool(args.expect_violation),
                    check_init=not bool(args.no_check_init),
                    json_compact=bool(args.json_compact),
                )
            )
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

    elif args.cmd == "conformance":
        import conformance

        sys.exit(
            conformance.run_conformance_cli(
                args.spec,
                args.obs,
                cmd=args.impl_cmd,
                export_contracts_to=args.export_contracts,
                episodes=args.episodes,
                depth=args.depth,
                seed=args.seed,
                timeout=args.timeout,
                parallel_rate=args.parallel_rate,
                check_init=not bool(args.no_check_init),
                require_action_coverage=bool(args.require_action_coverage),
                json_out=args.json_out,
                json_compact=bool(args.json_compact),
            )
        )

    elif args.cmd == "prove":
        bridge_kind = "equiv" if args.equiv is not None else ("implies" if args.implies is not None else None)
        if bridge_kind is not None:
            if args.proof is not None:
                raise XiryuError("cannot combine <proof.xrytt> with --equiv or --implies")
            import tt_bridge

            pair = args.equiv if bridge_kind == "equiv" else args.implies
            sys.exit(
                tt_bridge.run_prove_bridge_cli(
                    kind=bridge_kind,
                    lhs=pair[0],
                    rhs=pair[1],
                    domain=args.domain,
                    name=args.name,
                    out_path=args.out,
                    nat_vars=args.nat_vars,
                )
            )
        bad_bridge_flags = [
            flag
            for flag, active in (
                ("--domain", args.domain is not None),
                ("--name", args.name is not None),
                ("--nat-var", bool(args.nat_vars)),
                ("-o/--out", args.out is not None),
            )
            if active
        ]
        if bad_bridge_flags:
            raise XiryuError(f"{' / '.join(bad_bridge_flags)} require --equiv or --implies")
        if args.proof is None:
            raise XiryuError("prove requires <proof.xrytt> or --equiv / --implies")
        res = run_tt_proof(args.proof)
        print("\n".join([f"[xiryu-tt] Result: {res.status}", *([res.detail] if res.detail else [])]))
        sys.exit(0 if res.status == "VERIFIED" else 1)

    elif args.cmd == "refine":
        try:
            import refine

            code = refine.run(
                args.design,
                args.requirements,
                args.mapping,
                domain=args.domain,
                design_domain=args.design_domain,
                req_domain=args.req_domain,
                check_deadlock_free=bool(args.check_deadlock_free),
                terminals=args.terminals,
                max_states=args.max_states,
                check_liveness=bool(args.check_liveness),
                liveness_steps=args.liveness_steps,
            )
        except (XrySpecError, XiryuError):
            raise
        except (RecursionError, MemoryError) as e:
            raise XiryuError(f"refine: resource limit ({type(e).__name__}); no verdict") from e
        except Exception as e:
            raise XiryuError(f"refine: internal error ({type(e).__name__}): {e}; no verdict") from e
        sys.exit(code)

    elif args.cmd == "structure":
        import structure_audit

        if args.domain:
            sys.exit(_domain_guard(lambda: structure_audit.run_structure_cli(args)))
        try:
            code = structure_audit.run_structure_cli(args)
        except (XrySpecError, XiryuError):
            raise
        except (RecursionError, MemoryError) as e:
            raise XiryuError(f"structure: resource limit ({type(e).__name__}); no verdict") from e
        except Exception as e:
            raise XiryuError(f"structure: internal error ({type(e).__name__}): {e}; no verdict") from e
        sys.exit(code)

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
            decl_schema = declarative_domain.is_declarative_domain(args.name)
            if decl_schema is not None:
                if args.case is not None:
                    raise XiryuError("--case is not applicable to declarative (.toml) domains")

                def _decl_gate() -> int:
                    passed, _ = declarative_domain.run_declarative_gate(decl_schema)
                    return 0 if passed else 1

                sys.exit(_domain_guard(_decl_gate))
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
        elif args.domain_cmd == "init":
            sys.exit(
                _domain_guard(
                    lambda: declarative_domain.init_declarative_domain(
                        args.out, template=args.template, name=args.name, force=args.force
                    )
                )
            )
        elif args.domain_cmd == "extract":
            if args.max_replicas < 1:
                raise XiryuError(f"--max-replicas must be >= 1, got {args.max_replicas}")
            if args.input == "-":
                try:
                    raw_text = sys.stdin.read()
                except (OSError, UnicodeDecodeError) as e:
                    raise XiryuError(f"cannot read stdin: {e}") from e
                filename = "<stdin>"
            else:
                in_path = Path(args.input)
                raw_text = _read_input(in_path)
                filename = in_path.name
            dsl_text = config_extract.extract_config(
                raw_text,
                fmt=args.format,
                filename=filename,
                max_replicas=args.max_replicas,
                emit_pools=bool(args.emit_pools),
                ignore_kinds=args.ignore_kinds,
            )
            if args.output is not None:
                try:
                    args.output.parent.mkdir(parents=True, exist_ok=True)
                    args.output.write_text(dsl_text, encoding="utf-8")
                except OSError as e:
                    raise XiryuError(f"cannot write {args.output}: {e.strerror or e}") from e
                print(f"[domain-extract] Wrote {args.output}")
            else:
                sys.stdout.write(dsl_text)
            sys.exit(0)
        elif args.domain_cmd == "sql-extract":
            sqlm_text = sql_extract.extract_sql_migration(
                args.inputs,
                dialect=args.dialect,
                releases_path=args.releases,
                allow_rollback=bool(args.allow_rollback),
                horizon=args.horizon,
                checks=args.checks,
            )
            if args.output is not None:
                try:
                    args.output.parent.mkdir(parents=True, exist_ok=True)
                    args.output.write_text(sqlm_text, encoding="utf-8")
                except OSError as e:
                    raise XiryuError(f"cannot write {args.output}: {e.strerror or e}") from e
                print(f"[domain-sql-extract] Wrote {args.output}")
            else:
                sys.stdout.write(sqlm_text)
            sys.exit(0)
        elif args.domain_cmd == "new":
            if args.declarative:
                bad_gate_opts = [
                    opt
                    for opt, val in (
                        ("--count", args.count),
                        ("--seed", args.seed),
                        ("--fresh-seed", args.fresh_seed),
                        ("--fresh-count", args.fresh_count),
                    )
                    if val is not None
                ]
                if bad_gate_opts:
                    raise XiryuError(f"{' / '.join(bad_gate_opts)} not supported with --declarative")
                sys.exit(
                    _domain_guard(
                        lambda: declarative_domain.forge_declarative_domain(
                            args.name,
                            args.requirements,
                            args.llm_cmd,
                            out_path=args.out,
                            force=args.force,
                        )
                    )
                )
            if args.out is not None:
                raise XiryuError("--out is only supported with --declarative")
            sys.exit(
                _domain_guard(
                    lambda: forge_domain(
                        args.name,
                        args.requirements,
                        args.llm_cmd,
                        count=DEFAULT_GATE_COUNT if args.count is None else args.count,
                        seed=DEFAULT_GATE_SEED if args.seed is None else args.seed,
                        fresh_seed=args.fresh_seed,
                        fresh_count=DEFAULT_FRESH_COUNT if args.fresh_count is None else args.fresh_count,
                        force=args.force,
                    )
                )
            )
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
