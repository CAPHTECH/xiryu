# External DSFL Frontend Plugins (`xiryu-frontend/v1`)

`xiryu` supports arbitrary custom DSFL syntax via the zero-dependency
`xiryu-frontend/v1` JSON-over-stdio protocol (Issue #426). `xiryu` ships no
Wasm runtime, no embedded scripting engine, and no extra Rust crate
dependencies (`serde` is not used).

> **Security warning:** `xiryu` executes external stdio plugins
> **unsandboxed**. Every subprocess launch prints a sanitized warning line to
> stderr before executing:
>
> `[xiryu] WARNING: unsandboxed external stdio plugin execution (<role>): <cmd> (xiryu provides no OS sandbox or Wasm runtime; isolate untrusted plugins externally)`
>
> To run untrusted plugins safely, isolate them outside `xiryu` using an OS
> sandbox, container, or an external Wasm host wrapper executable referenced in
> the manifest's `command` / `translator` / `reference` argv.

## Manifest format (TOML)

### Tier 1: single external frontend (lowering unproved)

```toml
[plugin]
protocol = "xiryu-frontend/v1"
mode = "tier1"
command = ["python3", "tier1_plugin.py"]

[limits] # optional; all values must be > 0
timeout_ms = 30000
max_stdout_bytes = 16777216
max_stderr_bytes = 65536
max_json_depth = 64
max_json_nodes = 65536
max_diagnostic_chars = 512
```

### Tier 2: two distinct commands (direct 1-step DRAT TV)

```toml
[plugin]
protocol = "xiryu-frontend/v1"
mode = "tier2"
domain = "sample_kv_sm"
translator = ["python3", "tier2_translator.py"]
reference = ["python3", "tier2_reference.py"]

[limits] # optional
timeout_ms = 30000
```

`translator` and `reference` must be non-empty and distinct command arrays;
identical `argv` lists fail closed with exit code `2`. Shared interpreters with
distinct script/argument lists (such as `python3`) are permitted;
`distinct_commands: true` records only that `translator.argv != reference.argv`
and does **not** prove distinct underlying binaries or independent authors.

Relative `argv[0]` paths containing a path separator are resolved relative to
the manifest directory, and the subprocess working directory is set to the
manifest directory.

## Wire protocol (`xiryu-frontend/v1`)

Requests (single JSON object on stdin, then EOF):

- Tier 1 (`compile`):
  `{"protocol":"xiryu-frontend/v1","mode":"tier1","op":"compile","source":"...","source_name":"..."}`
- Tier 2 Path A (`lower`):
  `{"protocol":"xiryu-frontend/v1","mode":"tier2","op":"lower","source":"...","source_name":"..."}`
- Tier 2 Path B (`semantics`):
  `{"protocol":"xiryu-frontend/v1","mode":"tier2","op":"semantics","source":"...","source_name":"..."}`

Responses (single strict UTF-8 JSON object on stdout; duplicate keys, lone
surrogates, non-finite numbers, extreme exponents, depth `> max_json_depth`, and
node counts `> max_json_nodes` fail closed with exit `2`):

- Error: `{"protocol":"xiryu-frontend/v1","ok":false,"error_kind":"...","message":"..."}`
- Tier 1 success: `{"protocol":"xiryu-frontend/v1","ok":true,"schema_toml":"...","dsl_text":"...","origin":"..."}`
  (`origin` matches `^[A-Za-z0-9][A-Za-z0-9._:/-]*$`).
- Tier 2 Path A success: `{"protocol":"xiryu-frontend/v1","ok":true,"schema_toml":"...","dsl_text":"..."}`
  (must **not** include non-null `origin` or `#: x.frontend.origin:`).
- Tier 2 Path B success: `{"protocol":"xiryu-frontend/v1","ok":true,"semantics":{...}}`
  (`semantics` matches `BSemantics::from_json_at`). Duplicate `vars[*].name`,
  duplicate `transitions[*].name`, and duplicate values within any non-bool
  `vars[*].values` fail closed with `InvalidSemantics` (exit `2`) before TV
  runs. Duplicate transition display `label` values remain permitted because
  correspondence keys transitions by `name`.

## CLI usage & supported commands

Pass `--frontend-plugin <manifest.toml>` (cannot be combined with `--domain`):

- `xiryu check --frontend-plugin <manifest.toml> [--json] [--json-out PATH] [--evidence] [--emit-xry PATH] <spec...>`
- `xiryu meta --frontend-plugin <manifest.toml> [--json-out PATH] <spec>`
- `xiryu refine --frontend-plugin <manifest.toml> <design> <req> <map>`
- `xiryu diff --frontend-plugin <manifest.toml> [--json] <old> <new>`
- `xiryu structure --frontend-plugin <manifest.toml> <spec>`
- `xiryu capability --frontend-plugin <manifest.toml> [--json] <spec>`
- `xiryu ambiguity --frontend-plugin <manifest.toml> [--json] <spec>`
- `xiryu prove --frontend-plugin <manifest.toml> ...` — rejected cleanly with exit `2` without spawning any plugin.

## Assurance, evidence, and limits

- **Tier 1 (`external_frontend`):** discloses `origin` in `[xiryu] Assurance:`,
  `[xiryu] Scope: ...; unmodeled:`, optional `frontend_origins`, and
  `evidence.external_frontend` (`translation_validated: false`, assumption
  `external_frontend_lowering_unproved`), plus
  `evidence.frontend_plugin = {"protocol":"xiryu-frontend/v1","mode":"tier1","origin":"...","sandboxed":false}`.
  Front-end lowering from the custom syntax to `.dsl` is **not** independently
  translation-validated.
- **Tier 2 (`native_verified_domain`):** runs Path A (`translator`) then Path B
  (`reference`) and performs direct 1-step DRAT TV via `xiryu-kernel` with zero
  single-path fallback. Sets `evidence.surface = "native_verified_domain"`,
  `evidence.native_domain.present = true`, and
  `evidence.frontend_plugin = {"protocol":"xiryu-frontend/v1","mode":"tier2","domain":"...","sandboxed":false,"distinct_commands":true}`.
  (`distinct_commands: true` records only that `translator.argv != reference.argv`;
  shared interpreters such as `python3` are allowed, and this field does not
  prove distinct underlying binaries or independent authors.)
  Action labels are canonicalized from validated Path A DSL declarations
  (matching by TV-validated `tr.name`, so duplicate or mismatched Path B display
  `label`s cannot spoof actions or reject valid models), and the parsed
  translator `DeclarativeSchema` is retained so `--must-enable` (`capability`),
  `--allow` (`diff`), `refine` maps, and `structure` expressions can reference
  schema `[exprs.*]` macros.
  Under `--json` / `--json-out`, Tier 2 `xiryu-domain-check/v1` result records
  also emit the same `frontend_plugin` object at result level (`{protocol, mode,
  domain, sandboxed, distinct_commands}`) even without `--evidence`, including on
  error records (spec read failures, plugin / `DOMAIN MISMATCH` / tier-conflict
  failures, and `--emit-xry` write failures). Tier 1 runs carry optional
  result-level `frontend_origins` when origin tokens are present.
  Discloses residual correlated-misreading risk
  (`native_domain_correlated_misreading_risk`) in `unmodeled`.
  In `xiryu meta`, the base model passes 1-step DRAT TV while mutations run on
  the lowered `.xry` without per-mutant Path B re-validation (disclosed in
  `Scope:` / `unmodeled:`); mutant locations label `<src> (generated .xry)`
  rather than original plugin source lines, and `--verify-mutants-tv`,
  `--auto-steps`, `--strict`, `--no-reachability`, and `--include-synthetic` are
  rejected with exit `2`.
  Matching `--domain`, a non-`VERIFIED` base spec exits `1` (`VIOLATION`), `3`
  (`VACUOUS`/`INCONCLUSIVE`), or `4` (`REJECTED`). On non-`VERIFIED` bases or
  when a `VERIFIED` base yields no mutants (`ok: false`, exit `1`), `--json-out`
  is overwritten with a fresh report carrying `assurance: "none"` and
  `meta_status` (`"SKIPPED"` on non-`VERIFIED` base; `"FAILED"` with
  `meta_error` when no mutants are generated).
  In bounded `mode ltl`, when explicit search finds a fair counterexample past
  `steps`, Tier 2 returns `INCONCLUSIVE` (`phase: "bounded_ltl_beyond_bound"`,
  exit `3`, `assurance: "none"`) and records `bounded_ltl_counterexample_beyond_bound`
  in evidence. When explicit search truncates under `--require-reference`, Tier 2
  likewise returns `INCONCLUSIVE` (`phase: "explicit_budget"`, exit `3`,
  `assurance: "none"`, `--emit-xry` suppressed).
  Translator-side pipeline traces are emitted under `translator_trace` (including
  without `-v` when `reference_witness` is empty/null, without a synthetic `step`
  counter so stuttering steps produce empty diffs;
  `Translator-level .xry trace (NOT independently confirmed):`) rather than
  `reference_witness`, which is reserved for traces produced by independent
  Path B exploration. Variables whose names collide with step metadata keys
  (`step`, `transition`, `role`, `user`, `loop_start`, `action`, `variables`)
  are nested under `variables`.
- **Limits & exit codes:** `DOMAIN MISMATCH` (exit `2`) reports Path A/B
  disagreement; `SPEC ERROR` (exit `2`) reports lowered DSL syntax/spec errors;
  `ERROR` (exit `2`) reports declarative compilation limits
  (`LIMIT ERROR (plugin):`, `error_kind: "limit"`), schema errors, manifest load
  failures, tier conflicts, and transport/protocol errors (`PLUGIN TIMEOUT`,
  `PLUGIN LIMIT EXCEEDED` for stdout/stderr byte caps, invalid JSON, protocol
  mismatches). Under `--json`/`--json-out`, manifest load failures emit
  structured `ERROR` JSON (`xiryu-domain-check/v1`, `exit_code: 2`) and
  overwrite any stale `--json-out` file. Kernel proof rejection during TV exits
  `4` (`REJECTED`).
- **Process lifecycle:** each invocation runs in a dedicated process group / Job
  Object with its own temporary directory, bounded reader threads, wall-clock
  timeout, and deterministic kill/reap on timeout, overflow, or signal.

## Runnable reference samples

Zero-dependency Python 3 (stdlib-only) sample plugins live under
[`examples/plugins/`](../examples/plugins/README.md).
The reference `.kv` sample plugins (`tier1_plugin.py`, `tier2_translator.py`,
`tier2_reference.py`) treat `steps`, `states`, and `initial` as singleton
directives (defaulting `steps` to `1` when omitted) and reject duplicate
occurrences with exit `2`:

```sh
xiryu check --frontend-plugin examples/plugins/tier1.toml examples/plugins/sample.kv
xiryu check --frontend-plugin examples/plugins/tier1.toml --json --evidence examples/plugins/sample.kv
xiryu check --frontend-plugin examples/plugins/tier2.toml examples/plugins/sample.kv
xiryu check --frontend-plugin examples/plugins/tier2.toml --json --evidence examples/plugins/sample.kv
```

To gate a repository contract backed by an external plugin in `xiryu-contract.toml` (mutually exclusive with `domain`; `judgment` requires a declarative `domain` and `trace_check` supports core `.xry` and declarative `domain` only — both fail closed with exit `2` on `frontend_plugin`):

```toml
[[contract]]
name = "sample_kv_tier2"
spec = "examples/plugins/sample.kv"
frontend_plugin = "examples/plugins/tier2.toml"

[contract.structure]
checks = ["coverage", "determinism"]
```
