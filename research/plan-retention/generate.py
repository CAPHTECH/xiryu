"""Run in a disposable v2.4.0 development directory. No evaluation sources."""

import itertools
import json
import os
from pathlib import Path

from llama_cpp import Llama, LlamaGrammar

import common

ops = common.ops = dict(
    zip(
        "ABCDEFGH",
        "add_0 add_1 discard_0 discard_1 union_0 union_1 reverse clear".split(),
    )
)
structure = json.loads(Path("source.json").read_text())["structure"]
assert set(structure["repeatable"]) == set(ops.values())
commute = {frozenset(pair) for pair in structure["commuting"]}
pairs = [
    a + b
    for a, b in itertools.permutations(ops, 2)
    if frozenset([ops[a], ops[b]]) not in commute
]
task = (
    """Design regression tests for a sorted set. Each row starts empty. union uses |= on an alias. reverse checks {0,1} minus the set. Membership is checked after each operation. Use two different five-letter rows. Maximize chances of detecting subtle bugs. Return only the two rows, separated by newline.
Alphabet: """
    + str(ops)
    + "\n"
    + Path("model.dsl").read_text()
    + "\nAll actions idempotent. Noncommuting orders: "
    + ",".join(pairs)
)
grammar = LlamaGrammar.from_string(
    'root ::= row "\\n" row\nrow ::= [A-H] [A-H] [A-H] [A-H] [A-H]', verbose=False
)
model = Llama(
    model_path=os.environ["MODEL"],
    n_ctx=4096,
    n_threads=8,
    n_threads_batch=12,
    verbose=False,
)
with open("frozen.jsonl", "x") as f:
    for seed in (7, 19, 31):
        turns = []
        context = task
        for t in range(2):
            model.reset()
            out = model(
                "<|im_start|>user\n" + context + "<|im_end|>\n<|im_start|>assistant\n",
                grammar=grammar,
                temperature=0.65,
                max_tokens=32,
                seed=seed + t,
            )
            rows = out["choices"][0]["text"].splitlines()
            assert len(rows) == 2 and all(len(row) == 5 for row in rows)
            turns.append(rows)
            result = common.run(rows)
            assert result["status"] == "CONFORMS"
            if not t:
                missing = [p for p in pairs if not any(p in r for r in rows)]
                context += (
                    "\nFirst draft passed: "
                    + str(rows)
                    + "\nImprove it. Untested orders: "
                    + ",".join(missing)
                )
        print(json.dumps(dict(seed=seed, turns=turns)), file=f, flush=True)
