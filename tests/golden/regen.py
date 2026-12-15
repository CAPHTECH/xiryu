#!/usr/bin/env python3
"""Golden outputs of the native `xiryu` binary (Issue #137, Phase 1a).

The goldens freeze what the native binary prints today, while `xiryu.py` (with the Rust forge and
with the pure-Python forge) still agrees with it, so that later phases can delete the Python
implementation and keep a regression net that does not need a second implementation.

Files (all under tests/golden/):
- `<corpus>.cases.json`: the inputs. Each case is an argv for the native binary, the files it
  reads (written to a fresh temporary directory), its stdin and its working directory. Paths in an
  argv are written `{TMP}` (that directory) or `{REPO}` (the checkout).
- `<corpus>.golden.json`: what the native binary printed, per case.

What a golden holds depends on how stable the output is. At harvest each case is run twice
natively: once with the normal CaDiCaL and once with a CaDiCaL that searches differently
(`--phase=0 --lucky=0`, which gives other models). The level stored is the finest one on which
the two runs agree:
- `exact`: exit code, stdout and stderr (normalized, see `normalize`);
- `tagged`: exit code and the lines that start with `[` (`[xiryu] Result: ...`, `[structure] ...`):
  the verdict and summary lines without a solver-chosen counterexample trace;
- `rc`: exit code only.
A case whose exit code changes between the two runs is not stored (it is listed at harvest).

Corpora marked `text` store stdout/stderr verbatim; the others ("broad" corpora) store the tagged
lines verbatim and a SHA-256 of the full normalized output (when the level is `exact`). Files the
command writes (for example `--emit-xry`) are stored as a SHA-256 of their normalized text (a
`.json` file as canonical JSON: `json.loads` then sorted keys).

Normalization (also applied in check mode, so it is the same on every OS):
- on Windows, `\\r\\n` -> `\\n` (Python's text stdout writes `\\r\\n` where the native binary writes `\\n`);
- the temporary directory and the checkout, in every spelling (`\\\\?\\` prefix, resolved, as given),
  -> `<TMP>` / `<REPO>`, and backslashes in the rest of such a path -> `/`;
- timings `1.23s` -> `<T>s`.

Usage:
    python3 tests/golden/regen.py                 # check mode (what tests/test_golden.py runs)
    python3 tests/golden/regen.py --harvest       # rewrite the goldens; refuses on any disagreement
    python3 tests/golden/regen.py --corpus messages --harvest
Harvest runs every case natively (twice) and through `xiryu.py` with `XIRYU_REQUIRE_RUST_FORGE=1`
and with `XIRYU_NO_RUST_FORGE=1`, and writes a golden only if all three print the same normalized
exit code, stdout and stderr (and files written). If any case differs, nothing is written for that
corpus: the disagreements are listed and the command exits 1. A disagreement is resolved by fixing
the implementation or by moving the case to the `excluded` map of `<corpus>.cases.json` with the
reason; excluded cases are never run. Harvest needs a POSIX system (the perturbed-solver wrapper is a shell script).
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
_FORGE_ENV = ("XIRYU_NO_RUST_FORGE", "XIRYU_REQUIRE_RUST_FORGE")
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


def _spellings(path: Path) -> list[str]:
    out = set()
    for p in (str(path), os.path.realpath(path), os.path.abspath(path)):
        out.add(p)
        if os.name == "nt":
            out.add("\\\\?\\" + p)
            out.add(p.replace("\\", "/"))
    return sorted(out, key=len, reverse=True)


def normalize(text: str, tmp: Path | None) -> str:
    if os.name == "nt":
        text = text.replace("\r\n", "\n")
    for root, token in ((tmp, "<TMP>"), (REPO, "<REPO>")):
        if root is None:
            continue
        for s in _spellings(root):
            text = text.replace(s, token)
        if os.name == "nt":
            text = re.sub(re.escape(token) + r"[\\/][^\s'\":]*", lambda m: m.group(0).replace("\\", "/"), text)
    return _TIMING.sub("<T>s", text)


def tagged_lines(text: str) -> list[str]:
    return [ln for ln in text.split("\n") if ln.startswith("[")]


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


def run_case(case: dict, cmd: list[str], env_extra: dict[str, str] | None = None,
             drop_env: tuple[str, ...] = ()) -> dict:
    """Run `cmd + argv` for `case` in a fresh directory. Returns rc, normalized stdout/stderr and
    the normalized text of every file the command created or changed."""
    with tempfile.TemporaryDirectory(prefix="xiryu-golden-") as td, \
            tempfile.TemporaryDirectory(prefix="xiryu-golden-cache-") as cache:
        tmp = Path(td)
        _write_inputs(case, tmp)
        env = {k: v for k, v in os.environ.items() if k not in drop_env}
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


def check_corpus(corpus: str, native: Path | None = None, jobs: int | None = None) -> list[str]:
    """Run every case of `corpus` natively and compare with its golden. Returns the mismatches."""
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
        got = project(run_case(cases[cid], [str(native)]), want["level"], text)
        return None if got == want else _describe(cid, want, got)

    problems += [p for p in _pmap(one, ids, jobs or default_jobs()) if p]
    return problems


# --------------------------------------------------------------------------- harvest mode

_PERTURB = """#!/bin/sh
for a in "$@"; do case "$a" in --version|--build|-h|--help) exec "{real}" "$@";; esac; done
exec "{real}" --phase=0 --lucky=0 "$@"
"""


def _perturbed_cadical(workdir: Path) -> Path:
    real = os.environ.get("XIRYU_CADICAL") or shutil.which("cadical")
    if not real:
        raise FileNotFoundError("harvest needs CaDiCaL (XIRYU_CADICAL or `cadical` on PATH)")
    wrapper = workdir / "cadical"
    wrapper.write_text(_PERTURB.format(real=os.path.abspath(real)), encoding="utf-8")
    wrapper.chmod(0o755)
    return wrapper


def _full(out: dict) -> tuple:
    return out["rc"], out["stdout"], out["stderr"], out["files"]


def harvest_corpus(corpus: str, native: Path | None = None, jobs: int | None = None) -> tuple[dict, list[str]]:
    """Returns (golden document, disagreements). The golden holds only cases on which native,
    xiryu.py (Rust forge) and xiryu.py (pure-Python forge) agree byte for byte (normalized)."""
    if os.name == "nt":
        raise SystemExit("harvest runs on POSIX only (see the module docstring)")
    native = native or find_native_xiryu()
    text = CORPORA[corpus]
    cases = load_cases(corpus)
    py = [sys.executable, str(XIRYU_PY)]
    with tempfile.TemporaryDirectory(prefix="xiryu-golden-perturb-") as wd:
        pert = {"XIRYU_CADICAL": str(_perturbed_cadical(Path(wd)))}

        def one(case: dict):
            n1 = run_case(case, [str(native)])
            n2 = run_case(case, [str(native)], pert)
            prs = run_case(case, py, {"XIRYU_REQUIRE_RUST_FORGE": "1"}, drop_env=_FORGE_ENV)
            ppy = run_case(case, py, {"XIRYU_NO_RUST_FORGE": "1"}, drop_env=_FORGE_ENV)
            disagree = []
            for name, other in (("xiryu.py (Rust forge)", prs), ("xiryu.py (Python forge)", ppy)):
                if _full(other) != _full(n1):
                    disagree.append(_describe(f"{case['id']}: native vs {name}", project(n1, "exact", True),
                                              project(other, "exact", True), ("native", "xiryu.py")))
            level = next((lv for lv in LEVELS if project(n1, lv, text) == project(n2, lv, text)), None)
            return case["id"], n1, level, disagree

        results = _pmap(one, cases, jobs or default_jobs())
    doc = {"corpus": corpus, "cases": {}}
    problems = []
    for cid, n1, level, disagree in results:
        if disagree:
            problems += disagree
        elif level is None:
            problems.append(f"--- {cid}: exit code changes with a perturbed solver")
        else:
            doc["cases"][cid] = project(n1, level, text)
    return doc, problems


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--harvest", action="store_true", help="rewrite the goldens (refuses on any disagreement)")
    ap.add_argument("--corpus", action="append", choices=sorted(CORPORA), help="limit to these corpora")
    ap.add_argument("-j", "--jobs", type=int, default=None)
    args = ap.parse_args(argv)
    corpora = args.corpus or list(CORPORA)
    rc = 0
    for corpus in corpora:
        if args.harvest:
            doc, problems = harvest_corpus(corpus, jobs=args.jobs)
            levels = {lv: sum(1 for r in doc["cases"].values() if r["level"] == lv) for lv in LEVELS}
            print(f"[golden] {corpus}: {len(doc['cases'])} cases {levels}")
            if problems:
                rc = 1
                print("\n".join(problems))
                print(f"[golden] {corpus}: NOT written ({len(problems)} disagreements)")
                continue
            dump_json(GOLDEN_DIR / f"{corpus}.golden.json", doc)
        else:
            problems = check_corpus(corpus, jobs=args.jobs)
            print(f"[golden] {corpus}: {'OK' if not problems else f'{len(problems)} mismatches'}")
            if problems:
                rc = 1
                print("\n".join(problems))
    return rc


if __name__ == "__main__":
    sys.exit(main())
