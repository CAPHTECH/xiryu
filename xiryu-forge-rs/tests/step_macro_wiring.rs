//! End-to-end integration tests for Issue #424 Phase C host wiring:
//! - `[steps.*]` schema validation, nested macro expansion, capture-avoiding alpha-renaming,
//!   and 1-step DRAT TV (`declarative+tv+explore`).
//! - Fail-closed errors (cycle, duplicate label, invalid placeholder, unused/non-observable
//!   macro rejected by `domain check`, `distinct_params`, limit overflow, `sequences = false`).
//! - `meta` group/synthetic filtering (`step_macro:<seq>:<top_call_label>`,
//!   `--include-synthetic`) and deferred `#422` sequence-step reachability (`DEAD ACTION`).
//! - `refine` / `diff` stability between expanded macro call and equivalent explicit steps.
//! - Built-in templates `db_migration` and `cluster` pass `xiryu domain check`.

use std::path::{Path, PathBuf};
use std::process::{Command, Output};
use std::sync::atomic::{AtomicUsize, Ordering};

use xiryu_decl_ir::parser::{parse_declarative_spec, ParseOptions};
use xiryu_decl_ir::schema::load_declarative_schema_from_source;
use xiryu_decl_ir::DeclErrorKind;
use xiryu_forge_rs::json::{parse_json, Json};

static TMP_SEQ: AtomicUsize = AtomicUsize::new(0);

struct TempDir(PathBuf);

impl TempDir {
    fn new(prefix: &str) -> Self {
        let seq = TMP_SEQ.fetch_add(1, Ordering::Relaxed);
        let dir = std::env::temp_dir().join(format!("{prefix}-{}-{seq}", std::process::id()));
        std::fs::create_dir_all(&dir).expect("create temp dir");
        Self(dir)
    }

    fn write(&self, name: &str, body: &str) -> PathBuf {
        let p = self.0.join(name);
        std::fs::write(&p, body).expect("write temp file");
        p
    }
}

impl Drop for TempDir {
    fn drop(&mut self) {
        let _ = std::fs::remove_dir_all(&self.0);
    }
}

fn repo_root() -> PathBuf {
    Path::new(env!("CARGO_MANIFEST_DIR"))
        .parent()
        .expect("repo root")
        .to_path_buf()
}

fn run_xiryu(args: &[&str]) -> Output {
    let mut cmd = Command::new(env!("CARGO_BIN_EXE_xiryu"));
    cmd.args(args);
    cmd.current_dir(repo_root());
    if let Ok(p) = xiryu_forge_rs::cli::tools::find_cadical() {
        cmd.env("XIRYU_CADICAL", p);
    } else if let Ok(home) = std::env::var("HOME") {
        let fallback = PathBuf::from(home).join(format!(
            ".local/bin/cadical{}",
            std::env::consts::EXE_SUFFIX
        ));
        if fallback.is_file() {
            cmd.env("XIRYU_CADICAL", fallback);
        }
    }
    if let Ok(p) = xiryu_forge_rs::cli::tools::find_kernel("XIRYU_KERNEL", "xiryu-kernel") {
        cmd.env("XIRYU_KERNEL", p);
    } else {
        let local_k = repo_root().join(format!(
            "xiryu-kernel/target/release/xiryu-kernel{}",
            std::env::consts::EXE_SUFFIX
        ));
        if local_k.is_file() {
            cmd.env("XIRYU_KERNEL", local_k);
        }
    }
    cmd.output().expect("run xiryu")
}

fn code(out: &Output) -> i32 {
    out.status.code().unwrap_or(-1)
}

fn stdout_str(out: &Output) -> String {
    String::from_utf8_lossy(&out.stdout).into_owned()
}

fn stderr_str(out: &Output) -> String {
    String::from_utf8_lossy(&out.stderr).into_owned()
}

const VALID_MACRO_SCHEMA: &str = r#"
[domain]
name = "macro_test"
default_mode = "bmc"
allowed_modes = ["bmc", "induction"]
default_steps = 4

[features]
state_machine = false
sequences = true

[steps.leaf_set]
params = [
  { name = "guard_flag", type = "flag" },
  { name = "out_flag", type = "flag" },
]
distinct_params = [["guard_flag", "out_flag"]]
steps = [
  { suffix = "fire", clauses = "when {guard_flag} and not {out_flag} set {out_flag}" },
]

[steps.two_phase]
params = [
  { name = "a", type = "flag" },
  { name = "b", type = "flag" },
  { name = "c", type = "flag" },
]
distinct_params = [["a", "b"], ["b", "c"], ["a", "c"]]
steps = [
  { suffix = "prep", clauses = "when not {a} set {a}" },
  { suffix = "mid", call = "leaf_set({a}, {b})" },
  { suffix = "audit", clauses = "when {b} and not {c} set {c}", role = "synthetic" },
]

[[examples]]
name = "two_phase_safe"
expect = "VERIFIED"
spec = """
mode bmc
steps 4
var a
var b
var c
init not a and not b and not c
sequence deploy {
  apply roll: two_phase(a, b, c)
}
forbid c and not a
"""

[[examples]]
name = "two_phase_reaches_c"
expect = "VIOLATION"
spec = """
mode bmc
steps 4
var a
var b
var c
init not a and not b and not c
sequence deploy {
  apply roll: two_phase(a, b, c)
}
forbid c
"""

[[examples]]
name = "leaf_set_reaches_b"
expect = "VIOLATION"
spec = """
mode bmc
steps 2
var a
var b
init a and not b
sequence s {
  apply ls: leaf_set(a, b)
}
forbid b
"""
"#;

#[test]
fn valid_nested_expansion_origin_and_drat_tv() {
    let tmp = TempDir::new("xiryu-424-valid");
    let schema_path = tmp.write("macro_test.toml", VALID_MACRO_SCHEMA);
    let schema = load_declarative_schema_from_source(schema_path.to_str().unwrap(), None, None)
        .expect("load schema");
    assert_eq!(schema.own_step_macros, vec!["leaf_set", "two_phase"]);

    let spec_text = r#"
mode bmc
steps 4
var a
var b
var c
init not a and not b and not c
sequence deploy {
  apply roll: two_phase(a, b, c)
}
forbid c and not a
"#;
    let spec_path = tmp.write("safe.dsl", spec_text);
    let ir = parse_declarative_spec(&schema, spec_text, &ParseOptions::default())
        .expect("parse nested macro spec");
    assert_eq!(ir.used_step_macros, vec!["two_phase", "leaf_set"]);
    assert_eq!(ir.sequences.len(), 1);
    let steps = &ir.sequences[0].steps;
    assert_eq!(steps.len(), 3);
    assert_eq!(steps[0].label, "roll_prep");
    assert_eq!(steps[1].label, "roll_mid_fire");
    assert_eq!(steps[2].label, "roll_audit");
    for s in steps {
        assert_eq!(s.origin.group_id.as_deref(), Some("step_macro:deploy:roll"));
    }
    assert_eq!(steps[0].origin.synthetic_role.as_deref(), Some("user"));
    assert_eq!(steps[1].origin.synthetic_role.as_deref(), Some("user"));
    assert_eq!(steps[2].origin.synthetic_role.as_deref(), Some("synthetic"));

    // VERIFIED with 1-step DRAT TV (exit 0)
    let out_v = run_xiryu(&[
        "check",
        "--domain",
        schema_path.to_str().unwrap(),
        "--json",
        spec_path.to_str().unwrap(),
    ]);
    assert_eq!(code(&out_v), 0, "stdout={}\nstderr={}", stdout_str(&out_v), stderr_str(&out_v));
    let jv = parse_json(&stdout_str(&out_v)).expect("json");
    let rv = &jv.get("results").and_then(Json::as_array).expect("results")[0];
    assert_eq!(rv.get("status").and_then(Json::as_str), Some("VERIFIED"));
    assert_eq!(
        rv.get("assurance").and_then(Json::as_str),
        Some("declarative+tv+explore")
    );

    // VIOLATION with 1-step DRAT TV (exit 1)
    let viol_path = tmp.write(
        "viol.dsl",
        r#"
mode bmc
steps 4
var a
var b
var c
init not a and not b and not c
sequence deploy {
  apply roll: two_phase(a, b, c)
}
forbid c
"#,
    );
    let out_f = run_xiryu(&[
        "check",
        "--domain",
        schema_path.to_str().unwrap(),
        "--json",
        viol_path.to_str().unwrap(),
    ]);
    assert_eq!(code(&out_f), 1, "stdout={}\nstderr={}", stdout_str(&out_f), stderr_str(&out_f));
    let jf = parse_json(&stdout_str(&out_f)).expect("json");
    let rf = &jf.get("results").and_then(Json::as_array).expect("results")[0];
    assert_eq!(rf.get("status").and_then(Json::as_str), Some("VIOLATION"));
    assert_eq!(
        rf.get("assurance").and_then(Json::as_str),
        Some("declarative+tv+explore")
    );
}

#[test]
fn fail_closed_schema_spec_and_limit_errors_exit_2() {
    let tmp = TempDir::new("xiryu-424-errors");

    // 1. Cycle in [steps.*]
    let cyc_schema = tmp.write(
        "cycle.toml",
        r#"
[domain]
name = "cyc"
[features]
state_machine = false
sequences = true
[steps.a]
params = [{ name = "x", type = "flag" }]
steps = [{ suffix = "go", call = "b({x})" }]
[steps.b]
params = [{ name = "x", type = "flag" }]
steps = [{ suffix = "go", call = "a({x})" }]
"#,
    );
    let err = load_declarative_schema_from_source(cyc_schema.to_str().unwrap(), None, None)
        .expect_err("cycle must fail");
    assert_eq!(err.kind, DeclErrorKind::Schema);
    assert!(err.message.contains("cyclic"), "msg={}", err.message);

    // 2. Invalid placeholder in [steps.*]
    let bad_ph = tmp.write(
        "bad_ph.toml",
        r#"
[domain]
name = "badph"
[features]
state_machine = false
sequences = true
[steps.m]
params = [{ name = "x", type = "flag" }]
steps = [{ suffix = "go", clauses = "when {missing} set {x}" }]
"#,
    );
    let err = load_declarative_schema_from_source(bad_ph.to_str().unwrap(), None, None)
        .expect_err("undeclared placeholder must fail");
    assert_eq!(err.kind, DeclErrorKind::Schema);

    // 3. Depth limit overflow
    let deep_schema = tmp.write(
        "deep.toml",
        r#"
[domain]
name = "deep"
[limits]
max_step_macro_depth = 0
[features]
state_machine = false
sequences = true
[steps.inner]
params = [{ name = "x", type = "flag" }]
steps = [{ suffix = "s", clauses = "when not {x} set {x}" }]
[steps.outer]
params = [{ name = "x", type = "flag" }]
steps = [{ suffix = "call_in", call = "inner({x})" }]
"#,
    );
    let err = load_declarative_schema_from_source(deep_schema.to_str().unwrap(), None, None)
        .expect_err("depth overflow must fail");
    assert_eq!(err.kind, DeclErrorKind::Limit);

    // 4. Duplicate expanded label & distinct_params & max_sequence_steps via CLI (exit 2)
    let schema_path = tmp.write("valid.toml", VALID_MACRO_SCHEMA);
    let dup_spec = tmp.write(
        "dup.dsl",
        r#"
mode bmc
steps 2
var a
var b
var c
init not a and not b and not c
sequence deploy {
  step roll_prep: set a
  apply roll: two_phase(a, b, c)
}
forbid c
"#,
    );
    let out_dup = run_xiryu(&[
        "check",
        "--domain",
        schema_path.to_str().unwrap(),
        dup_spec.to_str().unwrap(),
    ]);
    assert_eq!(code(&out_dup), 2, "stderr={}", stderr_str(&out_dup));

    let distinct_spec = tmp.write(
        "distinct.dsl",
        r#"
mode bmc
steps 2
var a
init not a
sequence s {
  apply ls: leaf_set(a, a)
}
forbid a
"#,
    );
    let out_dist = run_xiryu(&[
        "check",
        "--domain",
        schema_path.to_str().unwrap(),
        distinct_spec.to_str().unwrap(),
    ]);
    assert_eq!(code(&out_dist), 2, "stderr={}", stderr_str(&out_dist));

    // 5. Expanded step count exceeds max_sequence_steps (Limit, exit 2)
    let lim_schema = tmp.write(
        "lim.toml",
        r#"
[domain]
name = "lim"
[limits]
max_sequence_steps = 2
[features]
state_machine = false
sequences = true
[steps.three]
params = [{ name = "x", type = "flag" }]
steps = [
  { suffix = "s1", clauses = "when not {x} set {x}" },
  { suffix = "s2", clauses = "when {x} clear {x}" },
  { suffix = "s3", clauses = "when not {x} set {x}" },
]
"#,
    );
    let lim_spec = tmp.write(
        "lim.dsl",
        r#"
mode bmc
steps 3
var x
init not x
sequence s {
  apply t: three(x)
}
forbid x
"#,
    );
    let out_lim = run_xiryu(&[
        "check",
        "--domain",
        lim_schema.to_str().unwrap(),
        lim_spec.to_str().unwrap(),
    ]);
    assert_eq!(code(&out_lim), 2, "stderr={}", stderr_str(&out_lim));
}

#[test]
fn domain_check_rejects_unused_and_non_observable_step_macros() {
    let tmp = TempDir::new("xiryu-424-gate");

    // Unused macro
    let unused_schema = tmp.write(
        "unused.toml",
        r#"
[domain]
name = "unused_sm"
default_mode = "bmc"
allowed_modes = ["bmc"]
[features]
state_machine = false
sequences = true
[steps.never_called]
params = [{ name = "x", type = "flag" }]
steps = [{ suffix = "go", clauses = "when not {x} set {x}" }]
[[examples]]
name = "ok_ver"
expect = "VERIFIED"
spec = """
mode bmc
steps 1
var x
init not x
action noop: true => unchanged(x)
forbid x
"""
[[examples]]
name = "ok_viol"
expect = "VIOLATION"
spec = """
mode bmc
steps 1
var x
init not x
action flip: when not x set x
forbid x
"""
"#,
    );
    let out_u = run_xiryu(&["domain", "check", unused_schema.to_str().unwrap()]);
    assert_ne!(code(&out_u), 0, "unused macro must fail gate: {}", stdout_str(&out_u));
    assert!(
        stdout_str(&out_u).contains("never_called") || stderr_str(&out_u).contains("never_called"),
        "stdout={}\nstderr={}",
        stdout_str(&out_u),
        stderr_str(&out_u)
    );

    // Non-observable macro (exercised in VERIFIED example, but dropping/mutating doesn't flip)
    let nonobs_schema = tmp.write(
        "nonobs.toml",
        r#"
[domain]
name = "nonobs_sm"
default_mode = "bmc"
allowed_modes = ["bmc"]
[features]
state_machine = false
sequences = true
[steps.harmless]
params = [{ name = "x", type = "flag" }]
steps = [{ suffix = "go", clauses = "when not {x} set {x}" }]
[[examples]]
name = "ver_unused_flag"
expect = "VERIFIED"
spec = """
mode bmc
steps 2
var x
var y
init not x and not y
sequence s {
  apply h: harmless(x)
}
forbid y
"""
[[examples]]
name = "viol_unrelated"
expect = "VIOLATION"
spec = """
mode bmc
steps 1
var y
init not y
action boom: when not y set y
forbid y
"""
"#,
    );
    let out_n = run_xiryu(&["domain", "check", nonobs_schema.to_str().unwrap()]);
    assert_ne!(
        code(&out_n),
        0,
        "non-observable macro must fail gate: {}",
        stdout_str(&out_n)
    );
    assert!(
        stdout_str(&out_n).contains("harmless") || stderr_str(&out_n).contains("harmless"),
        "stdout={}\nstderr={}",
        stdout_str(&out_n),
        stderr_str(&out_n)
    );
}

#[test]
fn meta_group_synthetic_filtering_and_sequence_reachability() {
    let tmp = TempDir::new("xiryu-424-meta");
    let schema_path = tmp.write("macro_test.toml", VALID_MACRO_SCHEMA);

    // Group + synthetic filtering on `apply roll: two_phase(a, b, c)`
    let meta_spec = tmp.write(
        "meta.dsl",
        r#"
mode bmc
steps 4
var a
var b
var c
init not a and not b and not c
sequence deploy {
  apply roll: two_phase(a, b, c)
}
forbid c and not a
"#,
    );
    let def_json_path = tmp.0.join("meta_def.json");
    let out_def = run_xiryu(&[
        "meta",
        "--domain",
        schema_path.to_str().unwrap(),
        "--json-out",
        def_json_path.to_str().unwrap(),
        meta_spec.to_str().unwrap(),
    ]);
    let so_def = std::fs::read_to_string(&def_json_path).unwrap_or_else(|e| {
        panic!(
            "meta default json missing ({e}): stdout={}\nstderr={}",
            stdout_str(&out_def),
            stderr_str(&out_def)
        )
    });
    let j_def = parse_json(&so_def).expect("meta default json");
    let excl = j_def
        .get("excluded_synthetic_count")
        .and_then(Json::as_i64)
        .unwrap_or(0);
    assert!(excl >= 1, "expected synthetic step excluded by default: {so_def}");
    let weak_def = j_def
        .get("weakening_mutants")
        .and_then(Json::as_array)
        .expect("weakening_mutants");
    assert!(
        weak_def
            .iter()
            .all(|m| m.get("role").and_then(Json::as_str) != Some("synthetic")),
        "synthetic mutant leaked in default meta: {so_def}"
    );
    assert!(
        weak_def
            .iter()
            .any(|m| m.get("group").and_then(Json::as_str) == Some("step_macro:deploy:roll")),
        "missing step_macro group on default meta: {so_def}"
    );

    let inc_json_path = tmp.0.join("meta_inc.json");
    let out_inc = run_xiryu(&[
        "meta",
        "--domain",
        schema_path.to_str().unwrap(),
        "--include-synthetic",
        "--json-out",
        inc_json_path.to_str().unwrap(),
        meta_spec.to_str().unwrap(),
    ]);
    let so_inc = std::fs::read_to_string(&inc_json_path).unwrap_or_else(|e| {
        panic!(
            "meta inc json missing ({e}): stdout={}\nstderr={}",
            stdout_str(&out_inc),
            stderr_str(&out_inc)
        )
    });
    let j_inc = parse_json(&so_inc).expect("meta include-synthetic json");
    let weak_inc = j_inc
        .get("weakening_mutants")
        .and_then(Json::as_array)
        .expect("weakening_mutants");
    assert!(
        weak_inc
            .iter()
            .any(|m| m.get("role").and_then(Json::as_str) == Some("synthetic")
                && m.get("group").and_then(Json::as_str) == Some("step_macro:deploy:roll")),
        "expected synthetic mutant under step_macro:deploy:roll with --include-synthetic: {so_inc}"
    );
    let groups = j_inc.get("groups").and_then(Json::as_array).expect("groups");
    assert!(
        groups
            .iter()
            .any(|g| g.get("group_id").and_then(Json::as_str) == Some("step_macro:deploy:roll")),
        "missing step_macro:deploy:roll group summary: {so_inc}"
    );

    // Deferred #422 sequence-step reachability: unreachable second step reported as DEAD ACTION.
    let dead_spec = tmp.write(
        "dead_seq.dsl",
        r#"
mode bmc
steps 2
var a
var b
init not a and not b
sequence flow {
  step start: when not a set a
  step never_fires: when false set b
}
forbid b
"#,
    );
    let out_dead = run_xiryu(&[
        "meta",
        "--domain",
        schema_path.to_str().unwrap(),
        dead_spec.to_str().unwrap(),
    ]);
    let dead_out = format!("{}\n{}", stdout_str(&out_dead), stderr_str(&out_dead));
    assert!(
        dead_out.contains("DEAD ACTION") && dead_out.contains("flow.never_fires"),
        "expected DEAD ACTION for flow.never_fires in meta output:\n{dead_out}"
    );
}

#[test]
fn refine_and_diff_stability_with_explicit_expansion() {
    let tmp = TempDir::new("xiryu-424-refine-diff");
    let schema_path = tmp.write("macro_test.toml", VALID_MACRO_SCHEMA);

    let macro_spec = tmp.write(
        "macro.dsl",
        r#"
mode bmc
steps 4
var a
var b
var c
init not a and not b and not c
sequence deploy {
  apply roll: two_phase(a, b, c)
}
forbid c and not a
"#,
    );
    let explicit_spec = tmp.write(
        "explicit.dsl",
        r#"
mode bmc
steps 4
var a
var b
var c
init not a and not b and not c
sequence deploy {
  step roll_prep: when not a set a
  step roll_mid_fire: when a and not b set b
  step roll_audit: when b and not c set c
}
forbid c and not a
"#,
    );

    let map_path = tmp.write(
        "map.txt",
        "a := a\nb := b\nc := c\ndeploy.pc := case (deploy.pc == at_roll_prep) -> at_roll_prep | (deploy.pc == at_roll_mid_fire) -> at_roll_mid_fire | (deploy.pc == at_roll_audit) -> at_roll_audit | (deploy.pc == done) -> done\n",
    );
    let out_ref = run_xiryu(&[
        "refine",
        "--domain",
        schema_path.to_str().unwrap(),
        macro_spec.to_str().unwrap(),
        explicit_spec.to_str().unwrap(),
        map_path.to_str().unwrap(),
    ]);
    assert_eq!(
        code(&out_ref),
        0,
        "refine failed: stdout={}\nstderr={}",
        stdout_str(&out_ref),
        stderr_str(&out_ref)
    );

    let out_diff = run_xiryu(&[
        "diff",
        "--domain",
        schema_path.to_str().unwrap(),
        macro_spec.to_str().unwrap(),
        explicit_spec.to_str().unwrap(),
    ]);
    assert_eq!(
        code(&out_diff),
        0,
        "diff failed: stdout={}\nstderr={}",
        stdout_str(&out_diff),
        stderr_str(&out_diff)
    );
}

#[test]
fn quantified_step_macro_check_and_meta_e2e() {
    let tmp = TempDir::new("xiryu-424-quant");
    let schema_path = tmp.write(
        "quant_macro.toml",
        r#"
[domain]
name = "quant_macro_test"
default_mode = "bmc"
allowed_modes = ["bmc", "induction"]
default_steps = 4

[features]
state_machine = false
sequences = true
pools = true
maps = true

[steps.commit_when_all_ready]
params = [
  { name = "nodes", type = "pool" },
  { name = "out", type = "flag" },
]
steps = [
  { suffix = "check", clauses = "when forall(n in {nodes}: n.ready) and exists(m in {nodes}: m.ready) and count(c in {nodes}: c.ready) >= 2 and not {out} set {out}" },
]
"#,
    );
    let schema = load_declarative_schema_from_source(schema_path.to_str().unwrap(), None, None)
        .expect("load quantified macro schema");

    let spec_text = r#"
mode bmc
steps 4
pool workers {n1, n2} {
  ready: bool = false
}
var committed
var _smbv0
var _smmeta0
init not committed and not _smbv0 and not _smmeta0
action mark(w in workers): when not w.ready set w.ready
sequence deploy {
  apply q: commit_when_all_ready(workers, committed)
}
forbid committed and not forall(w in workers: w.ready)
"#;
    let spec_path = tmp.write("quant.dsl", spec_text);
    let ir = parse_declarative_spec(&schema, spec_text, &ParseOptions::default())
        .expect("parse quantified step macro spec");
    assert_eq!(ir.used_step_macros, vec!["commit_when_all_ready"]);
    assert_eq!(ir.sequences.len(), 1);
    assert_eq!(ir.sequences[0].steps[0].label, "q_check");

    // 1. xiryu check: VERIFIED with 1-step DRAT TV (exit 0)
    let out_v = run_xiryu(&[
        "check",
        "--domain",
        schema_path.to_str().unwrap(),
        "--json",
        spec_path.to_str().unwrap(),
    ]);
    assert_eq!(
        code(&out_v),
        0,
        "quantified macro check failed: stdout={}\nstderr={}",
        stdout_str(&out_v),
        stderr_str(&out_v)
    );
    let jv = parse_json(&stdout_str(&out_v)).expect("check json");
    let rv = &jv.get("results").and_then(Json::as_array).expect("results")[0];
    assert_eq!(rv.get("status").and_then(Json::as_str), Some("VERIFIED"));
    assert_eq!(
        rv.get("assurance").and_then(Json::as_str),
        Some("declarative+tv+explore")
    );

    // 2. xiryu meta: mutation auditing parses and evaluates quantified macro mutants
    let meta_json_path = tmp.0.join("quant_meta.json");
    let out_m = run_xiryu(&[
        "meta",
        "--domain",
        schema_path.to_str().unwrap(),
        "--json-out",
        meta_json_path.to_str().unwrap(),
        spec_path.to_str().unwrap(),
    ]);
    let m_combined = format!("{}\n{}", stdout_str(&out_m), stderr_str(&out_m));
    assert!(
        !m_combined.contains("must not contain '__'")
            && !m_combined.contains("__smbv")
            && !m_combined.contains("__smmeta"),
        "invalid bound var leaked in meta output:\n{m_combined}"
    );
    let so_m = std::fs::read_to_string(&meta_json_path).unwrap_or_else(|e| {
        panic!("quant meta json missing ({e}):\n{m_combined}")
    });
    assert!(
        !so_m.contains("__smbv") && !so_m.contains("__smmeta") && !so_m.contains("_smmeta0"),
        "invalid or colliding bound var in meta json:\n{so_m}"
    );
    let jm = parse_json(&so_m).expect("meta json");
    let weak = jm
        .get("weakening_mutants")
        .and_then(Json::as_array)
        .expect("weakening_mutants");
    let step_muts: Vec<&Json> = weak
        .iter()
        .filter(|m| m.get("group").and_then(Json::as_str) == Some("step_macro:deploy:q"))
        .collect();
    assert!(
        !step_muts.is_empty(),
        "expected weakening mutants for step_macro:deploy:q:\n{so_m}"
    );
    assert!(
        so_m.contains("_smmeta1") && so_m.contains("_smmeta2") && so_m.contains("_smmeta3"),
        "expected collision-free _smmeta1..3 bound vars in meta json:\n{so_m}"
    );
    assert!(
        step_muts
            .iter()
            .any(|m| m.get("status").and_then(Json::as_str) == Some("CAUGHT")),
        "expected at least one CAUGHT mutant for quantified step macro:\n{so_m}"
    );
}

#[test]
fn expr_precedence_preserved_in_top_level_and_nested_step_macros() {
    let tmp = TempDir::new("xiryu-r12-precedence");
    let schema_path = tmp.write(
        "prec.toml",
        r#"
[domain]
name = "prec_test"
default_mode = "bmc"
allowed_modes = ["bmc", "induction"]
default_steps = 2

[features]
state_machine = false
sequences = true

[steps.test]
params = [{ name = "cond", type = "expr" }]
steps = [
  { suffix = "check", clauses = "when not {cond} set bad" },
]

[steps.inner]
params = [{ name = "c", type = "expr" }]
steps = [
  { suffix = "fire", clauses = "when not {c} set bad" },
]

[steps.outer]
params = [{ name = "cond", type = "expr" }]
steps = [
  { suffix = "wrap", call = "inner(not {cond})" },
]
"#,
    );

    // Top-level: init a and b and not bad, forbid bad.
    // `when not (a or b) set bad` is disabled when a=true, b=true -> VERIFIED (exit 0).
    for (label, call_arg) in [
        ("bare_or", "a or b"),
        ("wrapped_or", "(a or b)"),
        ("split_parens_or", "(a) or (b)"),
    ] {
        let spec_path = tmp.write(
            &format!("top_{label}.dsl"),
            &format!(
                r#"
mode bmc
steps 2
var a
var b
var bad
init a and b and not bad
sequence s {{
  apply t: test({call_arg})
}}
forbid bad
"#
            ),
        );
        let out = run_xiryu(&[
            "check",
            "--domain",
            schema_path.to_str().unwrap(),
            spec_path.to_str().unwrap(),
        ]);
        assert_eq!(
            code(&out),
            0,
            "top-level {label} ({call_arg}) expected VERIFIED (exit 0): stdout={}\nstderr={}",
            stdout_str(&out),
            stderr_str(&out)
        );
        assert!(
            stdout_str(&out).contains("Result: VERIFIED"),
            "top-level {label} missing VERIFIED: {}",
            stdout_str(&out)
        );
    }

    // Nested: outer(a or b) -> inner(not (a or b)) -> when not (not (a or b)) set bad.
    // With a=true, b=true, not (not (a or b)) is true -> bad becomes true -> VIOLATION (exit 1).
    for (label, call_arg) in [("nested_bare_or", "a or b"), ("nested_wrapped_or", "(a or b)")] {
        let spec_path = tmp.write(
            &format!("{label}.dsl"),
            &format!(
                r#"
mode bmc
steps 2
var a
var b
var bad
init a and b and not bad
sequence s {{
  apply o: outer({call_arg})
}}
forbid bad
"#
            ),
        );
        let out = run_xiryu(&[
            "check",
            "--domain",
            schema_path.to_str().unwrap(),
            spec_path.to_str().unwrap(),
        ]);
        assert_eq!(
            code(&out),
            1,
            "{label} ({call_arg}) expected VIOLATION (exit 1): stdout={}\nstderr={}",
            stdout_str(&out),
            stderr_str(&out)
        );
        assert!(
            stdout_str(&out).contains("Result: VIOLATION"),
            "{label} missing VIOLATION: {}",
            stdout_str(&out)
        );
    }
}

#[test]
fn typed_step_macro_args_reject_clause_injection_and_type_mismatch() {
    let tmp = TempDir::new("xiryu-r12-typed-args");
    let schema_path = tmp.write(
        "typed.toml",
        r#"
[domain]
name = "typed_test"
default_mode = "bmc"
allowed_modes = ["bmc", "induction"]
default_steps = 2

[features]
state_machine = true
sequences = true

[steps.flag_clear]
params = [{ name = "cond", type = "flag" }]
steps = [
  { suffix = "go", clauses = "when {cond} clear b" },
]

[steps.int_inc]
params = [{ name = "cnt", type = "int" }]
steps = [
  { suffix = "up", clauses = "when {cnt} < 3 inc {cnt}" },
]

[steps.expr_guard]
params = [{ name = "e", type = "expr" }]
steps = [
  { suffix = "hit", clauses = "when {e} set bad" },
]

[steps.outer_wrong_nested]
params = [{ name = "n", type = "int" }]
steps = [
  { suffix = "bad", call = "flag_clear({n})" },
]

[steps.state_or_flag_guard]
params = [{ name = "sf", type = "state_or_flag" }]
steps = [
  { suffix = "fire", clauses = "when {sf} set bad" },
]
"#,
    );

    let reject_cases: &[(&str, &str, &str)] = &[
        (
            "clause_injection_flag",
            r#"
mode bmc
steps 2
states idle, active
initial idle
var a
var b
var bad
init a and b and not bad
sequence s {
  apply t: flag_clear(a set bad)
}
forbid bad
"#,
            "flag_clear",
        ),
        (
            "int_passed_to_flag",
            r#"
mode bmc
steps 2
states idle, active
initial idle
var b
int x 0..3
init b and x == 0
sequence s {
  apply t: flag_clear(x)
}
forbid not b
"#,
            "flag_clear",
        ),
        (
            "flag_passed_to_int",
            r#"
mode bmc
steps 2
states idle, active
initial idle
var a
init a
sequence s {
  apply t: int_inc(a)
}
forbid a
"#,
            "int_inc",
        ),
        (
            "undeclared_var_flag",
            r#"
mode bmc
steps 2
states idle, active
initial idle
var b
init b
sequence s {
  apply t: flag_clear(no_such_var)
}
forbid not b
"#,
            "flag_clear",
        ),
        (
            "clause_injection_expr",
            r#"
mode bmc
steps 2
states idle, active
initial idle
var a
var bad
init a and not bad
sequence s {
  apply t: expr_guard(a set bad)
}
forbid bad
"#,
            "expr_guard",
        ),
        (
            "nested_wrong_type",
            r#"
mode bmc
steps 2
states idle, active
initial idle
var b
int x 0..3
init b and x == 0
sequence s {
  apply t: outer_wrong_nested(x)
}
forbid not b
"#,
            "flag_clear",
        ),
    ];

    for (name, spec_text, expected_macro) in reject_cases {
        let spec_path = tmp.write(&format!("rej_{name}.dsl"), spec_text);
        let out = run_xiryu(&[
            "check",
            "--domain",
            schema_path.to_str().unwrap(),
            spec_path.to_str().unwrap(),
        ]);
        assert_eq!(
            code(&out),
            2,
            "case {name} expected SPEC ERROR (exit 2), got {}: stdout={}\nstderr={}",
            code(&out),
            stdout_str(&out),
            stderr_str(&out)
        );
        let combined = format!("{}\n{}", stdout_str(&out), stderr_str(&out));
        assert!(
            !combined.contains("Result: VIOLATION")
                && combined.contains("SPEC ERROR")
                && combined.contains(expected_macro),
            "case {name} must report SPEC ERROR naming `{expected_macro}` (not VIOLATION):\n{combined}"
        );
    }

    // Valid `state_or_flag` with bare state name works in both `check` and `meta`.
    let sof_spec = tmp.write(
        "sof_state.dsl",
        r#"
mode bmc
steps 2
states idle, active
initial idle
var bad
init not bad
sequence s {
  apply g: state_or_flag_guard(idle)
}
forbid bad
"#,
    );
    let out_sof = run_xiryu(&[
        "check",
        "--domain",
        schema_path.to_str().unwrap(),
        sof_spec.to_str().unwrap(),
    ]);
    assert_eq!(
        code(&out_sof),
        1,
        "state_or_flag(idle) expected VIOLATION (exit 1): stdout={}\nstderr={}",
        stdout_str(&out_sof),
        stderr_str(&out_sof)
    );
    assert!(
        stdout_str(&out_sof).contains("Result: VIOLATION"),
        "state_or_flag(idle) missing VIOLATION: {}",
        stdout_str(&out_sof)
    );

    let sof_meta_spec = tmp.write(
        "sof_meta.dsl",
        r#"
mode bmc
steps 2
states idle, active
initial active
var bad
init not bad
sequence s {
  apply g: state_or_flag_guard(idle)
}
forbid bad
"#,
    );
    let meta_json_path = tmp.0.join("sof_meta.json");
    let out_sof_meta = run_xiryu(&[
        "meta",
        "--domain",
        schema_path.to_str().unwrap(),
        "--json-out",
        meta_json_path.to_str().unwrap(),
        sof_meta_spec.to_str().unwrap(),
    ]);
    let so_sof = std::fs::read_to_string(&meta_json_path).unwrap_or_else(|e| {
        panic!(
            "state_or_flag meta json missing ({e}): stdout={}\nstderr={}",
            stdout_str(&out_sof_meta),
            stderr_str(&out_sof_meta)
        )
    });
    let j_sof = parse_json(&so_sof).expect("sof meta json");
    let sof_weak = j_sof
        .get("weakening_mutants")
        .and_then(Json::as_array)
        .expect("weakening_mutants");
    assert!(
        sof_weak
            .iter()
            .any(|m| m.get("group").and_then(Json::as_str) == Some("step_macro:s:g")
                && m.get("status").and_then(Json::as_str) == Some("CAUGHT")),
        "expected CAUGHT weakening mutant for state_or_flag step macro in meta json:\n{so_sof}"
    );

    // Forward-declared var and cross-sequence `<seq>.pc` inside `expr` arg resolve cleanly.
    let fwd_spec = tmp.write(
        "fwd_cross_seq.dsl",
        r#"
mode bmc
steps 3
states idle, active
initial idle
sequence s1 {
  apply g: expr_guard(later_flag and s2.pc == at_done_flag)
}
sequence s2 {
  step done_flag: when not later_flag set later_flag
}
var later_flag
var bad
init not later_flag and not bad
forbid bad
"#,
    );
    let out_fwd = run_xiryu(&[
        "check",
        "--domain",
        schema_path.to_str().unwrap(),
        fwd_spec.to_str().unwrap(),
    ]);
    assert_eq!(
        code(&out_fwd),
        0,
        "forward var + cross-sequence pc in expr arg expected VERIFIED (exit 0): stdout={}\nstderr={}",
        stdout_str(&out_fwd),
        stderr_str(&out_fwd)
    );
    assert!(
        stdout_str(&out_fwd).contains("Result: VERIFIED"),
        "forward var + cross-sequence pc missing VERIFIED: {}",
        stdout_str(&out_fwd)
    );
}

#[test]
fn nested_state_or_flag_forwarding_works_in_check_and_meta() {
    let tmp = TempDir::new("xiryu-r13-nested-sof");
    let schema_path = tmp.write(
        "nested_sof.toml",
        r#"
[domain]
name = "nested_sof_test"
default_mode = "bmc"
allowed_modes = ["bmc", "induction"]
default_steps = 2

[features]
state_machine = true
sequences = true

[steps.inner_sof]
params = [{ name = "d", type = "state_or_flag" }]
steps = [
  { suffix = "fire", clauses = "when {d} set bad" },
]

[steps.outer_sof]
params = [{ name = "c", type = "state_or_flag" }]
steps = [
  { suffix = "fwd", call = "inner_sof({c})" },
]

[steps.inner_expr]
params = [{ name = "e", type = "expr" }]
steps = [
  { suffix = "hit", clauses = "when {e} set bad" },
]

[steps.outer_neg_expr]
params = [{ name = "c", type = "state_or_flag" }]
steps = [
  { suffix = "neg", call = "inner_expr(not {c})" },
]

[steps.pair_inner]
params = [
  { name = "x", type = "state_or_flag" },
  { name = "y", type = "state_or_flag" },
]
distinct_params = [["x", "y"]]
steps = [
  { suffix = "go", clauses = "when {x} and {y} set bad" },
]

[steps.pair_outer]
params = [
  { name = "a", type = "state_or_flag" },
  { name = "b", type = "state_or_flag" },
]
steps = [
  { suffix = "fwd", call = "pair_inner({a}, {b})" },
]
"#,
    );

    // 1. Nested state_or_flag -> state_or_flag with state:ready, bare ready, and flag:f
    //    through both `xiryu check --json` (VERIFIED exit 0 + VIOLATION exit 1)
    //    and `xiryu meta --json-out`.
    let nested_cases: &[(&str, &str, &str, &str, &str, &str)] = &[
        ("state_prefix", "state:ready", "idle", "not f and not bad", "ready", "not f and not bad"),
        ("bare_state", "ready", "idle", "not f and not bad", "ready", "not f and not bad"),
        ("flag_prefix", "flag:f", "idle", "not f and not bad", "idle", "f and not bad"),
    ];

    for (label, arg, ver_state, ver_init, viol_state, viol_init) in nested_cases {
        let ver_spec = tmp.write(
            &format!("nested_{label}_ver.dsl"),
            &format!(
                r#"
mode bmc
steps 2
states idle, ready
initial {ver_state}
var f
var bad
init {ver_init}
sequence s {{
  apply g: outer_sof({arg})
}}
forbid bad
"#
            ),
        );
        let out_v = run_xiryu(&[
            "check",
            "--domain",
            schema_path.to_str().unwrap(),
            "--json",
            ver_spec.to_str().unwrap(),
        ]);
        assert_eq!(
            code(&out_v),
            0,
            "nested {label} ({arg}) expected VERIFIED (exit 0): stdout={}\nstderr={}",
            stdout_str(&out_v),
            stderr_str(&out_v)
        );
        let jv = parse_json(&stdout_str(&out_v)).expect("verified check json");
        let rv = &jv.get("results").and_then(Json::as_array).expect("results")[0];
        assert_eq!(rv.get("status").and_then(Json::as_str), Some("VERIFIED"));
        assert_eq!(
            rv.get("assurance").and_then(Json::as_str),
            Some("declarative+tv+explore")
        );

        let viol_spec = tmp.write(
            &format!("nested_{label}_viol.dsl"),
            &format!(
                r#"
mode bmc
steps 2
states idle, ready
initial {viol_state}
var f
var bad
init {viol_init}
sequence s {{
  apply g: outer_sof({arg})
}}
forbid bad
"#
            ),
        );
        let out_f = run_xiryu(&[
            "check",
            "--domain",
            schema_path.to_str().unwrap(),
            "--json",
            viol_spec.to_str().unwrap(),
        ]);
        assert_eq!(
            code(&out_f),
            1,
            "nested {label} ({arg}) expected VIOLATION (exit 1): stdout={}\nstderr={}",
            stdout_str(&out_f),
            stderr_str(&out_f)
        );
        let jf = parse_json(&stdout_str(&out_f)).expect("violation check json");
        let rf = &jf.get("results").and_then(Json::as_array).expect("results")[0];
        assert_eq!(rf.get("status").and_then(Json::as_str), Some("VIOLATION"));
        assert_eq!(
            rf.get("assurance").and_then(Json::as_str),
            Some("declarative+tv+explore")
        );

        let meta_json_path = tmp.0.join(format!("nested_{label}_meta.json"));
        let out_m = run_xiryu(&[
            "meta",
            "--domain",
            schema_path.to_str().unwrap(),
            "--json-out",
            meta_json_path.to_str().unwrap(),
            ver_spec.to_str().unwrap(),
        ]);
        let m_combined = format!("{}\n{}", stdout_str(&out_m), stderr_str(&out_m));
        assert!(
            !m_combined.contains("SPEC ERROR"),
            "nested {label} ({arg}) meta hit SPEC ERROR:\n{m_combined}"
        );
        let so_m = std::fs::read_to_string(&meta_json_path).unwrap_or_else(|e| {
            panic!("nested {label} ({arg}) meta json missing ({e}):\n{m_combined}")
        });
        let jm = parse_json(&so_m).expect("meta json");
        let weak = jm
            .get("weakening_mutants")
            .and_then(Json::as_array)
            .expect("weakening_mutants");
        assert!(
            weak.iter()
                .any(|m| m.get("group").and_then(Json::as_str) == Some("step_macro:s:g")
                    && m.get("status").and_then(Json::as_str) == Some("CAUGHT")),
            "nested {label} ({arg}) expected CAUGHT weakening mutant for step_macro:s:g:\n{so_m}"
        );
    }

    // 2. Nested state_or_flag -> expr via `call = "inner_expr(not {c})"` in `xiryu check`.
    let neg_cases: &[(&str, &str, &str, &str, &str, &str)] = &[
        ("state_prefix", "state:ready", "ready", "not f and not bad", "idle", "not f and not bad"),
        ("bare_state", "ready", "ready", "not f and not bad", "idle", "not f and not bad"),
        ("flag_prefix", "flag:f", "idle", "f and not bad", "idle", "not f and not bad"),
    ];

    for (label, arg, ver_state, ver_init, viol_state, viol_init) in neg_cases {
        let ver_spec = tmp.write(
            &format!("neg_{label}_ver.dsl"),
            &format!(
                r#"
mode bmc
steps 2
states idle, ready
initial {ver_state}
var f
var bad
init {ver_init}
sequence s {{
  apply g: outer_neg_expr({arg})
}}
forbid bad
"#
            ),
        );
        let out_v = run_xiryu(&[
            "check",
            "--domain",
            schema_path.to_str().unwrap(),
            "--json",
            ver_spec.to_str().unwrap(),
        ]);
        assert_eq!(
            code(&out_v),
            0,
            "neg {label} ({arg}) expected VERIFIED (exit 0): stdout={}\nstderr={}",
            stdout_str(&out_v),
            stderr_str(&out_v)
        );
        let jv = parse_json(&stdout_str(&out_v)).expect("neg verified json");
        let rv = &jv.get("results").and_then(Json::as_array).expect("results")[0];
        assert_eq!(rv.get("status").and_then(Json::as_str), Some("VERIFIED"));

        let viol_spec = tmp.write(
            &format!("neg_{label}_viol.dsl"),
            &format!(
                r#"
mode bmc
steps 2
states idle, ready
initial {viol_state}
var f
var bad
init {viol_init}
sequence s {{
  apply g: outer_neg_expr({arg})
}}
forbid bad
"#
            ),
        );
        let out_f = run_xiryu(&[
            "check",
            "--domain",
            schema_path.to_str().unwrap(),
            "--json",
            viol_spec.to_str().unwrap(),
        ]);
        assert_eq!(
            code(&out_f),
            1,
            "neg {label} ({arg}) expected VIOLATION (exit 1): stdout={}\nstderr={}",
            stdout_str(&out_f),
            stderr_str(&out_f)
        );
        let jf = parse_json(&stdout_str(&out_f)).expect("neg violation json");
        let rf = &jf.get("results").and_then(Json::as_array).expect("results")[0];
        assert_eq!(rf.get("status").and_then(Json::as_str), Some("VIOLATION"));
    }

    // 3. Nested distinct_params rejects equivalent `state:ready` and bare `ready`.
    let distinct_spec = tmp.write(
        "nested_distinct.dsl",
        r#"
mode bmc
steps 2
states idle, ready
initial ready
var bad
init not bad
sequence s {
  apply p: pair_outer(state:ready, ready)
}
forbid bad
"#,
    );
    let out_dist = run_xiryu(&[
        "check",
        "--domain",
        schema_path.to_str().unwrap(),
        distinct_spec.to_str().unwrap(),
    ]);
    assert_eq!(
        code(&out_dist),
        2,
        "nested distinct_params expected exit 2: stdout={}\nstderr={}",
        stdout_str(&out_dist),
        stderr_str(&out_dist)
    );
    let dist_combined = format!("{}\n{}", stdout_str(&out_dist), stderr_str(&out_dist));
    assert!(
        dist_combined.contains("SPEC ERROR") && !dist_combined.contains("Result: VIOLATION"),
        "nested distinct_params must report SPEC ERROR (not VIOLATION):\n{dist_combined}"
    );
}

#[test]
fn meta_reachability_excludes_synthetic_macro_step_by_default() {
    let tmp = TempDir::new("xiryu-r47-synth-reach");
    let schema_path = tmp.write(
        "synth_reach.toml",
        r#"
[domain]
name = "synth_reach_test"
default_mode = "bmc"
allowed_modes = ["bmc"]
default_steps = 1

[features]
state_machine = false
sequences = true

[steps.user_then_synth]
params = [
  { name = "ok", type = "flag" },
  { name = "a", type = "flag" },
  { name = "b", type = "flag" },
]
distinct_params = [["ok", "a"], ["a", "b"], ["ok", "b"]]
steps = [
  { suffix = "go", clauses = "when {ok} set {a}" },
  { suffix = "audit", clauses = "when {a} and not {b} set {b}", role = "synthetic" },
]
"#,
    );
    let spec_path = tmp.write(
        "synth_reach.dsl",
        r#"
mode bmc
steps 1
var ok
var a
var b
init not a and not b
sequence flow {
  apply s: user_then_synth(ok, a, b)
}
forbid a and not ok
"#,
    );

    // Default (include_synthetic = false): synthetic step s_audit is excluded from reachability
    // warnings and counts, so strict meta exits 0 with no DEAD ACTION warning.
    let out_def = run_xiryu(&[
        "meta",
        "--strict",
        "--domain",
        schema_path.to_str().unwrap(),
        spec_path.to_str().unwrap(),
    ]);
    let def_combined = format!("{}\n{}", stdout_str(&out_def), stderr_str(&out_def));
    assert_eq!(
        code(&out_def),
        0,
        "meta --strict should exclude synthetic step from reachability by default:\n{def_combined}"
    );
    assert!(
        !def_combined.contains("DEAD ACTION"),
        "default meta --strict must not emit DEAD ACTION for synthetic step:\n{def_combined}"
    );
    assert!(
        def_combined.contains("all 0 declared state(s) and 1 action(s) reachable (1 synthetic action(s) excluded)"),
        "expected synthetic step exclusion summary in reachability line:\n{def_combined}"
    );

    // With --include-synthetic: s_audit is checked for reachability and fails strict meta (exit 1).
    let out_inc = run_xiryu(&[
        "meta",
        "--strict",
        "--include-synthetic",
        "--domain",
        schema_path.to_str().unwrap(),
        spec_path.to_str().unwrap(),
    ]);
    let inc_combined = format!("{}\n{}", stdout_str(&out_inc), stderr_str(&out_inc));
    assert_eq!(
        code(&out_inc),
        1,
        "meta --strict --include-synthetic should fail on unreachable synthetic step:\n{inc_combined}"
    );
    assert!(
        inc_combined.contains("DEAD ACTION") && inc_combined.contains("flow.s_audit"),
        "expected DEAD ACTION for flow.s_audit with --include-synthetic:\n{inc_combined}"
    );
}

#[test]
fn builtin_db_migration_and_cluster_gates_pass() {
    for name in ["db_migration", "cluster"] {
        let out = run_xiryu(&["domain", "check", name]);
        assert_eq!(
            code(&out),
            0,
            "domain check {name} failed: stdout={}\nstderr={}",
            stdout_str(&out),
            stderr_str(&out)
        );
        assert!(
            stdout_str(&out).contains("Declarative gate PASSED"),
            "domain check {name} missing PASSED line: {}",
            stdout_str(&out)
        );
    }
}

#[test]
fn enum_value_step_macro_end_to_end_and_fail_closed() {
    let dir = TempDir::new("xiryu-enum-value-macro");
    let schema = dir.write(
        "enum_val.toml",
        r#"
[domain]
name = "enum_val_test"
default_mode = "bmc"
allowed_modes = ["bmc", "induction"]
default_steps = 2

[features]
state_machine = false
sequences = true
vars = true
enums = true
init = true
actions = true
raw_forbid = true
stutter = true

[steps.tamper_report]
params = [{ name = "kind", type = "enum_value" }]
steps = [
  { suffix = "edit", clauses = "report == genuine and answer == none => next.report == {kind}" },
]

[[examples]]
name = "tamper_safe"
expect = "VERIFIED"
spec = """
mode bmc
steps 2
enum report = genuine | wrong_status | truncated
enum answer = none | accepted
init report == genuine and answer == none
sequence flow {
  apply t: tamper_report(wrong_status)
}
forbid answer == accepted and report == wrong_status
"""

[[examples]]
name = "tamper_reachable"
expect = "VIOLATION"
spec = """
mode bmc
steps 2
enum report = genuine | wrong_status | truncated
enum answer = none | accepted
init report == genuine and answer == none
sequence flow {
  apply t: tamper_report(wrong_status)
}
forbid report == wrong_status
"""
"#,
    );

    // 1. domain check gate passes (observability flip satisfied).
    let gate = run_xiryu(&["domain", "check", schema.to_str().unwrap()]);
    assert_eq!(
        code(&gate),
        0,
        "domain check failed: stdout={}\nstderr={}",
        stdout_str(&gate),
        stderr_str(&gate)
    );

    // 2. check passes on valid enum_value argument.
    let ok_spec = dir.write(
        "ok.dsl",
        r#"
mode bmc
steps 2
enum report = genuine | wrong_status | truncated
enum answer = none | accepted
init report == genuine and answer == none
sequence flow {
  apply t: tamper_report(truncated)
}
forbid answer == accepted and report == truncated
"#,
    );
    let ok = run_xiryu(&[
        "check",
        "--domain",
        schema.to_str().unwrap(),
        ok_spec.to_str().unwrap(),
    ]);
    assert_eq!(code(&ok), 0, "stdout={}\nstderr={}", stdout_str(&ok), stderr_str(&ok));

    // 3. Unknown enum value fails closed (exit 2) with suggestion.
    let bad_val = dir.write(
        "bad_val.dsl",
        r#"
mode bmc
steps 2
enum report = genuine | wrong_status | truncated
enum answer = none | accepted
init report == genuine and answer == none
sequence flow {
  apply t: tamper_report(wrong_statu)
}
forbid answer == accepted
"#,
    );
    let bv = run_xiryu(&[
        "check",
        "--domain",
        schema.to_str().unwrap(),
        bad_val.to_str().unwrap(),
    ]);
    assert_eq!(code(&bv), 2, "stdout={}\nstderr={}", stdout_str(&bv), stderr_str(&bv));
    assert!(
        stderr_str(&bv).contains("unknown enum value") && stderr_str(&bv).contains("wrong_status"),
        "expected unknown enum value diagnostic with suggestion:\n{}",
        stderr_str(&bv)
    );

    // 4. Value belonging to a DIFFERENT enum fails closed (exit 2) during expression parsing.
    let wrong_enum = dir.write(
        "wrong_enum.dsl",
        r#"
mode bmc
steps 2
enum report = genuine | wrong_status
enum answer = none | accepted
init report == genuine and answer == none
sequence flow {
  apply t: tamper_report(accepted)
}
forbid answer == accepted
"#,
    );
    let we = run_xiryu(&[
        "check",
        "--domain",
        schema.to_str().unwrap(),
        wrong_enum.to_str().unwrap(),
    ]);
    assert_eq!(code(&we), 2, "stdout={}\nstderr={}", stdout_str(&we), stderr_str(&we));
}

#[test]
fn enum_parenthesization_error_includes_macro_type_hint() {
    let dir = TempDir::new("xiryu-enum-paren-hint");
    let schema = dir.write(
        "hint_schema.toml",
        r#"
[domain]
name = "hint_schema"
default_mode = "bmc"
allowed_modes = ["bmc"]
default_steps = 2

[features]
state_machine = false
vars = true
enums = true
init = true
raw_forbid = true

[exprs.eq_genuine]
params = [{ name = "lhs", type = "expr" }]
expr = "{lhs} == genuine"
"#,
    );

    // 1. Direct parenthesized enum variable: `(report) == genuine`.
    let paren_spec = dir.write(
        "paren.dsl",
        r#"
mode bmc
steps 2
enum report = genuine | bad
init report == genuine
forbid (report) == bad
"#,
    );
    let paren = run_xiryu(&[
        "check",
        "--domain",
        schema.to_str().unwrap(),
        paren_spec.to_str().unwrap(),
    ]);
    assert_eq!(code(&paren), 2, "stdout={}\nstderr={}", stdout_str(&paren), stderr_str(&paren));
    let paren_err = stderr_str(&paren);
    assert!(
        paren_err.contains("`report` requires `== <value>` or `!= <value>`"),
        "expected original prefix:\n{paren_err}"
    );
    assert!(
        paren_err.contains("type = \"enum\""),
        "expected actionable type = \"enum\" hint:\n{paren_err}"
    );

    // 2. [exprs.*] macro with `type = "expr"` wraps arg in parens, hitting the same hint.
    let macro_spec = dir.write(
        "macro_expr_enum.dsl",
        r#"
mode bmc
steps 2
enum report = genuine | bad
init report == genuine
forbid eq_genuine(report)
"#,
    );
    let mres = run_xiryu(&[
        "check",
        "--domain",
        schema.to_str().unwrap(),
        macro_spec.to_str().unwrap(),
    ]);
    assert_eq!(code(&mres), 2, "stdout={}\nstderr={}", stdout_str(&mres), stderr_str(&mres));
    let m_err = stderr_str(&mres);
    assert!(
        m_err.contains("`report` requires `== <value>` or `!= <value>`")
            && m_err.contains("type = \"enum\""),
        "expected prefix and hint for [exprs.*] type=\"expr\":\n{m_err}"
    );

    // 3. Non-parenthesized bare enum keeps the original message without the hint.
    let bare_spec = dir.write(
        "bare.dsl",
        r#"
mode bmc
steps 2
enum report = genuine | bad
var ok
init report == genuine and ok
forbid report and ok
"#,
    );
    let bare = run_xiryu(&[
        "check",
        "--domain",
        schema.to_str().unwrap(),
        bare_spec.to_str().unwrap(),
    ]);
    assert_eq!(code(&bare), 2, "stdout={}\nstderr={}", stdout_str(&bare), stderr_str(&bare));
    let bare_err = stderr_str(&bare);
    assert!(
        bare_err.contains("`report` requires `== <value>` or `!= <value>`"),
        "expected original prefix:\n{bare_err}"
    );
    assert!(
        !bare_err.contains("cannot be parenthesized"),
        "did not expect parenthesization hint on bare enum:\n{bare_err}"
    );
}
