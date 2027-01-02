"""Rerun the current list checks on the M42 pairs and compare them with the frozen results."""
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory

from measure import CHECKS, HERE, TARGETS, comparison_report, pick, run

# Self-extension reaches the resource limit by design and has its own oracle.
NAMES = [name for name in CHECKS if name != "self_extend"]


def rerun(repos, pythons, templates, line, row):
    key, fix, parent, before, after = line.split()
    label, mode = row["loaded"].split()
    sides = []
    for revision, path in ((parent, before), (fix, after)):
        with TemporaryDirectory() as tmp:
            data = subprocess.run(["git", "-C", f"{repos}/{TARGETS[key][0]}", "archive", revision, "--",
                                   path.split("/")[0]], check=True, stdout=subprocess.PIPE).stdout
            subprocess.run(["tar", "-x", "-C", tmp], input=data, check=True)
            if not sides:
                suggested = pick(comparison_report(Path(tmp) / path)["test_candidates"], TARGETS[key][3])
            sides.append(run(pythons[label], mode, Path(tmp), key, path,
                             [(templates[name], CHECKS[name][2]) for name in NAMES]))
    return suggested, sides


def main(repos, new, mixed, old):
    repos = Path(repos).resolve()
    pythons = {label: str(Path(path).absolute())
               for label, path in (("3.11-new", new), ("3.11-old", mixed), ("3.9-old", old))}
    rows = list(map(json.loads, (HERE / "results.jsonl").open()))
    jobs = [(line, row) for line, row in zip((HERE / "changes.pairs").read_text().splitlines(), rows)
            if row["loaded"]]
    with TemporaryDirectory() as tmp:
        source = Path(tmp) / "template.py"
        source.write_text("class Template(list): pass\n")
        templates = pick(comparison_report(source)["test_candidates"], "Template")
    suggestions, outcomes, separated = Counter(), Counter(), []
    with ThreadPoolExecutor(16) as pool:
        results = pool.map(lambda job: rerun(repos, pythons, templates, *job), jobs)
        for (line, row), (suggested, sides) in zip(jobs, results):
            frozen = {item["check"]: item for item in row["checks"]}
            for name, item in frozen.items():
                suggestions[row["target"], item["now"], name in suggested] += 1
            for name, parent, after in zip(NAMES, *sides):
                for was, now in ((frozen[name]["parent"], parent), (frozen[name]["after"], after)):
                    if (was == "pass") != (now == "pass"):
                        outcomes[row["target"], name, "pass" if was == "pass" else "fail",
                                 "pass" if now == "pass" else "fail"] += 1
                if parent != "pass" and after == "pass":
                    separated.append(f"{row['fix'][:8]} {name}{'' if name in suggested else ' (not suggested)'}")
    print("suggestions (class, M42, now):")
    for key, count in sorted(suggestions.items()):
        if key[1] != key[2]:
            print(" ", *key, count)
    print("changed outcomes (class, check, M42, now):")
    for key, count in sorted(outcomes.items()):
        print(" ", *key, count)
    print("parent-only failures:", *sorted(separated), sep="\n  ")


if __name__ == "__main__":
    main(*sys.argv[1:])
