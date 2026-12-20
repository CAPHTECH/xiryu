import ast
import hashlib
import itertools
import json
import os
import re
import time
from pathlib import Path

from llama_cpp import Llama, LlamaGrammar

from common import base, git, ops, run


def methods(text, cls, names):
    node = next(
        n for n in ast.parse(text).body if isinstance(n, ast.ClassDef) and n.name == cls
    )
    return "\n".join(
        ast.unparse(n) for n in node.body if getattr(n, "name", "") in names
    )


review = json.loads(Path("source.json").read_text())
source = methods(
    Path("src/cachetools/__init__.py").read_text(),
    "TLRUCache",
    ["__setitem__", "__contains__", "expire", "clear"],
)
tests = methods(
    git("show", base + ":tests/test_tlru.py").decode(),
    "TLRUCacheTest",
    ["test_ttu", "test_ttu_expired"],
)
spec = Path("model.dsl").read_text()
commute = {frozenset(pair) for pair in review["structure"]["commuting"]}
pairs = [
    a + b
    for a, b in itertools.permutations(ops, 2)
    if frozenset([ops[a], ops[b]]) not in commute
]
diagnosis = (
    "Xiryu structure: all actions idempotent. Ordered pairs not certified commuting: "
    + ",".join(pairs)
)
task = (
    """Design short diverse regression tests of cache membership after each step. Two separate initially empty caches, capacity 2. Time starts at zero. put writes a value with TTL 1, zero writes with TTL 0, advance increments time by one, expire cleans up. Choose two five-letter sequences. No spaces. One sequence per line. Maximize chances of finding subtle implementation errors in another version. Alphabet: """
    + str(ops)
)
grammar = LlamaGrammar.from_string(
    'root ::= row "\\n" row\nrow ::= [A-G] [A-G] [A-G] [A-G] [A-G]', verbose=False
)
llm = Llama(
    model_path=os.environ["MODEL"],
    n_ctx=4096,
    n_threads=8,
    n_threads_batch=12,
    verbose=False,
)
with open("frozen.jsonl", "x") as f:
    for seed in [7, 19, 31]:
        for arm in "ABCDE":
            context = task + "\nImplementation:\n" + source
            for minimum, label, data in [
                ("B", "Unit examples", tests),
                ("C", "Protocol", spec),
                ("D", "Diagnostics", diagnosis),
            ]:
                if arm >= minimum:
                    context += "\n" + label + ":\n" + data
            record = {"seed": seed, "arm": arm, "turns": []}
            for t in range(2):
                prompt = (
                    "<|im_start|>user\n"
                    + context
                    + "\nReturn two test sequences only.<|im_end|>\n<|im_start|>assistant\n"
                )
                llm.reset()
                start = time.monotonic()
                out = llm(
                    prompt,
                    grammar=grammar,
                    temperature=0.65,
                    max_tokens=32,
                    seed=seed + t,
                )
                elapsed = time.monotonic() - start
                rows = out["choices"][0]["text"].splitlines()
                assert len(rows) == 2 and all(
                    re.fullmatch("[A-G]{5}", row) for row in rows
                )
                record["turns"].append(
                    {
                        "rows": rows,
                        "seconds": round(elapsed, 3),
                        "usage": out["usage"],
                        "prompt_sha256": hashlib.sha256(prompt.encode()).hexdigest(),
                    }
                )
                if not t:
                    context += (
                        "\nFirst draft: "
                        + str(rows)
                        + "\nReview and improve your draft."
                    )
                    if arm == "E":
                        start = time.monotonic()
                        result = run(rows)
                        assert result["status"] == "CONFORMS"
                        observed = [
                            "".join(
                                next(c for c, v in ops.items() if v == o["action"])
                                for o in case["observations"][1:]
                            )
                            for case in result["plan"]["results"]
                        ]
                        assert observed == rows
                        missing = [
                            p for p in pairs if not any(p in row for row in observed)
                        ]
                        record.update(
                            missing=missing,
                            feedback_seconds=round(time.monotonic() - start, 3),
                        )
                        context += (
                            "\nDevelopment conformance passed. Untested order-sensitive pair candidates: "
                            + ",".join(missing)
                        )
            print(json.dumps(record), file=f, flush=True)
            print(seed, arm, flush=True)
