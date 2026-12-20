"""Supplementary paired observation analysis, kept separate from the frozen primary study."""
from study import HERE, ROOT, EX, PY, OBS, observe, plans, dsfl_rank, sha
from argparse import Namespace
from pathlib import Path
import itertools
import subprocess
import json
import shutil
import tempfile
import shlex


def project(raw):
    return tuple((outcome, orders == [7], receipt == 7, events == [["submitted", 7]])
                 for outcome, receipt, orders, events in raw)


def groups(rows):
    classes = {}
    for key, row in rows.items():
        if "exclude" not in row:
            classes.setdefault(project(row["raw"]), []).append(key)
    return classes


def make(root, key, content):
    folder = root/key
    folder.mkdir()
    (folder/"app.py").write_text(content)
    shutil.copyfile(HERE/"probe.py", folder/"probe.py")
    base = PY + [str(folder/"probe.py"), sha(content)]
    raw, error = observe(base+["probe"])
    assert error is None
    return shlex.join(base+[str(ROOT/"sdk/python")]), project(raw)


def gate(bits):
    return {(1,1): "True", (0,0): "False", (1,0): "accepted", (0,1): "not accepted"}[bits]


def compare(root, past):
    source = (HERE/"behavior.py").read_text()
    cmd, clean = make(root, "original", source)
    assert clean == (("applied", True, True, True), ("rejected", True, True, True))
    variants, selected = [], {}
    for a,b,c,d in itertools.product((0,1), repeat=4):
        expected = (("applied", True, bool(a), bool(b)), ("rejected", True, bool(c), bool(d)))
        if expected == clean or expected in past:
            continue
        key = f"h{a}{b}{c}{d}"
        changed = source.replace('outbox[:] = [("submitted", order)]',
                  f'outbox[:] = [("submitted", order)] if {gate((b,d))} else []').replace(
                  'return accepted, order', f'return accepted, order if {gate((a,c))} else None')
        variant, trace = make(root, key, changed)
        assert trace == expected
        variants.append((key, variant))
        selected[key] = dict(trace=trace, sha=sha(changed))
    cases = json.loads((HERE/"cases.json").read_bytes())
    args = Namespace(domain="protocol", spec=EX/"model.dsl", cmd=cmd, timeout=10)
    hits = {}
    for label, obs in OBS.items():
        digest = plans.tp.digest(plans.runner._read_input(obs))
        docs = {k: dict(v, inputs=dict(v["inputs"], obs=digest)) for k, v in cases.items()}
        run, status = dsfl_rank.evaluate(args, obs, docs, variants, root/label)
        assert status == 0
        hits[label] = []
        for key, row in run["variants"].items():
            assert row["outcome"] != "unresolved"
            selected[key][label] = row
            if row["outcome"] == "detected":
                hits[label].append(key)
    return dict(outcomes=selected, hits=hits)


def main():
    assert __debug__
    subprocess.run(["sha256sum", "--check", "--quiet", "supplement.sha256"], check=True, cwd=HERE)
    data = json.loads((HERE/"results.json").read_bytes())
    old = {project(t) for t in data["previous"].values()}
    past = old.copy()
    result = {}
    for project_name in ("storage", "memory"):
        rows = data[project_name]["variants"]
        by_trace = groups(rows)
        past.update(by_trace)
        result[project_name] = [dict(keys=keys, trace=t, previous=t in old,
                                    detected=[g for g in OBS if rows[keys[0]][g]["outcome"] == "detected"])
                                for t, keys in by_trace.items()]
        for keys in by_trace.values():
            for label in OBS:
                assert len({rows[k][label]["outcome"] for k in keys}) == 1
    with tempfile.TemporaryDirectory() as td:
        result["supplement"] = compare(Path(td), past)
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    main()
