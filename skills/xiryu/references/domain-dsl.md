# Domain DSL Reference (`domain` subcommand)

xiryu supports domain-specific formal languages under `domains/<name>/` that lower to `.xry` IR
instead of inventing a new SAT compiler from scratch.

## Commands

| Command | Purpose |
| :--- | :--- |
| `python3 "$XIRYU/xiryu.py" domain list` | Show every domain under `domains/` and its gate status (`ACCEPTED` / `UNVERIFIED` / `STALE`) |
| `python3 "$XIRYU/xiryu.py" domain check <name> [--count N] [--seed S]` | Run the acceptance gate: examples + N differential checks against `reference.py` + all fault injections in `faults.py`. Writes `.gate.json` on pass (exit 0); removes `.gate.json` on fail (exit 1). |
| `python3 "$XIRYU/xiryu.py" domain verify <name> <spec> [--emit-xry PATH] [--auto-steps [MAX]]` | Translate `<spec>` -> `.xry` and verify via `xiryu-kernel`. Refuses (`ERROR`, exit 2) unless `<name>` is `ACCEPTED`. |
| `python3 "$XIRYU/xiryu.py" check --domain <name> [--emit-xry PATH] <spec> ...` | Same gated domain verification via `check`. |
| `python3 "$XIRYU/xiryu.py" domain new <name> <requirements.md> [--llm-cmd "CMD"] [--count N] [--seed S] [--force]` | Prompt an LLM CLI (`prompts/domain_forge_system.md`) to generate `domains/<name>/` and immediately run `domain check <name>`. |

## Shipped Domain: `approval_flow`

Located at `domains/approval_flow/` (language reference in `domains/approval_flow/spec.md`):
- Models finite-horizon approval workflows (`states`, `initial`, `roles`, `flags`, `counter`, `transition ... when/set/clear/inc/reset`, `deny`, `assume`) and safety properties (`forbid_state`, `forbid_flag`, `require_before`).
- Examples live in `domains/approval_flow/examples/`.

## Guarantee Scope

When reporting results from `domain verify` or `check --domain`:
- **Accepted gate != correctness proof of `translator.py`.** It guarantees only zero mismatches against `reference.py` over the shipped examples and the `count` generated specs from `generator.py`, and non-zero detection on every fault in `faults.py`.
- Any edit to `spec.md`, `translator.py`, `reference.py`, `generator.py`, `faults.py`, or `examples/` invalidates the SHA-256 hashes in `.gate.json` (`STALE`), causing `domain verify` / `check --domain` to refuse with exit 2 until `domain check <name>` passes again.
