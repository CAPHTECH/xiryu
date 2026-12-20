"""Run with the local Qwen GGUF, without access to implementation or later docs in prompts."""
import os
import sys
import json
from pathlib import Path
from hashlib import sha256
from llama_cpp import Llama, LlamaGrammar

spec = Path(sys.argv[1]).read_bytes()
assert sha256(spec).hexdigest() == "9e4a02a9e9603d469286f615afd2a58fb7bc73f2dc2f5723964b2f11cca998a4"
lines = spec.decode().splitlines()
excerpt = "\n".join(f"{i+235}: {lines[i-1]}" for a,b in [(198,205),(272,273),(283,286),(564,583)]
                    for i in range(a,b+1))
llm = Llama(model_path=os.environ["MODEL"], n_ctx=4096, n_threads=8, n_threads_batch=12, verbose=False)
task = """Synchronous two-state Machine, starts A. F advances A to B, G returns B to A (otherwise invalid).
In either state I is internal, R reflexive, C fails its condition for going to B,
E raises in before going to B, L raises in after going to A.
We currently observe only state. Each test starts fresh."""
grammar = LlamaGrammar.from_string('root ::= ' + ' "\\n" '.join(['word']*16) +
                                   '\nword ::= [FGIRCEL] [FGIRCEL] [FGIRCEL] [FGIRCEL]', verbose=False)
def ask(request, cap, constraint=None):
    llm.reset()
    prompt = f"<|im_start|>user\n{excerpt}\n{task}\n{request}<|im_end|>\n<|im_start|>assistant\n"
    return llm(prompt, temperature=0.45, seed=19, max_tokens=cap, grammar=constraint)["choices"][0]["text"]

with open("ai.json", "x") as out:
    review = ask("From the spec identify three missing observations or obligations in our state-only model. Cite line numbers. Be concise.", 220)
    words = ask("Choose 16 diverse four-letter sequences of triggers to expose regressions. One word per line.", 128, grammar).splitlines()
    assert len(words) == 16
    extract = ask("Copy three exact short phrases from the numbered text about callbacks invisible to state-only tests. Include the source number of each phrase. Do not infer new rules.", 180)
    json.dump(dict(review=review, words=words, extract=extract), out, indent=2)
