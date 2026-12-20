"""Shared prompt and fixed seeds, standalone extraction before exposing the menu."""
import json
import os
from pathlib import Path
import sys
from llama_cpp import Llama, LlamaGrammar
from review import contracts, HERE

api = contracts(sys.argv[1])
cases = json.loads((HERE/"cases.json").read_text())
report = json.loads((HERE/"diagnosis.json").read_text())
spec = "\n".join(f"{name}:{line} {doc}" for name, (line, doc) in api.items()
                 if name in {case[1] for case in cases.values()})
common = f"""{spec}
Model: { (HERE/'signal.dsl').read_text() }
Current tests and their only observations: { (HERE/'baseline.json').read_text() }
Review this notification API for missing test coverage."""
checklist = "Check multiplicity, boundaries, failures, effects, time, concurrency, identity, lifecycle."
menu = "\n".join(f"{k}: {v[2]}" for k,v in cases.items())
gaps = "\n".join(f"{k}: model={r['model']} executed={r['executed']} "
                 f"unobserved={r['unobserved']} outcome={r['effect']}" for k,r in report.items())
if "--reverse" in sys.argv:
    menu = "\n".join(reversed(menu.splitlines()))
    gaps = "\n".join(reversed(gaps.splitlines()))
llm = Llama(model_path=os.environ["MODEL"], n_ctx=4096, n_threads=8, n_threads_batch=12, verbose=False)


def ask(question, seed, grammar=None, budget=180):
    prompt = f"<|im_start|>user\n{common}\n{question}<|im_end|>\n<|im_start|>assistant\n"
    llm.reset()
    return llm(prompt, seed=seed, temperature=0.65, grammar=grammar,
               max_tokens=budget)["choices"][0]["text"]


if "--reverse" not in sys.argv:
    free = ask("List four missing scenarios with public method names and line numbers. No code.", 7)
    print(json.dumps(dict(free=free)), flush=True)
grammar = LlamaGrammar.from_string('root ::= ' + ' " " '.join(['[A-P]']*16), verbose=False)
for seed in (7,19):
    for arm, advice in [("A",""), ("C",checklist), ("X",checklist+"\n"+gaps)]:
        q = f"""{menu}
{advice}
Rank the 16 test IDs by likely new bug detection. Prioritize untested cases. Each letter once."""
        raw = ask(q, seed, grammar, 64)
        print(json.dumps(dict(seed=seed, arm=arm, raw=raw)), flush=True)
