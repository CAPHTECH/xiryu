---
name: xiryu-qa
description: "Assess changes to CAPHTECH/xiryu itself, measure test effectiveness, review and retest fixes, or recommend whether to advance a release candidate (品質保証、品質計測、リリース可否). Use xiryu for checking user models and xiryu-release for release operations."
---

# Xiryu quality assurance

## Define the comparison

Record the base and candidate SHAs, local changes, intended differences and the
contract that must survive. Include verdicts, exit codes, observable state, writes
and their order, including what must stop after rejection. Derive expectations
from requirements before reading the candidate's output.

Use separate clean checkouts with their own rebuilt binaries. Match OS, tool
versions, CaDiCaL, inputs, seeds, flags and time budgets. Record commands, logs
and any differences. Rerun both sides when a change in instrumentation or
dependencies would invalidate a comparison.

For changes to modeled behavior, apply the [adequacy review workflow](../xiryu/references/adequacy-review.md)
to the affected self-test. Keep independent expected verdicts and negative controls.
If no model covers the change, report the gap and run the relevant direct tests.

## Select and run checks

Start with the smallest reproducer that fails for the expected reason. Trace
callers and shared dependencies before limiting the scope. For a PR run from
the repository root with CaDiCaL on PATH in a fail-fast shell:

```sh
(cd xiryu-kernel && cargo build --release && XIRYU_REQUIRE_CADICAL=1 cargo test)
(cd xiryu-forge-rs && cargo build --release && cargo test --workspace)
PYTHONDONTWRITEBYTECODE=1 python3 tests/run_tests.py --smoke
```

For non-trivial changes also run `PYTHONDONTWRITEBYTECODE=1 python3 tests/run_tests.py --fast`.
Follow [AGENTS.md](../../AGENTS.md) for domain gates, TCB Lean and differential
checks, and patch guide tests when applicable. Expand to integration or platform
checks where shared paths or environment matter. Report skips explicitly.
[PR CI](../../docs/ci.en.md) covers only the light tier.

## Review evidence and repeat

For each affected contract keep paired before/after results with raw counts.
Use the project's available tools and identify missing measurements explicitly.

| Evidence | Record for each run |
| --- | --- |
| Coverage | Tool, included files, exclusions, covered/total lines and branches separately, changed paths missed and their impact. Inspect assertions on exercised paths. |
| Property-based tests | Independent property, generator domain and distribution, boundary values, seed, trials, discards and minimized failing input. Replay that input on both revisions. |
| Mutation tests | Fix operators and target sites. Report killed / (killed + surviving non-equivalent) with raw counts. List justified equivalents, timeouts, invalid builds and unrun mutants separately. Keep unresolved survivors in the denominator. Report an empty denominator as unavailable. |

Review each failure, missed boundary and survivor against the contract. For
DSFLs keep model verification separate from implementation observations. Save
the counterexample, observation map, action order, resets and any external
effects directly measured. Identify invisible effects and untested schedules.

When fixes are in scope, preserve the failing case as a regression, change the
cause and replay it before repeating the wider checks and measurements. Keep
the oracle and budgets fixed unless requirements change. Review the diff again.
Stop when required behavior and checks pass and remaining gaps are understood
and acceptable. Otherwise report a hold with the unresolved impact and the
next check needed, including when further work is blocked or outside scope.

## Reproduce a hold decision

After building, use the disposable Python fixture. The contract allows two
gateway retries and rejects the third. Inject a configuration fault and restore
the limit without editing the plan or the model.

```sh
x=xiryu-forge-rs/target/release/xiryu
p=examples/conformance/payment
s=examples/api/payment_v2_design.dsl
o=examples/api/payment_diff_obs.toml
"$x" check --domain workflow "$s"
echo "check exit=$?"
for limit in 1 2; do
  "$x" conformance --domain workflow "$s" "$o" --plan "$p/plan.json" \
    --check-properties --cmd "python3 -B $p/payment.py $limit"
  echo "limit=$limit exit=$?"
done
```

Example report for `e55237edf99cc12293f2e970a8189ac6b9244129`, Linux,
Python 3.13.5, release binaries, fixed serial plan above:

- Model VERIFIED (0), k-induction at k=7. This covers the declared properties
  under model assumptions. The implementation can still reject a valid retry.
- Limit 1 gives CONFORMANCE_VIOLATED (1), ENABLED_REJECTED at step 4 after
  submit, dispatch and one retry. The third-retry case was never run.
- Limit 2 gives CONFORMS (0), two cases, eight applied steps and one rejection.
  The projection reads state, risk_passed, gateway_authed and auth_retries.
  Accept this fixture correction for the observed sequences. External gateway
  calls and concurrent retries remain unchecked. Code coverage, generated
  properties and mutation detection were unmeasured in this replay.
- **Hold release** on this evidence alone. The replay cannot establish platform
  compatibility or archive integrity. Obtain both run records below.

## Release handoff

Hand the report to [xiryu-release](../xiryu-release/SKILL.md). Include the exact
main SHA, environment, commands, results, outstanding risks and owners if known.
Require successful manual QA and manual Release dry run on that same main
commit, including Linux x86_64 and aarch64, macOS arm64 and Windows x86_64.
Verify the actual checkout and attach run links. Missing or mismatched evidence
means hold. Reassess if main advances.

Example recommendation template (fill from verified records only):
“Recommend advancing <main SHA>. <local results and conditions> meet <contract>.
Manual QA <run URL> and all four dry-run targets <run URL> passed on this SHA.
<Residual risk> is acceptable because <evidence>.”

Tagging and publication are outside QA.
