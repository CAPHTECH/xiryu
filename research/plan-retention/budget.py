"""Use the frozen retained cases. Generate with the development version, then replay offline."""

import argparse
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile

from score import git, ops, plan, replay, spec, x


def guide(base, limit, *extra):
    cmd = [
        x,
        "test",
        "plan",
        "guide",
        "--domain",
        "protocol",
        "--max-steps",
        str(limit),
        base,
        *spec,
        "--report",
        "base-report.json",
        *extra,
    ]
    p = subprocess.run(cmd, stdout=subprocess.PIPE, check=False)
    assert p.returncode in (0, 3)
    return json.loads(p.stdout)


def propose(seed, rows, targets):
    from llama_cpp import LlamaGrammar

    grammar = LlamaGrammar.from_string(
        'root ::= row "\\n" row "\\n" row\nrow ::= [A-H] [A-H]', verbose=False
    )
    task = (
        "Propose three different two-letter tests for a sorted set. Each test starts empty. "
        "Union uses |= on an alias. Reverse checks {0,1} minus the set. "
        "Cover untested actions. Return only three lines. Alphabet: "
        + str(ops)
        + "\nExisting tests: "
        + str(rows)
    )
    result = {}
    for arm in ("control", "guided"):
        text = task
        if arm == "guided":
            text += "\nPrioritize these untested letters: " + ",".join(
                k for k, v in ops.items() if v in targets
            )
        model.reset()
        answer = model(
            "<|im_start|>user\n" + text + "<|im_end|>\n<|im_start|>assistant\n",
            grammar=grammar,
            temperature=0.65,
            max_tokens=32,
            seed=seed,
        )
        result[arm] = answer["choices"][0]["text"].splitlines()
    return result


def prepare(seed, turns):
    before, after = [plan(seed + str(i), rows) for i, rows in enumerate(turns)]
    base = Path(seed + "-base.json")
    p = subprocess.run(
        [
            x,
            "test",
            "plan",
            "compare",
            "--domain",
            "protocol",
            before,
            after,
            *spec,
            "--retain",
            base,
        ],
        stdout=subprocess.PIPE,
    )
    assert p.returncode in (0, 3)
    cases = json.loads(base.read_text())["cases"]
    alphabet = {v: k for k, v in ops.items()}
    rows = ["".join(alphabet[s["action"]] for s in case["steps"]) for case in cases]
    run = subprocess.check_output(
        [
            x,
            "conformance",
            "--domain",
            "protocol",
            *spec,
            "--cmd",
            "python3 -B driver.py",
            "--plan",
            base,
            "--check-properties",
            "--json",
        ]
    )
    Path("base-report.json").write_bytes(run)
    return base, rows, sum(map(len, rows)) + 2


parser = argparse.ArgumentParser(description=__doc__)
parser.add_argument("--generate", action="store_true")
args = parser.parse_args()
if args.generate:
    from llama_cpp import Llama

    model = Llama(
        model_path=os.environ["MODEL"],
        n_ctx=4096,
        n_threads=8,
        n_threads_batch=12,
        verbose=False,
    )
    proposals = {}
else:
    proposals = json.loads(Path("proposals.json").read_text())
results = {}
plans = {}
for sample in map(json.loads, Path("frozen.jsonl").read_text().splitlines()):
    seed = str(sample["seed"])
    base, rows, limit = prepare(seed, sample["turns"])
    initial = guide(base, limit)
    if args.generate:
        proposals[seed] = propose(int(seed), rows, initial["targets"])
        continue
    plans[seed + "-base"] = base
    for arm, candidates in proposals[seed].items():
        assert len(candidates) == 3 and all(len(r) == 2 for r in candidates)
        label = seed + "-" + arm
        pool = plan(label + "-pool", candidates)
        doc = json.loads(pool.read_text())
        for case in doc["cases"]:
            case["id"] = "extra/" + case["id"]
        pool.write_text(json.dumps(doc))
        out = Path(label + ".json")
        info = guide(base, limit, "--probes", pool, "--out", out)
        chosen = out if info["written"] else base
        subprocess.run(
            [x, "test", "plan", "compare", "--domain", "protocol", base, chosen, *spec],
            stdout=subprocess.PIPE,
            check=True,
        )
        assert replay(chosen, Path.cwd()) == "pass"
        plans[label] = chosen
        results[label] = dict(
            targets=initial["targets"],
            selected=info["selected"],
            steps=limit - info["remaining_steps"],
        )
if args.generate:
    with open("proposals.json", "x") as f:
        print(json.dumps(proposals, indent=2), file=f)
else:
    fix = "01242ace85227018708c6d81f742d330a74fc244"
    union = "94b7d8f6e1e3514db0a315e840677c1d99f0bf98"
    # The older union fix still contains the reverse defect. Keep whole-plan
    # results, and check the original failing case independently on both sides.
    for label in ("19-base", "19-control", "19-guided"):
        doc = json.loads(plans[label].read_text())
        case = doc["cases"][1]
        assert [step["action"] for step in case["steps"]] == [ops[c] for c in "AAACE"]
        single = Path(label + "-witness.json")
        single.write_text(json.dumps(dict(doc, cases=[case])))
        plans[label + "-witness"] = single
    for rev in (fix + "^", fix, union + "^", union):
        with tempfile.TemporaryDirectory() as temp:
            folder = Path(temp)
            subprocess.run(
                ["tar", "xf", "-"],
                input=git("archive", rev, "sortedcontainers"),
                cwd=folder,
                check=True,
            )
            for name in ("driver.py", "stdio_driver.py"):
                shutil.copy(name, folder)
            for label, path in plans.items():
                outcome = replay(path, folder)
                assert replay(path, folder) == outcome
                results.setdefault(label, {})[rev] = outcome
    Path("budget-results.json").write_text(json.dumps(results, indent=2) + "\n")
