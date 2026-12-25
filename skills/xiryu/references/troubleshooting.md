# Setup and troubleshooting

## Install layout

```text
$XIRYU/xiryu-forge-rs/target/release/xiryu      # CLI entry point (native; built by cargo)
$XIRYU/xiryu-forge/delegate.py                          # host of the delegated commands (python3, stdlib only)
$XIRYU/xiryu-forge/                      # untrusted Python frontend of the delegated commands: compiler, runner, trace checker, DSFL engine
$XIRYU/xiryu-kernel/target/debug/xiryu-kernel   # DRAT checker (built by cargo)
$XIRYU/xiryu-kernel/target/debug/xiryu-tt       # dependent-type checker (built by cargo)
$XIRYU/tests/                            # parallel test runner: python3 tests/run_tests.py [--fast] (or unittest discover -s tests)
```

`xiryu-forge/delegate.py` finds the kernels relative to its own location, so you can run it from any cwd; spec and
proof paths are resolved against your cwd. `xiryu-forge/delegate.py` does not read `XIRYU_HOME` (this skill uses it as a
convention for the checkout location). The native `xiryu` binary does: it takes `$XIRYU_HOME` as the checkout
if it contains `xiryu-forge/delegate.py`, otherwise `share/xiryu` next to its own executable (the release archive) or the nearest ancestor directory that does, and uses
it for `domains/`, the declarative templates and the commands it runs through `xiryu-forge/delegate.py`.

Requirements: Python 3.11+, Rust `cargo` (to build kernels), CaDiCaL for `check`/`meta`/`structure`/`refine`/`forge`/`domain`
(`prove` — standalone `.xrytt` and `--equiv`/`--implies` incl. `--nat-var` — does not need CaDiCaL). The solver is taken from `XIRYU_CADICAL` if set (it must be an executable file),
otherwise `cadical` in the same directory as the resolved `xiryu-kernel` (for the native `xiryu` binary: as the
`xiryu` executable, as in the release archive), otherwise `cadical` on PATH.

## Symptoms

All setup errors are one line on stderr starting with `[xiryu] ERROR: `, exit code 2, no `Result:` line.

| Symptom | Cause | Fix |
| :--- | :--- | :--- |
| `[xiryu] ERROR: CaDiCaL SAT solver not found on PATH; install it (...) or set XIRYU_CADICAL ...` | no cadical | `sudo apt install cadical` / `brew install cadical`, or `export XIRYU_CADICAL=/path/to/cadical` |
| `[xiryu] ERROR: XIRYU_CADICAL=<path> is not an executable file; ...` | wrong `XIRYU_CADICAL` (it is not ignored in favour of PATH) | fix or `unset XIRYU_CADICAL` |
| `[xiryu] ERROR: kernel binary not built: .../target/debug/xiryu-kernel (run ...cargo build)` (or `xiryu-tt`) | kernels not built (or only `--release`) | `(cd "$XIRYU/xiryu-kernel" && cargo build)` |
| `[xiryu] ERROR: kernel binary is stale or incompatible; run cd xiryu-kernel && cargo build (...)` | the kernel in `target/debug/` was built from older sources (or is not a xiryu kernel): it did not answer `--protocol` with exactly `xiryu-kernel protocol 2` / `xiryu-tt protocol 2`. No verdict was read from it | `(cd "$XIRYU/xiryu-kernel" && cargo build)`; check with `"$XIRYU/xiryu-kernel/target/debug/xiryu-kernel" --protocol` |
| `[xiryu] ERROR: cannot read <path>: No such file or directory` | wrong spec/proof path (any command) | fix the path (relative to your cwd) |
| `[xiryu] ERROR: CaDiCaL exited with code N: ...` | solver failed (not SAT/UNSAT) | inspect the message; usually a broken cadical install |
| `[xiryu] ERROR: cannot run CaDiCaL (...)` / `CaDiCaL wrote non-UTF-8 output` | the solver file cannot be executed (e.g. a wrapper script whose interpreter is missing) or is not CaDiCaL | point `XIRYU_CADICAL` at a working cadical (a relative path is resolved against the cwd) |
| `[xiryu] ERROR: CaDiCaL answered SAT without a valid model (...)` / `answered UNSAT but wrote no proof file` | the solver's answer is not usable (model missing, contradictory or falsifying a clause; no DRAT file): no verdict is derived from it | use a real CaDiCaL; a wrapper must pass the model (`v` lines) and the proof file through unchanged |
| `[xiryu] ERROR: xiryu-kernel was killed by signal N` / `exited with unexpected code N` (or `xiryu-tt`) | the kernel crashed or was killed (e.g. out of memory); this is not a REJECTED certificate/proof | rerun; rebuild the kernels if it persists |
| `[xiryu] ERROR: terminated by signal N` (Windows: `interrupted`) | the run was ended early, for example by Ctrl-C or `timeout`: no verdict. The programs that xiryu started are ended too and its temporary directories are removed. After a forced end (`kill -9`), a solver or an LLM command can keep running on Linux and macOS | rerun; after a forced end, look for a leftover `cadical` before you start another long run |
| ``[xiryu] ERROR: `<cmd>` received Python DSFL '<name>'; `<cmd>` supports declarative .toml DSFLs only`` (on `meta --domain`, `refine --domain`, or `prove --domain`; the native `xiryu meta --domain` says ``domain "<name>" is a legacy Python domain; `xiryu meta --domain` supports declarative .toml DSFLs only`` instead, or `unknown domain "<name>"` without a checkout) | a custom Python DSFL (e.g. `approval_flow`) was passed where only declarative `.toml` schemas / built-in templates are supported (`structure --domain` also refuses a Python DSFL, with ``domain "<name>" is a Python DSFL; `xiryu structure --domain` supports declarative .toml DSFLs only``; audit the `.xry` from `xiryu check --domain <name> --emit-xry out.xry SPEC` with `xiryu structure out.xry` instead) | use a declarative `.toml` schema or built-in template (`workflow`, `state_machine`, `protocol`, `cluster`, `config_policy`, `db_migration`) |
| `[xiryu] ERROR: too many free boolean parameters (N > max 6)` / `total proof case-split domain (...) exceeds maximum (256)` / `subtraction on Nat is not supported in prove` / chained or untyped `==` or `!=` / nesting depth `> 64` / `#` or control chars (on `prove --equiv` / `--implies`) | `NatRec` synthesis caps free boolean variables at 6 (without `--nat-var`), `--nat-var` bounds at `0 <= LO <= HI <= 16` with total product $2^b \cdot \prod (hi_i - lo_i + 1) \le 256$, `Nat` literals at `0..64` (Peano value `<= 1024`), and true nesting depth at 64 (flat associative `and`/`or`/`<->` chains excluded); rejects subtraction `-` and negative literals on `Nat` (since `Nat` subtraction truncates at `0`), inline `#`/control/newline characters, chained `a == b == c`, and untyped boolean `==`/`!=` (requiring both boolean operands statically `Bool` or `flag:`-prefixed on `state_or_flag` macro args) | rewrite `a - b <= c` as `a <= b + c`, tighten `--nat-var` ranges or factor sub-lemmas into unbounded `.xrytt` (`examples/tt_universal/universal_invariants.xrytt`), remove inline `#`/newlines, parenthesize comparisons, and write `<->` / `not (... <-> ...)` for boolean equivalence |
| `[xiryu] ERROR: ...` on `domain extract k8s --ignore-kind ...` or `domain extract terraform ...` with AWS `prefix_list_id(s)` / Azure service tags (exit 2) | `--ignore-kind` was given a workload, network/exposure, availability/cert/webhook/CRD, security-modeled, or unknown Kind (e.g. `Pod`, `DaemonSet`, `Job`, `Gateway`, `HorizontalPodAutoscaler`, `Issuer`, `Certificate`, `CustomResourceDefinition`, `Deployment`), non-canonical shorthand, or a resource whose `apiVersion` does not match the expected standard Kubernetes / `monitoring.coreos.com` API group for that `Kind`; or a Terraform ingress rule used an opaque AWS `prefix_list_id`/`prefix_list_ids` or unmodeled Azure service tag | `--ignore-kind` only accepts the 20 passive non-workload, non-routing metadata/RBAC/storage/monitoring Kinds (`ConfigMap`, `Secret`, `Namespace`, `ServiceAccount`, `Role`, `ClusterRole`, `RoleBinding`, `ClusterRoleBinding`, `ResourceQuota`, `LimitRange`, `PriorityClass`, `RuntimeClass`, `Lease`, `StorageClass`, `PersistentVolume`, `PersistentVolumeClaim`, `VolumeAttachment`, `ServiceMonitor`, `PodMonitor`, `PrometheusRule`) with valid standard `apiVersion` groups; for mixed Kubernetes directories containing `DaemonSet`/`Job`/`CronJob`/`Pod`/`HorizontalPodAutoscaler`/CRDs, use `xiryu guard k8s` (which sets `skip_unmodeled_kinds = true` and explicitly reports every skipped kind in `NOTE`, `Scope`, and `unmodeled`); replace opaque AWS prefix lists / Azure service tags with explicit CIDRs for static plan verification |
| `usage: xiryu ... invalid choice` (exit 2) | subcommand and file passed as one quoted string, or a typo | `"$XIRYU/xiryu-forge-rs/target/release/xiryu" check file.xry` |

Not errors, but common surprises:

| Symptom | Cause | Fix |
| :--- | :--- | :--- |
| `ltl_complete` stays `INCONCLUSIVE` as `steps` grows, or each run takes minutes | the bound needed is the longest simple path in state × monitor × fairness tracker; it grows with the reachable state space and the number of fairness lines (Peterson: `steps 13`, about 25 s) | shrink the model (fewer values per `int`/`enum`, drop irrelevant variables), or report the bounded result of `mode ltl` honestly |
| `ltl` / `ltl_complete` gives `VACUOUS` with `no fair infinite run (lasso) ...` | unsatisfiable fairness, every run deadlocks (with `action`s: no action can run), or `steps` too small for a fair loop | see interpreting-results.md, VACUOUS |
| `[meta] FAIL: no mutants generated ...` (exit 1) | no removable `rule`/`assume`/`trans`/fairness line and no action guard other than literal `true` | ordinary weakening has no target. Use `--check-properties` for property strengthening or a reachability probe for an expected path |
| `[structure] commutativity: SKIPPED (spec has N > 16 actions ...)`, `DIAMOND-SAFE (enablement unverified: BFS truncated ...)`, or `[structure] scc: ... (TRUNCATED at --max-states=...)` (exits 1 under `--strict`) | spec has `> 16` actions without an explicit `--actions` filter, or reachable state space exceeds `--max-states` (default `50000`) on a BFS-dependent check (`coverage`, `commutativity` without universal DRAT enablement, or `scc`) | pass `--actions ACT1,ACT2,...` to audit targeted action pairs, increase `--max-states N`, or pass `--checks determinism,idempotence` / `--checks none` when checking purely symbolic non-BFS DRAT obligations only |
| `prove` stops with the stale-kernel ERROR after updating xiryu | `xiryu-tt` must now answer `xiryu-tt protocol 2` (the shorthand syntax changed the protocol) | `(cd "$XIRYU/xiryu-kernel" && cargo build)` |

The kernel is needed for every UNSAT answer, so without a built kernel almost every `check` stops with the
kernel ERROR. A run whose first queries are SAT (e.g. a violation at step 0) can still print VIOLATION
without the kernel, because counterexamples are not kernel-checked.

## `forge`

`forge <requirements.md> [-o out.xry] [--llm-cmd "CMD"]` sends `xiryu-forge/prompts/forge_system.md` +
the requirements on stdin to `CMD` (split with shell rules; default `claude -p`), strips lines starting with
```` ``` ````, writes the rest to `-o` as UTF-8 (default `generated.xry` in the cwd, overwritten), then runs `check`
and exits like `check` (0/1/3/4). Exit 2 with one `[xiryu] ERROR: <msg>` line on stderr if the requirements
file cannot be read, `-o` cannot be written, `--llm-cmd` is empty or cannot be split, or the LLM command is not
found, fails or writes non-UTF-8 output on stdout or stderr (as well as for the `check` errors above); exit 2 with
`[forge] Generated .xry is invalid: <msg>` on stdout if the generated spec is invalid. Treat the generated spec like your own draft:
read it, fix it, and apply the VERIFIED checklist. For offline testing use a fake command:

```bash
# expect-exit: 0
# expect-stdout: [xiryu] Result: VERIFIED
printf 'mode bmc\nsteps 1\nvar a\ninit not a\ntrans next.a -> a\nforbid a\n' > my.xry
"$XIRYU_HOME/xiryu-forge-rs/target/release/xiryu" forge "$XIRYU_HOME/examples/poc_approval/requirements.md" -o out.xry \
  --llm-cmd "sh -c 'cat >/dev/null; cat my.xry'"
```
