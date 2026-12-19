# Property-based tests

The suites use exhaustive enumeration for small finite inputs and seeded generation for larger spaces.
The table lists representative properties. Passing a sample gives evidence only for the inputs exercised.

| When | Source | Property |
|---|---|---|
| PR, main and QA | [Kernel](../xiryu-kernel/tests/kernel_cli.rs) | For CNFs found satisfiable by brute force, generated proof attempts must be rejected with exit 1. |
| PR, main and QA | [Exploration](../xiryu-forge-rs/src/explore.rs) | Packed and vector state exploration agree on 4,000 generated models. |
| PR, main and QA | [Composition](../xiryu-forge-rs/src/compose/tests.rs) | Reachability, shortest distances and the safety verdict agree with a four-state graph. Violation traces replay. |
| PR, main and QA | [Contracts](../xiryu-forge-rs/src/compose/contracts/tests.rs) | Contract assessment agrees with full exploration in 1,024 cases varying edges, synchronization and a guard. A separate truth table checks assumption consistency and fallback. |
| TCB checks and QA | [Type theory](../xiryu-proof/TT_MODEL_GAP.md) | Compare the Rust checker with the executable model using generated and extracted programs. See [CI triggers](ci.en.md). |
| QA | [Encoder](../tests/differential/test_differential.py) | Compare four verification modes with the explicit-state reference. Each mode must exercise both VERIFIED and VIOLATION in the 200-case sample. |
| QA | [Translation validation](../tests/test_domain_tv.py) | Equivalent expressions yield UNSAT obligations. Perturbations yield SAT witnesses checked by the bridge. |
| QA | [Refinement](../tests/test_refine.py) and [concurrent traces](../tests/test_trace_concurrent.py) | Compare finite-state refinement and generated histories with reference checks. |

## Reproduce the composition checks

From the repository root, run the composition suite, including both enumeration tests, with the following command.

```sh
(cd xiryu-forge-rs && cargo test -p xiryu-forge-rs --lib compose:: -- --nocapture)
```

The product test covers 16 × 16 local transition relations with and without synchronization
(512 cases). Each unit starts at 0, has one unguarded action and exposes its state.
Bit `2 * from + to` of each mask selects an edge. The independent graph checks all candidate
edges and relaxes distances three times. The production search gets depth four to expand all
reachable states. This test does not cover hidden states, guards or larger products.

The assumption test varies all 16 subsets of forbidden rows for two independently stoppable
units. All four rows are reachable. Any excluded row requires fallback and a replayable
counterexample. Only excluding every row makes the assumptions contradictory.
The test does not address unreachable but logically consistent rows.

## Reproduce the extra Linux QA sample

After the release builds and CaDiCaL setup in [CI](ci.en.md), run

```sh
python3 -B tests/differential/run_diff.py --maps --seed 73 --count 500
```

The runner exits 1 for a mismatch or generator error. Inspect the category totals before
interpreting a pass. Joint rejection and expected bound limitations are counted separately
from matches. Keep the seed, index and generator revision when reporting a failure.
Use `--save-repros` locally to shrink and save single-file examples. Multi-file examples
are printed without shrinking or saving. Add a regression test for the failing property.

When extending coverage, specify the input domain, an independent expected result or invariant,
and a way to reproduce a failure. Check that the generator exercises the relevant outcomes.
Keep small deterministic checks in the PR tier and larger samples in manual QA.
