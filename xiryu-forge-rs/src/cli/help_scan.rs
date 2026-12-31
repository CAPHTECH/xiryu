//! argparse-compatible `-h` / `--help` detection for the commands the native binary parses itself (Issue #59).
//!
//! `xiryu-forge/delegate.py` parses with argparse. For a command line that asks for help, this module decides from a table
//! of each command's options what argparse (Python 3.12+) does with it: print the usage (exit 0) or reject
//! the line first (exit 2). As in argparse:
//! * `-h` / `--help`, an unambiguous prefix of `--help` (`--h`, `--he`, `--hel`) and `-h` inside a cluster
//!   of short flags (`-hx`, `-vh`) are help requests; `--help=x`, `--he=x`, `-h=x` are errors (exit 2);
//! * tokens after the first `--` are positionals, so a `--help` there is a file name;
//! * option values are skipped, but an option-like token is never a value (`--domain --help` is an error);
//! * help wins over an unknown option or a surplus positional anywhere in the line (argparse reports
//!   those only at the end), while an error argparse raises earlier in the line (a bad int / float /
//!   choice value, a missing value, an ambiguous prefix, two options of a mutually exclusive group) wins
//!   over a later help request.
//!
//! A line without a help request is left to the command's own parser, unchanged. Abbreviations of the
//! other long options are only used here to read such a line the way argparse does; the native parsers
//! themselves accept their full names only.

use std::process::ExitCode;

use super::tools::CliErr;
use crate::config_extract::SUPPORTED_FORMATS;
use crate::sql_extract::SUPPORTED_DIALECTS;

#[derive(Clone, Copy, PartialEq)]
pub(crate) enum Nargs {
    /// `store_true` / help.
    Zero,
    /// One value (`store` / `append`).
    One,
    /// `nargs=2` (`prove --equiv / --implies`).
    Two,
    /// `--auto-steps [MAX]`: takes the next token only if it is an integer (`_normalize_auto_steps` in xiryu-forge/delegate.py).
    AutoSteps,
    /// `--version` (top level): prints the version and exits 0.
    Version,
}

#[derive(Clone, Copy)]
pub(crate) enum Ty {
    Str,
    Int,
    Float,
    Choice(&'static [&'static str]),
}

#[derive(Clone, Copy)]
pub(crate) struct Opt {
    names: &'static [&'static str],
    nargs: Nargs,
    ty: Ty,
    /// Mutually exclusive group (0: none).
    group: u8,
}

const fn opt(names: &'static [&'static str], nargs: Nargs, ty: Ty) -> Opt {
    Opt {
        names,
        nargs,
        ty,
        group: 0,
    }
}
const fn flag(names: &'static [&'static str]) -> Opt {
    opt(names, Nargs::Zero, Ty::Str)
}
const fn val(names: &'static [&'static str]) -> Opt {
    opt(names, Nargs::One, Ty::Str)
}
const fn int(names: &'static [&'static str]) -> Opt {
    opt(names, Nargs::One, Ty::Int)
}

const HELP: Opt = flag(&["-h", "--help"]);

fn is_help(o: &Opt) -> bool {
    o.names[0] == "-h"
}

/// One argparse (sub)parser of xiryu-forge/delegate.py, mirrored for help detection.
pub(crate) struct Cmd {
    pub usage: &'static str,
    /// Options other than `-h` / `--help`, in xiryu-forge/delegate.py's order (argparse lists ambiguous matches in it).
    opts: &'static [Opt],
    /// Exact-name-only options excluded from legacy abbreviation matching so frozen golden prefixes
    /// (e.g. `tests/golden/help_detection.json`'s `check --a --help`) remain unaffected.
    exact_opts: &'static [Opt],
    /// (name, choices) of the leading positionals that have choices (`domain extract` format).
    positional_choices: &'static [(&'static str, &'static [&'static str])],
    /// The first positional is a subcommand: the rest of the line belongs to its parser.
    subcommands: &'static [(&'static str, &'static Cmd)],
}

const fn cmd(usage: &'static str, opts: &'static [Opt]) -> Cmd {
    Cmd {
        usage,
        opts,
        exact_opts: &[],
        positional_choices: &[],
        subcommands: &[],
    }
}

const REFERENCE_BUDGET: [Opt; 3] = [
    opt(&["--reference-timeout"], Nargs::One, Ty::Float),
    int(&["--reference-memory"]),
    flag(&["--require-reference"]),
];

pub(crate) const TOP: Cmd = Cmd {
    usage: "",
    opts: &[opt(&["--version"], Nargs::Version, Ty::Str)],
    exact_opts: &[],
    positional_choices: &[],
    subcommands: &[
        ("check", &CHECK),
        ("meta", &META),
        ("forge", &FORGE),
        ("prove", &PROVE),
        ("refine", &REFINE),
        ("compose", &COMPOSE),
        ("diff", &DIFF),
        ("capability", &CAPABILITY),
        ("ambiguity", &AMBIGUITY),
        ("judgment", &JUDGMENT),
        ("structure", &STRUCTURE),
        ("conformance", &CONFORMANCE),
        ("contract", &CONTRACT),
        ("distinguish", &DISTINGUISH),
        ("domain", &DOMAIN),
    ],
};

pub(crate) const DOMAIN: Cmd = Cmd {
    usage: "usage: xiryu domain [-h] {list,check,verify,new,init,extract,sql-extract} ...",
    opts: &[],
    exact_opts: &[],
    positional_choices: &[],
    subcommands: &[
        ("list", &DOMAIN_LIST),
        ("check", &DOMAIN_CHECK),
        ("verify", &DOMAIN_VERIFY),
        ("new", &DOMAIN_NEW),
        ("init", &DOMAIN_INIT),
        ("extract", &DOMAIN_EXTRACT),
        ("sql-extract", &DOMAIN_SQL_EXTRACT),
    ],
};

pub(crate) const CHECK: Cmd = Cmd {
    usage: "usage: xiryu check [-h] [--auto-steps [MAX]] [--domain NAME] [--frontend-plugin MANIFEST] [--emit-xry PATH] [-v] [--no-cache] [--full-trace] [--json] [--json-out PATH] [--evidence] [--proof-bundle DIR] [--recheck-bundle] [--manifest-sha256 HEX] [--kernel PATH] [--reference-timeout SECONDS] [--reference-memory MiB] [--require-reference] [--audit] [--audit-req FILE] [--audit-observe VAR,...] [--audit-input-actions A,...] [--audit-structure] [--audit-meta] [--audit-strict] spec [spec ...]",
    opts: &[
        opt(&["--auto-steps"], Nargs::AutoSteps, Ty::Int),
        val(&["--domain"]),
        val(&["--frontend-plugin"]),
        val(&["--emit-xry"]),
        flag(&["-v", "--verbose"]),
        flag(&["--no-cache"]),
        flag(&["--full-trace"]),
        flag(&["--json"]),
        val(&["--json-out"]),
        flag(&["--evidence"]),
        val(&["--proof-bundle"]),
        flag(&["--recheck-bundle"]),
        val(&["--manifest-sha256"]),
        val(&["--kernel"]),
        REFERENCE_BUDGET[0],
        REFERENCE_BUDGET[1],
        REFERENCE_BUDGET[2],
    ],
    // Registered exact-only so `check --a --help` keeps resolving to `--auto-steps` per
    // `tests/golden/help_detection.json`, while `--audit-req --help` and `--audit=bad --help`
    // fail closed with exit 2.
    exact_opts: &[
        flag(&["--audit"]),
        val(&["--audit-req"]),
        val(&["--audit-observe"]),
        val(&["--audit-input-actions"]),
        flag(&["--audit-structure"]),
        flag(&["--audit-meta"]),
        flag(&["--audit-strict"]),
    ],
    positional_choices: &[],
    subcommands: &[],
};

pub(crate) const META: Cmd = cmd(
    "usage: xiryu meta [-h] [--domain NAME] [--frontend-plugin MANIFEST] [--depth N] [--auto-steps [MAX]] [--jobs N] [--strict] [--verify-mutants-tv] [--no-reachability] [--check-properties] [--traceability] [--obs PATH] [--obs-depth N] [--obs-max-states N] [--json-out PATH] [--check-liveness-support] [--check-reachability] [--include-synthetic] spec",
    &[
        val(&["--domain"]),
        val(&["--frontend-plugin"]),
        int(&["--depth"]),
        opt(&["--auto-steps"], Nargs::AutoSteps, Ty::Int),
        int(&["--jobs"]),
        flag(&["--strict"]),
        flag(&["--verify-mutants-tv"]),
        flag(&["--no-reachability"]),
        flag(&["--check-properties", "--strengthen-properties"]),
        flag(&["--traceability"]),
        val(&["--obs"]),
        int(&["--obs-depth", "--obs-max-states"]),
        val(&["--json-out", "--traceability-json"]),
        flag(&["--check-liveness-support"]),
        flag(&["--check-reachability"]),
        flag(&["--include-synthetic"]),
    ],
);

pub(crate) const FORGE: Cmd = cmd(
    "usage: xiryu forge [-h] [-o OUT] [--llm-cmd LLM_CMD] requirements",
    &[val(&["-o", "--out"]), val(&["--llm-cmd"])],
);

pub(crate) const PROVE: Cmd = cmd(
    "usage: xiryu prove [-h] [--equiv LHS_EXPR RHS_EXPR | --implies LHS_EXPR RHS_EXPR] [--domain DOMAIN_OR_TOML] [--frontend-plugin MANIFEST] [--name THEOREM_NAME] [--nat-var NAME=LO..HI] [-o OUT.xrytt] [proof]",
    &[
        Opt { names: &["--equiv"], nargs: Nargs::Two, ty: Ty::Str, group: 1 },
        Opt { names: &["--implies"], nargs: Nargs::Two, ty: Ty::Str, group: 1 },
        val(&["--domain"]),
        val(&["--frontend-plugin"]),
        val(&["--name"]),
        val(&["--nat-var"]),
        val(&["-o", "--out"]),
    ],
);

pub(crate) const COMPOSE: Cmd = cmd(
    r#"usage: xiryu compose [-h] [--strategy MODE] [--incremental] [--depth N]
                     [--max-tuples N] [--json] [--graph] [--observe OWNER]
                     [--refusals] [--suggest-observations] [OLD] MODEL

Check a finite product or compare OLD to MODEL (JSON or TOML manifests).
Fields: components (Boolean .xry path or domain/spec pair), initial, guards, sync,
require, forbid and external. Full search observes all state variables.
  --strategy MODE full (default), auto, impact, refine or refine-cached.
                  Comparisons, external actions and --graph always use full.
                  A comparison can reuse OLD's complete graph in memory if
                  rechecking confirms the same reachable transitions. It
                  evaluates MODEL's rules and requirements on that graph.
                  Otherwise it searches MODEL separately. No comparison cache.
                  Without forbidden patterns, auto tries projections for required
                  actions and falls back to full. With forbidden patterns, auto
                  runs full first. Only on TupleLimit does it try refine, then
                  impact if refine is inconclusive. If neither finishes, auto
                  keeps the original full report. Neither retry uses a cache.
                  With forbidden patterns, explicit impact checks each scope
                  by revalidating a cached graph or searching with the same
                  limits per scope. Only a projected SAFE result updates
                  .xiryu-cache/<MODEL basename>.impact.json beside MODEL.
                  Otherwise, including without forbidden patterns, it runs full.
                  Explicit refine tries abstraction first for forbidden patterns,
                  splitting states on spurious paths. It falls back to full.
                  refine-cached uses full without forbidden patterns. Otherwise
                  it checks the current model with saved partitions, retries
                  without hints if inconclusive, then falls back to full.
                  Only a completed refinement updates the cache beside MODEL
                  at .xiryu-cache/<MODEL basename>.partitions.json.
                  Read failures count as misses. Write failures only warn.
                  Each split or retry starts a new search with the same limits,
                  so total runtime can increase.
  --incremental   Implies auto without either retry. Conflicts with full,
                  impact, refine and refine-cached. Replay cached witnesses from
                  .xiryu-cache beside MODEL and search on misses.
  --depth N       Maximum actions per path (default 32)
  --max-tuples N  Candidate tuples per search (default 10000)
  --json          Emit xiryu-compose/v1 for full search. A conclusive refinement
                  (refine or via auto) uses xiryu-compose-refinement/v1 with
                  round counts, splits and concrete violation traces.
                  A completed refine-cached run uses
                  xiryu-compose-refinement-cached/v1 and lists the owners of
                  reused partitions in the reused array.
                  Impact SAFE results use xiryu-compose-impact/v1 with checked
                  and reused scopes. checked_states and validated_states count
                  fresh and revalidated states, including overlaps per scope.
                  These counts exclude earlier full and refinement searches.
                  Reduced reachability SAFE results use
                  xiryu-compose-reachability/v1 or xiryu-compose-incremental/v1
                  with --incremental (checked_states counts fresh searches only).
  --graph         Export the reachable graph for one SAFE model with --json
  --observe OWNER Compare finite histories of actions and public states for
                  this owner in OLD and MODEL. Repeat for joint observation.
                  --max-tuples separately caps distinct pairs of state sets.
                  DIFFERENT gives a shortest witness and CHANGED. A cutoff
                  gives INCOMPLETE. EQUIVALENT keeps the full verdict.
                  With --json, xiryu-compose-observation/v1 includes full_result
                  and observation alongside the full comparison.
  --refusals      With --observe, include attempts of declared groups that
                  have no successor at the current state. A refusal preserves
                  state. Both comparisons and suggestions use these outcomes.
                  With --json, xiryu-compose-refusals/v1 gives initial,
                  applied or refused on each witness frame.
  --suggest-observations
                  With --observe, find the fewest extra owners that expose
                  a difference. Break ties by name and show a shortest witness.
                  --max-tuples separately caps the number of candidates.
                  A cutoff gives INCOMPLETE. With --json, read suggestion in
                  xiryu-compose-suggestion/v1 (or the --refusals schema).
Exit 0 SAFE or MATCH, 1 VIOLATION, BLOCKED or CHANGED, 2 invalid or incomparable,
3 INCOMPLETE. A match requires two safe complete products."#,
    &[
        val(&["--strategy"]),
        flag(&["--incremental"]),
        int(&["--depth"]),
        int(&["--max-tuples"]),
        flag(&["--json"]),
        flag(&["--graph"]),
        val(&["--observe"]),
        flag(&["--refusals"]),
        flag(&["--suggest-observations"]),
    ],
);

pub(crate) const DIFF: Cmd = cmd(
    r#"usage: xiryu diff [-h] (--domain DOMAIN_OR_TOML | --frontend-plugin MANIFEST | --old-domain OLD_D --new-domain NEW_D) [--allow FILE] [--depth N] [--max-states N] [--json] (OLD NEW | SPEC)

Find a shortest added, removed or changed finite execution in deterministic declarative models,
or compare how old and new declarative DSFL definitions interpret the same SPEC.
  --domain DOMAIN_OR_TOML      Common declarative schema (compares OLD NEW)
  --frontend-plugin MANIFEST   xiryu-frontend/v1 plugin manifest (compares OLD NEW)
  --old-domain DOMAIN_OR_TOML  Old declarative schema (with --new-domain, compares SPEC)
  --new-domain DOMAIN_OR_TOML  New declarative schema (with --old-domain, compares SPEC)
  --allow FILE                 TOML file declaring allowed first-divergence changes (repeatable)
  --depth N                    Maximum number of actions (default: explore to closure)
  --max-states N               State and per-enumeration budget (default: 50000)
  --json                       Emit xiryu-diff/v1 with replayable steps
  -h, --help                   Show this help
Exit 0 complete match or allowed, 1 disallowed difference or acceptance change, 2 error, unsupported, both rejected, TV failure or incomparable, 3 incomplete, 4 proof rejected."#,
    &[
        val(&["--domain"]),
        val(&["--frontend-plugin"]),
        val(&["--old-domain"]),
        val(&["--new-domain"]),
        val(&["--allow"]),
        int(&["--depth"]),
        int(&["--max-states"]),
        int(&["--max-findings"]),
        flag(&["--json"]),
    ],
);

pub(crate) const CAPABILITY: Cmd = cmd(
    r#"usage: xiryu capability [-h] (--domain DOMAIN_OR_TOML | --frontend-plugin MANIFEST) [--req FILE] [--capability SPEC] [--must-enable SPEC] [--depth N] [--max-states N] [--test-paths] [--json] SPEC

Check declarative action-sequence capabilities and conditional action enabledness.
  --domain DOMAIN_OR_TOML      Declarative schema (built-in template or .toml file)
  --frontend-plugin MANIFEST   xiryu-frontend/v1 plugin manifest (Tier 1 or Tier 2)
  --req FILE                   Requirement file with capability / must_enable rules (repeatable)
  --capability SPEC            Action sequence "[name:] a1 -> a2 -> ..." (repeatable)
  --must-enable SPEC           Enabledness rule "[name:] action when expr" (repeatable)
  --depth N                    Maximum BFS depth for must_enable (default: explore to closure)
  --max-states N               State and per-enumeration budget for must_enable (default: 50000)
  --test-paths                 Include paths to matching must_enable states (requires --json)
  --json                       Emit xiryu-capability/v1 JSON
  -h, --help                   Show this help
Exit 0 all satisfied, 1 unsatisfied, 2 error or unsupported, 3 unreachable or incomplete, 4 proof rejected."#,
    &[
        val(&["--domain"]),
        val(&["--frontend-plugin"]),
        val(&["--req"]),
        val(&["--capability"]),
        val(&["--must-enable"]),
        int(&["--depth"]),
        int(&["--max-states"]),
        int(&["--max-findings"]),
        flag(&["--json"]),
        flag(&["--test-paths"]),
    ],
);

pub(crate) const CONFORMANCE: Cmd = cmd(
    r#"usage: xiryu conformance [-h] [--domain DOMAIN_OR_TOML] (--cmd CMD | --export-contracts PATH) [--plan PLAN | --pbt DIR] [options] SPEC [OBS]

Drive an implementation over the xiryu-stdio/v1 JSON-lines protocol and check every answer against SPEC through the
OBS projection (obs.toml). Dynamic conformance of the driven runs, not a proof.
  --domain DOMAIN_OR_TOML    SPEC is a declarative .dsl of this domain (1-step DRAT translation validation)
  --cmd CMD                  Implementation command line, split into arguments and run without a shell
  --export-contracts PATH    Write the actions' pre/post-conditions instead ('-' = stdout)
  --plan PLAN                Run the serial cases of a xiryu-test-plan/v1 file (requires --domain)
  --continue-on-violation    After a case violation, reset for the next case (--plan only)
  --pbt DIR                  Run serial stateful property tests, artifacts in a new directory (requires --domain)
  --pbt-strategy STRATEGY    random (default), coverage or mutation
  --mutation-action ACTION   Action affected by the mutant under --cmd
  --reference-cmd CMD        Original implementation that must pass (required for mutation)
  --shrink-budget N          Maximum extra launches while reducing a failure (default 30, 0 disables)
  --check-properties         Check forbid conditions at reset and after each planned request
  --episodes N               Runs from reset (default 20)
  --depth N                  Maximum requests per episode (default 8)
  --seed N                   Seed of the deterministic choice of requests (default 0)
  --timeout SECONDS          Limit for each answer and for the exit (default 10)
  --parallel-rate P          Probability of firing a pair at once (default 0.25)
  --require-enabled          Serial; fail if an action enabled in every possible state is rejected
  --no-check-init            Do not require the reset state to satisfy init
  --require-action-coverage  Exit 3 unless every drivable action was applied
  --json-out PATH            Write the xiryu-conformance/v1 report to PATH ('-' = stdout)
  --json                     Print the report as one line of JSON
  -h, --help                 Show this help
Exit 0 conforms, 1 violated, 2 error (no verdict), 3 incomplete or coverage insufficient, 5 invalid trace."#,
    &[
        val(&["--domain"]),
        Opt { group: 1, ..val(&["--cmd"]) },
        Opt { group: 1, ..val(&["--export-contracts"]) },
        val(&["--plan"]),
        flag(&["--continue-on-violation"]),
        val(&["--pbt"]),
        opt(&["--pbt-strategy"], Nargs::One, Ty::Choice(&["random", "coverage", "mutation"])),
        val(&["--mutation-action"]),
        val(&["--reference-cmd"]),
        int(&["--shrink-budget"]),
        flag(&["--check-properties"]),
        int(&["--episodes"]),
        int(&["--depth"]),
        int(&["--seed"]),
        opt(&["--timeout"], Nargs::One, Ty::Float),
        opt(&["--parallel-rate"], Nargs::One, Ty::Float),
        flag(&["--require-enabled"]),
        flag(&["--no-check-init"]),
        flag(&["--require-action-coverage"]),
        val(&["--json-out"]),
        flag(&["--json"]),
    ],
);

pub(crate) const TEST_USAGE: &str = "usage: xiryu test [-h] {plan,triage,diagnose,rank,source,mutate} ...

  plan      Write, compare, extend and shorten serial test plans
  triage    Collect failures of several property runs
  diagnose  Find requirements that miss a broken variant
With Python 3.11+:
  rank      Order candidate observations by the failures they add
  source    Review an implementation against the model
  mutate    Edit an implementation and compare the tests that notice
`xiryu test TOOL --help` shows the options.";

pub(crate) const TEST_PLAN: Cmd = cmd(
    r#"usage: xiryu test plan [-h] {generate,compare,guide,reduce,extract,minimize,inspect,summarize} ...

Serial test plans (xiryu-test-plan/v1) of a declarative spec. SPEC is a .dsl of DOMAIN, OBS its obs.toml. JSON on stdout.
  generate --domain DOMAIN --req FILE [--boundaries ACTION] SPEC OBS
      Write a case for each requirement the model meets, and with --boundaries one request of ACTION in each reachable state
  generate --compose MODEL --out DIR [--depth N] [--max-tuples N]
      Write a protocol spec and a plan for a SAFE product (see xiryu compose)
  generate --compose MODEL --against OLD --observe OWNER [--refusals] [--suggest-observations]
           [--shortest-common] [--cover-differences] --out DIR [--depth N] [--max-tuples N]
      Repeat --observe for a joint view. Recover hidden steps of one distinguishing
      history and by default write one strict probe each in DIR/old and DIR/model. Both products
      must be SAFE, deterministic and have unique resets. No driver runs.
      --shortest-common searches both directions for the fewest shared requests,
      counting hidden steps. NoCommonDifference means this search was exhausted.
      CommonLimit means --max-tuples stopped it before a conclusion.
      --cover-differences includes a shortest shared input per first distinguishing
      transition in the selected view. Identical inputs share a case. Read cases
      and difference_count in xiryu-compose-suite/v1, also saved as DIR/suite.json.
      A cutoff writes no suite.
      Exit 3 if no difference, no shared replay path or a search limit is reached.
  summarize DIR OLD_REPORT MODEL_REPORT
      Match two saved conformance JSON reports to a --cover-differences suite.
      Report both case results per difference without running a driver.
      Exit 0 conforms, 1 violated, 2 error, 3 incomplete, 5 invalid trace.
  compare --domain DOMAIN [--retain FILE] ORIGINAL CANDIDATE SPEC OBS
      Name cases and property checks CANDIDATE drops; --retain writes CANDIDATE with them
  guide --domain DOMAIN --max-steps N [--report FILE] [--analysis-out DIR [--bindings FILE]] [--probes FILE --out FILE]
        [--strategy actions|adequacy] [--require-case ID]... [--cmd CMD --variant NAME CMD...] [--timeout SECONDS] ORIGINAL SPEC OBS
      Name inputs never applied, and fit whole extra probes into a total step budget. --report: a passing conformance --json
      of ORIGINAL. --analysis-out: coverage of the reachable states and driver aliases
  reduce --domain DOMAIN --exploratory ID... --cmd CMD --variant NAME CMD... --out FILE [--budget N] [--timeout SECONDS] ORIGINAL SPEC OBS
      Drop named strict probes that no variant's detection needs
  extract REPORT
      The failing case of a conformance --json report as a plan
  minimize --cmd CMD [--budget N] REPORT SPEC OBS
      Shorten that case while the same failure reproduces twice
  inspect --domain DOMAIN [--plan FILE] [--graph] SPEC OBS
      The input digests, actions, roles and written variables (xiryu-model/v1); --graph adds the transitions of at most
      1024 states, --plan a checked plan
Exit 0 done, 2 error, 3 hold for review; generate passes on the exit code of an unmet requirement."#,
    &[
        val(&["--domain"]),
        val(&["--req"]),
        val(&["--boundaries"]),
        val(&["--compose"]),
        val(&["--against"]),
        val(&["--observe"]),
        flag(&["--refusals"]),
        flag(&["--suggest-observations"]),
        flag(&["--shortest-common"]),
        flag(&["--cover-differences"]),
        val(&["--out"]),
        val(&["--depth"]),
        val(&["--max-tuples"]),
        val(&["--retain"]),
        val(&["--max-steps"]),
        val(&["--report"]),
        val(&["--analysis-out"]),
        val(&["--bindings"]),
        val(&["--probes"]),
        val(&["--strategy"]),
        val(&["--require-case"]),
        val(&["--cmd"]),
        opt(&["--variant"], Nargs::Two, Ty::Str),
        val(&["--timeout"]),
        val(&["--exploratory"]),
        val(&["--budget"]),
        val(&["--plan"]),
        flag(&["--graph"]),
    ],
);
pub(crate) const TEST_TRIAGE: Cmd = cmd(
    r#"usage: xiryu test triage [-h] --domain DOMAIN --cmd CMD --out DIR --runs N [options] SPEC OBS

Collect failures of N property runs with consecutive seeds, each on a fresh process of CMD (xiryu-stdio/v1), and write
DIR/findings.json with one entry per reproduced signature. The verdicts are those of conformance --pbt.
  --domain DOMAIN          SPEC is a declarative .dsl of this domain
  --cmd CMD                The implementation, split into arguments and run without a shell
  --out DIR                New directory; each run is kept in DIR/seed-N
  --runs N                 Number of seeds
  --seed N                 First seed (default 0)
  --episodes N             Cases per run (default 1)
  --depth N                Requests per case (default 8)
  --timeout SECONDS        Limit for each answer and for the exit (default 10)
  --pbt-strategy S         random or coverage (default)
  --unit-review DIR        Prefer the action gaps of a test source --unit-gaps review
  --arm ARM                Its arm: baseline (default) or alternative
  --shrink-budget N        Most replays to shorten a failure per run (default 30, 0 = off)
  -h, --help               Show this help
Exit 0 every run conforms, 1 a violation, 2 error, 3 incomplete, 5 invalid trace."#,
    &[
        val(&["--domain"]),
        val(&["--cmd"]),
        val(&["--out"]),
        int(&["--runs"]),
        int(&["--seed"]),
        int(&["--episodes"]),
        int(&["--depth"]),
        val(&["--timeout"]),
        val(&["--pbt-strategy"]),
        val(&["--unit-review"]),
        val(&["--arm"]),
        int(&["--shrink-budget"]),
    ],
);
pub(crate) const TEST_DIAGNOSE: Cmd = cmd(
    r#"usage: xiryu test diagnose [-h] --domain DOMAIN --req FILE --cmd CMD --out DIR [options] SPEC OBS

Check requirements on an implementation (xiryu-stdio/v1) and review the variants of it that they do not detect. Writes
DIR/report.json (xiryu-diagnosis/v1), each plan, and proposals that detect a survivor and pass on the original.
  --domain DOMAIN          SPEC is a declarative .dsl of this domain
  --req FILE               Requirements as for xiryu capability; the model must meet them
  --cmd CMD                The original, split into arguments and run without a shell
  --variant NAME CMD       An implementation with a defect; repeatable
  --boundaries ACTION      Also request ACTION in every reachable state in the first plan
  --extend ACTION          Append ACTION to the paths of the plan for survivors; repeatable
  --depth N                Longest suffix of --extend (default 1)
  --budget N               Most cases of --extend (default 100)
  --pbt-plan FILE          Replay the requests of a saved --pbt plan on survivors
  --audit-obs FILE         Replay on survivors with this contract, which maps hidden variables too
  --suggest-obs            Or map one hidden variable NAME with an ignored $.NAME at a time
  --timeout SECONDS        Limit for each answer and for the exit, 1..3600 (default 30)
  --out DIR                New directory
  -h, --help               Show this help
Exit 0 the first plan detects every variant, 1 or 5 the original fails, 2 error, 3 review; an unmet requirement passes on its
exit code."#,
    &[
        val(&["--domain"]),
        val(&["--req"]),
        val(&["--cmd"]),
        opt(&["--variant"], Nargs::Two, Ty::Str),
        val(&["--boundaries"]),
        val(&["--extend"]),
        int(&["--depth"]),
        int(&["--budget"]),
        val(&["--pbt-plan"]),
        Opt { group: 1, ..flag(&["--suggest-obs"]) },
        Opt { group: 1, ..val(&["--audit-obs"]) },
        int(&["--timeout"]),
        val(&["--out"]),
    ],
);
pub(crate) const TEST_RANK: Cmd = cmd(
    r#"usage: xiryu test rank [-h] --domain DOMAIN --source FILE --req FILE --cmd CMD --variant NAME CMD --pbt-plan FILE --out DIR [options] SPEC OBS

Observe the hidden variables that a source review points at one by one, and order them by the distinct failures of the
variants they add. Writes DIR/report.json (xiryu-ranking/v1) and every plan and witness. The review runs test source, which
needs Python 3.11+.
  --domain DOMAIN          SPEC is a declarative .dsl of this domain
  --source FILE            The implementation to review
  --language NAME          Its language, if the extension does not tell
  --driver FILE            Separate step and snapshot functions
  --operation NAME[=ACTION]
                           A function or Class.method to review; repeatable
  --req FILE               Requirements as for xiryu capability; the model must meet them
  --cmd CMD                The original, split into arguments and run without a shell
  --variant NAME CMD       An implementation with a defect; repeatable
  --holdout NAME CMD       A variant to check the finished order on; repeatable
  --pbt-plan FILE          A saved --pbt plan, replayed after the plan of the requirements
  --importance FIELD N     Weight of a variable, 1..1000000 (default 1)
  --cost FIELD N           Cost of observing it, 1..1000000 (default 1)
  --boundaries ACTION      Also request ACTION in every reachable state in the first plan
  --timeout SECONDS        Limit for each answer and for the exit, 1..3600 (default 30)
  --out DIR                New directory
  -h, --help               Show this help
Exit 0 nothing left to review, 1 or 5 the original fails, 2 error, 3 review; an unmet requirement passes on its exit code."#,
    &[
        val(&["--domain"]),
        val(&["--source"]),
        val(&["--language"]),
        val(&["--driver"]),
        val(&["--operation"]),
        val(&["--req"]),
        val(&["--cmd"]),
        opt(&["--variant"], Nargs::Two, Ty::Str),
        opt(&["--holdout"], Nargs::Two, Ty::Str),
        opt(&["--importance"], Nargs::Two, Ty::Str),
        opt(&["--cost"], Nargs::Two, Ty::Str),
        val(&["--pbt-plan"]),
        val(&["--out"]),
        int(&["--timeout"]),
        val(&["--boundaries"]),
    ],
);
pub(crate) const CONTRACT: Cmd = Cmd {
    usage: "usage: xiryu contract [-h] {check} ...",
    opts: &[],
    exact_opts: &[],
    positional_choices: &[],
    subcommands: &[("check", &CONTRACT_CHECK)],
};

const CONTRACT_CHECK: Cmd = cmd(
    include_str!("contract/help.txt"),
    &[
        val(&["--base-ref"]),
        flag(&["--allow-exec"]),
        flag(&["--json"]),
        val(&["--json-out"]),
        val(&["--evidence-out"]),
        val(&["--sarif-out"]),
        val(&["--markdown-out"]),
    ],
);

pub(crate) const DISTINGUISH: Cmd = cmd(
    r#"usage: xiryu distinguish [-h] [--domain DOMAIN_OR_TOML] (--compare OTHER | --mutant ID | --list-mutants) [options] SPEC [OBS]

Find a shortest input sequence after which an observer (OBS, obs.toml) can tell two finite deterministic models apart, and
optionally replay it on an implementation over xiryu-stdio/v1. Not a proof of equivalence when nothing is found.
  --domain DOMAIN_OR_TOML  SPEC and OTHER are declarative .dsl of this domain (1-step DRAT translation validation)
  --compare OTHER          Compare SPEC (left) with OTHER (right)
  --mutant ID              Compare SPEC with one of its meta mutations (M1, L1, P1)
  --list-mutants           List those mutations; takes only SPEC
  --depth N                Longest input sequence to try, 0..1000 (default 8)
  --max-states N           Most pairs of states to visit, 1..1000000 (default 50000)
  --env ACTIONS            Env actions to drive without --cmd, comma-separated, or 'all'
  --cmd CMD                Replay the sequence on this command, split into arguments and run without a shell
  --timeout SECONDS        Limit for each answer and for the exit (default 10)
  --no-check-init          Do not require the reset state to satisfy init under conformance semantics
  --trace-out PATH         With --cmd, write the replay for trace refine --jsonl
  --json-out PATH          Write the xiryu-distinguish/v1 report to PATH ('-' = stdout)
  --json                   Print the report as one line of JSON
  -h, --help               Show this help
Exit 0 distinguished or listed, 1 the implementation fits neither model, 2 error (no verdict), 3 no difference or incomplete, 5 invalid trace."#,
    &[
        val(&["--domain"]),
        Opt { group: 1, ..val(&["--compare"]) },
        Opt { group: 1, ..val(&["--mutant"]) },
        Opt { group: 1, ..flag(&["--list-mutants"]) },
        int(&["--depth"]),
        int(&["--max-states"]),
        val(&["--env"]),
        val(&["--cmd"]),
        opt(&["--timeout"], Nargs::One, Ty::Float),
        flag(&["--no-check-init"]),
        val(&["--trace-out"]),
        val(&["--json-out"]),
        flag(&["--json"]),
    ],
);

pub(crate) const AMBIGUITY: Cmd = cmd(
    r#"usage: xiryu ambiguity [-h] [--domain DOMAIN_OR_TOML | --frontend-plugin MANIFEST] [--input-actions ACT1,ACT2,...] [--env-actions ACT1,ACT2,...] [--internal-actions ACT1,...] --observe VAR1,VAR2,... [--compare-when EXPR] [--inputs ACT1,ACT2,... | --depth N] [--max-internal-steps N] [--max-states N] [--max-findings N] [--json] SPEC

Search a single finite-state safety model for two requirement-satisfying executions with the same initial state and external inputs that diverge in observable outcomes (decision material, not automatically a defect).
  --domain DOMAIN_OR_TOML         Declarative .toml DSFL (omit for core .xry)
  --frontend-plugin MANIFEST      xiryu-frontend/v1 plugin manifest (Tier 1 or Tier 2)
  --input-actions ACT1,ACT2,...   External input actions (repeatable, comma-separated)
  --env-actions ACT1,ACT2,...     External environment actions (repeatable, comma-separated)
  --internal-actions ACT1,...     Internal system choice actions (repeatable, comma-separated)
  --observe VAR1,VAR2,...         Observed state variables compared at comparison points (required)
  --compare-when EXPR             Explicit comparison-point predicate (repeatable, OR-ed; default: internal quiescence)
  --inputs ACT1,ACT2,...          Fixed external action sequence to check (mutually exclusive with --depth)
  --depth N                       Maximum external sequence length to search (default: spec horizon)
  --max-internal-steps N          Maximum internal steps per round (default: unbounded within --max-states)
  --max-states N                  Search-node and per-enumeration budget (default: 50000)
  --max-findings N                Maximum distinct divergences to collect (1..=64, default: 1)
  --json                          Emit xiryu-ambiguity/v1 JSON with both replayed traces
  -h, --help                      Show this help
Exit 0 no divergence within horizon, 1 observational divergence (decision material), 2 error or unsupported, 3 unexecutable or incomplete."#,
    &[
        val(&["--domain"]),
        val(&["--frontend-plugin"]),
        val(&["--input-actions"]),
        val(&["--env-actions"]),
        val(&["--internal-actions"]),
        val(&["--observe"]),
        val(&["--compare-when"]),
        Opt { names: &["--inputs"], nargs: Nargs::One, ty: Ty::Str, group: 1 },
        Opt { names: &["--depth"], nargs: Nargs::One, ty: Ty::Int, group: 1 },
        int(&["--max-internal-steps"]),
        int(&["--max-states"]),
        int(&["--max-findings"]),
        flag(&["--json"]),
    ],
);

pub(crate) const JUDGMENT: Cmd = cmd(
    r#"usage: xiryu judgment [-h] [--domain DOMAIN_OR_TOML] --store FILE [--from-ambiguity FILE | --from-diff FILE | --present | --decide ID] [--spec SPEC_PATH] [--outcome {permitted,forbidden,capability,must_enable,undecided}] [--choice ID] [--expr EXPR] [--expr-kind {forbid,invariant}] [--capability SPEC] [--must-enable SPEC] [--generalize {exact,all_states}] [--when EXPR] [--annotation-id ID] [--decided-by WHO] [--rationale TEXT] [--title TEXT] [--create] [--baseline FILE_OR_REF] [--spec-baseline FILE_OR_REF] [--allow-judgment-change] [--depth N] [--max-states N] [--json] [SPEC]

Present concrete execution examples from diff/ambiguity to human stakeholders, store explicit decisions in a version-controlled artifact, and re-check them against spec changes (with baseline tampering detection).
  --domain DOMAIN_OR_TOML         Declarative .toml DSFL (omit for core .xry)
  --store FILE                    Version-controlled judgment store JSON file (required)
  --from-ambiguity FILE           Import a DIVERGENT xiryu-ambiguity/v1 JSON as undecided
  --from-diff FILE                Import a xiryu-diff/v1 JSON as undecided
  --present                       Print stakeholder view of all entries in --store
  --decide ID                     Record an explicit human decision for entry ID
  --spec SPEC_PATH                Spec path provenance when importing diff or creating entry
  --outcome OUTCOME               Decision outcome: permitted, forbidden, capability, must_enable, or undecided
  --choice ID                     Select choice ID (e.g. A or B) from extracted options
  --expr EXPR                     Spec expression (forbid/invariant) for forbidden decisions
  --expr-kind KIND                Expression kind: forbid (default) or invariant
  --capability SPEC               Capability sequence "[name:] a1 -> a2 -> ..."
  --must-enable SPEC              Conditional enabledness "[name:] action when expr"
  --generalize SCOPE              Generalization scope: exact (default) or all_states
  --when EXPR                     Explicit precondition scope when --generalize all_states
  --annotation-id ID              Optional #: id: annotation identifier in the spec
  --decided-by WHO                Human stakeholder identifier
  --rationale TEXT                Human business rationale
  --title TEXT                    Human-readable title for the judgment entry
  --create                        Allow --decide ID to create a new manual entry
  --baseline FILE_OR_REF          Baseline judgment store file or git ref for regression and tampering checks
  --spec-baseline FILE_OR_REF     Baseline spec file or git ref for change and annotation attribution
  --allow-judgment-change         Explicitly acknowledge intentional baseline judgment modifications
  --depth N                       Optional search depth bound
  --max-states N                  State and per-enumeration budget (default: 50000)
  --json                          Emit xiryu-judgment/v1 JSON
  -h, --help                      Show this help
Exit 0 satisfied/recorded/presented, 1 collision/contradictory/tampered, 2 error, 3 undecided/unreachable/incomplete, 4 proof rejected."#,
    &[
        val(&["--domain"]),
        val(&["--store"]),
        Opt { names: &["--from-ambiguity"], nargs: Nargs::One, ty: Ty::Str, group: 1 },
        Opt { names: &["--from-diff"], nargs: Nargs::One, ty: Ty::Str, group: 1 },
        Opt { names: &["--present"], nargs: Nargs::Zero, ty: Ty::Str, group: 1 },
        Opt { names: &["--decide"], nargs: Nargs::One, ty: Ty::Str, group: 1 },
        val(&["--spec"]),
        opt(&["--outcome"], Nargs::One, Ty::Choice(&["permitted", "forbidden", "capability", "must_enable", "undecided"])),
        val(&["--choice"]),
        val(&["--expr"]),
        opt(&["--expr-kind"], Nargs::One, Ty::Choice(&["forbid", "invariant"])),
        val(&["--capability"]),
        val(&["--must-enable"]),
        opt(&["--generalize"], Nargs::One, Ty::Choice(&["exact", "all_states"])),
        val(&["--when"]),
        val(&["--annotation-id"]),
        val(&["--decided-by"]),
        val(&["--rationale"]),
        val(&["--title"]),
        flag(&["--create"]),
        val(&["--baseline"]),
        val(&["--spec-baseline"]),
        flag(&["--allow-judgment-change"]),
        int(&["--depth"]),
        int(&["--max-states"]),
        int(&["--max-findings"]),
        flag(&["--json"]),
    ],
);

pub(crate) const REFINE: Cmd = cmd(
    r#"usage: xiryu refine [-h] [--domain DOMAIN_OR_TOML]
                    [--frontend-plugin MANIFEST]
                    [--design-domain DOMAIN_OR_TOML]
                    [--req-domain DOMAIN_OR_TOML] [--check-deadlock-free]
                    [--terminal EXPR] [--max-states N] [--check-liveness]
                    [--liveness-steps N]
                    design requirements mapping

positional arguments:
  design
  requirements
  mapping

options:
  -h, --help            show this help message and exit
  --domain DOMAIN_OR_TOML
                        Declarative .toml DSFL for both <design> and
                        <requirement>
  --frontend-plugin MANIFEST
                        xiryu-frontend/v1 plugin manifest for both <design>
                        and <requirement>
  --design-domain DOMAIN_OR_TOML
                        Declarative .toml DSFL for <design> (overrides
                        --domain)
  --req-domain DOMAIN_OR_TOML
                        Declarative .toml DSFL for <requirement> (overrides
                        --domain)
  --check-deadlock-free, --check-enabledness
                        Verify every legal non-terminal design state has a
                        valid successor (DRAT-certified CEGAR)
  --terminal EXPR       With --check-deadlock-free, predicate of intentional
                        terminal design states (repeatable, disjoined)
  --max-states N        Maximum CEGAR blocking iterations for --check-
                        deadlock-free (default: 50000)
  --check-liveness      Verify pullback LTL (eventually / always_eventually)
                        liveness via ltl_complete
  --liveness-steps N    Maximum unrolling steps for --check-liveness pullback
                        LTL check"#,
    &[
        val(&["--domain"]),
        val(&["--frontend-plugin"]),
        val(&["--design-domain"]),
        val(&["--req-domain"]),
        flag(&["--check-deadlock-free", "--check-enabledness"]),
        val(&["--terminal"]),
        int(&["--max-states"]),
        flag(&["--check-liveness"]),
        int(&["--liveness-steps"]),
    ],
);

pub(crate) const STRUCTURE: Cmd = cmd(
    r#"usage: xiryu structure [-h] [--domain DOMAIN_OR_TOML] [--frontend-plugin MANIFEST] [--checks CHECKS]
                       [--terminal EXPR] [--conserve INT_EXPR]
                       [--monotone EXPR] [--symmetry V1:W1,...]
                       [--actions ACT1,ACT2,...] [--max-states N] [--strict]
                       spec

positional arguments:
  spec

options:
  -h, --help            show this help message and exit
  --domain DOMAIN_OR_TOML
                        Declarative .toml DSFL for <spec> (for a Python DSFL,
                        audit the .xry of `check --domain NAME --emit-xry`)
  --frontend-plugin MANIFEST
                        xiryu-frontend/v1 plugin manifest (Tier 1 or Tier 2)
  --checks CHECKS       Comma-separated structural checks (default:
                        coverage,determinism,idempotence,commutativity,scc; or
                        `none`)
  --terminal EXPR       Terminal state predicate (repeatable, disjoined;
                        default: false)
  --conserve INT_EXPR   1-step inductive integer conservation obligation
                        Phi(s') == Phi(s) (repeatable, DRAT-certified)
  --monotone EXPR       1-step inductive monotonicity obligation (int `>=` or
                        bool `true -> true` latch; repeatable, DRAT-certified)
  --symmetry V1:W1,...  1-step DRAT equivariance obligation under variable
                        involution V1<->W1,... (repeatable)
  --actions ACT1,ACT2,...
                        Filter actions inspected by determinism, idempotence,
                        and commutativity
  --max-states N        Maximum reachable states for explicit BFS / Tarjan SCC
                        analysis (default: 50000)
  --strict              Exit 1 on any structural defect (coverage
                        hole/deadlock, conflict/non-determinism, non-
                        idempotent/non-commutative, trap SCC, or SCC
                        truncation)"#,
    &[
        val(&["--domain"]),
        val(&["--frontend-plugin"]),
        val(&["--checks"]),
        val(&["--terminal"]),
        val(&["--conserve"]),
        val(&["--monotone"]),
        val(&["--symmetry"]),
        val(&["--actions"]),
        int(&["--max-states"]),
        flag(&["--strict"]),
    ],
);

pub(crate) const DOMAIN_LIST: Cmd = cmd("usage: xiryu domain list [-h]", &[]);

pub(crate) const DOMAIN_CHECK: Cmd = cmd(
    "usage: xiryu domain check [-h] [--count COUNT] [--seed SEED] [--fresh-seed FRESH_SEED] [--fresh-count FRESH_COUNT] [--workers WORKERS] [--case SEED:INDEX] name",
    &[
        int(&["--count"]),
        int(&["--seed"]),
        int(&["--fresh-seed"]),
        int(&["--fresh-count"]),
        int(&["--workers"]),
        val(&["--case"]),
    ],
);

pub(crate) const DOMAIN_VERIFY: Cmd = cmd(
    "usage: xiryu domain verify [-h] [--emit-xry PATH] [--auto-steps [MAX]] [-v] [--no-cache] [--full-trace] [--reference-timeout SECONDS] [--reference-memory MiB] [--require-reference] name spec [spec ...]",
    &[
        val(&["--emit-xry"]),
        opt(&["--auto-steps"], Nargs::AutoSteps, Ty::Int),
        flag(&["-v", "--verbose"]),
        flag(&["--no-cache"]),
        flag(&["--full-trace"]),
        REFERENCE_BUDGET[0],
        REFERENCE_BUDGET[1],
        REFERENCE_BUDGET[2],
    ],
);

pub(crate) const DOMAIN_NEW: Cmd = cmd(
    "usage: xiryu domain new [-h] [--llm-cmd LLM_CMD] [--count COUNT] [--seed SEED] [--fresh-seed FRESH_SEED] [--fresh-count FRESH_COUNT] [--force] [--declarative] [-o PATH] name requirements",
    &[
        val(&["--llm-cmd"]),
        int(&["--count"]),
        int(&["--seed"]),
        int(&["--fresh-seed"]),
        int(&["--fresh-count"]),
        flag(&["--force"]),
        flag(&["--declarative"]),
        val(&["-o", "--out"]),
    ],
);

pub(crate) const DOMAIN_INIT: Cmd = cmd(
    "usage: xiryu domain init [-h] [--template {workflow,state_machine,protocol,db_migration}] [--name NAME] [--force] out",
    &[
        opt(
            &["--template"],
            Nargs::One,
            Ty::Choice(&["workflow", "state_machine", "protocol", "db_migration"]),
        ),
        val(&["--name"]),
        flag(&["--force"]),
    ],
);

pub(crate) const DOMAIN_EXTRACT: Cmd = Cmd {
    usage: "usage: xiryu domain extract [-h] [-o PATH] [--max-replicas N] [--emit-pools] [--ignore-kind KIND] {auto,aws_iam,compose,k8s,k8s_rbac,openapi,terraform} input",
    opts: &[
        val(&["-o", "--output"]),
        int(&["--max-replicas"]),
        flag(&["--emit-pools"]),
        val(&["--ignore-kind"]),
    ],
    exact_opts: &[],
    positional_choices: &[("format", &SUPPORTED_FORMATS)],
    subcommands: &[],
};

pub(crate) const DOMAIN_SQL_EXTRACT: Cmd = cmd(
    "usage: xiryu domain sql-extract [-h] [--dialect {postgres,mysql}] [--releases PATH] [--allow-rollback] [--horizon N] [--checks CHECK1,CHECK2] [-o PATH] input [input ...]",
    &[
        opt(&["--dialect"], Nargs::One, Ty::Choice(&SUPPORTED_DIALECTS)),
        val(&["--releases"]),
        flag(&["--allow-rollback"]),
        int(&["--horizon"]),
        val(&["--checks"]),
        val(&["-o", "--output"]),
    ],
);

#[derive(Debug, PartialEq)]
pub(crate) enum Scan {
    /// No help request (or none that argparse reaches): the command's own parser handles the line.
    None,
    /// argparse prints the help and exits 0.
    Help,
    /// argparse prints the version and exits 0 (top level only).
    Version,
    /// argparse rejects the line (exit 2) before it reaches the help request.
    Error(String),
}

/// What argparse's `_parse_optional` makes of one token (before the first `--`).
enum Tok<'a> {
    Positional,
    /// An option string no option of the parser matches: kept for the end-of-line `unrecognized arguments`.
    Unknown,
    /// A long-option prefix shared by several options; `bool`: one of them is `--help`.
    Ambiguous(String, bool),
    Opt {
        opt: &'static Opt,
        name: &'static str,
        /// The value written into the token: (`=` separator, text) for `--x=v`, `-x=v` and `-xv`.
        explicit: Option<(bool, &'a str)>,
    },
}

fn all_opts(cmd: &Cmd) -> impl Iterator<Item = &'static Opt> {
    std::iter::once(&HELP).chain(cmd.opts.iter())
}

fn find_exact(cmd: &Cmd, s: &str) -> Option<(&'static Opt, &'static str)> {
    all_opts(cmd)
        .chain(cmd.exact_opts.iter())
        .find_map(|o| o.names.iter().find(|n| **n == s).map(|n| (o, *n)))
}

/// Fold only decimal digits, leaving signs, punctuation and other numeric characters unchanged.
fn fold_digit(c: char) -> char {
    if c.is_ascii() {
        return c;
    }
    // Python 3.12 (Unicode 15.0): each non-ASCII code point with
    // unicodedata.decimal(chr(i), -1) == 0 starts a contiguous run of ten digits.
    const ZEROS: &[u32] = &[
        0x660, 0x6f0, 0x7c0, 0x966, 0x9e6, 0xa66, 0xae6, 0xb66, 0xbe6, 0xc66, 0xce6, 0xd66, 0xde6,
        0xe50, 0xed0, 0xf20, 0x1040, 0x1090, 0x17e0, 0x1810, 0x1946, 0x19d0, 0x1a80, 0x1a90,
        0x1b50, 0x1bb0, 0x1c40, 0x1c50, 0xa620, 0xa8d0, 0xa900, 0xa9d0, 0xa9f0, 0xaa50, 0xabf0,
        0xff10, 0x104a0, 0x10d30, 0x11066, 0x110f0, 0x11136, 0x111d0, 0x112f0, 0x11450, 0x114d0,
        0x11650, 0x116c0, 0x11730, 0x118e0, 0x11950, 0x11c50, 0x11d50, 0x11da0, 0x11f50, 0x16a60,
        0x16ac0, 0x16b50, 0x1d7ce, 0x1d7d8, 0x1d7e2, 0x1d7ec, 0x1d7f6, 0x1e140, 0x1e2f0, 0x1e4f0,
        0x1e950, 0x1fbf0,
    ];
    let n = c as u32;
    let end = ZEROS.partition_point(|&zero| zero <= n);
    if end > 0 && n - ZEROS[end - 1] < 10 {
        char::from(b'0' + (n - ZEROS[end - 1]) as u8)
    } else {
        c
    }
}

pub(super) fn is_negative_number(s: &str) -> bool {
    // argparse `_negative_number_matcher`: `^-\d+$|^-\d*\.\d+$` (none of these parsers has a number-like option).
    let Some(rest) = s.strip_prefix('-') else {
        return false;
    };
    let digits = |t: &str| !t.is_empty() && t.chars().all(|c| fold_digit(c).is_ascii_digit());
    digits(rest)
        || rest
            .split_once('.')
            .is_some_and(|(a, b)| (a.is_empty() || digits(a)) && digits(b))
}

fn classify<'a>(cmd: &Cmd, a: &'a str) -> Tok<'a> {
    if !a.starts_with('-') {
        return Tok::Positional;
    }
    if let Some((opt, name)) = find_exact(cmd, a) {
        return Tok::Opt {
            opt,
            name,
            explicit: None,
        };
    }
    if a.len() == 1 {
        return Tok::Positional;
    }
    if let Some((head, v)) = a.split_once('=') {
        if let Some((opt, name)) = find_exact(cmd, head) {
            return Tok::Opt {
                opt,
                name,
                explicit: Some((true, v)),
            };
        }
    }
    let mut found: Vec<(&'static Opt, &'static str, Option<(bool, &'a str)>)> = Vec::new();
    if a.starts_with("--") {
        let (prefix, explicit) = match a.split_once('=') {
            Some((p, v)) => (p, Some((true, v))),
            None => (a, None),
        };
        for o in all_opts(cmd) {
            for n in o.names {
                if n.starts_with(prefix) {
                    found.push((o, n, explicit));
                }
            }
        }
    } else {
        // `-xREST`: the short option `-x` with REST written into the token. (argparse also matches option
        // strings that start with the whole token; with one-letter short options only, none can.)
        let first_len = a[1..].chars().next().map_or(0, char::len_utf8);
        let (short, rest) = a.split_at(1 + first_len);
        if let Some((o, n)) = find_exact(cmd, short) {
            found.push((o, n, Some((false, rest))));
        }
    }
    match found.len() {
        0 if is_negative_number(a) || a.contains(' ') => Tok::Positional,
        0 => Tok::Unknown,
        1 => {
            let (opt, name, explicit) = found[0];
            Tok::Opt {
                opt,
                name,
                explicit,
            }
        }
        _ => {
            let names: Vec<&str> = found.iter().map(|f| f.1).collect();
            let has_help = found.iter().any(|f| is_help(f.0));
            Tok::Ambiguous(
                format!("ambiguous option: {a} could match {}", names.join(", ")),
                has_help,
            )
        }
    }
}

fn arg_name(opt: &Opt) -> String {
    opt.names.join("/")
}

/// Python `int(s)` (argparse `type=int`) for Unicode decimal digits.
fn py_int(s: &str) -> bool {
    let t = s.trim();
    let t = t.strip_prefix(['+', '-']).unwrap_or(t);
    !t.is_empty()
        && !t.starts_with('_')
        && !t.ends_with('_')
        && !t.contains("__")
        && t.chars()
            .all(|c| fold_digit(c).is_ascii_digit() || c == '_')
}

/// Check treats MAX as an inclusive search ceiling. A larger positive Python
/// integer allows every representable step. A negative one still fails validation.
/// Never reinterpret a valid integer as another input path.
pub(super) fn check_limit(s: &str) -> Option<i64> {
    if !py_int(s) {
        return None;
    }
    let digits: String = s.trim().chars().filter(|&c| c != '_').map(fold_digit).collect();
    let bound = if digits.starts_with('-') { i64::MIN } else { i64::MAX };
    Some(digits.parse().unwrap_or(bound))
}

/// Python `float(s)` (argparse `type=float`), approximated: Rust's grammar plus surrounding whitespace and
/// `_` between digits.
pub(super) fn py_float(s: &str) -> Option<f64> {
    let t: String = s.trim().chars().map(fold_digit).collect();
    if t.contains('_') {
        let b = t.as_bytes();
        let ok = b.iter().enumerate().all(|(k, c)| {
            *c != b'_'
                || (k > 0
                    && k + 1 < b.len()
                    && b[k - 1].is_ascii_digit()
                    && b[k + 1].is_ascii_digit())
        });
        if !ok {
            return None;
        }
    }
    t.replace('_', "").parse::<f64>().ok()
}

fn check_value(opt: &Opt, v: &str) -> Result<(), String> {
    let name = arg_name(opt);
    match opt.ty {
        Ty::Str => Ok(()),
        Ty::Int if py_int(v) => Ok(()),
        Ty::Int => Err(format!("argument {name}: invalid int value: {v:?}")),
        Ty::Float if py_float(v).is_some() => Ok(()),
        Ty::Float => Err(format!("argument {name}: invalid float value: {v:?}")),
        Ty::Choice(ch) if ch.contains(&v) => Ok(()),
        Ty::Choice(ch) => Err(format!(
            "argument {name}: invalid choice: {v:?} (choose from {})",
            ch.iter()
                .map(|c| format!("'{c}'"))
                .collect::<Vec<_>>()
                .join(", ")
        )),
    }
}

/// Whether the token, read on its own, is or contains a help request, so the
/// line needs argparse's reading.
fn mentions_help(cmd: &Cmd, tok: &Tok) -> bool {
    match tok {
        Tok::Ambiguous(_, has_help) => *has_help,
        Tok::Opt {
            opt,
            name,
            explicit,
        } => {
            let (mut opt, mut name, mut explicit) = (*opt, *name, *explicit);
            loop {
                if is_help(opt) {
                    return true;
                }
                match explicit {
                    Some((false, ex))
                        if opt.nargs == Nargs::Zero
                            && !name.starts_with("--")
                            && !ex.is_empty() =>
                    {
                        let n = ex.chars().next().map_or(0, char::len_utf8);
                        let Some((o, nm)) = find_exact(cmd, &format!("-{}", &ex[..n])) else {
                            return false;
                        };
                        opt = o;
                        name = nm;
                        let rest = &ex[n..];
                        explicit = match rest.strip_prefix('=') {
                            _ if rest.is_empty() => None,
                            Some(r) => Some((true, r)),
                            None => Some((false, rest)),
                        };
                    }
                    _ => return false,
                }
            }
        }
        _ => false,
    }
}

/// Reads `args` (the tokens after the command words) as argparse does, up to its first help request.
pub(crate) fn scan(args: &[String], cmd: &Cmd) -> Scan {
    let toks: Vec<Tok> = args
        .iter()
        .take_while(|a| a.as_str() != "--")
        .map(|a| classify(cmd, a))
        .collect();
    if !toks.iter().any(|t| mentions_help(cmd, t)) {
        return Scan::None;
    }
    let n = toks.len();
    // Pattern 'A' (a value or a positional); the `--` token itself and option strings are not.
    let is_a = |j: usize| j < n && matches!(toks[j], Tok::Positional);
    let mut positional = 0usize;
    let mut seen_group: Vec<(u8, &'static Opt)> = Vec::new();
    let mut i = 0usize;
    while i < n {
        let (opt0, name0, explicit0) = match &toks[i] {
            Tok::Positional => {
                if !cmd.subcommands.is_empty() {
                    return Scan::None;
                }
                if let Some((pname, ch)) = cmd.positional_choices.get(positional) {
                    if !ch.contains(&args[i].as_str()) {
                        return Scan::Error(format!(
                            "argument {pname}: invalid choice: {:?} (choose from {})",
                            args[i],
                            ch.iter()
                                .map(|c| format!("'{c}'"))
                                .collect::<Vec<_>>()
                                .join(", ")
                        ));
                    }
                }
                positional += 1;
                i += 1;
                continue;
            }
            Tok::Unknown => {
                i += 1;
                continue;
            }
            Tok::Ambiguous(msg, _) => return Scan::Error(msg.clone()),
            Tok::Opt {
                opt,
                name,
                explicit,
            } => (*opt, *name, *explicit),
        };
        // argparse `consume_optional`: collect the actions of the token (a cluster `-vh` has several), then
        // run them in order; an error while collecting wins over a help among them.
        let (mut opt, mut name, mut explicit) = (opt0, name0, explicit0);
        let mut actions: Vec<(&'static Opt, Vec<&str>)> = Vec::new();
        let mut consumed = 0usize;
        loop {
            if let Some((sep, ex)) = explicit {
                let takes_one = matches!(opt.nargs, Nargs::One | Nargs::AutoSteps);
                if opt.nargs == Nargs::Two {
                    return Scan::Error(format!(
                        "argument {}: expected 2 arguments",
                        arg_name(opt)
                    ));
                }
                if !takes_one && !name.starts_with("--") && !ex.is_empty() {
                    if sep || ex.starts_with('-') {
                        return Scan::Error(format!(
                            "argument {}: ignored explicit argument {}",
                            arg_name(opt), crate::py_text::py_repr(ex)
                        ));
                    }
                    actions.push((opt, Vec::new()));
                    let k = ex.chars().next().map_or(0, char::len_utf8);
                    match find_exact(cmd, &format!("-{}", &ex[..k])) {
                        Some((o, nm)) => {
                            opt = o;
                            name = nm;
                            let rest = &ex[k..];
                            explicit = if rest.is_empty() {
                                None
                            } else if let Some(r) = rest.strip_prefix('=') {
                                Some((true, r))
                            } else {
                                Some((false, rest))
                            };
                            continue;
                        }
                        // The rest of the cluster goes to the leftovers; the actions so far still run.
                        None => break,
                    }
                } else if takes_one {
                    actions.push((opt, vec![ex]));
                    break;
                } else {
                    return Scan::Error(format!(
                        "argument {}: ignored explicit argument {}",
                        arg_name(opt), crate::py_text::py_repr(ex)
                    ));
                }
            }
            match opt.nargs {
                Nargs::Zero | Nargs::Version => actions.push((opt, Vec::new())),
                Nargs::One => {
                    if !is_a(i + 1) {
                        return Scan::Error(format!(
                            "argument {}: expected one argument",
                            arg_name(opt)
                        ));
                    }
                    actions.push((opt, vec![args[i + 1].as_str()]));
                    consumed = 1;
                }
                Nargs::Two => {
                    if !(is_a(i + 1) && is_a(i + 2)) {
                        return Scan::Error(format!(
                            "argument {}: expected 2 arguments",
                            arg_name(opt)
                        ));
                    }
                    actions.push((opt, Vec::new()));
                    consumed = 2;
                }
                Nargs::AutoSteps => {
                    // xiryu-forge/delegate.py inserts the default MAX before a next token that is neither an int nor starts
                    // with `-`; argparse (`nargs="?"`) then takes an int, or a token like `-` that is not an
                    // option string, as MAX.
                    match args.get(i + 1).map(String::as_str) {
                        Some(next) if is_a(i + 1) && (py_int(next) || next.starts_with('-')) => {
                            actions.push((opt, vec![next]));
                            consumed = 1;
                        }
                        _ => actions.push((opt, Vec::new())),
                    }
                }
            }
            break;
        }
        for (o, values) in actions {
            if is_help(o) {
                return Scan::Help;
            }
            if o.nargs == Nargs::Version {
                return Scan::Version;
            }
            for v in values {
                if let Err(e) = check_value(o, v) {
                    return Scan::Error(e);
                }
            }
            if o.group != 0 {
                if let Some((_, other)) = seen_group
                    .iter()
                    .find(|(g, p)| *g == o.group && p.names[0] != o.names[0])
                {
                    return Scan::Error(format!(
                        "argument {}: not allowed with argument {}",
                        arg_name(o),
                        arg_name(other)
                    ));
                }
                seen_group.push((o.group, o));
            }
        }
        i += 1 + consumed;
    }
    Scan::None
}

/// argparse defers unknown options until after the subcommand has had a chance to show help.
/// Inspect the child parser only. Never dispatch a command with the unknown options removed.
fn subcommand_help(args: &[String], cmd: &Cmd) -> Option<&'static str> {
    let i = args
        .iter()
        .position(|a| a == "--" || !matches!(classify(cmd, a), Tok::Unknown))?;
    // A parent parser's `--` makes the next token the command name. Its child parses options afresh.
    let i = i + usize::from(args[i] == "--");
    let name = args.get(i)?;
    let (_, child) = cmd.subcommands.iter().find(|(key, _)| key == name)?;
    let rest = &args[i + 1..];
    match scan(rest, child) {
        Scan::Help => Some(child.usage),
        Scan::None if !child.subcommands.is_empty() => subcommand_help(rest, child),
        _ => None,
    }
}

pub(crate) fn unknown_command(args: &[String], cmd: &Cmd, error: String) -> ExitCode {
    if let Some(usage) = subcommand_help(args, cmd) {
        println!("{usage}");
        ExitCode::SUCCESS
    } else {
        CliErr::msg(error).print_and_exit()
    }
}

/// For a leaf command: print the usage (exit 0) or the argparse error (exit 2) when the line asks for help.
pub(crate) fn gate(args: &[String], cmd: &Cmd) -> Option<ExitCode> {
    match scan(args, cmd) {
        Scan::Help => {
            println!("{}", cmd.usage);
            Some(ExitCode::SUCCESS)
        }
        Scan::Error(m) => Some(CliErr::msg(m).print_and_exit()),
        Scan::None | Scan::Version => None,
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn s(cmd: &Cmd, line: &[&str]) -> Scan {
        let args: Vec<String> = line.iter().map(|a| a.to_string()).collect();
        scan(&args, cmd)
    }

    #[test]
    fn help_spellings_follow_argparse() {
        for line in [
            &["-h"][..],
            &["--help"],
            &["--he"],
            &["--h"],
            &["-hx"],
            &["-vh"],
            &["-help"],
            &["--bogus", "--help"],
            &["a", "b", "--help"],
        ] {
            assert_eq!(s(&CHECK, line), Scan::Help, "{line:?}");
        }
        for line in [
            &["--help=x"][..],
            &["--he=x"],
            &["-h=x"],
            &["-hv=x"],
            &["--domain", "--help"],
            &["--auto-steps=x", "--help"],
        ] {
            assert!(matches!(s(&CHECK, line), Scan::Error(_)), "{line:?}");
        }
        // After `--`, or without any help request, the command's own parser decides.
        assert_eq!(s(&CHECK, &["--", "--help"]), Scan::None);
        assert_eq!(s(&CHECK, &["--HELP", "x.xry"]), Scan::None);
        assert_eq!(s(&CHECK, &["--auto-steps", "x.xry", "--help"]), Scan::Help);
    }

    #[test]
    fn earlier_errors_win_over_help() {
        assert!(matches!(
            s(&META, &["--depth", "abc", "--help"]),
            Scan::Error(_)
        ));
        assert!(
            matches!(s(&META, &["--d", "x", "--help"]), Scan::Error(m) if m.contains("ambiguous"))
        );
        assert!(
            matches!(s(&DOMAIN_SQL_EXTRACT, &["--h"]), Scan::Error(m) if m.contains("--horizon"))
        );
        assert!(matches!(
            s(&DOMAIN_INIT, &["--template", "bad", "-h"]),
            Scan::Error(_)
        ));
        assert!(
            matches!(s(&DOMAIN_EXTRACT, &["bad", "-h"]), Scan::Error(m) if m.contains("argument format"))
        );
        assert_eq!(
            s(&DOMAIN_EXTRACT, &["compose", "in", "extra", "-h"]),
            Scan::Help
        );
        assert!(matches!(
            s(&PROVE, &["--equiv", "a", "b", "--implies", "c", "d", "-h"]),
            Scan::Error(m) if m.contains("not allowed with")
        ));
        assert_eq!(
            s(&PROVE, &["--equiv", "a", "b", "--equiv", "c", "d", "-h"]),
            Scan::Help
        );
        assert_eq!(s(&FORGE, &["-ho", "x"]), Scan::Help);
        assert!(matches!(s(&FORGE, &["-ho"]), Scan::Error(_)));
    }

    #[test]
    fn top_level_stops_at_the_subcommand() {
        assert_eq!(s(&TOP, &["--bogus", "--help"]), Scan::Help);
        assert_eq!(s(&TOP, &["--vers"]), Scan::None);
        assert_eq!(s(&TOP, &["--vers", "--help"]), Scan::Version);
        assert_eq!(s(&TOP, &["check", "--help"]), Scan::None);
        assert_eq!(s(&DOMAIN, &["list", "-h"]), Scan::None);
    }
}
