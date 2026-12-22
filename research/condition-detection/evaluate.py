"""Replay frozen cases on every later revision of the package and attribute resolved disagreements.

evaluate.py REPO SEALED OUT NAME=CASES...   (REPO is a bare clone)
A case detects a revision when it disagrees identically twice on the parent and twice agrees after it.
"""
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory

from select_fixes import extract, git

HERE = Path(__file__).resolve().parent


def replay(tree, cases):
    proc = subprocess.run([sys.executable, "-B", HERE / "direct.py", cases], capture_output=True, text=True,
                          env=dict(os.environ, PYTHONPATH=str(tree)), timeout=900)
    if proc.returncode:
        return {"error": proc.stderr[-300:]}
    return {k: ("invalid" if "invalid" in v else [v["step"], v["kinds"], v["detail"]] if v["kinds"] else None)
            for k, v in json.loads(proc.stdout).items()}


def main():
    repo, sealed, out, *sets = sys.argv[1:]
    sealed = json.loads(Path(sealed).read_bytes())
    revs = git(repo, "log", "--no-merges", "--reverse", "--format=%H",
               f"{sealed['base']}..{sealed['head']}", "--", "tomlkit").split()
    with TemporaryDirectory() as temp:
        temp = Path(temp)
        merged = []
        for entry in sets:
            name, path = entry.split("=", 1)
            merged += [dict(c, id=f"{name}/{c['id']}") for c in json.loads(Path(path).read_bytes())]
        (temp / "cases.json").write_text(json.dumps(merged))
        points = [sealed["base"], *revs]
        # Between these points the package directory does not change, so the previous point is the parent source.
        for before, after in zip(points, revs):
            if subprocess.run(["git", "-C", repo, "diff", "--quiet", before, after + "^", "--", "tomlkit"]).returncode:
                raise ValueError("history is not linear for the package")
        for rev in points:
            (temp / rev).mkdir()
            extract(repo, rev, "tomlkit", temp / rev)
        with ThreadPoolExecutor(14) as pool:
            jobs = [[pool.submit(replay, temp / rev, temp / "cases.json") for _ in range(2)] for rev in points]
            runs = [[job.result() for job in pair] for pair in jobs]
    result = dict(python=sys.version.split()[0], revisions=points, broken=[r for r, pair in zip(points, runs) if any("error" in x for x in pair)],
                  candidates=[c["fix"] for c in sealed["candidates"]], cases={})
    for case in merged:
        name = case["id"]
        line = [pair[0].get(name, "missing") if pair[0].get(name) == pair[1].get(name) else "unstable" for pair in runs]
        fixed = [points[i] for i in range(1, len(points)) if isinstance(line[i - 1], list) and line[i] is None]
        moved = [points[i] for i in range(1, len(points))
                 if isinstance(line[i - 1], list) and isinstance(line[i], list) and line[i] != line[i - 1]]
        broke = [points[i] for i in range(1, len(points)) if line[i - 1] is None and isinstance(line[i], list)]
        # Only the first repair of a disagreement that already exists on the base counts as a latent defect.
        first = next((i for i, x in enumerate(line) if x is None), None)
        latent = [points[first]] if first and points[first] in fixed and all(isinstance(x, list) for x in line[:first]) else []
        result["cases"][name] = dict(base=line[0], head=line[-1], fixed_by=latent,
                                     later_repairs=[r for r in fixed if r not in latent],
                                     became_valid="invalid" in line and line[-1] != "invalid", moved_by=moved, broken_by=broke,
                                     unstable="unstable" in line)
    Path(out).write_text(json.dumps(result, indent=1) + "\n")
    print(len(points), "revisions", len(merged), "cases", len(result["broken"]), "broken revisions")


if __name__ == "__main__":
    main()
