# Goldens of the native `xiryu` binary

Issue #137. The Rust implementation is canonical, and these files are its regression net:
`tests/test_golden.py` (part of `python3 tests/run_tests.py --fast`) runs every case through the
native binary (`xiryu-forge-rs/target/release/xiryu`) and compares the exit code and output with the
stored golden. A missing binary fails the test; nothing is skipped.

- `<corpus>.cases.json`: the inputs (argv, files, stdin, working directory) and an `excluded` map
  (case id -> reason) of cases that are never run.
- `<corpus>.golden.json`: what the native binary printed, per case, at level `exact`, `tagged`
  or `rc` (see the docstring of `regen.py` for the levels and the normalization), always with the
  run's verdict lines (`verdict`: `[xiryu] Result:`, `[structure] Result:`, `[meta] Summary:`, each meta
  mutant's classification `[meta] VACUOUS (...): 'label'`, `REFINES`, `[domain] ... gate PASSED`, the
  `status` / `exit_code` fields of a `--json` document and of every `.json` file the command writes, a
  labelled row named by its label, ...; see `verdict_lines` and `json_verdicts` in `regen.py`), and an
  `updates` list recording every deliberate change.

## Checking

    python3 tests/golden/regen.py                  # all corpora; exit 1 and a diff per mismatch
    python3 tests/golden/regen.py --corpus messages

## Changing a golden (deliberate output changes only)

When a change to the native binary changes what it prints on purpose (a reworded message, a new
line, a different exit code), record it in the same pull request:

    python3 tests/golden/regen.py --corpus messages --update --reason "Issue #N: <what changes and why>"

`--update` (POSIX only) runs each case natively with the normal CaDiCaL and with three
configurations that search differently (`PERTURBATIONS` in `regen.py`: other initial phases, variable
order, elimination and random seed), stores each case at the finest level on which all the runs
agree, and prints every case it adds, removes or changes. It writes the corpus only if
something changed, and appends `{"reason", "added", "removed", "changed"}` to the file's `updates`
list, so the reason is reviewed together with the diff. It refuses (exit 1, no file written, for
any of the selected corpora) if a case's exit code or verdict lines depend on the solver: only the
witness (trace, counterexample details, which property a meta counterexample happened to violate, the
solver's detail of an INCONCLUSIVE mutant) may differ between the runs, never the verdict, so
VACUOUS in one run and INCONCLUSIVE in the other (both exit 3) is refused, and so is mutant A
VACUOUS / B INCONCLUSIVE in one run and the other way round in another (same counts, same exit code). `--update` without
`--reason` is refused.

`python3 tests/golden/regen.py --perturb` runs check mode with a fourth configuration that
`--update` never uses (`CHECK_PERTURBATION`); it is how a change to the levels is checked against a
solver that searches differently from all of them. Outputs are normalized for the OS (`normalize`:
CRLF, the temporary directory and the checkout in every spelling; on Windows, backslashes in paths
only (`<TMP>` / `<REPO>` paths, drive and UNC paths, the relative paths of the case's argv), so a JSON
value `a\\b` stays distinct from `a/b`; and the OS error text, which keeps its class:
`<OS-ERROR:ENOENT>`, `<OS-ERROR:EACCES>`, ...), so the same goldens hold on Linux, macOS and Windows.
Windows reports opening a directory as "Access is denied." (EACCES) where POSIX says EISDIR (CPython does
the same: `test_directory_open_error_per_platform`). That is not normalized away: a case that opens a
directory carries `"nt_os_error": {"EISDIR": "EACCES"}`, and check mode on Windows expects exactly
`<OS-ERROR:EACCES>` where the golden has `<OS-ERROR:EISDIR>` (`regen.platform_golden`; such a case keeps
running on every OS).

Review rule: a golden diff in a pull request is a behaviour change. Each changed case must be
explained by the `reason`; an unexplained change is a regression, not something to regenerate.
There is no second implementation to compare with any more (until Phase 1b `--harvest` also
required `xiryu.py`, with the Rust and with the pure-Python forge, to print the same thing).

## Adding cases

Add the case to `<corpus>.cases.json` (ids must be unique; `posix_only: true` for cases that cannot
run on Windows; `nt_os_error` for a case whose OS error class differs there, see above) and run `--update` for that corpus with the reason. Inputs over 4 KB are stored
compressed (`z64`); see `encode_file` in `regen.py`.

A case whose implementation is a Python program writes `{PYTHON}` for the interpreter in its argv. In the golden it is
`<PYTHON>`, `elapsed_ms` is 0 and the release in the plan section of a conformance report is `<RELEASE>`.

The `conformance`, `test_plan` and `test_review` (`test diagnose`, `test rank`) goldens (2026-12) were compared with the
Python driver, plan, diagnosis and ranking tools before those were removed. They replace that comparison.

## `help_detection.json` (not a corpus)

The help-detection outcomes of every command that the native binary parses itself (`{"argv", "exit",
"usage"}` per line), frozen in Issue #137 P2b from the argparse parsers of `xiryu.py` at the commit
before `meta`, `forge`, `prove`, `refine` and `domain init` / `extract` / `sql-extract` / `new` left it
(both CLIs agreed on all of them then). `tests/test_cli_coverage.py` checks the native binary against it,
and `xiryu.py` too for the commands it still hosts. `regen.py` does not read or write it.
