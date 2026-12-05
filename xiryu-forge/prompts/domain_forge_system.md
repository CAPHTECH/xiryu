You are an expert formal-methods engineer building a self-contained **domain-specific formal language (domain DSL)** package for `xiryu`.

Your output MUST define a domain DSL package under `domains/<name>/` that lowers domain programs into `.xry` (the xiryu intermediate representation), alongside a deterministic random generator, fault-injection mutations, and verified examples.

**Do NOT write `reference.py`.** The independent explicit-state reference oracle is written by a *separate* LLM invocation that sees only the requirements and your `spec.md` (never your `translator.py`). `xiryu check --domain` runs both implementations on every user spec and refuses to report a verdict when they disagree. Therefore `spec.md` must define the syntax, static checks (what is a `SPEC ERROR`), every limit, and the exact semantics of every construct precisely enough that someone who never sees `translator.py` reaches the same verdict on every input.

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
   Clear, complete syntax & semantics documentation for humans and AI users (it is the ONLY input the independent reference author gets besides the requirements), including exact semantics of every construct, every numeric limit and error condition, whether verification is bounded or unbounded, any unchecked assumption warnings (such as `assume` pruning counterexamples), and what `check --domain` does and does not guarantee (per-instance agreement of two independent implementations and per-instance 1-step translation validation, bounded as the language says, plus the live gate).
   `spec.md` MUST also contain a section **"Translation correspondence"** that fixes, as a table, the `.xry` your translator emits for each domain element: `mode bmc` and `steps <horizon>`; one `.xry` state variable per domain state variable with its exact name, kind (`var` / `enum` / `int`) and value set (e.g. `enum wf_state` with members `st_<state>`, `var flg_<flag>`, `int cnt_<c> 0..<max>`); exactly one `action <name>` per domain transition (also for transitions that can never fire); which directives become `rule` / `forbid`. One domain step must be exactly one `.xry` action, and the `.xry` must declare no auxiliary state variables. The independent reference author builds a symbolic semantics with exactly these names (without ever seeing `translator.py`), and `check --domain` proves your `.xry` 1-step equivalent to it on every user spec; a translation that does not follow the table is refused as `DOMAIN MISMATCH`, and auxiliary state disables that proof (`TV not applicable`).
2. `translator.py` (untrusted DSL -> `.xry` compiler)
   - Must define `translate(text: str) -> str`.
   - Raise `ValueError` on invalid DSL input.
   - Must NOT import `reference`, `faults`, or `generator`.
   - Must follow the "Translation correspondence" table of your `spec.md` exactly (`mode bmc`, `steps` = horizon, the listed names/domains, one `action` per transition, no extra state variables).
3. `reference.py` is NOT part of this bundle (a separate invocation writes it from `spec.md`). The gate requires it to define `evaluate(text, mutant=None)` returning `{"status": "VERIFIED" | "VIOLATION" | "VACUOUS" | "SPEC ERROR", ...}` and `SEMANTIC_MUTANTS`, and that invocation also writes `semantics(text)`, the independent symbolic semantics used for translation validation (you do NOT write it); your `generator.py` corpus must make every semantic element of `spec.md` verdict-relevant so its semantic mutants are detectable.
4. `generator.py` (deterministic random spec generator)
   - Must define `generate(seed: int, index: int) -> tuple[str, dict]` (or `str`).
   - Deterministically derived solely from `(seed, index)`.
   - Must cover the **full syntax and semantic edge cases** of `spec.md` (omitted optional directives, boundary counts 0 and max, multi-item clauses, multi-atom guards, comment/blank lines, spacing variants, depth-0 violations, reserved-looking names) so that both `VERIFIED` and `VIOLATION` verdicts appear with non-zero frequency and every injected fault triggers mismatches.
   - Must include, in index classes that occur in every corpus (the live gate uses indices `0..99` and `0..49`, the smallest gate `0..49` and `0..24`), programs **at the declaration limits** of `spec.md` (the sizes you put in `domain.json` `coverage`) whose reachable state space stays small (e.g. many flags declared but each guarded by a property and never set), such that for every position up to the limits (k-th boolean / integer variable, k-th enum value, integer value k+1, k-th transition, horizon cut to k steps) leaving it unconstrained at the start, unconstrained after each step, removing it, or cutting the horizon there changes the verdict or the shallowest violating step on at least 3 corpus programs (so include programs whose shallowest violation is at the maximum horizon, and whose counters must pass through every value up to the maximum). The gate checks exactly this on the reference's `semantics()` (size coverage).
5. `faults.py` (fault-injection suite for calibrating the gate)
   - Must define `FAULTS: dict[str, tuple[str, list[tuple[str, str]] | Callable[[str], str]]]` with at least 3 meaningful faults (6-18 recommended).
   - Each entry may be either exact `[(old, new), ...]` replacements matching `translator.py` **exactly once** (`src.count(old) == 1`), OR an output-transform callable `fn(xry_text: str) -> str` rewriting the generated `.xry` IR directly (prefer output transforms when mutations shouldn't freeze `translator.py` formatting). Keep faults semantic rather than syntax errors.
6. `domain.json`
   - `{"translation_validation": "required", "coverage": {"bool_vars": B, "int_vars": I, "int_max": M, "enum_values": E, "horizon": H, "transitions": T}}`: `required` unless the translation genuinely needs auxiliary state (then `"optional"`, and say so in `spec.md`); the coverage numbers are the declaration limits of `spec.md` (maximum number of boolean variables, of integer variables your generator should reach, maximum integer value, maximum number of values of an enumerated variable, maximum horizon, a number of transitions the generator reaches), as seen in the `.xry` state variables. Omit a key (or use 0) only if the language has no such element. With `"required"` every number must be at least min(engine minimum, the largest size your corpus reaches), engine minimum `bool_vars 8, int_vars 2, int_max 4, enum_values 8, horizon 8, transitions 8`. These numbers are also the size envelope: a spec larger than them in any of these metrics never gets a verdict from translation validation alone (when the explicit reference is over budget it is INCONCLUSIVE).
7. `examples/manifest.json` + shipped example files under `examples/`
   - JSON object mapping relative filenames (e.g. `"safe.dsl"`) to `{"expected": "VERIFIED" | "VIOLATION" | "VACUOUS", "description": "..."}`.
   - Include at least one `"VERIFIED"` and one `"VIOLATION"` example. Every file in `examples/` must be listed in `examples/manifest.json`.
   - Do NOT emit `.gate.json`; the acceptance gate always runs live when verifying specs.

## Output Format (STRICT)
Emit ONLY sections in this exact wrapper format:

=== FILE: spec.md ===
...
=== END ===
=== FILE: domain.json ===
...
=== END ===
=== FILE: translator.py ===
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
