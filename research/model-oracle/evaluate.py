"""Replay frozen proposals on every later revision and credit fixes that move the first failure on.

evaluate.py REPO SEALED LIBRARY OUT NAME=PROJECT_DIR...
"""
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import sys
from tempfile import TemporaryDirectory

from run_cases import replay
from select_fixes import extract, git


def credits(line):
    """Indexes where the first failure present on the base passes. line: position, None (pass) or "?"."""
    out, now = [], line[0]
    for i, at in enumerate(line[1:], 1):
        if not isinstance(now, int) or now < 1 or isinstance(at, str) or at == 0:
            break
        if at is None or at > now:
            out.append(i)
        elif at < now:
            break
        now = at
    return out


def main():
    repo, sealed, library, out, *sets = sys.argv[1:]
    sealed = json.loads(Path(sealed).read_bytes())
    package = sealed["package"]
    revs = git(repo, "log", "--no-merges", "--reverse", "--format=%H", f"{sealed['base']}..{sealed['head']}", "--",
               package).split()
    points = [sealed["base"], *revs]
    projects = dict(s.split("=", 1) for s in sets)
    with TemporaryDirectory() as temp:
        for before, after in zip(points, revs):
            if git(repo, "diff", "--name-only", before, after + "^", "--", package).strip():
                raise ValueError("history is not linear for the package")
        for rev in points:
            os.mkdir(f"{temp}/{rev}")
            extract(repo, rev, f"{temp}/{rev}", package)
        home = Path(package).parent
        with ThreadPoolExecutor(28) as pool:
            jobs = {(who, rev, k): pool.submit(replay, library, Path(temp, rev, home), Path(p).resolve())
                    for who, p in projects.items() for rev in points for k in (1, 2)}
            runs = {key: job.result() for key, job in jobs.items()}
    known, cases = {c["fix"] for c in sealed["candidates"]}, {}
    for who in projects:
        for name in runs[who, points[0], 1]:
            line = []
            for rev in points:
                a, b = (runs[who, rev, k].get(name, {"at": "?"}).get("at") for k in (1, 2))
                line.append(a if a == b else "?")
            found = [points[i] for i in credits(line)]
            cases[f"{who}/{name}"] = dict(base=line[0], head=line[-1], fixes=[f for f in found if f in known],
                                          other=[f for f in found if f not in known], unstable="?" in line,
                                          detail=runs[who, points[-1], 1][name].get("detail") if line[-1] else None)
    Path(out).write_text(json.dumps(dict(python=sys.version.split()[0], revisions=points, candidates=sorted(known),
                                         cases=cases), indent=1, ensure_ascii=False) + "\n")
    print(len(points), "revisions", len(cases), "cases")


if __name__ == "__main__":
    main()
