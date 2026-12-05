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
   Clear, concise syntax & semantics documentation for humans and AI users, including an explicit note on what the acceptance gate does and does not guarantee.
2. `translator.py` (untrusted DSL -> `.xry` compiler)
   - Must define `translate(text: str) -> str`.
   - Raise `ValueError` on invalid DSL input.
   - Must NOT import `reference`, `faults`, or `generator`.
3. `reference.py` (independent explicit-state semantic oracle)
   - Must define `evaluate(text: str) -> dict` returning `{"status": "VERIFIED" | "VIOLATION" | "VACUOUS" | "SPEC ERROR", ...}` (or raising `ValueError` for `"SPEC ERROR"`).
   - **MUST be implemented completely independently from `translator.py`** (own parser + own explicit-state evaluator/BFS).
   - Must NOT import `translator`, `bmc_compiler`, `runner`, `mutator`, `forge`, `domain_engine`, `domain_forge`, `importlib`, or use `exec`/`eval`.
4. `generator.py` (deterministic random spec generator)
   - Must define `generate(seed: int, index: int) -> tuple[str, dict]` (or `str`).
   - Deterministically derived solely from `(seed, index)`.
   - Must generate diverse valid (and optionally targeted invalid) domain programs exercising EVERY construct in your DSL so that both `VERIFIED` and `VIOLATION` verdicts appear with non-zero frequency and every injected fault triggers mismatches.
5. `faults.py` (fault-injection suite for calibrating the gate)
   - Must define `FAULTS: dict[str, tuple[str, list[tuple[str, str]]]]` with at least 3 meaningful faults (4-8 recommended).
   - Each `(old, new)` replacement MUST match `translator.py` **exactly once** (`src.count(old) == 1`) and represent a realistic semantic bug in `translator.py` (e.g., dropping a guard, inverting a condition, omitting a frame/effect, off-by-one bound) rather than a syntax error.
6. `examples/manifest.json` + shipped example files under `examples/`
   - JSON object mapping relative filenames (e.g. `"safe.dsl"`) to `{"expected": "VERIFIED" | "VIOLATION" | "VACUOUS", "description": "..."}`.
   - Include at least one `"VERIFIED"` and one `"VIOLATION"` example. Every file in `examples/` must be listed in `examples/manifest.json`.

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
