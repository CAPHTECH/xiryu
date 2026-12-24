# Side-by-Side Comparison: Plain AI Review vs. AI Agent + xiryu Skill

[日本語版](demo-comparison.ja.md) | [README](../README.md) | [AI Agent Skill](../skills/xiryu/SKILL.md)

Users never need to memorize CLI commands or write formal specifications by hand. You ask your AI coding agent in plain language; with the `xiryu` skill installed, the agent checks your change against a minimal zero-dependency Rust proof kernel behind the scenes and returns counterexamples, fixes, and exact verified scope.

## Scenario 1 — Rolling deploy that drops quorum (`cluster` DSFL)

**Prompt:** *"Can this 3-node rolling deploy break quorum?"*

| Plain AI agent review | AI agent + `xiryu` skill |
| :--- | :--- |
| Reads `begin_upgrade` and `finish_upgrade` one at a time. Each touches only a single node. Replies: *"Looks safe!"* | Silently runs `xiryu check --domain cluster examples/infra/rolling_deploy_unsafe.dsl` (exit `1`, `VIOLATION`). |
| Misses the interleaving where node 1 starts upgrading before node 2 is healthy again. | Reports exact 2-step counterexample: `begin_upgrade__2` -> `begin_upgrade__1` (only `nodes__0__healthy` left). |
| No fix, no proof. | Adds guard `count(m in nodes: m.healthy) > 2` and re-checks the quorum with `xiryu check --domain cluster examples/infra/rolling_deploy_quorum.dsl` (exit `0`, `INFINITE-STEP VERIFIED (k-Induction)`). Then checks that the upgrade finishes with `examples/infra/rolling_deploy_safe.dsl` (exit `0`, `INFINITE-STEP VERIFIED (complete LTL, steps=8)`). |

**What is proved (and not proved):**
- Proved for the quorum (`rolling_deploy_quorum.dsl`, `quorum_ready nodes`): `unbounded: every reachable state (k-induction, k=3, kernel-certified)` with `1-step TV passed (10 obligations kernel-checked)` and explicit-state `explore()` agreement (20 states).
- Proved for completion (`rolling_deploy_safe.dsl`, same pool and actions; it does not check the quorum): `unbounded: every fair run (complete LTL, completeness bound 8, kernel-certified)` with `1-step TV passed (18 obligations kernel-checked)` and explicit-state `explore()` agreement (20 states).
- Unmodeled: finite (deadlocking) runs (completion check only), anything not declared in the spec or not modeled by the DSFL, `rule`/`assume`/`fairness` (assumed, not checked), and a mistake in the shared declarative frontend (`xiryu-decl-ir`).

## Scenario 2 — Two security groups whose union exposes the database to all of IPv4 (`guard terraform`)

**Prompt:** *"Does this Terraform plan expose the `orders` database to the internet?"*

| Plain AI agent review | AI agent + `xiryu` skill |
| :--- | :--- |
| Sees `publicly_accessible = false`, encrypted storage, and no `0.0.0.0/0` rule in either group. Replies: *"Looks safe!"* | Silently runs `xiryu guard terraform examples/infra/fixtures/tf_plan_split_sg.json` (exit `1`, `FAIL`). |
| Misses that `sg-office-vpn` (`0.0.0.0/1`) ∪ `sg-partner-api` (`128.0.0.0/1`) covers the entire IPv4 space on port 5432. | Fails `tf.no-public-db` and `tf.no-broad-public-db` with actionable hints to restrict attached security group CIDRs. |

**What is checked (and not checked):**
- Checked: bounded at `steps 0 (bmc)` on the facts read by the `config_policy` Terraform extractor (`1 of 1 selected unit(s) with a verdict on every applicable check`).
- Unmodeled: properties not in the pack's checks, fields the extractor does not read ([docs/guard.en.md](guard.en.md)), interactions between units, and the deployed system itself.

## What teammates see on the PR

When a check finishes with exit `0` (`VERIFIED` / `PASS`), the skill formats an honest verification block — including exact checked scope and unmodeled boundaries:

```markdown
**Verified with [xiryu](https://github.com/CAPHTECH/xiryu)**
- **Result:** `[xiryu] Result: VERIFIED` (exit 0)
- **Command / Mode:** `xiryu check --domain cluster examples/infra/rolling_deploy_quorum.dsl` (`induction`, steps=2)
- **Evidence:** `declarative+tv+explore` (1-step DRAT TV kernel-checked + explicit search agreed)
- **Scope:** `unbounded: every reachable state (k-induction, k=3, kernel-certified)`
- **Unmodeled:** `anything not declared in the spec or not modeled by the DSFL, rule/assume are assumed, not checked, a mistake in the shared declarative frontend (both sides come from one parse)`
- **Caught & fixed before merge:** 2-step quorum loss (`begin_upgrade__2 -> begin_upgrade__1`), fixed with `count(m in nodes: m.healthy) > 2`
```

In CI, [`action.yml`](../action.yml) also appends a concise summary block to `$GITHUB_STEP_SUMMARY` with the exact `[guard] Result:` and `[xiryu] Scope:` lines.

## Run or record the live demo

```bash
# Instant verification run (no pauses; exits 0 only if all expected live verdicts match)
./scripts/demo_side_by_side.sh --no-pause

# Paced playback for a ~15-second terminal recording (asciinema / VHS / screen capture)
asciinema rec xiryu-demo.cast -c ./scripts/demo_side_by_side.sh
```

## Short post templates (honest & grounded in exact verdicts)

**English:**
> Reading Terraform rules one by one misses split-CIDR exposures: `0.0.0.0/1` in one SG + `128.0.0.0/1` in another opens the whole IPv4 space even when `publicly_accessible = false`.
> With the xiryu skill installed, your AI agent catches both that and a 2-step rolling-deploy quorum loss automatically, then proves the fixed deploy model with a DRAT kernel-checked certificate — reporting exact checked scope and unmodeled limits.
> Try: `curl -fsSL https://raw.githubusercontent.com/CAPHTECH/xiryu/main/install.sh | sh -s -- --install-skill`

**Japanese:**
> TerraformのSGルールを1つずつ読むと、`0.0.0.0/1` と `128.0.0.0/1` の合算でDBが全IPv4に開いている事故は見逃します。
> xiryuのスキルを入れておけば、人間がコマンドを打たなくてもAIエージェントが裏で機械検査し、反例発見・修正・DRATカーネル検証済み証明（と「証明していない範囲」）まで付けて返してくれます。
> 導入: `curl -fsSL https://raw.githubusercontent.com/CAPHTECH/xiryu/main/install.sh | sh -s -- --install-skill`
