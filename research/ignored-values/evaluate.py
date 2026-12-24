"""Measure protocol.md. evaluate.py EVIDENCE_DIR PYTHON XIRYU > results.json (EVIDENCE_DIR: dsfl-centered/evidence.zip, unpacked)"""
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory

HERE = Path(__file__).resolve().parent
ev, python, xiryu = Path(sys.argv[1]).resolve(), sys.argv[2], sys.argv[3]
grid = json.loads((ev / "grid.json").read_bytes())
# Not one of the sealed faults: a repeated capture charges the fixed fee again. Shows that the check can fire.
CONTROL = """now, params = self._clock.now(), ("capture", payment_id, amount, final)
        if done := self._replay(key, params, amount, now):
""", """            self._find(payment_id).fee += 30
"""
LOG = "\n        import service\n        service.log(request['op'], reply, request.get('action'))\n"


def run(job):
    """Status of `check.sh dsfl` and the log of every driver process, by its arguments and requests."""
    who, target, name = job
    impl = ev / f"target-{target}" / ("service.py" if name == "service" else f"faults/{'f01' if name == 'control' else name}.py")
    with TemporaryDirectory() as temp:
        suite, service, logs = (Path(temp, n) for n in ("suite", "service", "logs"))
        shutil.copytree(ev / f"suites/{who}/{target}", suite)
        service.mkdir(), logs.mkdir()
        shutil.copy(impl, service / "impl.py")
        if name == "control":
            source = (ev / "target-A/service.py").read_text()
            assert source.count(CONTROL[0]) == 1
            (service / "impl.py").write_text(source.replace(CONTROL[0], "".join(CONTROL)))
        shutil.copy(HERE / "shim.py", service / "service.py")
        adapter = suite / "stdio_driver.py"
        text = adapter.read_text()
        cut = "\n        print(json.dumps(reply), flush=True)"
        assert text.count(cut) == 1
        adapter.write_text(text.replace(cut, "\n        if request['op'] != 'handshake':" + LOG.replace("\n        ", "\n            ") + cut))
        env = dict(PATH=os.environ["PATH"], HOME=temp, LANG="C.UTF-8", SERVICE_DIR=str(service), PYTHON=python, XIRYU=xiryu,
                   PYTHONDONTWRITEBYTECODE="1", PYTHONHASHSEED="0", RAW_LOG=str(logs))
        proc = subprocess.run(["sh", "check.sh", "dsfl"], cwd=suite, env=env, capture_output=True, text=True, timeout=110)
        maps = {p.stem: set(re.findall(r"\$\.(\w+)", p.read_text())) for p in suite.glob("*obs*.toml")}
        out = {}
        for path in logs.iterdir():
            rows = [json.loads(line) for line in path.read_text().splitlines()]
            part = (rows[0]["argv"] or [""])[0][:3]
            seen = next((m for stem, m in maps.items() if part and stem.startswith(part)), None) or set().union(*maps.values())
            for row in rows:
                row["state"] = {k: v for k, v in row["state"].items() if k in seen}
            out[json.dumps([rows[0]["argv"], [r["action"] for r in rows]])] = rows
        return proc.returncode, out, (proc.stdout + proc.stderr)[-600:]


def moved(logs):
    """Per recorded item: steps that left the observed state unchanged, and how often the item changed on them."""
    steps, items = 0, Counter()
    for rows in logs.values():
        for before, after in zip(rows, rows[1:]):
            if after["op"] == "step" and before["state"] == after["state"]:
                steps += 1
                items.update(k for k in after["raw"] if before["raw"].get(k) != after["raw"][k])
    return steps, items


jobs = [(w, t, f"f{n:02}") for w in ("D1", "D2", "D3") for t in "AB" for n in range(1, 25)]
jobs = [j for j in jobs if all(s == 0 for s in grid[f"{j[0]}/{j[1]}/dsfl/{j[2]}"]["status"])]
jobs += [(w, "A", "control") for w in ("D1", "D2", "D3")]
clean = [(w, t, "service") for w in ("D1", "D2", "D3") for t in "AB"]
with ThreadPoolExecutor(8) as pool:
    done = dict(zip(clean + jobs, pool.map(run, clean + jobs)))
result = {}
for who, target, _ in clean:
    status, good, tail = done[who, target, "service"]
    assert status == 0, (who, target, tail)
    steps, items = moved(good)
    names = {k for rows in good.values() for r in rows for k in r["raw"]}
    row = result[f"{who}/{target}"] = dict(
        steps=sum(len(r) - 1 for r in good.values()), unchanged_state=steps, items=len(names),
        noisy={k: n for k, n in sorted(items.items())}, faults={})
    for w, t, name in jobs:
        if (w, t) == (who, target):
            status, bad, tail = done[w, t, name]
            same = set(bad) == set(good)
            visible = sorted({k for key in good if key in bad for a, b in zip(good[key], bad[key])
                              for k in names | set(b["raw"]) if a["raw"].get(k) != b["raw"].get(k)})
            hits = {k: n for k, n in sorted(moved(bad)[1].items()) if k not in items}
            row["faults"][name] = dict(status=status, same_requests=same, visible=visible, stutter=hits)
print(json.dumps(result, indent=1, ensure_ascii=False))
