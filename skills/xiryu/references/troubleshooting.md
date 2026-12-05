# Setup and troubleshooting

## Install layout

```
$XIRYU/xiryu.py                          # CLI entry point (python3, stdlib only)
$XIRYU/xiryu-forge/                      # untrusted frontend: compiler, runner, mutator, forge prompt
$XIRYU/xiryu-kernel/target/debug/xiryu-kernel   # DRAT checker (built by cargo)
$XIRYU/xiryu-kernel/target/debug/xiryu-tt       # dependent-type checker (built by cargo)
```

`xiryu.py` finds the kernels relative to its own location, so you can run it from any cwd; spec and
proof paths are resolved against your cwd. `XIRYU_HOME` is only a convention used by this skill
(xiryu itself does not read it).

Requirements: Python 3.10+, Rust `cargo` (to build kernels), CaDiCaL (`cadical` on PATH) for `check`/`meta`/`forge`.
`prove` does not need CaDiCaL.

## Symptoms

| Symptom | Cause | Fix |
| :--- | :--- | :--- |
| `FileNotFoundError: [Errno 2] No such file or directory: 'cadical'` | CaDiCaL not on PATH | `export PATH=/dir/with/cadical:$PATH` or install it (`brew install cadical`, distro package, or build from source) |
| `FileNotFoundError: ... xiryu-kernel/target/debug/xiryu-kernel` (or `xiryu-tt`) | kernels not built (or built only with `--release`) | `(cd "$XIRYU/xiryu-kernel" && cargo build)` |
| `RuntimeError: CaDiCaL error: ...` | solver exited with something other than SAT(10)/UNSAT(20) | inspect the message; usually a broken cadical install |
| `[xiryu-tt] Result: REJECTED` + `No such file or directory (os error 2)` | wrong `.xrytt` path | fix the path (this REJECTED is not a proof failure) |
| `usage: xiryu ... invalid choice` (exit 2) | subcommand and file passed as one quoted string, or a typo | `python3 "$XIRYU/xiryu.py" check file.xry` |
| VIOLATION without the kernel built | expected: VIOLATION does not use the kernel; VERIFIED does | build kernels before trusting anything |

Note: a VIOLATION can be printed even when the kernels are missing, because only UNSAT results go to the kernel.

## Pending upstream changes (check before relying on them)

These are planned in the xiryu repo and may not be in your checkout yet:
- `XIRYU_CADICAL=/path/to/cadical` to select the solver binary, and a clear error message (instead of a traceback)
  when cadical or the kernel binaries are missing. Check: `grep -n XIRYU_CADICAL "$XIRYU/xiryu-forge/runner.py"`.
  If it prints nothing, use PATH as above.
- A test suite under `$XIRYU/tests/`.

## `forge`

`forge <requirements.md> [-o out.xry] [--llm-cmd "CMD"]` sends `xiryu-forge/prompts/forge_system.md` +
the requirements on stdin to `CMD` (split with shell rules; default `claude -p`), strips lines starting with
```` ``` ````, writes the rest to `-o` (default `generated.xry` in the cwd, overwritten), then runs `check`.
Exit 2 if the LLM command fails, else as `check`. Treat the generated spec like your own draft: read it,
fix it, and apply the VERIFIED checklist. An empty or property-less generated file prints VERIFIED.
For offline testing use a fake command, e.g. `--llm-cmd "sh -c 'cat >/dev/null; cat my.xry'"`.
