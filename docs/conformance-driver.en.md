# Active stdio conformance driver: `xiryu conformance`

```sh
xiryu conformance examples/conformance/booking.xry examples/conformance/obs.toml \
    --cmd "python3 examples/conformance/booking_impl.py correct"
xiryu conformance SPEC.xry obs.toml --cmd "./target/debug/my-driver --db test" --episodes 200 --depth 12 --seed 3 --json
xiryu conformance SPEC.xry --export-contracts contracts.json
```

`conformance` is Phase 4 of issue #29. [`trace refine`](trace-refinement.en.md) audits traces that already exist (the passive entry point); `conformance` instead starts the implementation itself, chooses the requests, and checks every answer as it arrives. It is meant as an intensifier for risky action pairs and boundaries, not as the main way to test an implementation. The native `xiryu` binary runs the command without Python. It compares numbers of up to 38 significant digits exactly and ends with exit 2 beyond that.

For declarative `.dsl` specs use `--domain DOMAIN` with `--cmd`. Add
[`--pbt NEW_DIR`](../skills/xiryu/references/test-plans.md#stateful-property-testing)
to generate serial requests with mandatory acceptance, check forbidden states
at reset and after requests, and save reduced regression plans. Use [guided exploration](../skills/xiryu/references/test-plans.md#guided-exploration-and-surviving-mutants)
to prioritize less-tried state/action pairs or confirm a violation against an
original implementation and a separately supplied mutant.

**Assurance.** A pass is `CONFORMS`: every driven answer is explained by the spec. This is dynamic conformance over the runs that were driven, never a proof. By default the driver does not check the spec's own properties. For [fixed serial plans](../skills/xiryu/references/test-plans.md), `--check-properties` checks observed states. For the model itself, run `xiryu check` on the spec, and `xiryu refine` against the requirements. Refinement transitivity (implementation ⊑ `.xry` ⊑ requirements) then carries those results over only as far as the driven runs go. Every verdict prints one `[xiryu] Scope: ...; unmodeled: ...` line, and the JSON report has the same text in `scope` / `unmodeled`.

## The implementation command (`--cmd`)

- Only the command passed with `--cmd` is run. It is split into an argv list the same way as `--llm-cmd`: `shlex` on POSIX, and `CommandLineToArgvW`-style quoting on Windows. It runs **without a shell**, so `;`, `$(...)`, globs and redirections reach the program as literal arguments. Spec and trace data travel only over stdin, never on the command line.
- It inherits the environment and the working directory. `TMPDIR` points to a private run directory that is removed afterwards.
- It runs in its own process group (POSIX: a new session; Windows: a new process group in a Job Object). When the run ends, on a timeout, on an error, or when `xiryu` receives SIGINT/SIGTERM/SIGHUP (Windows: Ctrl-C or Ctrl-Break), the whole group is killed. On Windows the job also ends the processes when `xiryu` itself is ended. This is best effort: if the job cannot be set up, only the process tree is killed at the end of the run.
- **stdout carries only the protocol.** Logs must go to stderr. Any output written to stdout after the last answer (an extra line or an unterminated one) is a protocol error. The driver keeps the last 4 KiB of stderr and puts the end of it (the last 300 characters) in error messages.
- Timeouts: each request must be read, and each answer must arrive, within `--timeout` seconds (default 10). After the run, stdin is closed, and the process must then exit with code 0 within `--timeout`.
- Bounds: one answer line may be at most 1 MiB, and at most 8 unread lines are buffered (a child that floods stdout blocks on its own pipe). `--episodes` must be in 1..10000 and `--depth` in 1..1000. Checking stops after 5,000,000 state checks (exit 2, no verdict); actions that write many variables make the enabledness search expensive and can hit this bound. An unexpected internal exception is also an `ERROR` (exit 2, no verdict), never a verdict.

**Fail-closed.** Each of the following ends the run with exit 2 and **no verdict**: a command that cannot start, a protocol violation (invalid or strict-JSON-violating answer, unknown or missing key, wrong protocol name, oversized line, unterminated last line), a timeout, the implementation exiting before it answers, a nonzero exit, not exiting after EOF, output after the last answer, or a spec with nothing to drive (every action is an `env` action the handshake did not declare). None of these can produce `CONFORMS`. The one exception: if a violation was already found, it is reported (exit 1/5) whatever the exit code of the process.

## Protocol `xiryu-stdio/v1`

The protocol is JSON lines. Each request and each answer is one UTF-8 JSON object followed by `\n`. Answers are parsed as strictly as `trace refine` traces: duplicate keys, `NaN` / `Infinity` and unknown keys are errors, and numbers are exact decimals.

| Request | Answer |
| :--- | :--- |
| `{"op":"handshake","protocol":"xiryu-stdio/v1","actions":[{"name":"book","role":"input"},...]}` | `{"protocol":"xiryu-stdio/v1","env":["close"],"parallel":true}` (`env` and `parallel` are optional: default `[]` / `false`) |
| `{"op":"reset"}` | `{"state": <raw JSON state>}` |
| `{"op":"step","action":"book"}` | `{"outcome":"applied"\|"rejected"\|"error","state":<raw JSON>,"detail":"..."}` (`state` may be omitted only with `error`; `detail` is optional) |
| `{"op":"parallel","actions":["book","book"]}` | `{"results":[{"outcome":...,"detail":...}, ...],"state":<raw JSON>}` (one result per action, in request order) |

**Names.** Action names on the protocol are the spec's public names. For a spec with maps (Issue #119) an
instance of an indexed action `action lock(k in locked)` is `lock(alice)` in the handshake `actions`, in
`step` / `parallel` requests and in the `env` answer; the driver never sends an internal name such as `@a0.0`.
A name in `env` that is not a public action name of the spec (an internal name, an unknown key, a bare
template name such as `lock`) is a protocol violation (exit 2, no verdict).

For `parallel`, the implementation should start all the requests together, for example behind a barrier, and answer with the state reached after all of them finish. It is sent only if the handshake declared `"parallel": true`.

## Action roles: `#: x.conformance.role:`

```
#: Sales close.
#: x.conformance.role: env
action close: open => not next.open
```

| Role | Driven? |
| :--- | :--- |
| `input` (default) | yes: an external request |
| `internal` | yes: internal progress the implementation exposes as a request, such as a worker tick |
| `env` | only if the handshake lists the action in `env` (timeouts, failures, clock). Every other `env` action is listed as `UNDRIVEN_ENV` in the report, and in `unmodeled` |

A role written on an indexed action applies to every instance (`#:` annotations on the template are inherited).

Issue #29 writes the role as `#: role:`. In the existing `#:` annotation reader, `role:` is a reserved key that is rejected with `ANNOTATION ERROR` (exit 2). `trace check`, `trace refine` and the other commands depend on that, so #80 retains `#: x.conformance.role:` as the supported spelling. A value other than `input` / `internal` / `env` is an error (exit 2).

## What is checked

The answers are projected through `obs.toml` exactly as in `trace refine`: the same fail-closed projection, ghosts, `hidden` belief states, and `rank`. With maps, `[map]` keys and `hidden` name each cell publicly (`"locked[alice]" = "$.locks.alice"`); an internal name (`@0.0`) is an undeclared variable (exit 2). The reset state must satisfy `init` (`--no-check-init` skips this). Every state must satisfy `assume` / `rule`.

| Answer | Required | Violation |
| :--- | :--- | :--- |
| `applied` | the spec guard holds in some belief state, and the effect (auto-frame included) plus `trans` explain the new abstract state. An abstract self-loop also needs `rank` to decrease | `GUARD_FALSE`, `EFFECT_MISMATCH`, `STUTTER_NOT_DECREASING` |
| `rejected` | the abstract state is unchanged. By default a legitimate refusal (403 / 409 / business rule) is allowed even when the spec guard holds, because the implementation may strengthen a guard. It needs no `rank` decrease | `REJECTED_STATE_CHANGED` |
| `error` | always a violation | `IMPLEMENTATION_ERROR` |
| `parallel` | some serial order of the fired actions explains every outcome and the final state: an applied action as a spec step, a rejected one as "unchanged". Intermediate states are enumerated from the spec, and no `rank` check is made inside a firing | `NON_LINEARIZABLE` |
| whole run | **Existential enabledness.** An action that was tried while the spec could fire it in *every* belief state (guard true and some successor satisfying effect, `trans` and `assume`) must be applied at least once in the run. Tries count both from a serial `step` and, per action, from a `parallel` firing. In a firing an action counts only if it can still fire after each other fired action, so losing a `CONFLICT` race legitimately (for example `book` after `close`) does not count. The successor search has no size cap: it is bounded only by the state-check budget, and running out of that budget ends the run with exit 2 (no verdict); it is never read as enabled or disabled. So an implementation that refuses everything (a "deadlock implementation") cannot pass on trace inclusion alone, whether its requests come serially or in parallel | `NEVER_APPLIED` |

`RANK_NEGATIVE`, `ASSUME_VIOLATED` and `INIT_VIOLATED` behave as in `trace refine`. A projection gap (`MAP_NOT_TOTAL`, `UNMAPPED_FIELD`) is `INVALID_TRACE` (exit 5). By default the run stops at the first violation. An incomplete planned case can continue with a fresh reset. The report includes the request/answer log of the reported episode through the offending answer.

For independent fixed cases, [`--plan FILE --continue-on-violation`](../skills/xiryu/references/test-plans.md#continue-after-a-case-violation) skips the remaining steps of a failing case and sends the same process a fresh reset for the next one. Inspect `plan.results` for each case. An implementation error, invalid projection or protocol fault still stops execution.

## Testing mandatory acceptance

Use [the Python and Node.js payment example](../skills/xiryu/references/distinguish.md#test-the-same-payment-workflow-in-python-and-nodejs)
when the implementation must accept enabled requests. Each language has a serial adapter in
`examples/conformance/payment/stdio_driver.*` that calls reset, step and snapshot. The payment
code owns the state. The driver here owns request selection and comparison with the spec.

With `--require-enabled`, a state-preserving rejection fails immediately with `ENABLED_REJECTED`
(exit 1) if every possible pre-state admits a legal successor for the action, including the guard,
effect, `trans` and `assume`. If only some states admit it, the usual refusal rules apply.
The JSON settings include `require_enabled: true` with this flag or `--pbt`. The flag defaults to serial execution
and rejects nonzero `--parallel-rate` or `--export-contracts` (exit 2).
Use `--require-action-coverage` separately for actions the run never applies.

## How requests are chosen

Requests are chosen by a deterministic random walk: the same `--seed`, spec and deterministic implementation give the same run. Each episode starts with `reset` and makes at most `--depth` requests:

- When the implementation supports `parallel`, then with probability `--parallel-rate` (default 0.25) a pair of actions is fired together, provided both are enabled in every belief state. Pairs that have not been fired yet are preferred.
- Otherwise, with probability 0.8, an action is chosen whose guard holds in some belief state. Actions that have never been applied are preferred. In the remaining cases, a disabled action is chosen as a negative probe, which the implementation should reject.
- When no action is enabled, one negative probe is sent and the episode ends.

**Parallel pairs** are pairs (a, b), with a = b allowed, such that one action writes a variable the other reads (in its guard or effect; `trans` is not considered) or writes (`INTERFERING`). If the spec has at most 65,536 abstract states, every state that satisfies `assume` is enumerated, and each pair is classified further:

- `CONFLICT`: firing one action can disable the other.
- `NON-COMMUTATIVE`: the two serial orders reach different states.

These are the same notions that `xiryu structure` audits with SAT, decided here by explicit enumeration without a solver. The classification has its own budget of 2,000,000 state checks; past it, the remaining pairs stay `INTERFERING` (this changes only the firing order, not any verdict). `CONFLICT` pairs are listed first, and each pair's `fired` count is in the report.

## Exit codes and report

| Exit | Status |
| :--- | :--- |
| 0 | `CONFORMS` (or `--export-contracts` written) |
| 1 | `CONFORMANCE_VIOLATED` |
| 2 | `SPEC ERROR` / `ANNOTATION ERROR` / `ERROR` (usage, spec, `obs.toml`, protocol, process errors; no report) |
| 3 | `COVERAGE_INSUFFICIENT` (`--require-action-coverage` and some drivable action was never applied) |
| 5 | `INVALID_TRACE` |

`--json` prints the `xiryu-conformance/v1` report as one compact line. `--json-out PATH` writes it indented, and `--json-out -` prints only the indented JSON. A path that leads to SPEC, OBS, the plan, the domain file, or a file that one of them names with `include` or `extends`, is refused before anything runs (exit 2). Without a verdict (exit 2, or a signal) no report is written and an earlier file at PATH stays, so read the exit code first. The report has these keys:

- `status`, `exit_code`, `scope`, `unmodeled`
- `command` (the argv), `settings`, `handshake`, `roles`, `undriven_env`
- `stats` (episodes, steps, parallel firings, applied/rejected)
- `coverage`, with `actions` (per-action attempted / attempted_enabled / applied / rejected), `actions_never_applied` and `parallel_pairs`
- `violation` (reason code, episode, step, detail, observed abstract state, belief sample, episode log)
- `implementation_exit_code`

Every action and variable name in the report (`roles`, `handshake.env`, `undriven_env`, `coverage`, the
`observed` and belief-sample keys, the log's `action` / `actions` / `linearization`, `detail`) is a public name.

## Static contract export (`--export-contracts`)

`conformance SPEC --export-contracts PATH|-` runs nothing. It writes `xiryu-contracts/v1`, a language-independent JSON document with these parts:

- the variables and their domains;
- `init`, `assume`, `trans` and `forbid`, each with its source text, location and a JSON AST. A `forbid` AST is the bad-state predicate, so an `invariant` is negated;
- for every action: its role, `pre` (the guard) and `post` (the effect, including the frame), each as source text plus a JSON AST, and the `writes`, `reads` and `frame` variable lists.

With maps (Issue #119) every name is public. Each cell is a variable (`locked[alice]`); a `map` / `set` default
adds one `init` item per cell whose `text`, `file` and `line` are those of the declaration and whose `default_of`
names the map; explicit `init` lines keep their own text and line. Each instance of an indexed action is one
contract named `lock(alice)` with the template's `file`, `line` and `pre` / `post` text, plus `template` (`lock`)
and `binding` (`{"k": "alice"}`, the key the template's parameter stands for); its ASTs and variable lists are the
instance's own. Items are matched to source lines through the spec's origin tables, never by position alone; a
mismatch is an internal error (exit 2, no export).

AST nodes are `{"const": b}`, `{"var": v, "next": bool}` (a bool variable), `{"var": v, "next": bool, "eq": value}` (an enum or int value), `{"not": n}`, `{"and": [...]}`, `{"or": [...]}`, `{"implies": [l, r]}`, `{"iff": [l, r]}` and `{"action_taken": name}`. Int comparisons appear lowered to value literals, the same relation that `check` encodes.

External static verifiers (Kani, CBMC, ...) or skills can generate code-level contracts from this JSON. The command itself does not verify the spec, so run `xiryu check` first; it also generates no language-specific code.

## Reference example (`examples/conformance/`)

`booking.xry` (seats 0..3, `open`; `book`, `cancel`, env `close`), `obs.toml`, and `booking_impl.py MODE`:

| Mode | Result |
| :--- | :--- |
| `correct` | `CONFORMS` (exit 0) |
| `guard_bug` | books after sales closed: `GUARD_FALSE` (exit 1) |
| `deadlock` | rejects every request: `NEVER_APPLIED` (exit 1) |
| `racy` | unlocked read-modify-write: two parallel `book` requests lose an update, `NON_LINEARIZABLE` (exit 1). With `--parallel-rate 0` it conforms, because the race only shows under parallel firing |

## Not implemented in this phase

- Concurrency beyond pairs. Each `parallel` firing has 2 actions and is checked in isolation; interval/linearizability checking of free-running concurrent logs is Phase 3.
- #80 leaves `mutator` injection out until the boundary values and expected outcomes for each
  scenario are specified. Without those rules a rejected input need not indicate a defect.
- #80 keeps the explicit pair enumeration above. Running `structure` directly would repeat the
  classification and add a solver dependency to the driver.
- LCOV source attestation of driven runs (Phase 2).
- Liveness, fairness and lassos.
