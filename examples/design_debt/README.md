# Reviewing design debt before implementation

[日本語](README.ja.md)

Use the [bodd-design-debt skill](https://github.com/CAPHTECH/boundary-driven-dev/blob/main/skills/bodd-design-debt/SKILL.md) to ask which assumptions would break if requirements changed. HigherGraphen MCP identifies dependencies worth inspecting. xiryu checks the current design and alternatives against explicit requirements.

**Looking for the external frontend plugin?** Start with the [relational DSFL walkthrough](#relational). The [manifest](relational/plugin.toml) registers the translator and reference implementation. The [tenant model](relational/tenants.toml) is the input.

| Area | Change | Failure | Checks |
|---|---|---|---|
| [Membership](#membership) | Allow multiple organizations | Adding a membership drops the first or is blocked | `refine`, `capability` |
| [Relational DSFL](#relational) | Hold roles and leave organizations independently | Uniqueness is too broad or grants lack a membership reference | `check`, `refine`, `capability` |
| [Payment API](#api) | Retry after losing a reply | A paid order is charged again | `check`, `capability` |
| [Events](#events) | Report cancellation reasons | Two reasons produce identical records | Compare two saved results with `check` and confirm reachability with `capability` |

[Compare six designs](#scenarios) to isolate constraints, then [compare seven futures](#futures) to decide how much to invest today, including the possibility that nothing changes.

## Replay the review

Run from the repository root with Python 3.11+, Bash, jq, `highergraphen mcp`, CaDiCaL and the built xiryu CLI and kernels. To use a different CLI, set `XIRYU_BIN` to its absolute path.
The external plugin runs **without sandboxing**. Inspect the [manifest](relational/plugin.toml), [translator](relational/relational.py) and [reference implementation](relational/reference.py) before running it.

```bash
bash examples/design_debt/replay.sh
```

The [script](replay.sh) exits 0 when all results match, including expected violations. It checks the plugin tests, three dependency graphs, 15 verdicts and exit codes, scenarios and optimization results. For 16 histories it also compares the state after each action in a `capability --json` witness, including first membership, normal payment and retry after rejection. A witness establishes that one path exists. Other paths may differ in a nondeterministic model.

Look for `Scenario reports` in the output. The new directory contains evidence and pending decisions. Set `DESIGN_DEBT_REPORT` to an unused path to choose the location. Existing judgments are preserved.

```bash
# Inspect failing actions and pending judgments.
out=$(mktemp -d)/review
DESIGN_DEBT_REPORT="$out" bash examples/design_debt/replay.sh
jq '.capabilities.checks[] | select(.status=="UNSATISFIED") | [.name,.ground.failing_action]' "$out/global.json"
xiryu-forge-rs/target/release/xiryu judgment --domain state_machine --store "$out/pending.json" --present
```

<a id="relational"></a>

## Compare database designs with an external DSFL

**Scope role uniqueness to each membership** if users can hold roles across organizations. Reference the composite membership key from each grant. An account and an organization can both exist without the account belonging to that organization.

The [tenant model](relational/tenants.toml) fixes four organizations and two accounts at initialization. Memberships and grants start empty. Users can be readers or admins. The four tables have 30 candidate rows and expand to 49 actions. Only U in A has a promotion action.

| Design | Observation |
|---|---|
| `UNIQUE(user)` | An admin in A cannot also become a reader in B in the four-action history. UNSATISFIED (1) |
| `UNIQUE(tenant,user)` | The same history preserves admin rights in A. SATISFIED (0) |
| Separate references from grant to org and account | One action grants a role to a nonmember from the initial state. VIOLATION (1) |
| Reference to `member(tenant,user)` | All eight membership requirements and generated key constraints hold. VERIFIED (0) |

The [tests](relational/test_relational.py) vary constraints in temporary files. For the corrected model they compare every row after each step as U joins A, becomes a reader, is promoted, joins B, becomes an admin there, revokes the role in A and leaves A. They also check that leaving with a live grant and adding a second role to one membership are blocked.

### Run the plugin

The plugin uses the Python 3.11+ standard library and the [xiryu-frontend/v1 protocol](../../docs/frontend-plugin.en.md). Run from the repository root after reviewing both external commands.

```bash
x=xiryu-forge-rs/target/release/xiryu
d=examples/design_debt/relational
"$x" check --frontend-plugin "$d/plugin.toml" "$d/tenants.toml"
"$x" capability --frontend-plugin "$d/plugin.toml" --max-states 70000 \
  --must-enable 'leave_D_V when member_D_V and not grant_D_V_admin and not grant_D_V_reader' "$d/tenants.toml"
"$x" refine --frontend-plugin "$d/plugin.toml" "$d/rows.toml" \
  examples/design_debt/membership/v2.dsl "$d/map.txt"
python3 -B "$d/test_relational.py" -v
```

- `check` proved the invariants for all reachable states by induction at k=3. Explicit exploration exceeded its budget. The run reported `native_domain+tv` assurance and 52 one-step translation checks.
- `capability` explored 65,536 states. V could leave D in all 16,384 states where V belonged to D without a role (SATISFIED, exit 0). Each of eight organization/account pairs can be absent, a member without a role, a reader or an admin, giving 4⁸ states. The command checks V in D. The full test checks 48 conditions across all pairs.
- `refine` returns REFINES (0) for the small [multiple-row model](relational/rows.toml). Tests also compare [overwrite](relational/overwrite.toml) and [single membership](relational/reject.toml) against the same requirements as the handwritten models using a separate [observation map](relational/map.txt). Appending each of three actions to representative paths to reachable states gives 30 cases. Tests compare availability and, when enabled, membership after every step.

<a id="regression"></a>

### Distinguish lost actions from missing requirements

The [tests](relational/test_relational.py) enumerate four organizations and two users independently of the model's domains. Each pair must support joining when absent, leaving and either grant when a member without a role, and revoking each role when held. A single `must-enable` run checks 48 conditions and completes exploration of 65,536 states. The tests also compare all eight business invariants with expected formulas so even rewrites require review.

The suite includes two controlled changes on temporary copies.

| Change | `diff` | Independent check |
|---|---|---|
| Require U to be absent from C for revocation | REMOVED (1) at step 3 | After U joins C and becomes an admin, `revoke_C_U_admin` is UNSATISFIED (1) |
| Retain only one of eight business invariants | MATCH (0) after complete exploration, with `requirements` in JSON `changes` | Seven `affected_properties`. The baseline checks all eight formulas |

Review declaration changes even on MATCH. The comparison covers action sequences. Requirements can differ while the retained foreign keys keep the same sequences possible.

### Cross-check translation and effects

The default [Tier 2 manifest](relational/plugin.toml) runs the [declarative DSL translator](relational/relational.py) and [reference semantics](relational/reference.py) in separate processes. The reference reads TOML directly, compares candidate rows in pairs and builds transition formulas from key conflicts and parent relationships. Swapping reader and admin grant names for V in C in the translator alone yields DOMAIN MISMATCH (2). Both implementations could still misunderstand the same requirement.

The [SQLite tests](relational/test_relational.py) use separately written DDL and SQL. They compare all four tables with witnesses after each action across 17 paths covering all 49 actions. Sixteen paths exercise every organization, user and role combination alongside an existing grant elsewhere. One covers promotion. Other small models exercise NULL in unique and composite foreign keys, parent key changes, non-key updates and deletion of a parent referenced by two tables. These comparisons cover selected paths.

A migration check copies two existing rows with organization IDs to a table with the new unique key and compares their values. After adding a role in another organization, copying back violates the old unique key. Rolling back the failed copy preserves two old rows and three new rows. Decide how to handle the extra rows on rollback before enabling concurrent roles.

The [design comparison](#scenarios) uses [evaluation criteria](relational/options.json) and measured scenario results.

### Audit mutation detection separately

Tier 2 `meta` validates one-step translation for the original model only. Mutated generated code receives no individual translation check. Tier 2 exits 2 with `--strict`. Use [Tier 1](relational/tier1.toml) for a strict declarative DSL audit, with external translation unverified. Keep the reports and exit codes separate.

```bash
d=examples/design_debt/relational
audit=$(mktemp -d)
for mode in plugin tier1; do
  flags=()
  if [[ $mode == tier1 ]]; then flags+=(--strict); fi
  result=0
  xiryu-forge-rs/target/release/xiryu meta --frontend-plugin "$d/$mode.toml" \
    --check-properties "${flags[@]}" --depth 3 --jobs 4 \
    --json-out "$audit/$mode.json" "$d/tenants.toml" >"$audit/$mode.log" 2>&1 || result=$?
  echo "$mode exit $result, log $audit/$mode.log"
  jq '.weakening_mutants | group_by(.status) | map({status: .[0].status, count: length})' "$audit/$mode.json"
done
```

| Audit | Mutants | Detected | Survived | Inconclusive | Exit |
|---|---:|---:|---:|---:|---:|
| Tier 2 generated code | 49 | 25 | 16 | 8 | 1 |
| Tier 1 strict | 148 | 73 | 51 | 24 | 1 |

- All 16 Tier 2 survivors remove revocation guards. Deleting a missing grant leaves storage unchanged. Eight join guard removals were inconclusive.
- Of 51 Tier 1 survivors, 48 allow duplicate joins or grants, leaving when absent or revoking an absent grant. Three remove promotion conditions. One permits promotion without reader status and two remove checks implied by uniqueness and membership. The 24 inconclusive cases remove entire join guards or existence checks on fixed organizations and accounts. Reachability exploration stopped at 50,000 states.
- The baseline now checks rejection on 49 paths covering the 48 invalid actions and promotion without reader status. A successful no-op differs from a disabled action. Survivors and inconclusive results remain in the original audits, which used different mutant populations.

PR smoke tests cover line endings, swapped translation and action regression. The fast QA suite runs all relational tests including SQLite and full exploration. Neither requires HigherGraphen. The replay script handles graph analysis and optimization.

### Write a relational TOML model

- `domain` lists finite values per column. Column names, table names and values are alphanumeric and start with a letter. Each candidate row becomes a Boolean `table_value_value` in column order. Rows omitted from `initial` are absent.
- Each `table` requires `columns` and `primary`. Use a list of column lists for `unique`. A `nullable` non-primary column admits NULL. Unique keys containing NULL do not conflict and foreign keys containing NULL skip reference checks. `references` uses columns named like the target primary key. Self-references are unsupported.
- Each `action` inserts, deletes or updates one row. Set `row` to fix the target. Omitting it for insert or delete expands the action per candidate row. An update atomically replaces an existing `row` with `to`. Key violations and deletion of referenced parents disable the action. Use declarative DSL expressions over generated variables in `when` and top-level `invariants`.
- Limits are 64 candidate rows across all tables and 128 actions. Membership requirements start with `mode induction` (LF or CRLF). The Tier 2 reference parser supports states, initial, steps, flags, transitions with a single flag set, and invariants. Expressions support Booleans, state equality and inequality, parentheses, not, and, or and implication. Arbitrary DDL, concurrency, unbounded rows and full SQL NULL semantics are outside scope.

<a id="scenarios"></a>

## Test changes as independent scenarios

**Choose scoped if roles must vary by organization.** Keep global as an option while that requirement is uncertain. The unscoped design allows every example sequence but also grants roles to nonmembers.

Apply the [design changes](scenarios/designs.toml) to the [common model](relational/tenants.toml). Run the same `check` and [tenant requirements](scenarios/tenant.req) for every design. Integrity covers invariants. Each other column requires an executable sequence with the [expected final rows](scenarios/outcomes.json). A cross indicates a violation or blocked sequence. Errors and inconclusive results stop the run.

| Design | Integrity | Existing workflow | Multiple memberships | Scoped roles | Leave with roles in two orgs | Leave after promotion |
|---|---|---|---|---|---|---|
| single, one membership | ✓ | ✓ | × | × | × | × |
| global, one role per user | ✓ | ✓ | ✓ | × | × | × |
| unscoped, no membership reference | × | ✓ | ✓ | ✓ | ✓ | ✓ |
| sticky, cannot leave while in B | ✓ | ✓ | ✓ | ✓ | × | × |
| no_promotion, cannot promote | ✓ | ✓ | ✓ | ✓ | ✓ | × |
| scoped, one role per membership | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ |

The existing workflow joins, grants, revokes and leaves. Leaving A must preserve reader access in B. The promotion path upgrades a reader in A to admin and preserves admin access in B. The hypothetical sticky and no_promotion variants isolate failures. These histories use U. The [48 conditions](#regression) separately check availability across all pairs.

### Interpret the results

The [runner](scenarios/review.py) saves each variant's source TOML, verdicts, witnesses and failing actions. HigherGraphen MCP receives the measured matrix. The [expected matrix](scenarios/expected.json) serves as a regression check.

- `hg_fca` groups designs by satisfied requirements. Only scoped satisfies all six columns among these candidates.
- For all 15 design pairs, `hg_optimization` uses `hitting_set` to select a minimum set of distinguishing columns. With unit costs, integrity and all four future columns are necessary (`exact=true`). Keep the shared workflow as a regression test.
- `pareto` requires integrity and the existing workflow, then minimizes declarations changed from global and unsupported future scenarios. Global changes zero declarations and misses three scenarios. Scoped changes one and misses none. Declaration counts approximate effort. Overlapping failures may share a single fix.

### Check intent

1. Given `join_a` then `add_b`, `ambiguity` finds `only_b` and `both` in the [unresolved requirement](scenarios/ambiguous.dsl) (DIVERGENT, exit 1). `judgment` imports the question into `pending.json` without recording human approval. For this input v2 returns NO_DIVERGENCE (0).
2. `diff` reports CHANGED (1) at step two and a requirement declaration change. Encode whether A remains as a Boolean. Requiring both outcomes for the same operation gives `hg_sat` a minimal conflict consisting of v1 and v2. If both workflows matter, separate switching from adding.
3. Run the same SQLite `INSERT OR REPLACE` with single and composite keys. Pass observed memberships to `trace check`. Each matching version returns CONFORMS (0). Cross-checking versions gives EFFECT_MISMATCH (5) at step two. This covers only that SQL and input history.

### Look for stalled workflows

For multiple memberships, [payment](scenarios/payment.req) and [cancellation reasons](scenarios/events.req), `structure` found zero reachable deadlocks outside declared terminals and zero closed nonterminal strongly connected components in the corrected models. The two payment lookup actions cannot both be enabled. Payment coverage has a HOLE at `unknown` with `charges=2` (strict exit 1). This state is unreachable from the initial state. None of the five reachable states stalls unexpectedly. Revisit initialization and recovery if production can resume in that state.

<a id="futures"></a>

## Compare the costs of being wrong

**Under the baseline assumptions, implement scoped roles and capture grant history now. Defer reporting.** If a later role migration is cheap, start with capture alone. Investigate whether scoped roles will be needed and how costly migration would be.

The six investment strategies start from global or scoped. Both pass integrity and the existing workflow and support multiple memberships. Readiness for scoped roles uses the measured results for scoped roles and both departure paths.

### What depends on implementation order?

For the [order model](futures/order.dsl) and [two histories](futures/order.req), `check` returns VIOLATION (1) and `capability` returns SATISFIED (0) for both paths.

| Order | Final features | Grant history |
|---|---|---|
| Start capture → enable roles → grant → keep capture → report | Roles, capture, reports | Preserved |
| Enable roles → grant → start capture → report | Roles, capture, reports | Missing |

Assume one grant and no other evidence. The run checks in `histories.json` that the features converge while the saved facts differ. The comparison models the risk of a grant occurring before capture begins.

### Regret across possible futures

The [cost assumptions](futures/paths.toml) use illustrative relative units without probabilities. Sum current implementation and maintenance, later additions, removal and lost information over the same horizon. Regret is the excess over the cheapest feasible choice in each column. Keep every strategy with the smallest row maximum.

| Invest now | No change | Scoped roles | Audit | Both | Simplify | Outsource | Retire | Worst |
|---|---:|---:|---:|---:|---:|---:|---:|---:|
| Defer all | 0 | 6 | 12 | 18 | 0 | 0 | 0 | 18 |
| Roles | 3 | 0 | 15 | 12 | 4 | 5 | 4 | 15 |
| Capture | 1 | 7 | 2 | 8 | 1 | 1 | 2 | 8 |
| Roles and capture | 4 | 1 | 5 | 2 | 5 | 6 | 6 | **6** |
| Capture and reports | 5 | 11 | 0 | 6 | 5 | 7 | 7 | 11 |
| All features | 8 | 5 | 3 | 0 | 9 | 12 | 11 | 12 |

If both roles and audit arrive, deferring everything costs 9 + 2 + 6 for additions and 9 for missing history. The total of 26 exceeds 8 for all features by 18. The loss of 9 assumes gaps are tolerable and assigns no recovery cost. With mandatory history, any strategy with gaps is infeasible in that future and drops out of consideration for covering every future.

| Changed assumption | Minimum worst-case regret strategy | Worst regret |
|---|---|---:|
| Role migration costs 4 instead of 9 | Capture | 3 |
| Missing history costs 0 instead of 9 | Roles or roles and capture (tie) | 6 |
| Both changes | Capture | 3 |
| Audit history must be complete | Roles and capture | 6 |

HigherGraphen `hg_order` orders the four additive futures by requirement inclusion. The least upper bound of roles and audit contains both. Simplification, outsourcing and retirement are separate futures with removal costs. The model does not verify operational workflows for all seven futures.

### What should we learn first?

The [evaluator](futures/evaluate.py) assumes a definite answer before investment and recomputes minimax regret separately for the yes and no groups. Even the worse group improves from 6 to 2 if we know whether scoped roles will be needed. Knowing whether audit is needed or whether outsourcing or retirement will happen reduces 6 to 5. These upper bounds omit investigation cost and delay.

With [assumed answer reliability and investigation costs](futures/information.json), `hg_voi` ranks asking the auditor first, checking the contract second and checking the roadmap third. This normalized information measure uses different units and objectives from regret. It supplies no probabilities to the cost matrix.

The replay saves costs, regret, ties, exclusions and question results in `regret.json`. Reuse `out` from the replay to try different assumptions in a fresh directory.

```bash
trial=$(mktemp -d)
cp "$out/context.json" "$out/histories.json" "$trial/"
cp examples/design_debt/futures/paths.toml "$trial/"
# Optionally edit costs in the trial copy of paths.toml.
python3 -B examples/design_debt/futures/evaluate.py "$trial" "$trial/paths.toml"
jq '.base | {choices, worst, questions}' "$trial/regret.json"
```

<a id="membership"></a>

## Can we add B without losing A?

For one user and organizations A and B, **store separate rows if multiple memberships become a requirement**. Overwriting loses A and rejecting the addition blocks the workflow. A hypothetical change alone gives little reason to migrate today. Recovering overwritten history later requires another record.

- The [current specification](membership/v1.dsl) switches from A to B.
- The [future specification](membership/v2.dsl) retains both. Either organization can be first. Introduce a separate operation if switching must remain available.
- The [map](membership/map.txt) interprets rows as membership sets. All designs share state names and restrict reachable states through update rules. The auxiliary `joined` flag records the first join and prevents later writes in the rejecting design.

The [input graph](membership/impact.json) assumes a chain from storage through writes and the read API to observing A after adding B. HigherGraphen `hg_slicing` returned all four elements (`truncated=false`) and excluded independent billing. Verify API changes and billing impact against the implementation separately. The graph is hand-authored.

| Design and specification | `refine` | Can add B while in A? |
|---|---|---|
| [Overwrite](membership/overwrite.dsl), current | REFINES (0) | Outside current requirements |
| Overwrite, future | REFINEMENT VIOLATION (1) | SATISFIED (0) |
| [Reject](membership/reject.dsl), future | REFINES (0) | UNSATISFIED (1) |
| [Separate rows](membership/rows.dsl), future | REFINES (0) | SATISFIED (0) |

After `join_a` reaches `row_a`, overwriting with `add_b` reaches `row_b` where the requirement expects `two_rows`. Rejection disables the transition and leaves no violating update. Use `capability --must-enable` to require availability in every reachable A-only state. Separate rows yield `none → row_a → two_rows`.

The checks cover finite executions and reachable model states. They leave adding A after B, concurrent updates, real DDL, API responses, migration and cost unchecked. Availability alone cannot guarantee completion in every environment.

<a id="api"></a>

## Does a payment timeout mean failure?

**Return an unknown outcome when a successful payment can lose its reply.** Wait for a definitive negative lookup before charging again. Clients that retry every failure also need a compatible policy.

HigherGraphen MCP selected response mapping, lookup, retry policy and charge count from the [dependency graph](api/impact.json). Receipts are assumed independent.

| Model | `check` for at most one charge per order |
|---|---|
| [Current](api/current.dsl), definitive replies only | VERIFIED (0) |
| [Lost reply](api/blind.dsl), timeout treated as rejection | VIOLATION (1) |
| [Lookup](api/lookup.dsl), distinguish unknown from rejected | VERIFIED (0) |

In the counterexample, `lose_reply` charges once and enters `rejected`. The next `retry` charges again. For the corrected design `capability` returns SATISFIED (0) for three requirements.

- A lookup can confirm payment after a lost reply.
- A retry can follow lookup when the request never arrived.
- Every reachable rejected state permits retry.

Lookup reads the modeled charge count and assumes an accurate final result for the same order. This reasoning fails if a delayed original request can still settle. Lookup completion, concurrent requests and real provider behavior remain unchecked.

<a id="events"></a>

## Can we report cancellation reasons later?

**Capture the reason at publication** if the event is the only record and future reports may distinguish customer requests from stock shortages. Treat older reasons as unknown unless other evidence exists. Applying a default retrospectively can distort reports.

Tracing the [graph](events/impact.json) backward with HigherGraphen MCP selects the report, payload and producer. Notifications also consume the event but do not feed the report. Check their compatibility separately.

| Model | `check` |
|---|---|
| [Current](events/current.dsl), cancellation status only | VERIFIED (0) |
| [Recover reasons from unchanged records](events/lossy.dsl) | VIOLATION (1) |
| [Save the reason at publication](events/reason.dsl) | VERIFIED (0) |

Cancel one order at customer request and another for lack of stock. Excluding order IDs, observe (cancelled, out of stock). Both old records yield (true, false). A report receiving identical inputs cannot recover both reasons correctly.

With capture, only the second yields (true, true). The sequence `customer_cancel → stock_cancel` reaches the comparison point (SATISFIED, exit 0 from `capability`). These two cases leave arbitrary histories, new reasons, mixed versions and serialization unchecked.

## Decide what to change now

| Area | Cost and compatibility today | Consequences of waiting |
|---|---|---|
| Membership | Migrate to a join table, revise writes and a single-ID API, enforce single membership while required | Current values can migrate later. Overwritten history needs another source |
| Payments | Add lookup and client branching, address older automatic retries | Lost replies already risk double charges. Suspending retries increases recovery work |
| Events | Record reasons and check reader compatibility | Reports can wait. Earlier reasons may be lost permanently |

### Narrow down event changes

The [coverage problem](events/coverage.json) requires recording and reading. Assume tagging and decoding cost one each, and a separate ledger and join cost two each. The `hg_optimization` hitting set chooses `tag` and `decode` (total 2, `exact=true`). Minimality applies to these candidates and weights. Coverage alone cannot guarantee compatible formats. Here both use events and the model distinguishes the two records.

The [timing comparison](events/options.json) assigns one unit each to capture and reporting. It evaluates remaining work if reports become necessary and the loss of reasons in the meantime.

| Strategy | Work now | Work later | Reasons lost |
|---|---:|---:|---|
| defer | 0 | 2 | Yes |
| capture | 1 | 1 | No |
| full | 2 | 0 | No |
| reader_only | 1 | 1 | Yes |

Only `reader_only` drops off the Pareto frontier. Capture preserves information for the same work. Choose it if future reporting is uncertain and preserving reasons now is worthwhile. These illustrative counts exclude storage costs and probabilities.

## Test whether the checks catch regressions

```bash
python3 -B examples/design_debt/test_mutations.py
```

After a successful replay, the test makes a fresh temporary copy per change and checks that the corresponding history fails.

- Removing the initial `join_b` leaves a required action unresolved.
- Returning from `lookup_paid` to `unknown` prevents reaching `done`.
- Omitting the stock reason and staying in `first_saved` bypasses the invariant for two saved records. The sequence can run, but the checks for `both_saved` and stored values fail.
