"""Compare modules with the reference on seeded traces. distinguish.py TARGET_DIR SEEDS MODULE... prints JSON."""
from concurrent.futures import ProcessPoolExecutor
import importlib.util
import json
from pathlib import Path
import sys


def load(path, name):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


def trace(probe, module, seed):
    try:
        return json.dumps(probe.trace(module, seed), sort_keys=True)
    except Exception as exc:  # An unexpected crash is a difference unless the reference crashes too.
        return "crash " + type(exc).__name__


def differing(job):
    """Number of differing seeds and the first of them, stopping after 200 differences."""
    target, path, start, stop = job
    probe = load(Path(target, "probe.py"), "probe")
    reference, other = load(Path(target, "service.py"), "reference"), load(path, "candidate")
    found = []
    for seed in range(start, stop):
        expected = trace(probe, reference, seed)
        assert not expected.startswith("crash"), (target, seed, expected)
        if trace(probe, other, seed) != expected:
            found.append(seed)
            if len(found) == 200:
                break
    return path, found, seed + 1 - start


def main(target, seeds, *paths):
    step = 2500
    jobs = [(target, p, s, min(s + step, int(seeds))) for p in paths for s in range(0, int(seeds), step)]
    total = {p: dict(differs=0, tried=0, first=None) for p in paths}
    with ProcessPoolExecutor(16) as pool:
        for path, found, tried in pool.map(differing, jobs):
            row = total[path]
            row["differs"] += len(found)
            row["tried"] += tried
            if found and row["first"] is None:
                row["first"] = found[0]
    return {Path(p).stem: row for p, row in total.items()}


if __name__ == "__main__":
    print(json.dumps(main(*sys.argv[1:]), indent=1))
