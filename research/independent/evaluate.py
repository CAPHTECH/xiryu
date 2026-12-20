"""Reproduction only after opening the frozen evaluation set."""

import ast
import hashlib
import json
from pathlib import Path
import shlex
import shutil
import subprocess
import sys
import tempfile
import time

here = Path(__file__).resolve().parent
root = here.parents[1]
sys.path.insert(0, str(root / "scripts"))
from paired_evidence import compare

cli = root / "xiryu-forge-rs/target/release/xiryu"
repo = sys.argv[1]
start = "b12468329265c078eb582a375007f33ca9e92e3e"
end = "4998a257373f36e91edef7324572ed8df10f39d1"
apis = [
    "islice_extended",
    "peekable",
    "windowed",
    "ichunked",
    "chunked",
    "sliced",
    "seekable",
    "locate",
    "rlocate",
]
source = "more_itertools/more.py"
tests = "tests/test_more.py"
unit = """
import unittest,sys,json,more_itertools,test_more
from pathlib import Path
assert Path(more_itertools.__file__).resolve().parent == Path.cwd()/'more_itertools'
suite=unittest.defaultTestLoader.loadTestsFromTestCase(getattr(test_more,sys.argv[1]))
r=unittest.TextTestRunner().run(suite)
print(json.dumps(dict(n=r.testsRun,skips=len(r.skipped),errors=[t.id() for t,_ in r.errors],
                      failed=[t.id() for t,_ in r.failures])))
"""


def git(*args):
    return subprocess.check_output(["git", "-C", repo, *args])


def definitions(rev, path):
    return {
        node.name.lower().replace("_", ""): (node.name, ast.dump(node))
        for node in ast.parse(git("show", rev + ":" + path)).body
        if isinstance(node, (ast.FunctionDef, ast.ClassDef))
    }


def select(rev):
    old, new, prev, post = [
        definitions(r, p) for p in (source, tests) for r in (rev + "^", rev)
    ]
    for api in apis:
        name = api.replace("_", "")
        if name not in old or name not in new or old[name] == new[name]:
            continue
        for key in [name + "tests", name + "test"]:
            if key in prev and key in post and prev[key] != post[key]:
                return api, prev[key][0]


def execute(cmd, folder, is_unit):
    try:
        p = subprocess.run(cmd, cwd=folder, timeout=30, capture_output=True)
        d = json.loads(p.stdout)
    except (ValueError, subprocess.TimeoutExpired):
        return ["error"]
    if is_unit:
        if p.returncode or not d["n"] or d["errors"] or d["skips"]:
            return ["error", d]
        return ["fail" if d["failed"] else "pass", d]
    if p.returncode == 0 and d["status"] == "CONFORMS":
        return ["pass"]
    v = d.get("violation") or {}
    if (
        p.returncode == 1
        and d["status"] == "CONFORMANCE_VIOLATED"
        and v.get("reason_code") == "EFFECT_MISMATCH"
    ):
        return ["fail", v["episode"], v["step"]]
    return ["error", d.get("status"), v.get("reason_code")]


def run(rev, api, cls):
    result = dict(id=rev, api=api, runs={})
    for version in (rev + "^", rev):
        with tempfile.TemporaryDirectory() as td:
            folder = Path(td)
            subprocess.run(
                ["tar", "xf", "-"],
                input=git("archive", version, "more_itertools"),
                cwd=folder,
                check=True,
            )
            shutil.copy(here / "driver.py", folder)
            shutil.copy(root / "examples/conformance/payment/stdio_driver.py", folder)
            for method, ref in [
                ("unit", rev + "^"),
                ("confirmation", rev),
                ("basic", None),
                ("extended", None),
            ]:
                if ref:
                    (folder / "test_more.py").write_bytes(
                        git("show", ref + ":" + tests)
                    )
                    cmd = [sys.executable, "-B", "-c", unit, cls]
                else:
                    plan = "plan1.json" if method == "basic" else "plan2.json"
                    cmd = [
                        cli,
                        "conformance",
                        "--domain",
                        "protocol",
                        here / "model.dsl",
                        here / "obs.toml",
                        "--plan",
                        here / plan,
                        "--check-properties",
                        "--cmd",
                        shlex.join(
                            [sys.executable, "-B", str(folder / "driver.py"), api]
                        ),
                        "--json",
                    ]
                t = time.monotonic()
                pair = [execute(cmd, folder, bool(ref)) for _ in range(2)]
                result["runs"].setdefault(method, []).append(
                    dict(
                        status=pair[0][0] if pair[0] == pair[1] else "unstable",
                        evidence=pair,
                        ms=round(1000 * (time.monotonic() - t)),
                    )
                )
    for method, sides in result["runs"].items():
        a, b = [v["status"] for v in sides]
        result[method] = a == "fail" if a in ("fail", "pass") and b == "pass" else None
    if result["confirmation"] is not True:
        result["reason"] = "no confirmed assertion regression"
        result["unit"] = result["basic"] = result["extended"] = None
    return result


later = sys.argv[2:] == ["--later"]
if later:
    start, end = end, "38a26e64cb4527d8130cc1c64bb182cd3841946e"
for line in (here / "reproduction.sha256").read_text().splitlines():
    expected, path = line.split()
    if hashlib.sha256((root / path).read_bytes()).hexdigest() != expected:
        sys.exit("changed frozen input " + path)
filters = [] if later else ["-i", r"--grep=fix\|bug"]
revs = git("rev-list","--no-merges",*filters,start+".."+end,"--",source).decode().split()
assert len(revs) == (239 if later else 52)
assert not later or set(revs).isdisjoint(json.loads((here/"results.json").read_text())["population"])
rows = []
seen = set()
for rev in sorted(revs):
    if tests not in git("diff", "--name-only", rev + "^", rev).decode().splitlines():
        continue
    try:
        match = select(rev)
    except SyntaxError as exc:
        rows.append(dict(id=rev, reason=str(exc)))
        continue
    if match:
        delta = git("diff", rev + "^", rev, "--", source)
        patch = subprocess.check_output(
            ["git", "patch-id", "--stable"], input=delta
        ).split()[0]
        if patch not in seen:
            seen.add(patch)
            rows.append(run(rev, *match))
summary = compare(rows, ["unit", "basic", "extended"])
print(json.dumps(dict(population=revs, rows=rows, summary=summary), indent=2))
