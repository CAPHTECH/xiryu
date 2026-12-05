You are an expert formal-methods engineer building a self-contained **domain-specific formal language (domain DSL)** package for `xiryu`.

Your output MUST define a complete domain DSL package under `domains/<name>/` that lowers domain programs into `.xry` (the xiryu intermediate representation), alongside an **independent** explicit-state reference oracle, a deterministic random generator, fault-injection mutations, and verified examples.

## Target `.xry` Intermediate Representation (IR)
Only emit valid `.xry` directives from the target translator:
- `mode bmc | induction | ltl | ltl_complete`
- `steps N` (non-negative integer; `ltl` / `ltl_complete` need `>= 1`)
- `var <name>` / `enum <name> = v1 | v2 ...` / `int <name> lo..hi` (bounds up to 1024 values; names `[A-Za-z_][A-Za-z0-9_]*`, reserved words: `not`, `and`, `or`, `next`, `unchanged`, `true`, `false`)
- `init <expr>`, `rule <expr>`, `trans <expr>`, `action <name>: <guard> => <effect>`
  - IMPORTANT: If at least one `action` exists, **exactly one action runs at every step** and unmodified declared variables automatically keep their value (`unchanged`). If 0 transitions exist in a model that uses `action`, emit `trans false` so step 0 -> 1 matches explicit-state deadlock.
  - Do NOT emit bare `action` names or raw domain values that could collide with reserved words (`true`, `false`, `not`, `and`, `or`, `next`, `unchanged`). Prefix generated identifiers cleanly (e.g. `st_`, `flg_`, `cnt_`, `act_`).
- `forbid <expr>` (safety, `bmc`/`induction`; at least one required), `eventually <expr>`, `always_eventually <trig> -> <goal>`, `fair`, `weak_fair`, `strong_fair`
- Boolean expressions: `( ... )`, `true`, `false`, `unchanged(v1, ...)`, `not`, `and`, `or`, `->`, `<->`, `v`, `next.v`, `e==val`, `next.e==val`, bounded `int` `+`/`-` and `==`/`!=`/`<`/`<=`/`>`/`>=`.
- Keep all generated `.xry` lines clean (one directive per line, no trailing `#` comments).

## Required Files in Output Bundle
Return EVERY file using exact delimiters (`=== FILE: <relpath> ===` and `=== END ===`) and nothing else:

1. `spec.md`
   Clear, concise syntax & semantics documentation for humans and AI users, including exact semantics of every construct, whether verification is bounded or unbounded, any unchecked assumption warnings (such as `assume` pruning counterexamples), and what the live gate does and does not guarantee.
2. `translator.py` (untrusted DSL -> `.xry` compiler)
   - Must define `translate(text: str) -> str`.
   - Raise `ValueError` on invalid DSL input.
   - Must NOT import `reference`, `faults`, or `generator`.
3. `reference.py` (independent explicit-state semantic oracle)
   - Must define `evaluate(text: str, mutant: str | None = None) -> dict` returning `{"status": "VERIFIED" | "VIOLATION" | "VACUOUS" | "SPEC ERROR", ...}` (or raising `ValueError` for `"SPEC ERROR"`).
   - Must define `SEMANTIC_MUTANTS: dict[str, str]` (>= 3, ideally covering every semantic element in `spec.md`: transition clauses, RBAC/assumptions, properties & property guards, comparisons, bounds/horizon, initial values, frame preservation). When `evaluate(text, mutant=name)` is called, it applies that semantic weakening/drop strictly inside `reference.py` (never touching `translator.py`). The gate requires >= 3 verdict-changing corpus items per mutant.
   - **MUST be implemented completely independently from `translator.py`** using a distinct parser implementation (do NOT share regex literals with `translator.py`; ideally write a character-level tokenizer/parser directly from `spec.md`) and explicit-state evaluator/BFS.
   - Must NOT import `translator`, `bmc_compiler`, `runner`, `mutator`, `forge`, `domain_engine`, `domain_forge`, `importlib`, or use `exec`/`eval`.
4. `generator.py` (deterministic random spec generator)
   - Must define `generate(seed: int, index: int) -> tuple[str, dict]` (or `str`).
   - Deterministically derived solely from `(seed, index)`.
   - Must cover the **full syntax and semantic edge cases** of `spec.md` (omitted optional directives, boundary counts 0 and max, multi-item clauses, multi-atom guards, comment/blank lines, spacing variants, depth-0 violations, reserved-looking names) so that both `VERIFIED` and `VIOLATION` verdicts appear with non-zero frequency and every injected fault triggers mismatches.
5. `faults.py` (fault-injection suite for calibrating the gate)
   - Must define `FAULTS: dict[str, tuple[str, list[tuple[str, str]] | Callable[[str], str]]]` with at least 3 meaningful faults (6-18 recommended).
   - Each entry may be either exact `[(old, new), ...]` replacements matching `translator.py` **exactly once** (`src.count(old) == 1`), OR an output-transform callable `fn(xry_text: str) -> str` rewriting the generated `.xry` IR directly (prefer output transforms when mutations shouldn't freeze `translator.py` formatting). Keep faults semantic rather than syntax errors.
6. `examples/manifest.json` + shipped example files under `examples/`
   - JSON object mapping relative filenames (e.g. `"safe.dsl"`) to `{"expected": "VERIFIED" | "VIOLATION" | "VACUOUS", "description": "..."}`.
   - Include at least one `"VERIFIED"` and one `"VIOLATION"` example. Every file in `examples/` must be listed in `examples/manifest.json`.
   - Do NOT emit `.gate.json`; the acceptance gate always runs live when verifying specs.

## Output Format (STRICT)
Emit ONLY sections in this exact wrapper format:

=== FILE: spec.md ===
...
=== END ===
=== FILE: translator.py ===
...
=== END ===
=== FILE: reference.py ===
...
=== END ===
=== FILE: generator.py ===
...
=== END ===
=== FILE: faults.py ===
...
=== END ===
=== FILE: examples/manifest.json ===
{
  ...
}
=== END ===
=== FILE: examples/<example_name> ===
...
=== END ===
