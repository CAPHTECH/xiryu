"""Paired evaluation of frozen observation choices. No ranking on these results."""
from prepare import HERE, EX, ROOT, plans, diagnosis
from mutations import edits, sha
from argparse import Namespace
from pathlib import Path
import json
import shlex
import shutil
import subprocess
import sys
import tempfile

import dsfl_rank

PY = [sys.executable, "-B"]
OBS = dict(B=EX/"obs.toml", Q=HERE/"queued.toml", R=HERE/"receipt.toml", F=EX/"reviewed.toml")
MODES = ["unsaved", "missing_message", "missing_receipt", "both", "lost_on_retry"]


def observe(args):
    run = subprocess.run(args, capture_output=True, text=True, timeout=10)
    if run.returncode:
        return None, run.stderr.strip().splitlines()[-1]
    values = [json.loads(line) for line in run.stdout.splitlines()]
    assert len(values) == 2
    return values, None


def direct(folder, method):
    p = subprocess.run(PY+[folder/"unit.py", method], capture_output=True, text=True, timeout=10)
    return {(0, "passed"): "survived", (1, "failed"): "detected"}.get(
        (p.returncode, p.stdout.strip()), "unresolved")


def check_copy(root, key, source):
    folder = root/key
    folder.mkdir()
    (folder/"app.py").write_text(source)
    for file in ("unit.py", "driver.py"):
        shutil.copyfile(HERE/file, folder/file)
    driver = PY + [str(folder/"driver.py"), sha(source)]
    raw, error = observe(driver+["probe"])
    cmd = shlex.join(driver + [str(ROOT/"sdk/python")])
    return cmd, dict(raw=raw, error=error, unit=direct(folder, "test_order"),
                     notification=direct(folder, "test_notifications"))


def trial(root, project, previous, cases):
    source = (HERE/(project+".py")).read_text()
    cmd, clean = check_copy(root, "original", source)
    assert clean["raw"] and clean["notification"] == clean["unit"] == "survived"
    rows = {}
    variants = []
    for index, (edit, changed) in enumerate(edits(source), 1):
        key = project[0]+str(index).zfill(2)
        row = rows[key] = dict(edit=edit)
        try:
            compile(changed, "app.py", "exec")
            driver, info = check_copy(root, key, changed)
        except (SyntaxError, subprocess.TimeoutExpired) as exc:
            row["exclude"] = type(exc).__name__
            continue
        row.update(info)
        if info["raw"] is None or "unresolved" in [info["unit"], info["notification"]]:
            row["exclude"] = "execution_error"
            continue
        matched = [mode for mode, trace in previous.items() if trace == info["raw"]]
        if matched:
            row["exclude"] = "previous"
            row["matches"] = matched
            continue
        variants.append((key, driver))
    args = Namespace(domain="protocol", spec=EX/"model.dsl", cmd=cmd, timeout=10)
    checks = {}
    for label, obs in OBS.items():
        digest = plans.tp.digest(plans.runner._read_input(obs))
        docs = {k: dict(v, inputs=dict(v["inputs"], obs=digest)) for k, v in cases.items()}
        result, code = dsfl_rank.evaluate(args, obs, docs, variants, root/label)
        assert code == 0, result
        checks[label] = result["checks"]
        for key, run in result["variants"].items():
            rows[key][label] = run
            if run["outcome"] == "unresolved":
                rows[key]["exclude"] = "unresolved"
    # Replay the unchanged original after all variants, with all observations enabled.
    _, after = check_copy(root, "restored", source)
    assert clean == after and source == (HERE/(project+".py")).read_text()
    restored, status = dsfl_rank.evaluate(args, OBS["F"], docs, [], root/"restored-plans")
    assert status == 0 and restored["checks"] == checks["F"]
    return dict(source=sha(source), clean=clean, checks=checks, variants=rows, restored=after)


def main():
    assert __debug__
    subprocess.run(["sha256sum", "--check", "--quiet", "frozen.sha256"], check=True, cwd=HERE)
    cases = json.loads((HERE/"cases.json").read_bytes())
    previous = {name: observe(PY+[HERE/"previous.py", name])[0] for name in MODES}
    assert all(previous.values()) and len(set(map(str, previous.values()))) == len(MODES)
    data = dict(previous=previous)
    for project in ["storage", "memory"]:
        with tempfile.TemporaryDirectory() as td:
            data[project] = trial(Path(td), project, previous, cases)
    diagnosis.write(HERE/"results.json", data)


if __name__ == "__main__":
    main()
