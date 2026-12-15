#!/usr/bin/env python3
"""Golden outputs of the native `xiryu` binary (Issue #137, Phases 1a and 1b).

The goldens froze what the native binary printed in Phase 1a, when `xiryu.py` (with the Rust forge
and with the pure-Python forge) still agreed with it byte for byte. The Rust implementation is now
canonical (Phase 1b): there is no second implementation to compare against, so a golden changes
only through a deliberate, reviewed `--update` (see tests/golden/README.md).

Files (all under tests/golden/):
- `<corpus>.cases.json`: the inputs. Each case is an argv for the native binary, the files it
  reads (written to a fresh temporary directory), its stdin and its working directory. Paths in an
  argv are written `{TMP}` (that directory) or `{REPO}` (the checkout).
- `<corpus>.golden.json`: what the native binary printed, per case.

What a golden holds depends on how stable the output is. At `--update` each case is run natively
with the normal CaDiCaL and with each configuration of `PERTURBATIONS` (CaDiCaL options that search
differently and so give other models). The level stored is the finest one on which all the runs
agree:
- `exact`: exit code, stdout and stderr (normalized, see `normalize`);
- `tagged`: exit code and the lines that start with `[` (`[xiryu] Result: ...`, `[structure] ...`):
  the verdict and summary lines without a solver-chosen counterexample trace;
- `rc`: exit code only.
At every level a golden also holds the run's verdict lines (`verdict_lines`), and all the runs must
agree on them: VACUOUS and INCONCLUSIVE share exit code 3, so an exit code alone cannot tell a verdict
that depends on the solver. A case whose exit code or verdict changes between the runs is not
stored (it is listed by `--update`, which then writes nothing). `--perturb` runs check mode with
`CHECK_PERTURBATION`, a configuration `--update` never uses.

Corpora marked `text` store stdout/stderr verbatim; the others ("broad" corpora) store the tagged
lines verbatim and a SHA-256 of the full normalized output (when the level is `exact`). Files the
command writes (for example `--emit-xry`) are stored as a SHA-256 of their normalized text (a
`.json` file as canonical JSON: `json.loads` then sorted keys).

Normalization (also applied in check mode, so it is the same on every OS):
- on Windows, `\\r\\n` -> `\\n` (Python's text stdout writes `\\r\\n` where the native binary writes `\\n`);
- the temporary directory and the checkout, in every spelling (`\\\\?\\` prefix, resolved, as given,
  and JSON-escaped on Windows), -> `<TMP>` / `<REPO>`, and backslashes in the rest of such a path -> `/`;
- on Windows, a JSON-escaped backslash between path characters (`examples\\\\a.dsl`) -> `/`;
- the text of an OS error (`No such file or directory`, `The system cannot find the file specified.`,
  ...; see `_OS_ERRORS`) -> `<OS-ERROR>`;
- timings `1.23s` -> `<T>s`.

Usage:
    python3 tests/golden/regen.py                 # check mode (what tests/test_golden.py runs)
    python3 tests/golden/regen.py --corpus messages --update --reason "Issue #N: <why the output changes>"
`--update` runs every case of the corpus natively (once per solver configuration, as above), lists every case whose stored
golden changes (added, removed, changed) and rewrites `<corpus>.golden.json`, appending
`{"reason", "added", "removed", "changed"}` to its `updates` list so that the reason is reviewed
together with the diff. It refuses (writes nothing for that corpus, exit 1) if a case's exit code
or verdict changes under a perturbed solver. A case that cannot be stored is moved to the `excluded` map of
`<corpus>.cases.json` with the reason; excluded cases are never run. `--update` needs a POSIX system
(the perturbed-solver wrapper is a shell script).
"""
from __future__ import annotations

import argparse
import base64
import concurrent.futures
import difflib
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import zlib
from pathlib import Path

GOLDEN_DIR = Path(__file__).resolve().parent
REPO = GOLDEN_DIR.parent.parent
XIRYU_PY = REPO / "xiryu.py"
_EXE = ".exe" if sys.platform == "win32" else ""

# corpus name -> stores stdout/stderr verbatim (True) or as tagged lines plus a digest (False).
CORPORA = {
    "messages": True,
    "maps": True,
    "quantifiers": True,
    "extract": True,
    "examples": False,
    "declarative": False,
}
LEVELS = ("exact", "tagged", "rc")
TIMEOUT = 300
_TIMING = re.compile(r"\b\d+\.\d+s\b")
_INPUT_MTIME = 1_000_000_000  # inputs are dated 2001; any file with another mtime was written by the command


def find_native_xiryu() -> Path:
    """The native binary (release, then debug). A missing binary is an error, never a skip."""
    for profile in ("release", "debug"):
        p = REPO / "xiryu-forge-rs" / "target" / profile / f"xiryu{_EXE}"
        if p.is_file() and os.access(p, os.X_OK):
            return p
    raise FileNotFoundError(
        "native xiryu binary not built: checked xiryu-forge-rs/target/{release,debug}/xiryu "
        "(run `cd xiryu-forge-rs && cargo build --release`)"
    )


# --------------------------------------------------------------------------- normalization


def _spellings(path: Path | str, nt: bool | None = None) -> list[str]:
    nt = os.name == "nt" if nt is None else nt
    out = set()
    for p in (str(path), os.path.realpath(path), os.path.abspath(path)):
        out.add(p)
        if nt:
            for q in (p, "\\\\?\\" + p):
                out.add(q)
                out.add(q.replace("\\", "\\\\"))  # inside a JSON string (`--json`)
            out.add(p.replace("\\", "/"))
    return sorted(out, key=len, reverse=True)


# The text of an OS error differs between systems for the same error ("No such file or directory" on
# Linux and macOS, "The system cannot find the file specified." on Windows), so every known spelling,
# with Rust's " (os error N)" suffix, becomes `<OS-ERROR>` on every OS. The message around it (which
# file, which operation, the exit code) is still compared; which errno it was is not.
_OS_ERRORS = (
    # POSIX (glibc, macOS)
    "No such file or directory", "Permission denied", "Is a directory", "Not a directory", "File exists",
    "Directory not empty", "Read-only file system", "No space left on device", "File name too long",
    "Too many levels of symbolic links", "Operation not permitted",
    # Windows
    "The system cannot find the file specified.", "The system cannot find the path specified.",
    "Access is denied.", "The directory name is invalid.", "The file exists.",
    "Cannot create a file when that file already exists.", "The directory is not empty.",
    "The filename, directory name, or volume label syntax is incorrect.",
    "The process cannot access the file because it is being used by another process.",
)
_OS_ERROR = re.compile(
    r"(?<=: )(?:" + "|".join(re.escape(e) for e in sorted(_OS_ERRORS, key=len, reverse=True)) + r")"
    r"(?: \(os error \d+\))?(?=$|[\n\"')\]\\])", re.M)
# On Windows, a path separator inside a JSON string is an escaped backslash: `examples\\declarative\\a.dsl`.
_JSON_BACKSLASH_SEP = re.compile(r"(?<=[\w.~-])\\\\(?=[\w.~-])")


def normalize(text: str, tmp: Path | str | None, nt: bool | None = None) -> str:
    """See the module docstring. `nt` (default: this OS is Windows) selects the Windows rules, so the
    tests can apply them on any OS."""
    nt = os.name == "nt" if nt is None else nt
    if nt:
        text = text.replace("\r\n", "\n")
    for root, token in ((tmp, "<TMP>"), (REPO, "<REPO>")):
        if root is None:
            continue
        for s in _spellings(root, nt):
            text = text.replace(s, token)
        if nt:
            text = re.sub(re.escape(token) + r"[\\/][^\s'\":]*",
                          lambda m: m.group(0).replace("\\\\", "/").replace("\\", "/"), text)
    if nt:
        text = _JSON_BACKSLASH_SEP.sub("/", text)
    text = _OS_ERROR.sub("<OS-ERROR>", text)
    return _TIMING.sub("<T>s", text)


def tagged_lines(text: str) -> list[str]:
    return [ln for ln in text.split("\n") if ln.startswith("[")]


# The lines that state a verdict, by command family (stdout or stderr):
# - check / check --domain / domain verify / forge: `[xiryu] Result:`, `[xiryu] Summary:` (one per spec);
# - prove: `[xiryu-tt] Result:`, and the `QED [name]` / `VERIFIED` / `REJECTED` lines of a proof file;
# - structure / trace / guard / conformance: `[structure] Result:`, `[trace] Result:`, `[guard] Result:`,
#   `[conformance] Result:`;
# - meta: `[meta] Base spec:` (the base verdict), `[meta] Summary:` and `[meta] FAIL:`;
# - refine: `REFINES` / `REFINEMENT VIOLATION: <obligation>`;
# - domain check: `[domain] ... gate PASSED|FAILED`.
# A JSON document on stdout (`--json`) contributes its `status` / `exit_code` / `result` values instead.
# Timings in these lines are already `<T>s` (`normalize`).
VERDICT_LINE = re.compile(
    r"\[[A-Za-z][\w-]*\] (Result|Summary):|\[meta\] (Base spec|Summary|FAIL):|\[domain\] (.* )?[Gg]ate (PASSED|FAILED)"
    r"|REFINES$|REFINEMENT VIOLATION\b|QED\b|VERIFIED$|REJECTED$"
)
_VERDICT_KEYS = ("status", "exit_code", "result")


def verdict_lines(stdout: str, stderr: str) -> list[str]:
    """The verdict of a run: its verdict lines (`VERDICT_LINE`) and, for a JSON document on stdout, the
    `status` / `exit_code` / `result` values in it (as `json:<path>=<value>`)."""
    out = [ln for ln in (stdout + "\n" + stderr).split("\n") if VERDICT_LINE.match(ln)]
    if stdout.lstrip().startswith("{"):
        try:
            doc = json.loads(stdout)
        except ValueError:
            doc = None

        def walk(x, path: str) -> None:
            if isinstance(x, dict):
                for k in sorted(x):
                    if k in _VERDICT_KEYS and not isinstance(x[k], (dict, list)):
                        out.append(f"json:{path}/{k}={json.dumps(x[k])}")
                    else:
                        walk(x[k], f"{path}/{k}")
            elif isinstance(x, list):
                for i, y in enumerate(x):
                    walk(y, f"{path}[{i}]")

        walk(doc, "")
    return out


def sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8", "surrogateescape")).hexdigest()


# --------------------------------------------------------------------------- running a case


def _subst(s: str, tmp: Path) -> str:
    return s.replace("{TMP}", str(tmp)).replace("{REPO}", str(REPO))


def encode_file(data: bytes) -> dict:
    """An input file in a cases file: UTF-8 text as is; a large file (a generated deep expression)
    zlib-compressed; other bytes in base64."""
    if len(data) > 4096:
        return {"z64": base64.b64encode(zlib.compress(data, 9)).decode("ascii")}
    try:
        return {"text": data.decode("utf-8")}
    except UnicodeDecodeError:
        return {"b64": base64.b64encode(data).decode("ascii")}


def decode_file(spec: dict) -> bytes:
    if "z64" in spec:
        return zlib.decompress(base64.b64decode(spec["z64"]))
    return base64.b64decode(spec["b64"]) if "b64" in spec else spec["text"].encode("utf-8")


def _write_inputs(case: dict, tmp: Path) -> dict[str, bytes]:
    written = {}
    for rel, spec in case.get("files", {}).items():
        data = decode_file(spec)
        if b"{TOML_SEP}" in data:
            # A path written with this OS's separator inside a TOML string, as the original test wrote it
            # with `os.path.join` (`mig\\002_expand.sql` on Windows, `mig/002_expand.sql` elsewhere).
            data = data.replace(b"{TOML_SEP}", b"\\\\" if os.name == "nt" else b"/")
        p = tmp / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(data)
        os.utime(p, (_INPUT_MTIME, _INPUT_MTIME))
        written[rel] = data
    for rel in case.get("dirs", []):
        (tmp / rel).mkdir(parents=True, exist_ok=True)
    return written


def _snapshot(tmp: Path) -> dict[str, bytes]:
    """The files the command created or rewrote (an input keeps its old mtime unless written)."""
    out = {}
    for p in sorted(tmp.rglob("*")):
        if p.is_file() and "__pycache__" not in p.parts and p.stat().st_mtime != _INPUT_MTIME:
            out[p.relative_to(tmp).as_posix()] = p.read_bytes()
    return out


def run_case(case: dict, cmd: list[str], env_extra: dict[str, str] | None = None) -> dict:
    """Run `cmd + argv` for `case` in a fresh directory. Returns rc, normalized stdout/stderr and
    the normalized text of every file the command created or changed."""
    with tempfile.TemporaryDirectory(prefix="xiryu-golden-") as td, \
            tempfile.TemporaryDirectory(prefix="xiryu-golden-cache-") as cache:
        tmp = Path(td)
        _write_inputs(case, tmp)
        env = dict(os.environ)
        env["XIRYU_CACHE_DIR"] = cache
        env.update(env_extra or {})
        cwd = Path(_subst(case.get("cwd", "{TMP}"), tmp))
        stdin = case.get("stdin")
        p = subprocess.run(
            [*cmd, *(_subst(a, tmp) for a in case["args"])],
            cwd=str(cwd), env=env, capture_output=True, timeout=TIMEOUT,
            input=None if stdin is None else stdin.encode("utf-8"),
            stdin=subprocess.DEVNULL if stdin is None else None,
        )
        files = {rel: sha256(_file_text(rel, data, tmp)) for rel, data in _snapshot(tmp).items()}
        return {
            "rc": p.returncode,
            "stdout": normalize(p.stdout.decode("utf-8", "surrogateescape"), tmp),
            "stderr": normalize(p.stderr.decode("utf-8", "surrogateescape"), tmp),
            "files": files,
        }


def _file_text(rel: str, data: bytes, tmp: Path) -> str:
    """A written file as compared: normalized text; a `.json` file as canonical JSON (sorted keys,
    no layout), since the JSON reports are compared as data, not as text."""
    text = normalize(data.decode("utf-8", "surrogateescape"), tmp)
    if rel.endswith(".json"):
        try:
            return json.dumps(json.loads(text), sort_keys=True, ensure_ascii=True)
        except ValueError:
            pass
    return text


def project(out: dict, level: str, text: bool) -> dict:
    """The part of a run that a golden at `level` holds."""
    rec: dict = {"level": level, "rc": out["rc"]}
    verdict = verdict_lines(out["stdout"], out["stderr"])
    if verdict:
        rec["verdict"] = verdict
    if level == "exact":
        if text:
            rec["stdout"], rec["stderr"] = out["stdout"], out["stderr"]
        else:
            rec["tagged"] = tagged_lines(out["stdout"]) + tagged_lines(out["stderr"])
            rec["sha256"] = sha256(out["stdout"] + "\0" + out["stderr"])
        if out["files"]:
            rec["files"] = out["files"]
    elif level == "tagged":
        rec["tagged"] = tagged_lines(out["stdout"]) + tagged_lines(out["stderr"])
    return rec


# --------------------------------------------------------------------------- corpus I/O


def load_cases_doc(corpus: str) -> dict:
    """`{"cases": [...], "excluded": {id: reason}}`: excluded cases are kept as a record of what
    the goldens do not cover (for example a native/xiryu.py disagreement) and are never run."""
    return json.loads((GOLDEN_DIR / f"{corpus}.cases.json").read_text(encoding="utf-8"))


def load_cases(corpus: str, platform_only: bool = True) -> list[dict]:
    """The cases to run. A case marked `posix_only` (it reads `/dev/stdin`, or names a file with a
    trailing `/`) is not run on Windows; every other case runs on every OS."""
    doc = load_cases_doc(corpus)
    return [c for c in doc["cases"] if c["id"] not in doc.get("excluded", {})
            and not (platform_only and os.name == "nt" and c.get("posix_only"))]


def load_golden(corpus: str) -> dict:
    return json.loads((GOLDEN_DIR / f"{corpus}.golden.json").read_text(encoding="utf-8"))


def dump_json(path: Path, obj) -> None:
    path.write_text(json.dumps(obj, indent=1, sort_keys=True, ensure_ascii=True) + "\n", encoding="utf-8",
                    newline="\n")


def _pmap(fn, items, jobs: int):
    with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, jobs)) as ex:
        return list(ex.map(fn, items))


def default_jobs() -> int:
    if hasattr(os, "sched_getaffinity"):
        n = len(os.sched_getaffinity(0))
    else:
        n = os.cpu_count() or 1
    return max(2, min(8, n))


# --------------------------------------------------------------------------- check mode


def _describe(case_id: str, want: dict, got: dict, names: tuple[str, str] = ("golden", "native")) -> str:
    lines = [f"--- {case_id} (level {want['level']})"]
    for key in ("rc", "stdout", "stderr", "tagged", "sha256", "files"):
        if want.get(key) != got.get(key):
            w, g = want.get(key), got.get(key)
            if isinstance(w, str) and isinstance(g, str) and "\n" in w + g:
                diff = difflib.unified_diff(w.splitlines(), g.splitlines(), *names, lineterm="", n=1)
                lines.append(f"  {key}:\n    " + "\n    ".join(list(diff)[:40]))
            else:
                lines.append(f"  {key}: {names[0]}={w!r}\n  {' ' * len(key)}  {names[1]}={g!r}")
    return "\n".join(lines)


def check_corpus(corpus: str, native: Path | None = None, jobs: int | None = None,
                 env_extra: dict[str, str] | None = None) -> list[str]:
    """Run every case of `corpus` natively (with `env_extra`, e.g. another CaDiCaL) and compare with its
    golden. Returns the mismatches."""
    native = native or find_native_xiryu()
    text = CORPORA[corpus]
    cases = {c["id"]: c for c in load_cases(corpus)}
    golden = load_golden(corpus)["cases"]
    problems = [f"--- {cid}: case has no golden" for cid in sorted(set(cases) - set(golden))]
    known = {c["id"] for c in load_cases(corpus, platform_only=False)}
    problems += [f"--- {cid}: golden has no case" for cid in sorted(set(golden) - known)]
    ids = sorted(set(cases) & set(golden))

    def one(cid: str) -> str | None:
        want = golden[cid]
        got = project(run_case(cases[cid], [str(native)], env_extra), want["level"], text)
        return None if got == want else _describe(cid, want, got)

    problems += [p for p in _pmap(one, ids, jobs or default_jobs()) if p]
    return problems


# --------------------------------------------------------------------------- update mode

_PERTURB = """#!/bin/sh
for a in "$@"; do case "$a" in --version|--build|-h|--help) exec "{real}" "$@";; esac; done
exec "{real}" {options} "$@"
"""

# The CaDiCaL configurations a case is run with at `--update`, besides the normal one. Each searches
# differently (other initial phases, variable order, elimination, random seed), so a solver-chosen
# model (a counterexample or a trace) differs between them where the formula leaves it open. A case is
# `exact` only if all of them agree; another solver build (Windows, another CaDiCaL release) is then
# much less likely to print something else. `CHECK_PERTURBATION` is not among them: tests/test_golden.py
# runs check mode with it to show that the stored levels hold for a configuration `--update` never saw.
PERTURBATIONS = (
    "--phase=0 --lucky=0",
    "--reverse=1 --elim=0 --walk=0",
    "--shuffle=1 --shufflerandom=1 --seed=7",
)
CHECK_PERTURBATION = "--shuffle=1 --shufflerandom=1 --seed=1234567 --phase=0 --rephase=0 --lucky=0"


def perturbed_cadical(workdir: Path, options: str, name: str = "cadical") -> Path:
    real = os.environ.get("XIRYU_CADICAL") or shutil.which("cadical")
    if not real:
        raise FileNotFoundError("--update needs CaDiCaL (XIRYU_CADICAL or `cadical` on PATH)")
    d = workdir / name
    d.mkdir(parents=True, exist_ok=True)
    wrapper = d / "cadical"
    wrapper.write_text(_PERTURB.format(real=os.path.abspath(real), options=options), encoding="utf-8")
    wrapper.chmod(0o755)
    return wrapper


def update_corpus(corpus: str, native: Path | None = None, jobs: int | None = None) -> tuple[dict, list[str]]:
    """Returns (new golden cases, problems): every case of `corpus` run natively with the normal CaDiCaL
    and with each of `PERTURBATIONS`, stored at the finest level on which all the runs agree."""
    if os.name == "nt":
        raise SystemExit("--update runs on POSIX only (see the module docstring)")
    native = native or find_native_xiryu()
    text = CORPORA[corpus]
    cases = load_cases(corpus)
    with tempfile.TemporaryDirectory(prefix="xiryu-golden-perturb-") as wd:
        perts = [{"XIRYU_CADICAL": str(perturbed_cadical(Path(wd), o, f"p{i}"))} for i, o in enumerate(PERTURBATIONS)]

        def one(case: dict):
            n1 = run_case(case, [str(native)])
            others = [run_case(case, [str(native)], pert) for pert in perts]
            return case["id"], stable_record(n1, others, text)

        results = _pmap(one, cases, jobs or default_jobs())
    new, problems = {}, []
    for cid, rec in results:
        if rec is None:
            problems.append(f"--- {cid}: exit code or verdict changes with a perturbed solver")
        else:
            new[cid] = rec
    return new, problems


def stable_level(n1: dict, others: list[dict], text: bool) -> str | None:
    """The finest level on which the normal run `n1` and every perturbed run agree (None: not even
    the exit code and the verdict lines)."""
    return next((lv for lv in LEVELS if all(project(n1, lv, text) == project(o, lv, text) for o in others)),
                None)


def stable_record(n1: dict, others: list[dict], text: bool) -> dict | None:
    """The golden of a case from its normal run (`n1`) and its perturbed runs: `n1` at `stable_level`.
    Every level includes the exit code and the verdict lines, so a verdict that depends on the solver
    (VACUOUS in one run, INCONCLUSIVE in another, both exit 3) gives None (not storable)."""
    level = stable_level(n1, others, text)
    return None if level is None else project(n1, level, text)


def apply_update(corpus: str, new: dict, reason: str) -> dict:
    """The golden document for `corpus` with its cases replaced by `new` and the change recorded."""
    try:
        doc = load_golden(corpus)
    except FileNotFoundError:
        doc = {"corpus": corpus, "cases": {}}
    old = doc.get("cases", {})
    entry = {
        "reason": reason,
        "added": sorted(set(new) - set(old)),
        "removed": sorted(set(old) - set(new)),
        "changed": sorted(cid for cid in set(new) & set(old) if new[cid] != old[cid]),
    }
    out = {"corpus": corpus, "cases": new, "updates": [*doc.get("updates", []), entry]}
    return out


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--update", action="store_true",
                    help="rewrite the goldens from the native binary (needs --reason; see tests/golden/README.md)")
    ap.add_argument("--reason", default=None, help="why the output changes (recorded in the golden file)")
    ap.add_argument("--corpus", action="append", choices=sorted(CORPORA), help="limit to these corpora")
    ap.add_argument("-j", "--jobs", type=int, default=None)
    ap.add_argument("--perturb", action="store_true",
                    help="check mode with CHECK_PERTURBATION, a CaDiCaL configuration `--update` never uses (POSIX)")
    args = ap.parse_args(argv)
    if args.update and not (args.reason or "").strip():
        ap.error("--update needs --reason \"...\" (why the native output changes)")
    if args.reason is not None and not args.update:
        ap.error("--reason only goes with --update")
    corpora = args.corpus or list(CORPORA)
    if args.update:
        # Run every selected corpus first and write only if all of them are storable, so that a refusal
        # leaves every golden file as it was.
        docs, problems = {}, []
        for corpus in corpora:
            new, probs = update_corpus(corpus, jobs=args.jobs)
            problems += [f"{p} ({corpus})" for p in probs]
            docs[corpus] = apply_update(corpus, new, args.reason.strip())
        if problems:
            print("\n".join(problems))
            print(f"[golden] NOT written: {len(problems)} unstable case(s); no golden file was changed")
            return 1
        for corpus, doc in docs.items():
            entry, new = doc["updates"][-1], doc["cases"]
            if not (entry["added"] or entry["removed"] or entry["changed"]):
                print(f"[golden] {corpus}: unchanged ({len(new)} cases), not written")
                continue
            for key in ("added", "removed", "changed"):
                for cid in entry[key]:
                    print(f"[golden] {corpus}: {key} {cid}")
            levels = {lv: sum(1 for r in new.values() if r["level"] == lv) for lv in LEVELS}
            print(f"[golden] {corpus}: {len(new)} cases {levels}; written")
            dump_json(GOLDEN_DIR / f"{corpus}.golden.json", doc)
        return 0
    rc = 0
    for corpus in corpora:
        env = None
        if args.perturb:
            wd = tempfile.mkdtemp(prefix="xiryu-golden-check-perturb-")
            env = {"XIRYU_CADICAL": str(perturbed_cadical(Path(wd), CHECK_PERTURBATION))}
        problems = check_corpus(corpus, jobs=args.jobs, env_extra=env)
        print(f"[golden] {corpus}: {'OK' if not problems else f'{len(problems)} mismatches'}")
        if problems:
            rc = 1
            print("\n".join(problems))
    return rc


if __name__ == "__main__":
    sys.exit(main())
