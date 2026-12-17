"""Source-execution attestation (`xiryu-forge/delegate.py trace attest`): `#: src:` annotations x LCOV coverage.

Phase 2 of issue #29.  `trace refine` shows that implementation traces are explained by the actions
of a `.xry` spec, but a test harness can produce such traces from an in-memory mock without running
one line of production code.  `trace attest` closes that gap language-independently: it runs the
same refinement as `trace refine`, collects every spec action that explains a step of a conforming
trace, and requires each such action's `#: src:` locations to have been executed according to the
LCOV coverage of the run (`DA` line hits or `FN`/`FNDA` function hits > 0).  A fired action whose
production location was not executed is `UNATTESTED_SOURCE_EXECUTION`.

Locations (the `src:` grammar of `annotation_reader`, interpreted here):

* `path:LINE[:COL]`   -- the line itself (drift-prone: editing the file moves it).
* `path#@NAME`        -- the single line of `path` carrying the marker `xiryu-anchor: NAME`
                         (any comment syntax); survives edits above it.
* `path#fn:NAME`      -- the LCOV function record `NAME` of `path` (`FN`/`FNDA` or `FNL`/`FNA`).
* URLs and bare paths are listed but not checked; any other `#anchor` is an error.

Everything is fail-closed: malformed or truncated LCOV, relative LCOV paths without `--src-root`,
missing source files, missing or ambiguous anchors/functions, a line past the end of the source file
and an LCOV that is older than the source (a `DA` line past the end of the file) exit 2 with no
verdict.  The result is dynamic evidence about the observed run, never a proof.
"""
from __future__ import annotations

from dataclasses import dataclass, field
import json
import os
from pathlib import Path
import re
import sys
from typing import Any

import agent_output
import annotation_reader
import domain_tv
import runner
import trace_check
import trace_refine

SCHEMA_VERSION = "xiryu-trace-attest/v1"

STATUS_ATTESTED = "ATTESTED"
STATUS_UNATTESTED = "UNATTESTED_SOURCE_EXECUTION"

REASON_NO_FIRED_ACTION = "NO_FIRED_ACTION"
REASON_UNATTESTED_ACTION = "UNATTESTED_ACTION"
REASON_SRC_MISSING = "SRC_MISSING"            # fired action has no `#: src:` annotation
REASON_SRC_NOT_CHECKABLE = "SRC_NOT_CHECKABLE"  # only URLs / bare paths, nothing to look up in LCOV
REASON_SRC_NOT_EXECUTED = "SRC_NOT_EXECUTED"    # some checked location has no hit

RESULT_HIT = "HIT"
RESULT_NOT_EXECUTED = "NOT_EXECUTED"          # instrumented, hits == 0
RESULT_NOT_INSTRUMENTED = "NOT_INSTRUMENTED"  # file in LCOV, but no DA record for the line
RESULT_FILE_NOT_IN_LCOV = "FILE_NOT_IN_LCOV"  # the coverage run never loaded the file
RESULT_UNCHECKED = "UNCHECKED"

EXIT_CODES = {
    STATUS_ATTESTED: 0,
    "REFINEMENT_VIOLATED": 1,
    STATUS_UNATTESTED: 4,
    "INVALID_TRACE": 5,
}

MAX_LISTED_STEPS = 5
_ANCHOR_NAME = r"[A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*)*"
_ANCHOR_NAME_RE = re.compile(rf"^{_ANCHOR_NAME}$")
# Word boundaries on both sides: `notxiryu-anchor: a` and `xiryu-anchor: a-legacy` / `a.b` are not anchor `a`.
_ANCHOR_MARKER_RE = re.compile(rf"(?<![\w-])xiryu-anchor:[ \t]*({_ANCHOR_NAME})(?![\w.-])")
# Same `\d` as annotation_reader's `:line[:col]` split, so a non-ASCII digit is rejected, not read as a bare path.
_LINE_SUFFIX_RE = re.compile(r"^(.*?):(\d+)(?::\d+)?$")
_UINT_RE = re.compile(r"^[0-9]{1,19}$")  # bounded: int() of a 4300+ digit string raises ValueError
_MAX_LINE_DIGITS = 9
_WIN_DRIVE_RE = re.compile(r"^[A-Za-z]:(?=[/\\])")
# Line terminators other than `\n` / `\r\n` that some coverage tools count as line breaks (Python: a lone CR;
# JavaScript: U+2028 / U+2029). Line numbers would disagree with the coverage tool's, so refuse such sources.
_FOREIGN_LINE_BREAK_RE = re.compile("\r(?!\n)|[\u2028\u2029\x85]")


class AttestError(runner.XiryuError):
    """Fail-closed attestation input error (exit 2, no verdict)."""


# ------------------------------------------------------------------ LCOV
@dataclass
class FileCoverage:
    lines: dict[int, int] = field(default_factory=dict)       # line -> summed DA hits
    functions: dict[str, set[int]] = field(default_factory=dict)  # name -> start lines
    function_hits: dict[str, int] = field(default_factory=dict)
    has_function_records: bool = False
    referenced_lines: set[int] = field(default_factory=set)  # FN/FNL start+end, BRDA, MCDC lines (stale check)

    def merge(self, other: "FileCoverage") -> None:
        for ln, h in other.lines.items():
            self.lines[ln] = self.lines.get(ln, 0) + h
        for name, starts in other.functions.items():
            self.functions.setdefault(name, set()).update(starts)
        for name, h in other.function_hits.items():
            self.function_hits[name] = self.function_hits.get(name, 0) + h
        self.has_function_records = self.has_function_records or other.has_function_records
        self.referenced_lines |= other.referenced_lines


_LCOV_KEYS = frozenset({
    "TN", "VER", "SF", "FN", "FNDA", "FNF", "FNH", "FNL", "FNA",
    "BRDA", "BRF", "BRH", "DA", "LF", "LH", "MCDC",
})


def _uint(text: str, what: str, where: str) -> int:
    t = text.strip()
    if not _UINT_RE.match(t):
        raise AttestError(f"{where}: malformed LCOV {what} {text[:40]!r} (expected a non-negative integer of at most 19 digits)")
    return int(t)


def _pos(text: str, what: str, where: str) -> int:
    v = _uint(text, what, where)
    if v < 1:
        raise AttestError(f"{where}: LCOV {what} must be >= 1, got {v}")
    return v


def parse_lcov(text: str, name: str) -> dict[str, FileCoverage]:
    """Parse LCOV tracefile text into {SF path as written: coverage}. Fail-closed on anything malformed."""
    if text.startswith("\ufeff"):
        text = text[1:]
    out: dict[str, FileCoverage] = {}
    sf: str | None = None
    rec: FileCoverage | None = None
    counts: dict[str, int] = {}
    fn_declared: dict[str, int] = {}
    fn_pairs: set[tuple[str, int]] = set()
    fnda: dict[str, int] = {}
    fnl: dict[str, int] = {}
    fna_seen = False
    records = 0
    for ln_no, raw in enumerate(text.split("\n"), start=1):
        line = raw.strip()
        where = f"{name}:{ln_no}"
        if not line or line.startswith("#"):  # blank and `#comment` records may appear anywhere
            continue
        if line == "end_of_record":
            if sf is None or rec is None:
                raise AttestError(f"{where}: `end_of_record` outside an `SF:` record")
            n_lines = len(rec.lines)
            n_hit = sum(1 for h in rec.lines.values() if h > 0)
            if "LF" in counts and counts["LF"] != n_lines:
                raise AttestError(f"{where}: LF:{counts['LF']} but the record has {n_lines} DA line(s) ({sf})")
            if "LH" in counts and counts["LH"] != n_hit:
                raise AttestError(f"{where}: LH:{counts['LH']} but {n_hit} DA line(s) have hits ({sf})")
            if not fnl and not fna_seen:
                if "FNF" in counts and counts["FNF"] != len(fn_pairs):
                    raise AttestError(f"{where}: FNF:{counts['FNF']} but the record declares {len(fn_pairs)} function(s) ({sf})")
                unique_names = len(fn_pairs) == len(fn_declared)
                if unique_names and "FNH" in counts and counts["FNH"] != sum(1 for f in fn_declared if fnda.get(f, 0) > 0):
                    raise AttestError(f"{where}: FNH:{counts['FNH']} does not match the FNDA hits ({sf})")
            elif "FNF" in counts and "FNH" in counts and counts["FNH"] > counts["FNF"]:
                raise AttestError(f"{where}: FNH:{counts['FNH']} > FNF:{counts['FNF']} ({sf})")
            # Branch records are validated but not used for attestation (line/function hits only).
            if "BRF" in counts and "BRH" in counts and counts["BRH"] > counts["BRF"]:
                raise AttestError(f"{where}: BRH:{counts['BRH']} > BRF:{counts['BRF']} ({sf})")
            for fname, start in fn_pairs:
                rec.functions.setdefault(fname, set()).add(start)
            for fname in fn_declared:
                rec.function_hits[fname] = rec.function_hits.get(fname, 0) + fnda.get(fname, 0)
            if sf in out:
                out[sf].merge(rec)
            else:
                out[sf] = rec
            records += 1
            sf, rec = None, None
            continue
        key, sep, val = line.partition(":")
        if not sep or key not in _LCOV_KEYS:
            raise AttestError(f"{where}: unknown LCOV record {domain_tv.printable(line[:60])!r}")
        if key == "VER":  # version ID: belongs inside a section (lcov 2.x); also tolerated before one; ignored
            continue
        if key == "TN":
            if sf is not None:
                raise AttestError(f"{where}: `{key}:` inside an `SF:` record")
            continue
        if key == "SF":
            if sf is not None:
                raise AttestError(f"{where}: `SF:` before `end_of_record` of {sf!r} (truncated record)")
            path = val.strip()
            if not path or not path.isprintable():
                raise AttestError(f"{where}: empty or non-printable `SF:` path")
            sf, rec = path, FileCoverage()
            counts, fn_declared, fn_pairs, fnda, fnl, fna_seen = {}, {}, set(), {}, {}, False
            continue
        if sf is None or rec is None:
            raise AttestError(f"{where}: `{key}:` outside an `SF:` record")
        if key == "DA":
            parts = val.split(",")
            if len(parts) not in (2, 3):
                raise AttestError(f"{where}: malformed `DA:` record {val!r} (expected line,hits[,checksum])")
            ln = _pos(parts[0], "DA line", where)
            hits = _uint(parts[1], "DA hit count", where)
            rec.lines[ln] = rec.lines.get(ln, 0) + hits
        elif key == "FN":
            parts = val.split(",", 2)
            if len(parts) == 3 and _UINT_RE.match(parts[1].strip()):
                start, end, fname = _pos(parts[0], "FN line", where), _pos(parts[1], "FN end line", where), parts[2]
                if end < start:
                    raise AttestError(f"{where}: `FN:` end line {end} is before its start line {start}")
                rec.referenced_lines.add(end)
            else:
                p2 = val.split(",", 1)
                if len(p2) != 2:
                    raise AttestError(f"{where}: malformed `FN:` record {val!r} (expected line[,end],name)")
                start, fname = _pos(p2[0], "FN line", where), p2[1]
            fname = fname.strip()
            if not fname:
                raise AttestError(f"{where}: empty function name in `FN:`")
            fn_declared[fname] = start
            fn_pairs.add((fname, start))
            rec.has_function_records = True
        elif key == "FNDA":
            p2 = val.split(",", 1)
            if len(p2) != 2:
                raise AttestError(f"{where}: malformed `FNDA:` record {val!r} (expected hits,name)")
            hits = _uint(p2[0], "FNDA hit count", where)
            fname = p2[1].strip()
            if fname not in fn_declared:
                raise AttestError(f"{where}: `FNDA:` for undeclared function {fname!r} (no preceding `FN:`)")
            fnda[fname] = fnda.get(fname, 0) + hits
        elif key == "FNL":
            parts = val.split(",")
            if len(parts) not in (2, 3):
                raise AttestError(f"{where}: malformed `FNL:` record {val!r} (expected index,line[,end])")
            idx = parts[0].strip()
            _uint(idx, "FNL index", where)
            if idx in fnl:
                raise AttestError(f"{where}: duplicate `FNL:` index {idx}")
            fnl[idx] = _pos(parts[1], "FNL line", where)
            if len(parts) == 3:
                end = _pos(parts[2], "FNL end line", where)
                if end < fnl[idx]:
                    raise AttestError(f"{where}: `FNL:` end line {end} is before its start line {fnl[idx]}")
                rec.referenced_lines.add(end)
            rec.has_function_records = True
        elif key == "FNA":
            parts = val.split(",", 2)
            if len(parts) != 3:
                raise AttestError(f"{where}: malformed `FNA:` record {val!r} (expected index,hits,name)")
            idx = parts[0].strip()
            if idx not in fnl:
                raise AttestError(f"{where}: `FNA:` for undeclared index {idx!r} (no preceding `FNL:`)")
            hits = _uint(parts[1], "FNA hit count", where)
            fname = parts[2].strip()
            if not fname:
                raise AttestError(f"{where}: empty function name in `FNA:`")
            fna_seen = True
            rec.functions.setdefault(fname, set()).add(fnl[idx])
            rec.function_hits[fname] = rec.function_hits.get(fname, 0) + hits
        elif key == "BRDA":
            parts = val.split(",")
            if len(parts) < 4:
                raise AttestError(f"{where}: malformed `BRDA:` record {val!r} (expected line,block,branch,taken)")
            rec.referenced_lines.add(_pos(parts[0], "BRDA line", where))
            blk = parts[1].strip()
            _uint(blk[1:] if blk.startswith("e") else blk, "BRDA block", where)
            if not ",".join(parts[2:-1]).strip():  # lcov 2.x branch expressions may contain commas
                raise AttestError(f"{where}: empty BRDA branch id")
            taken = parts[-1].strip()
            if taken != "-":
                _uint(taken, "BRDA taken count", where)
        elif key == "MCDC":
            parts = val.split(",")
            if len(parts) < 2:
                raise AttestError(f"{where}: malformed `MCDC:` record {val!r}")
            rec.referenced_lines.add(_pos(parts[0], "MCDC line", where))
        else:  # LF LH FNF FNH BRF BRH
            if key in counts:
                raise AttestError(f"{where}: duplicate `{key}:` in one record")
            counts[key] = _uint(val, key, where)
    if sf is not None:
        raise AttestError(f"{name}: truncated LCOV: record for {sf!r} has no `end_of_record`")
    if records == 0:
        raise AttestError(f"{name}: no LCOV records (no `SF:` ... `end_of_record`); refusing to attest from empty coverage")
    return out


def parse_path_map(spec: str) -> tuple[str, str]:
    frm, sep, to = spec.partition("=")
    if not sep or not frm or not to:
        raise AttestError(f"--path-map {spec!r}: expected FROM=TO with non-empty FROM and TO")
    return frm, to


def _apply_path_map(sf: str, path_maps: list[tuple[str, str]]) -> str:
    for frm, to in path_maps:
        f = frm.rstrip("/\\")
        if not f:  # FROM is the root: map every absolute POSIX path
            if sf.startswith(("/", "\\")):
                return to.rstrip("/\\") + "/" + sf.lstrip("/\\")
            continue
        if sf == f or sf == frm:
            return to
        if sf.startswith(f + "/") or sf.startswith(f + "\\"):
            return to.rstrip("/\\") + sf[len(f):]
    return sf


def _canon(p: str) -> str:
    return os.path.normcase(os.path.realpath(p))


def merge_coverage(
    parsed: list[tuple[str, dict[str, FileCoverage]]],
    *,
    src_root: Path | None,
    path_maps: list[tuple[str, str]],
) -> dict[str, FileCoverage]:
    """Map every SF path to a canonical absolute path and sum the hits of all inputs."""
    merged: dict[str, FileCoverage] = {}
    for name, files in parsed:
        for sf, cov in files.items():
            mapped = _apply_path_map(sf, path_maps)
            if not os.path.isabs(mapped):
                if src_root is None:
                    raise AttestError(
                        f"{name}: LCOV path {sf!r} is relative; pass --src-root DIR (the directory it is relative to)"
                    )
                mapped = str(src_root / mapped)
            key = _canon(mapped)
            if key in merged:
                merged[key].merge(cov)
            else:
                fresh = FileCoverage()
                fresh.merge(cov)
                merged[key] = fresh
    return merged


# ------------------------------------------------------------------ `#: src:` locations
@dataclass(frozen=True)
class SrcLocation:
    raw: str
    kind: str  # line | anchor | function | url | path_only
    path: str | None
    line: int | None = None
    name: str | None = None

    @property
    def checked(self) -> bool:
        return self.kind in ("line", "anchor", "function")


def parse_src_entry(entry: str, action: str) -> SrcLocation:
    if "://" in entry:
        return SrcLocation(entry, "url", None)
    before, hsep, anchor = entry.partition("#")
    m = _LINE_SUFFIX_RE.match(before)
    line: int | None = None
    path = before
    if ":" in _WIN_DRIVE_RE.sub("", m.group(1) if m else before, count=1):
        # Only `:LINE` / `:LINE:COL` (and a leading Windows drive) may put a `:` in a location: anything else
        # (`a.py:21:`, `a.py:`, `a.py:x`) is a malformed location, never a silently unchecked bare path.
        raise AttestError(
            f"action `{action}`: `src: {entry}`: malformed location (use `path`, `path:LINE[:COL]`, "
            "`path#@NAME` or `path#fn:NAME`)"
        )
    if m:
        digits = m.group(2)
        if not (digits.isascii() and len(digits) <= _MAX_LINE_DIGITS):
            raise AttestError(f"action `{action}`: `src: {entry}`: line number must be ASCII digits (at most {_MAX_LINE_DIGITS})")
        path, line = m.group(1), int(digits)
    if not path:
        raise AttestError(f"action `{action}`: `src: {entry}` has an empty path")
    if hsep:
        if line is not None:
            raise AttestError(f"action `{action}`: `src: {entry}` combines `:LINE` with `#{anchor}`; use one of them")
        if anchor.startswith("@"):
            nm = anchor[1:]
            if not _ANCHOR_NAME_RE.match(nm):
                raise AttestError(f"action `{action}`: `src: {entry}`: anchor name {nm!r} must be a (dotted) identifier")
            return SrcLocation(entry, "anchor", path, name=nm)
        if anchor.startswith("fn:") and anchor[3:].strip():
            return SrcLocation(entry, "function", path, name=anchor[3:].strip())
        raise AttestError(
            f"action `{action}`: `src: {entry}`: unsupported anchor `#{anchor}` for attestation "
            "(use `path:LINE`, `path#@NAME` with a `xiryu-anchor: NAME` marker, or `path#fn:NAME`)"
        )
    if line is not None:
        if line < 1:
            raise AttestError(f"action `{action}`: `src: {entry}`: line must be >= 1")
        return SrcLocation(entry, "line", path, line=line)
    return SrcLocation(entry, "path_only", path)


class _SourceFiles:
    def __init__(self, base_dir: Path | None) -> None:
        self.base_dir = base_dir
        self._cache: dict[str, tuple[str, list[str]]] = {}

    def load(self, rel: str, ctx: str) -> tuple[str, list[str]]:
        if not os.path.isabs(rel):
            if self.base_dir is None:
                raise AttestError(f"{ctx}: relative `src:` path {rel!r} needs SPEC to be a regular file")
            p = str(self.base_dir / rel)
        else:
            p = rel
        key = _canon(p)
        if key not in self._cache:
            try:
                data = Path(p).read_bytes()
            except OSError as e:
                raise AttestError(f"{ctx}: cannot read source file {rel!r}: {e.strerror or e}") from e
            try:
                text = data.decode("utf-8")
            except UnicodeDecodeError as e:
                raise AttestError(f"{ctx}: source file {rel!r} is not UTF-8 text ({e.reason})") from e
            if text.startswith("\ufeff"):
                text = text[1:]
            bad = _FOREIGN_LINE_BREAK_RE.search(text)
            if bad:
                raise AttestError(
                    f"{ctx}: source file {rel!r} contains a line break other than LF / CRLF "
                    f"({bad.group(0)!r} at line {text.count(chr(10), 0, bad.start()) + 1}); line numbers would "
                    "disagree with the coverage tool"
                )
            lines = text.split("\n")
            if lines and lines[-1] == "":
                lines.pop()
            self._cache[key] = (key, lines)
        return self._cache[key]


def _locate(
    loc: SrcLocation,
    action: str,
    sources: _SourceFiles,
    coverage: dict[str, FileCoverage],
    stale_checked: set[str],
) -> dict[str, Any]:
    out: dict[str, Any] = {
        "src": loc.raw,
        "kind": loc.kind,
        "checked": loc.checked,
        "file": loc.path,
        "line": loc.line,
        "function": loc.name if loc.kind == "function" else None,
        "anchor": loc.name if loc.kind == "anchor" else None,
        "hits": None,
        "result": RESULT_UNCHECKED,
    }
    if not loc.checked:
        return out
    ctx = f"action `{action}`: `src: {loc.raw}`"
    key, lines = sources.load(loc.path, ctx)
    cov = coverage.get(key)
    if cov is not None and key not in stale_checked:
        # An LCOV taken from an older/longer version of the file cannot be matched by line.
        too_far = [ln for ln in cov.lines if ln > len(lines)]
        too_far += [ln for starts in cov.functions.values() for ln in starts if ln > len(lines)]
        too_far += [ln for ln in cov.referenced_lines if ln > len(lines)]
        if too_far:
            raise AttestError(
                f"{ctx}: LCOV refers to line {max(too_far)} but {loc.path!r} has {len(lines)} line(s); "
                "the coverage is stale (regenerate it from the current source)"
            )
        stale_checked.add(key)
    if loc.kind == "line":
        if loc.line > len(lines):
            raise AttestError(f"{ctx}: line {loc.line} is past the end of {loc.path!r} ({len(lines)} line(s)); line drift?")
        target = loc.line
    elif loc.kind == "anchor":
        found = [i for i, text in enumerate(lines, start=1) for m in _ANCHOR_MARKER_RE.finditer(text) if m.group(1) == loc.name]
        if not found:
            raise AttestError(f"{ctx}: no `xiryu-anchor: {loc.name}` marker in {loc.path!r}")
        if len(found) > 1:
            raise AttestError(
                f"{ctx}: `xiryu-anchor: {loc.name}` appears {len(found)} times in {loc.path!r} "
                f"(lines {', '.join(map(str, found))}); anchors must be unique per file"
            )
        target = found[0]
        out["line"] = target
    else:  # function
        if cov is None:
            out["result"] = RESULT_FILE_NOT_IN_LCOV
            return out
        if not cov.has_function_records:
            raise AttestError(f"{ctx}: the LCOV for {loc.path!r} has no function records (FN/FNL); use `#@NAME` or `:LINE`")
        starts = cov.functions.get(loc.name)
        if not starts:
            raise AttestError(f"{ctx}: no LCOV function named {loc.name!r} in {loc.path!r} (renamed?)")
        if len(starts) > 1:
            raise AttestError(
                f"{ctx}: LCOV function {loc.name!r} is ambiguous in {loc.path!r} (lines {', '.join(map(str, sorted(starts)))})"
            )
        out["line"] = next(iter(starts))
        hits = cov.function_hits.get(loc.name, 0)
        out["hits"] = hits
        out["result"] = RESULT_HIT if hits > 0 else RESULT_NOT_EXECUTED
        return out
    if cov is None:
        out["result"] = RESULT_FILE_NOT_IN_LCOV
        return out
    if target not in cov.lines:
        out["result"] = RESULT_NOT_INSTRUMENTED
        return out
    hits = cov.lines[target]
    out["hits"] = hits
    out["result"] = RESULT_HIT if hits > 0 else RESULT_NOT_EXECUTED
    return out


# ------------------------------------------------------------------ attestation
_SPECIAL_LABELS = frozenset({trace_refine.STUTTER, trace_refine.TRANS, trace_refine.REJECTED})


_REFINE_STATUSES = ("CONFORMS", "INVALID_TRACE", "REFINEMENT_VIOLATED")  # check_traces without coverage/properties


def _same(a: Any, b: Any) -> bool:
    """Equality that also requires equal types (`True` is not `1`, a tuple is not a list)."""
    if type(a) is not type(b):
        return False
    if isinstance(a, dict):
        return a.keys() == b.keys() and all(_same(a[k], b[k]) for k in a)
    if isinstance(a, list):
        return len(a) == len(b) and all(_same(x, y) for x, y in zip(a, b))
    return a == b


def _is_int(v: Any) -> bool:
    return type(v) is int  # not bool


def _diff_keys(x: Any, y: Any) -> str:
    """The keys in which two dicts differ, printable whatever the key types are."""
    if not (isinstance(x, dict) and isinstance(y, dict)):
        return "its type"
    ks = [k for k in list(x) + [k for k in y if k not in x] if not _same(x.get(k, KeyError), y.get(k, KeyError))]
    return ", ".join(sorted(repr(k) if not isinstance(k, str) else k for k in ks)) or "its key types"


def _check_refine_report(
    refine_report: Any, spec: Any, spec_text: str, obs_text: str, traces: list[tuple[str, str]], *,
    base_dir: Path | None, source_name: str | None, obs_name: str, jsonl: bool, check_init: bool,
) -> None:
    """Fail closed (exit 2, no verdict) unless the `trace refine` report is what `trace refine` produces
    for attest's own inputs and arguments.  Runs before any field is used: a missing, mistyped, empty or
    contradicting field could otherwise drop a fired action and read as ATTESTED.  `traces` is attest's
    own copy of the inputs, taken before `trace refine` ran.

    1. Shape of every field the attest summary reads: `status` is one of CONFORMS / INVALID_TRACE /
       REFINEMENT_VIOLATED; `traces` is a non-empty list of objects with `trace` (str), `status` (one of
       those), `reason_code` (str or null) and `failed_step` (int or null, not bool).
    2. For CONFORMS, without `trace refine`'s belief tracking: the input traces, re-read and split into
       partitions, name every step; each step of the report has `index` (int) = its position, `outcome`
       = the input record's, and `internal.action` = the input action converted here from its public
       name (an internal or unknown name is an error).
    3. For CONFORMS: the whole report equals, key for key with equal types (`True` is not `1`), the
       report that `trace refine` computes again from the same inputs and attest's own `check_init`
       (top-level `check_init`, `exit_code`, `coverage`, `hidden`, `premises`, ... and every trace and
       step: `observed`, `abstract`, belief sizes, explanations, failure metadata null).
    4. The explanation rule (`_check_explanation_rule`), which with 2 ties a labelled step to its
       input action even if `trace refine` computed it wrongly both times."""
    def bad(where: str, why: str) -> AttestError:
        return AttestError(f"trace attest: {where}: the trace refine report {why} (no verdict)")

    # 1. Shape.
    if not isinstance(refine_report, dict) or refine_report.get("status") not in _REFINE_STATUSES:
        st = refine_report.get("status") if isinstance(refine_report, dict) else None
        raise bad("report", f"has status {st!r}, expected one of {', '.join(_REFINE_STATUSES)}")
    results = refine_report.get("traces")
    if not isinstance(results, list) or not results:
        raise bad("report", "has no list of traces")
    for k, res in enumerate(results):
        if (not isinstance(res, dict) or not {"trace", "status", "reason_code", "failed_step"} <= set(res)
                or not isinstance(res.get("trace"), str)
                or res.get("status") not in _REFINE_STATUSES
                or not (res.get("reason_code") is None or isinstance(res.get("reason_code"), str))
                or not (res.get("failed_step") is None or _is_int(res.get("failed_step")))):
            raise bad(f"trace #{k}", "lacks `trace` / `status` / `reason_code` / `failed_step` of the right type")
    if refine_report["status"] != "CONFORMS":
        return

    # 2. Steps against the input, independent of the belief tracking.
    action_in = {spec.public_names.get(a.name, a.name): a.name for a in spec.actions}
    try:
        obs = trace_refine.load_obs(obs_text, spec, obs_name)
        parsed: list[Any] = []
        for name, text in traces:
            raw = trace_refine.parse_raw_trace(text, name, jsonl=jsonl, partitioned=obs.partition_by is not None)
            parsed.extend(trace_refine.split_partitions(raw, obs.partition_by) if obs.partition_by is not None else [raw])
    except runner.XiryuError as e:
        raise AttestError(f"trace attest: re-reading the input traces failed ({e}) (no verdict)") from None
    if len(results) != len(parsed):
        raise bad("report", f"lists {len(results)} trace(s), the input has {len(parsed)}")
    for res, tr in zip(results, parsed):
        infos = res.get("steps")
        if res["trace"] != tr.name or not isinstance(infos, list) or len(infos) != len(tr.steps):
            raise bad(tr.name, f"does not list the {len(tr.steps)} input step(s) of this trace in input order")
        for t, (info, (_snap, act, outcome)) in enumerate(zip(infos, tr.steps)):
            if act is not None and act not in action_in:
                raise AttestError(f"trace attest: {tr.name} step {t}: undeclared action {act!r} (no verdict)")
            iact = None if act is None else action_in[act]
            internal = info.get("internal") if isinstance(info, dict) else None
            if (not isinstance(internal, dict) or not _same(info.get("index"), t)
                    or not _same(info.get("outcome"), outcome) or not _same(internal.get("action", KeyError), iact)):
                raise bad(f"{tr.name} step {t}", f"disagrees with the input step (action {act!r}, outcome {outcome!r})")

    # 3. The whole report against a recomputation from the same inputs and arguments.
    try:
        again = trace_refine.check_traces(
            spec_text, obs_text, list(traces), base_dir=base_dir, source_name=source_name,
            obs_name=obs_name, jsonl=jsonl, check_init=check_init,
        )
    except runner.XiryuError as e:
        raise AttestError(f"trace attest: re-checking the input traces failed ({e}) (no verdict)") from None
    if not _same(refine_report, again):
        top = {k: v for k, v in refine_report.items() if k != "traces"}
        if not _same(top, {k: v for k, v in again.items() if k != "traces"}) or not isinstance(again.get("traces"), list) \
                or len(again["traces"]) != len(results):
            raise bad("report", f"differs from the recomputation in {_diff_keys(refine_report, again)}")
        res, exp = next((r, e) for r, e in zip(results, again["traces"]) if not _same(r, e))
        rs, es = res.get("steps"), exp.get("steps")
        if (isinstance(rs, list) and isinstance(es, list) and len(rs) == len(es)
                and _same({k: v for k, v in res.items() if k != "steps"}, {k: v for k, v in exp.items() if k != "steps"})):
            t = next(i for i, (x, y) in enumerate(zip(rs, es)) if not _same(x, y))
            raise bad(f"{exp.get('trace')} step {t}", f"differs from the recomputation in {_diff_keys(rs[t], es[t])}")
        raise bad(str(exp.get("trace")), f"differs from the recomputation in {_diff_keys(res, exp)}")

    # 4. The explanation rule (also catches a producer that is consistently wrong).
    _check_explanation_rule(results, [a.name for a in spec.actions])


def _check_explanation_rule(results: list[dict[str, Any]], action_names: list[str]) -> None:
    """Part 3 of `_check_refine_report` on CONFORMS trace results (internal names; for a `.dsl` report
    the emitted `.xry` names)."""
    def bad(where: str, why: str) -> AttestError:
        return AttestError(f"trace attest: {where}: the trace refine report {why} (no verdict)")

    names = frozenset(action_names)
    unlabelled_ok = names | {trace_refine.STUTTER} | (frozenset() if names else {trace_refine.TRANS})
    for res in results:
        infos = res["steps"]
        for t, info in enumerate(infos):
            where = f"{res['trace']} step {t}"
            internal = info.get("internal")
            if not isinstance(internal, dict) or not _same(info.get("index"), t):
                raise bad(where, "has no internal-name field for this step")
            act, outcome = internal.get("action", KeyError), info.get("outcome")
            labels, certain = internal.get("explanations"), internal.get("certain_label", KeyError)
            if (not isinstance(labels, list) or any(type(x) is not str for x in labels)
                    or labels != sorted(set(labels))):
                raise bad(where, "has no explanations for this step of a conforming trace")
            if t == 0:
                ok = act is None and outcome == "applied" and labels == [] and certain is None
            elif outcome == "rejected":
                ok = act in names and labels == [trace_refine.REJECTED] and certain == trace_refine.REJECTED
            elif outcome == "applied" and act is not None:
                ok = act in names and labels == [act] and certain == act
            elif outcome == "applied":
                ok = (bool(labels) and set(labels) <= unlabelled_ok
                      and certain == (labels[0] if len(labels) == 1 else None)
                      and (trace_refine.STUTTER not in labels or _same(info.get("observed"), infos[t - 1].get("observed"))))
            else:
                ok = False  # outcome "error" never conforms
            if not ok:
                raise bad(where, f"has explanations {labels!r} / certain_label {certain!r} that do not fit "
                                 f"the step (action {act!r}, outcome {outcome!r})")


def _fired_actions(refine_report: dict[str, Any], action_names: list[str]) -> dict[str, dict[str, Any]]:
    """{action: {certain, steps, at}} over the steps of CONFORMS traces (every possible explanation).

    Reads only the internal-name field (`steps[].internal`) of the `trace refine` report, never the
    display labels (Issue #119).  A rejected step (`<rejected>`), a stutter and a `trans` step fire no
    action.  Fail-closed (exit 2, no verdict): a step of a CONFORMS trace without its explanations, or a
    label that is not an action of the spec, would otherwise read as "not fired"."""
    fired: dict[str, dict[str, Any]] = {}
    for res in refine_report["traces"]:
        if res["status"] != "CONFORMS":
            continue
        for info in res["steps"]:
            internal = info.get("internal")
            labels = internal.get("explanations") if isinstance(internal, dict) else None
            if not isinstance(labels, list):
                raise AttestError(
                    f"trace attest: {res['trace']} step {info.get('index')}: the trace refine report has no "
                    "explanations for this step of a conforming trace (no verdict)"
                )
            for a in labels:
                if a in _SPECIAL_LABELS:
                    continue
                ent = fired.setdefault(a, {"certain": False, "steps": 0, "at": []})
                ent["steps"] += 1
                if internal.get("certain_label") == a:
                    ent["certain"] = True
                if len(ent["at"]) < MAX_LISTED_STEPS:
                    ent["at"].append({"trace": res["trace"], "step": info["index"]})
    unknown = sorted(set(fired) - set(action_names))
    if unknown:
        raise AttestError(
            f"trace attest: the trace refine report names {len(unknown)} label(s) that are not actions of the "
            f"spec: {', '.join(repr(u) for u in unknown)} (no verdict)"
        )
    return fired


def _assurance(status: str) -> str:
    if status == STATUS_ATTESTED:
        return ("dynamic evidence that every checked `#: src:` location of every fired action has hits > 0 in the "
                "supplied coverage; not a proof that these executions produced the traces")
    if status == STATUS_UNATTESTED:
        return "no attestation: some fired action (or every step) lacks executed source evidence; not a proof of anything"
    return "no attestation: source execution not judged because a trace does not refine the spec; not a proof"


def attest(
    spec_text: str,
    obs_text: str,
    traces: list[tuple[str, str]],
    lcovs: list[tuple[str, str]],
    *,
    base_dir: Path | None = None,
    source_name: str | None = None,
    obs_name: str = "obs",
    jsonl: bool = False,
    check_init: bool = True,
    src_root: Path | None = None,
    path_maps: list[tuple[str, str]] | None = None,
) -> dict[str, Any]:
    """Refine `traces` against the spec, then attest the fired actions' `#: src:` locations against `lcovs`."""
    if not lcovs:
        raise AttestError("trace attest needs at least one --lcov file")
    path_maps = list(path_maps or [])
    # Parse every input before any verdict: a broken LCOV is exit 2 whatever the traces say.
    parsed = [(name, parse_lcov(text, name)) for name, text in lcovs]
    coverage = merge_coverage(parsed, src_root=src_root, path_maps=path_maps)
    spec = trace_refine._load_spec(spec_text, base_dir, source_name)
    # attest's own copy of the inputs (tuples of strings), taken before `trace refine` sees the list.
    inputs = [(name, text) for name, text in traces]
    refine_report = trace_refine.check_traces(
        spec_text, obs_text, traces,
        base_dir=base_dir, source_name=source_name, obs_name=obs_name, jsonl=jsonl, check_init=check_init,
    )
    anns = annotation_reader._read_validated_xry_annotations(spec, spec_text, base_dir, source_name)
    action_names = [a.name for a in spec.actions]
    # Before any field of the report is used (Issue #119): shape, binding to the input, explanation rule.
    _check_refine_report(refine_report, spec, spec_text, obs_text, inputs, base_dir=base_dir, source_name=source_name,
                         obs_name=obs_name, jsonl=jsonl, check_init=check_init)

    refinement = {
        "status": refine_report["status"],
        "traces": [
            {"trace": r["trace"], "status": r["status"], "reason_code": r["reason_code"], "failed_step": r["failed_step"]}
            for r in refine_report["traces"]
        ],
    }
    base = {
        "schema": SCHEMA_VERSION,
        "status": None,
        "exit_code": None,
        "reason_code": None,
        "assurance": None,
        "check_init": bool(check_init),
        "refinement": refinement,
        "lcov": {
            "inputs": [name for name, _ in lcovs],
            "source_files": len(coverage),
            "src_root": str(src_root) if src_root is not None else None,
            "path_map": [[f, t] for f, t in path_maps],
            "hits": "cumulative over all --lcov inputs (not per trace or per action)",
        },
        "actions": [],
        "unattested_actions": [],
        "unfired_actions": [],
    }
    if refine_report["status"] in ("INVALID_TRACE", "REFINEMENT_VIOLATED"):
        st = refine_report["status"]
        # Not judged: fired actions are only established on conforming traces.
        return {**base, "status": st, "exit_code": EXIT_CODES[st], "assurance": _assurance(st),
                "actions": None, "unattested_actions": None, "unfired_actions": None}

    fired = _fired_actions(refine_report, action_names)
    sources = _SourceFiles(base_dir.resolve() if base_dir is not None else None)
    stale_checked: set[str] = set()
    actions: list[dict[str, Any]] = []
    # Internal names throughout; public names (`lock(alice)`) only in the report and messages (Issue #119).
    pub = spec.public_names
    for name in action_names:
        if name not in fired:
            continue
        shown = pub.get(name, name)
        ann = anns.by_action.get(name)
        srcs = ann.src if ann is not None else ()
        locs = [_locate(parse_src_entry(s, shown), shown, sources, coverage, stale_checked) for s in srcs]
        checked = [l for l in locs if l["checked"]]
        if not srcs:
            reason = REASON_SRC_MISSING
        elif not checked:
            reason = REASON_SRC_NOT_CHECKABLE
        elif any(l["result"] != RESULT_HIT for l in checked):
            reason = REASON_SRC_NOT_EXECUTED
        else:
            reason = None
        f = fired[name]
        actions.append({
            "action": shown,
            "fired": "certain" if f["certain"] else "possible",
            "steps": f["steps"],
            "at": f["at"],
            "status": STATUS_ATTESTED if reason is None else "UNATTESTED",
            "reason_code": reason,
            "locations": locs,
        })
    unattested = [a["action"] for a in actions if a["status"] != STATUS_ATTESTED]
    if not actions:
        status, reason = STATUS_UNATTESTED, REASON_NO_FIRED_ACTION
    elif unattested:
        status, reason = STATUS_UNATTESTED, REASON_UNATTESTED_ACTION
    else:
        status, reason = STATUS_ATTESTED, None
    return {
        **base,
        "status": status,
        "exit_code": EXIT_CODES[status],
        "reason_code": reason,
        "assurance": _assurance(status),
        "actions": actions,
        "unattested_actions": unattested,
        "unfired_actions": [pub.get(a, a) for a in action_names if a not in fired],
    }


# ------------------------------------------------------------------ output contract
_UNMODELED_RUN = (
    "whether the hits come from these traces (LCOV hits are cumulative over all --lcov inputs, not per trace or "
    "per action), branch outcomes within a line (BRDA), unchecked src entries (URLs, paths without a line or "
    "anchor), runs other than these traces, anything not declared in the spec"
)


def scope_contract(report: dict[str, Any]) -> tuple[str, str]:
    status = report.get("status")
    n = len(report["refinement"]["traces"])
    these = "this trace" if n == 1 else f"these {n} traces"
    if status == STATUS_ATTESTED:
        return (
            f"every spec action explaining a step of {these} (conforming) has each checked `#: src:` "
            "location executed (LCOV hits > 0) in the supplied coverage, not a proof",
            _UNMODELED_RUN,
        )
    if status == STATUS_UNATTESTED:
        if report.get("reason_code") == REASON_NO_FIRED_ACTION:
            return (
                f"not a proof (not attested): no step of {these} is explained by a spec action, "
                "so no source execution can be attested",
                "everything about source execution",
            )
        k = len(report["unattested_actions"])
        return (
            f"not a proof (not attested): {k} fired action(s) lack executed source evidence, so {these} "
            f"{'is' if n == 1 else 'are'} not shown to exercise the annotated production code",
            _UNMODELED_RUN,
        )
    if status in ("REFINEMENT_VIOLATED", "INVALID_TRACE"):
        return (
            f"not a proof: some trace does not refine the spec ({status}), source execution not judged",
            "everything about source execution",
        )
    return ("not a proof (no verdict)", "everything")


def with_scope(report: dict[str, Any]) -> dict[str, Any]:
    scope, unmodeled = scope_contract(report)
    return {**report, "scope": scope, "unmodeled": unmodeled}


def format_text_report(report: dict[str, Any]) -> str:
    p = domain_tv.printable
    status = report["status"]
    reason = report["reason_code"]
    n = len(report["refinement"]["traces"])
    n_lcov = len(report["lcov"]["inputs"])
    lines = [
        f"[trace] Result: {status} ({reason})" if reason else f"[trace] Result: {status}",
        "[trace] Detail: source-execution attestation "
        f"({n} trace{'s' if n != 1 else ''}, {n_lcov} LCOV input{'s' if n_lcov != 1 else ''}; "
        "dynamic evidence, not a proof), "
        f"refinement={report['refinement']['status']}, "
        f"check_init={'true' if report['check_init'] else 'false'}, "
        + (
            f"fired_actions={len(report['actions'])}, unattested={len(report['unattested_actions'])}"
            if report["actions"] is not None else "source execution not judged"
        ),
    ]
    if status in ("REFINEMENT_VIOLATED", "INVALID_TRACE"):
        for r in report["refinement"]["traces"]:
            if r["status"] == "CONFORMS":
                lines.append(f"[trace] {p(r['trace'])}: CONFORMS")
            else:
                lines.append(f"[trace] {p(r['trace'])}: {r['status']} ({r['reason_code']}) at step {r['failed_step']}")
    for a in report["actions"] or []:
        head = f"[trace]   {p(a['action'])}: {a['status']} ({a['fired']}, {a['steps']} step{'s' if a['steps'] != 1 else ''}"
        head += f"; {a['reason_code']})" if a["reason_code"] else ")"
        lines.append(head)
        for loc in a["locations"]:
            if not loc["checked"]:
                lines.append(f"[trace]     {p(loc['src'])}: not checked ({loc['kind']})")
                continue
            at = f"{p(loc['file'])}:{loc['line']}" if loc["line"] is not None else p(loc["file"])
            hits = "-" if loc["hits"] is None else str(loc["hits"])
            lines.append(f"[trace]     {p(loc['src'])} -> {at} hits={hits} {loc['result']}")
    if report["unfired_actions"]:
        lines.append(f"[trace] Not fired (not attested): {', '.join(p(a) for a in report['unfired_actions'])}")
    lines.append(agent_output.scope_line(report["scope"], report["unmodeled"]))
    return "\n".join(lines) + "\n"


def run_trace_attest_cli(*args: Any, **kwargs: Any) -> int:
    """CLI handler for `xiryu-forge/delegate.py trace attest`; returns the exit code of the report.

    Fail-closed: an unexpected exception is an ERROR (exit 2), not a traceback (exit 1, the REFINEMENT_VIOLATED
    code; Issue #67)."""
    return trace_check.run_fail_closed("trace attest", _run_trace_attest_cli, *args, **kwargs)


def _run_trace_attest_cli(
    spec_arg: str,
    obs_arg: str,
    trace_args: list[str],
    lcov_args: list[str],
    *,
    src_root: str | None = None,
    path_maps: list[str] | None = None,
    jsonl: bool = False,
    check_init: bool = True,
    json_out: str | None = None,
    json_compact: bool = False,
) -> int:
    """CLI handler for `xiryu-forge/delegate.py trace attest`; returns exit code (0 | 1 | 2 | 4 | 5)."""
    stdin_users = [a for a in [spec_arg, obs_arg, *trace_args, *lcov_args] if trace_check._is_stdin_target(a)]
    if len(stdin_users) > 1:
        raise runner.XiryuError("at most one of SPEC, OBS, TRACE and --lcov may read stdin")
    if trace_check._is_stdin_target(spec_arg) or trace_check._is_stdin_target(obs_arg):
        raise runner.XiryuError("SPEC and OBS must be files (only TRACE or --lcov may be '-')")
    maps = [parse_path_map(m) for m in (path_maps or [])]
    root: Path | None = None
    if src_root is not None:
        root = Path(src_root)
        if not root.is_dir():
            raise AttestError(f"--src-root {src_root!r} is not a directory")

    spec_path = Path(spec_arg)
    spec_text = runner._read_input(spec_path)
    base_dir, source_name = runner.include_base(spec_path)
    obs_text = runner._read_input(Path(obs_arg))

    def read(arg: str, what: str) -> tuple[str, str]:
        if arg == "-":
            return ("<stdin>", trace_check._read_stdin_utf8(what))
        return (arg, runner._read_input(Path(arg)))

    traces = [read(t, "trace") for t in trace_args]
    lcovs = [read(c, "lcov") for c in lcov_args]
    report = attest(
        spec_text, obs_text, traces, lcovs,
        base_dir=base_dir, source_name=source_name, obs_name=obs_arg, jsonl=jsonl, check_init=check_init,
        src_root=root, path_maps=maps,
    )
    report = with_scope(report)
    payload = json.dumps(report, indent=2, ensure_ascii=False) + "\n"
    if json_compact:
        if json_out not in (None, "-"):
            trace_check._write_json_out(json_out, payload)
        sys.stdout.write(agent_output.dumps_compact(report) + "\n")
    elif json_out == "-":
        sys.stdout.write(payload)
    else:
        if json_out is not None:
            trace_check._write_json_out(json_out, payload)
        sys.stdout.write(format_text_report(report))
    return int(report["exit_code"])
