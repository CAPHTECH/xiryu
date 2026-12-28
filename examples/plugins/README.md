# Reference `xiryu-frontend/v1` External DSFL Plugins

Zero-dependency Python 3 (stdlib-only) sample plugins demonstrating the
[`xiryu-frontend/v1`](../../docs/frontend-plugin.en.md) JSON-over-stdio protocol.

> **Security warning:** `xiryu` executes external stdio plugins **unsandboxed**
> and emits an explicit warning on stderr before each subprocess launch.
> Isolate untrusted plugins externally (e.g., OS sandbox, container, or an
> external Wasm host wrapper executable referenced in the manifest's `command` /
> `translator` / `reference` argv).

For a complete database example, see the [Tier 2 relational DSFL](../design_debt/README.md#relational). Its [manifest](../design_debt/relational/plugin.toml) runs a translator and a reference implementation on a [multi-tenant role model](../design_debt/relational/tenants.toml).

## Files

- `tier1.toml` / `tier1_plugin.py` — Tier 1 single frontend (`op: "compile"`).
  Emits `external_frontend` disclosure and marks lowering as unproved.
- `tier2.toml` / `tier2_translator.py` / `tier2_reference.py` — Tier 2
  distinct-command plugin (`op: "lower"` and `op: "semantics"` invoked via
  distinct `argv` lists; shared interpreters like `python3` are allowed and do
  not prove distinct underlying binaries or independent authors). Validated
  directly by 1-step DRAT translation validation (`xiryu-kernel`); fails closed
  with `DOMAIN MISMATCH` (exit 2) if Path A and Path B disagree.
- `sample.kv` — safe minimal key-value state-machine spec.
- `sample_v2.kv` — modified version of `sample.kv` (for `xiryu diff`).

The reference `.kv` sample plugins (`tier1_plugin.py`, `tier2_translator.py`,
`tier2_reference.py`) treat `steps`, `states`, and `initial` as singleton
directives (defaulting `steps` to `1` when omitted) and reject duplicate
occurrences with exit `2`.

## Quick Examples

```sh
xiryu check --frontend-plugin examples/plugins/tier1.toml examples/plugins/sample.kv
xiryu check --frontend-plugin examples/plugins/tier1.toml --json --evidence examples/plugins/sample.kv
xiryu check --frontend-plugin examples/plugins/tier2.toml examples/plugins/sample.kv
xiryu check --frontend-plugin examples/plugins/tier2.toml --json --evidence examples/plugins/sample.kv
xiryu diff --frontend-plugin examples/plugins/tier2.toml examples/plugins/sample.kv examples/plugins/sample_v2.kv
```
