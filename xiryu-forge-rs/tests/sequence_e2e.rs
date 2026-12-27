//! End-to-end CLI and multi-mode integration tests for named `sequence` blocks (Issue #422).

use std::path::{Path, PathBuf};
use std::process::{Command, Output};

fn repo_root() -> PathBuf {
    PathBuf::from(env!("CARGO_MANIFEST_DIR"))
        .parent()
        .expect("repo root")
        .to_path_buf()
}

fn xiryu_bin() -> PathBuf {
    PathBuf::from(env!("CARGO_BIN_EXE_xiryu"))
}

fn run_xiryu(args: &[&str]) -> Output {
    let mut cmd = Command::new(xiryu_bin());
    cmd.args(args);
    cmd.current_dir(repo_root());
    if std::env::var_os("XIRYU_CADICAL").is_none() {
        let fallback = Path::new("/home/rizumita/.local/bin/cadical");
        if fallback.is_file() {
            cmd.env("XIRYU_CADICAL", fallback);
        }
    }
    if std::env::var_os("XIRYU_KERNEL").is_none() {
        let local_k = repo_root().join("xiryu-kernel/target/release/xiryu-kernel");
        let main_k = Path::new("/home/rizumita/workspace/xiryu/xiryu-kernel/target/release/xiryu-kernel");
        if local_k.is_file() {
            cmd.env("XIRYU_KERNEL", local_k);
        } else if main_k.is_file() {
            cmd.env("XIRYU_KERNEL", main_k);
        }
    }
    cmd.output().expect("spawn xiryu")
}

fn temp_dir(tag: &str) -> PathBuf {
    let p = std::env::temp_dir().join(format!(
        "xiryu-seq-e2e-{tag}-{}-{}",
        std::process::id(),
        std::time::SystemTime::now()
            .duration_since(std::time::UNIX_EPOCH)
            .expect("time")
            .as_nanos()
    ));
    std::fs::create_dir_all(&p).expect("mkdir temp");
    p
}

fn stdout_str(out: &Output) -> String {
    String::from_utf8_lossy(&out.stdout).into_owned()
}

fn stderr_str(out: &Output) -> String {
    String::from_utf8_lossy(&out.stderr).into_owned()
}

#[test]
fn e2e_examples_bmc_induction_ltl_complete_tv_explore() {
    let schema = "examples/declarative/sequence_flow.toml";
    for (spec, expected_status, expected_code) in [
        ("examples/declarative/sequence_safe.dsl", "VERIFIED", 0),
        ("examples/declarative/sequence_before.dsl", "VERIFIED", 0),
        ("examples/declarative/sequence_after.dsl", "VERIFIED", 0),
        ("examples/declarative/sequence_liveness.dsl", "VERIFIED", 0),
    ] {
        let out = run_xiryu(&["check", "--domain", schema, "--json", spec]);
        let code = out.status.code().unwrap_or(-1);
        let so = stdout_str(&out);
        let se = stderr_str(&out);
        assert_eq!(code, expected_code, "{spec}: stdout={so}\nstderr={se}");
        assert!(so.contains(&format!("\"status\":\"{expected_status}\"")), "{spec}: {so}");
        assert!(
            so.contains("\"assurance\":\"declarative+tv+explore\""),
            "{spec}: expected declarative+tv+explore in {so}"
        );
    }

    // Also verify `mode ltl` (bounded lasso) finds VERIFIED or VIOLATION cleanly with TV.
    let dir = temp_dir("ltl_mode");
    let ltl_spec = dir.join("seq_ltl.dsl");
    std::fs::write(
        &ltl_spec,
        r#"
mode ltl
steps 4
var p
var q
init not p and not q
sequence tx {
  step prepare: set p
  step commit: when p set q
}
action idle: true => unchanged(p, q)
eventually tx.pc == done
"#,
    )
    .expect("write ltl spec");
    let out = run_xiryu(&["check", "--domain", schema, "--json", ltl_spec.to_str().unwrap()]);
    let so = stdout_str(&out);
    let se = stderr_str(&out);
    let _ = std::fs::remove_dir_all(&dir);
    assert_eq!(out.status.code(), Some(1), "mode ltl without fairness can stutter/violate? stdout={so}\nstderr={se}");
    assert!(so.contains("\"assurance\":\"declarative+tv+explore\""), "{so}");
}

#[test]
fn e2e_fail_closed_spec_and_limit_errors() {
    let dir = temp_dir("fail_closed");
    let schema_off = dir.join("off.toml");
    std::fs::write(
        &schema_off,
        r#"
[domain]
name = "seq_off"
extends = "protocol"
default_mode = "bmc"
allowed_modes = ["bmc"]
default_steps = 2
"#,
    )
    .expect("write off.toml");

    let schema_lim = dir.join("lim.toml");
    std::fs::write(
        &schema_lim,
        r#"
[domain]
name = "seq_lim"
extends = "cluster"
default_mode = "bmc"
allowed_modes = ["bmc"]
default_steps = 2

[features]
sequences = true

[limits]
max_sequences = 1
max_sequence_steps = 2
max_transitions = 3
"#,
    )
    .expect("write lim.toml");

    let schema_on = "examples/declarative/sequence_flow.toml";

    let spec_cases: &[(&str, &str, &str)] = &[
        (
            "feature_disabled",
            schema_off.to_str().unwrap(),
            "mode bmc\nsteps 2\nvar p\nsequence tx {\n  step a: set p\n}\nforbid false\n",
        ),
        (
            "empty_seq",
            schema_on,
            "mode bmc\nsteps 2\nvar p\nsequence tx {\n}\nforbid false\n",
        ),
        (
            "dup_seq",
            schema_on,
            "mode bmc\nsteps 2\nvar p\nsequence tx {\n  step a: set p\n}\nsequence tx {\n  step b: set p\n}\nforbid false\n",
        ),
        (
            "dup_step",
            schema_on,
            "mode bmc\nsteps 2\nvar p\nsequence tx {\n  step a: set p\n  step a: set p\n}\nforbid false\n",
        ),
        (
            "nested_seq",
            schema_on,
            "mode bmc\nsteps 2\nvar p\nsequence outer {\n  sequence inner {\n    step a: set p\n  }\n}\nforbid false\n",
        ),
        (
            "dynamic_while",
            schema_on,
            "mode bmc\nsteps 2\nvar p\nsequence tx {\n  step a: while p set p\n}\nforbid false\n",
        ),
        (
            "dynamic_goto",
            schema_on,
            "mode bmc\nsteps 2\nvar p\nsequence tx {\n  step a: goto a\n}\nforbid false\n",
        ),
        (
            "next_pc_write",
            schema_on,
            "mode bmc\nsteps 2\nvar p\nsequence tx {\n  step a: true => next.tx.pc == done\n}\nforbid false\n",
        ),
        (
            "invalid_pc_val",
            schema_on,
            "mode bmc\nsteps 2\nvar p\nsequence tx {\n  step a: set p\n}\nforbid tx.pc == bogus\n",
        ),
        (
            "unknown_seq_pc",
            schema_on,
            "mode bmc\nsteps 2\nvar p\nsequence tx {\n  step a: set p\n}\nforbid nope.pc == done\n",
        ),
        (
            "unchanged_pc",
            schema_on,
            "mode bmc\nsteps 2\nvar p\nsequence tx {\n  step a: true => unchanged(tx.pc)\n}\nforbid false\n",
        ),
        (
            "conflicting_clauses",
            schema_on,
            "mode bmc\nsteps 2\nvar p\nsequence tx {\n  step a: set p clear p\n}\nforbid false\n",
        ),
        (
            "name_collision",
            schema_on,
            "mode bmc\nsteps 2\nvar tx\nsequence tx {\n  step a: set tx\n}\nforbid false\n",
        ),
    ];

    for (tag, sch, text) in spec_cases {
        let p = dir.join(format!("{tag}.dsl"));
        std::fs::write(&p, text).expect("write bad spec");
        let out = run_xiryu(&["check", "--domain", sch, p.to_str().unwrap()]);
        assert_eq!(
            out.status.code(),
            Some(2),
            "{tag}: expected exit 2, got {:?}\nstdout={}\nstderr={}",
            out.status.code(),
            stdout_str(&out),
            stderr_str(&out)
        );
    }

    let limit_cases: &[(&str, &str, &str)] = &[
        (
            "max_sequences",
            "mode bmc\nsteps 2\nvar p\nsequence s1 {\n  step a: set p\n}\nsequence s2 {\n  step b: set p\n}\nforbid false\n",
            "sequence count (2) exceeds limit (1)",
        ),
        (
            "max_sequence_steps",
            "mode bmc\nsteps 2\nvar p\nsequence s1 {\n  step a: set p\n  step b: set p\n  step c: set p\n}\nforbid false\n",
            "sequence `s1` has 3 steps, exceeding limit (2)",
        ),
        (
            "max_transitions",
            "mode bmc\nsteps 2\nvar p\naction x1: true => next.p\naction x2: true => next.p\nsequence s1 {\n  step a: set p\n  step b: set p\n}\nforbid false\n",
            "total transitions (4) exceed limit (3)",
        ),
    ];

    for (tag, text, expected_err) in limit_cases {
        let p = dir.join(format!("{tag}.dsl"));
        std::fs::write(&p, text).expect("write limit spec");
        let out = run_xiryu(&["check", "--domain", schema_lim.to_str().unwrap(), p.to_str().unwrap()]);
        let code = out.status.code().unwrap_or(-1);
        let so = stdout_str(&out);
        let se = stderr_str(&out);
        assert_eq!(
            code, 2,
            "{tag}: expected fail-closed exit 2, got {code}\nstdout={so}\nstderr={se}"
        );
        assert!(
            se.contains("[xiryu] ERROR:"),
            "{tag}: expected `[xiryu] ERROR:` in stderr\nstdout={so}\nstderr={se}"
        );
        assert!(
            se.contains(expected_err),
            "{tag}: expected `{expected_err}` in stderr\nstdout={so}\nstderr={se}"
        );
    }

    // Verify `--json` contract for DeclRunErr::Limit (mapped to ERROR exit 2 in cli/mod.rs).
    let json_limit_spec = dir.join("max_sequence_steps.dsl");
    let out_json = run_xiryu(&[
        "check",
        "--domain",
        schema_lim.to_str().unwrap(),
        "--json",
        json_limit_spec.to_str().unwrap(),
    ]);
    let json_code = out_json.status.code().unwrap_or(-1);
    let json_so = stdout_str(&out_json);
    let json_se = stderr_str(&out_json);
    assert_eq!(
        json_code, 2,
        "max_sequence_steps --json: expected exit 2, got {json_code}\nstdout={json_so}\nstderr={json_se}"
    );
    assert!(
        json_se.contains("[xiryu] ERROR:"),
        "max_sequence_steps --json: expected `[xiryu] ERROR:` in stderr\nstdout={json_so}\nstderr={json_se}"
    );
    assert!(
        json_so.contains("\"schema\":\"xiryu-domain-check/v1\""),
        "max_sequence_steps --json: missing schema in {json_so}"
    );
    assert!(
        json_so.contains("\"exit_code\":2"),
        "max_sequence_steps --json: missing exit_code 2 in {json_so}"
    );
    assert!(
        json_so.contains("\"status\":\"ERROR\""),
        "max_sequence_steps --json: missing status ERROR in {json_so}"
    );
    assert!(
        json_so.contains("\"error\":\"sequence `s1` has 3 steps, exceeding limit (2)\""),
        "max_sequence_steps --json: missing expected error message in {json_so}"
    );

    let _ = std::fs::remove_dir_all(&dir);
}

#[test]
fn e2e_meta_structure_capability_ambiguity_diff_and_refine() {
    let schema = "examples/declarative/sequence_flow.toml";
    let safe = "examples/declarative/sequence_safe.dsl";

    // meta
    let out = run_xiryu(&["meta", "--domain", schema, safe]);
    assert!(
        matches!(out.status.code(), Some(0) | Some(1) | Some(3)),
        "meta exit={:?}\nstdout={}\nstderr={}",
        out.status.code(),
        stdout_str(&out),
        stderr_str(&out)
    );

    // structure
    let out = run_xiryu(&["structure", "--domain", schema, safe]);
    assert!(
        matches!(out.status.code(), Some(0) | Some(1) | Some(3)),
        "structure exit={:?}\nstdout={}\nstderr={}",
        out.status.code(),
        stdout_str(&out),
        stderr_str(&out)
    );
    assert!(
        stdout_str(&out).contains("tx.prepare") || stdout_str(&out).contains("tx.commit") || stdout_str(&out).contains("tx.pc"),
        "expected public sequence names in structure output:\n{}",
        stdout_str(&out)
    );

    // capability
    let out = run_xiryu(&[
        "capability",
        "--domain",
        schema,
        "--capability",
        "tx.prepare -> tx.commit",
        safe,
    ]);
    assert_eq!(
        out.status.code(),
        Some(0),
        "capability stdout={}\nstderr={}",
        stdout_str(&out),
        stderr_str(&out)
    );
    assert!(stdout_str(&out).contains("tx.pc"), "{}", stdout_str(&out));
    assert!(stdout_str(&out).contains("at_commit"), "{}", stdout_str(&out));
    assert!(stdout_str(&out).contains("done"), "{}", stdout_str(&out));

    // ambiguity
    let out = run_xiryu(&[
        "ambiguity",
        "--domain",
        schema,
        "--input-actions",
        "tick",
        "--internal-actions",
        "tx.prepare,tx.commit",
        "--observe",
        "tx.pc",
        safe,
    ]);
    assert_eq!(
        out.status.code(),
        Some(0),
        "ambiguity exit={:?}\nstdout={}\nstderr={}",
        out.status.code(),
        stdout_str(&out),
        stderr_str(&out)
    );
    assert!(stdout_str(&out).contains("NO_DIVERGENCE"), "{}", stdout_str(&out));

    // diff on two specs with the same step names (guard tightened on tx.commit)
    let dir = temp_dir("tools");
    let diff_left = dir.join("diff_left.dsl");
    let diff_right = dir.join("diff_right.dsl");
    std::fs::write(
        &diff_left,
        "mode bmc\nsteps 4\nvar prepared\nvar committed\ninit not prepared and not committed\nsequence tx {\n  step prepare: set prepared\n  step commit: set committed\n}\nforbid committed and not prepared\n",
    )
    .unwrap();
    std::fs::write(
        &diff_right,
        "mode bmc\nsteps 4\nvar prepared\nvar committed\ninit not prepared and not committed\nsequence tx {\n  step prepare: set prepared\n  step commit: when prepared set committed\n}\nforbid committed and not prepared\n",
    )
    .unwrap();
    let out = run_xiryu(&[
        "diff",
        "--domain",
        schema,
        "--json",
        diff_left.to_str().unwrap(),
        diff_right.to_str().unwrap(),
    ]);
    assert!(
        matches!(out.status.code(), Some(0) | Some(1)),
        "diff exit={:?}\nstdout={}\nstderr={}",
        out.status.code(),
        stdout_str(&out),
        stderr_str(&out)
    );

    // refine: sequence_after.dsl refines sequence_before.dsl via step-insertion map!
    let out = run_xiryu(&[
        "refine",
        "--domain",
        schema,
        "examples/declarative/sequence_after.dsl",
        "examples/declarative/sequence_before.dsl",
        "examples/declarative/sequence_step_insert_map.txt",
    ]);
    assert_eq!(
        out.status.code(),
        Some(0),
        "refine stdout={}\nstderr={}",
        stdout_str(&out),
        stderr_str(&out)
    );
    assert!(stdout_str(&out).contains("REFINES"), "{}", stdout_str(&out));
    let _ = std::fs::remove_dir_all(&dir);
}

#[test]
fn e2e_sequence_step_with_sym_writes_and_multiple_interleaving_sequences() {
    let dir = temp_dir("sym_multi");
    let schema = dir.join("seq_maps.toml");
    std::fs::write(
        &schema,
        r#"
[domain]
name = "seq_maps"
extends = "cluster"
default_mode = "induction"
allowed_modes = ["bmc", "induction"]
default_steps = 2

[features]
maps = true
sequences = true
"#,
    )
    .unwrap();
    let spec = dir.join("sym_seq.dsl");
    std::fs::write(
        &spec,
        r#"
mode bmc
steps 4
enum k = a | b
map done_by : a | b -> bool = false
var s2_ran
init not s2_ran

sequence s1 {
  step mark: true => next.done_by[k]
}

sequence s2 {
  step go: set s2_ran
}

forbid s1.pc == done and s2.pc == done and not done_by[a] and not done_by[b]
"#,
    )
    .unwrap();
    let out = run_xiryu(&["check", "--domain", schema.to_str().unwrap(), "--json", spec.to_str().unwrap()]);
    let so = stdout_str(&out);
    let se = stderr_str(&out);
    let _ = std::fs::remove_dir_all(&dir);
    assert_eq!(out.status.code(), Some(0), "stdout={so}\nstderr={se}");
    assert!(so.contains("\"status\":\"VERIFIED\""), "{so}");
    assert!(so.contains("\"assurance\":\"declarative+tv+explore\""), "{so}");
}

#[test]
fn e2e_meta_single_line_sequence_matches_multiline() {
    let dir = temp_dir("meta_single_line");
    let multi = dir.join("multi.dsl");
    let single = dir.join("single.dsl");
    std::fs::write(
        &multi,
        "mode bmc\nsteps 2\nvar ok\ninit not ok\nsequence maint {\n  step s: when ok set ok\n}\nforbid ok\n",
    )
    .unwrap();
    std::fs::write(
        &single,
        "mode bmc\nsteps 2\nvar ok\ninit not ok\nsequence maint { step s: when ok set ok }\nforbid ok\n",
    )
    .unwrap();

    let out_m = run_xiryu(&["meta", "--domain", "cluster", multi.to_str().unwrap()]);
    let out_s = run_xiryu(&["meta", "--domain", "cluster", single.to_str().unwrap()]);
    let so_m = stdout_str(&out_m);
    let se_m = stderr_str(&out_m);
    let so_s = stdout_str(&out_s);
    let se_s = stderr_str(&out_s);
    let _ = std::fs::remove_dir_all(&dir);

    assert_eq!(out_m.status.code(), Some(0), "multi stdout={so_m}\nstderr={se_m}");
    assert_eq!(out_s.status.code(), Some(0), "single stdout={so_s}\nstderr={se_s}");
    assert!(
        so_m.contains("step s: when ok set ok  [drop when]"),
        "multi missing guard mutant:\n{so_m}"
    );
    assert!(
        so_s.contains("step s: when ok set ok  [drop when]"),
        "single missing guard mutant:\n{so_s}"
    );
    assert!(
        so_s.contains("Summary: total=1 caught=1"),
        "single summary mismatch:\n{so_s}"
    );
    assert!(
        so_s.contains("group sequence:maint: outcome=passed members=1"),
        "single group mismatch:\n{so_s}"
    );
}

#[test]
fn e2e_loop_identifier_in_sequence_guard_vs_forbidden_statements() {
    let dir = temp_dir("loop_ident");
    let schema = "examples/declarative/sequence_flow.toml";

    // Declared variable named `loop` must behave identically regardless of spacing around `=>`
    // and inside clause guards / parens.
    for (tag, step_line) in [
        ("arrow_spaced", "step s: loop => true"),
        ("arrow_tight", "step s: loop=> true"),
        ("arrow_not_paren", "step s: not (loop) => true"),
        ("clause_when", "step s: when loop set ok"),
        ("clause_when_not_paren", "step s: when not (loop) set loop"),
    ] {
        let p = dir.join(format!("ok_{tag}.dsl"));
        std::fs::write(
            &p,
            format!(
                "mode bmc\nsteps 2\nvar loop\nvar ok\ninit not loop and not ok\nsequence maint {{\n  {step_line}\n}}\nforbid false\n"
            ),
        )
        .unwrap();
        let out = run_xiryu(&["check", "--domain", schema, "--json", p.to_str().unwrap()]);
        let so = stdout_str(&out);
        let se = stderr_str(&out);
        assert_eq!(
            out.status.code(),
            Some(0),
            "{tag}: expected VERIFIED (exit 0), got {:?}\nstdout={so}\nstderr={se}",
            out.status.code()
        );
        assert!(so.contains("\"status\":\"VERIFIED\""), "{tag}: {so}");
    }

    // Real forbidden control-flow statements inside a sequence must still fail closed with
    // `SPEC ERROR: dynamic loop` (exit 2), while braced forms fail closed at block collection
    // with `SPEC ERROR: ... nested '{' is not allowed` (exit 2).
    for (tag, seq_body, expected_substr) in [
        ("stmt_loop", "loop step a: set p", "SPEC ERROR: dynamic loop `loop`"),
        ("stmt_while", "while p set p", "SPEC ERROR: dynamic loop `while`"),
        ("stmt_for", "for i in 0..2", "SPEC ERROR: dynamic loop `for`"),
        ("stmt_repeat", "repeat 3 set p", "SPEC ERROR: dynamic loop `repeat`"),
        ("stmt_goto", "goto a", "SPEC ERROR: dynamic loop `goto`"),
        ("step_while", "step a: while p set p", "SPEC ERROR: dynamic loop `while`"),
        ("step_goto", "step a: goto a", "SPEC ERROR: dynamic loop `goto`"),
        (
            "braced_loop",
            "loop {\n    step a: set p\n  }",
            "nested '{' is not allowed",
        ),
        (
            "braced_while",
            "while p {\n    step a: set p\n  }",
            "nested '{' is not allowed",
        ),
        (
            "braced_for",
            "for i in 0..2 {\n    step a: set p\n  }",
            "nested '{' is not allowed",
        ),
        (
            "braced_repeat",
            "repeat 3 {\n    step a: set p\n  }",
            "nested '{' is not allowed",
        ),
    ] {
        let p = dir.join(format!("bad_{tag}.dsl"));
        std::fs::write(
            &p,
            format!("mode bmc\nsteps 2\nvar p\nsequence tx {{\n  {seq_body}\n}}\nforbid false\n"),
        )
        .unwrap();
        let out = run_xiryu(&["check", "--domain", schema, p.to_str().unwrap()]);
        let so = stdout_str(&out);
        let se = stderr_str(&out);
        assert_eq!(
            out.status.code(),
            Some(2),
            "{tag}: expected exit 2, got {:?}\nstdout={so}\nstderr={se}",
            out.status.code()
        );
        assert!(
            se.contains(expected_substr),
            "{tag}: expected `{expected_substr}` in stderr, got stdout={so}\nstderr={se}"
        );
    }

    let _ = std::fs::remove_dir_all(&dir);
}

#[test]
fn diff_reports_changed_sequence_step_and_modified_var() {
    let schema = "examples/declarative/sequence_flow.toml";
    let dir = temp_dir("diff_seq_affected");

    // Identical sequence step labels (`tx.prepare`, `tx.commit`); only `tx.commit` guard changes.
    // Because `tx.prepare` already sets `prepared`, no witness needs to fire on a mismatch, so
    // reporting `tx.commit` and `committed` requires structural sequence-step comparison.
    let guard_left = dir.join("guard_left.dsl");
    let guard_right = dir.join("guard_right.dsl");
    std::fs::write(
        &guard_left,
        "mode bmc\nsteps 4\nvar prepared\nvar committed\nvar untouched\ninit not prepared and not committed and not untouched\nsequence tx {\n  step prepare: set prepared\n  step commit: set committed\n}\nforbid committed and not prepared\n",
    )
    .unwrap();
    std::fs::write(
        &guard_right,
        "mode bmc\nsteps 4\nvar prepared\nvar committed\nvar untouched\ninit not prepared and not committed and not untouched\nsequence tx {\n  step prepare: set prepared\n  step commit: when prepared set committed\n}\nforbid committed and not prepared\n",
    )
    .unwrap();
    let out_guard = run_xiryu(&[
        "diff",
        "--domain",
        schema,
        "--json",
        guard_left.to_str().unwrap(),
        guard_right.to_str().unwrap(),
    ]);
    let so_guard = stdout_str(&out_guard);
    let se_guard = stderr_str(&out_guard);
    assert!(
        matches!(out_guard.status.code(), Some(0) | Some(1)),
        "guard diff exit={:?}\nstdout={so_guard}\nstderr={se_guard}",
        out_guard.status.code()
    );
    assert!(
        so_guard.contains("\"affected_actions\":[\"tx.commit\"]"),
        "expected tx.commit in affected_actions:\n{so_guard}"
    );
    assert!(
        so_guard.contains("\"affected_vars\":[\"committed\"]"),
        "expected committed in affected_vars:\n{so_guard}"
    );

    // Effect-only change on `tx.commit` (same step labels): both old and new modified vars are reported.
    let eff_right = dir.join("eff_right.dsl");
    std::fs::write(
        &eff_right,
        "mode bmc\nsteps 4\nvar prepared\nvar committed\nvar untouched\ninit not prepared and not committed and not untouched\nsequence tx {\n  step prepare: set prepared\n  step commit: set untouched\n}\nforbid committed and not prepared\n",
    )
    .unwrap();
    let out_eff = run_xiryu(&[
        "diff",
        "--domain",
        schema,
        "--json",
        guard_left.to_str().unwrap(),
        eff_right.to_str().unwrap(),
    ]);
    let so_eff = stdout_str(&out_eff);
    let se_eff = stderr_str(&out_eff);
    let _ = std::fs::remove_dir_all(&dir);
    assert!(
        matches!(out_eff.status.code(), Some(0) | Some(1)),
        "effect diff exit={:?}\nstdout={so_eff}\nstderr={se_eff}",
        out_eff.status.code()
    );
    assert!(
        so_eff.contains("\"affected_actions\":[\"tx.commit\"]"),
        "expected tx.commit in affected_actions:\n{so_eff}"
    );
    assert!(
        so_eff.contains("\"affected_vars\":[\"committed\",\"untouched\"]"),
        "expected committed and untouched in affected_vars:\n{so_eff}"
    );
}

#[test]
fn meta_check_liveness_support_includes_sequence_steps() {
    let schema = "examples/declarative/sequence_flow.toml";
    let dir = temp_dir("meta_liveness_seq");
    let json_path = dir.join("liveness_report.json");

    let out = run_xiryu(&[
        "meta",
        "--domain",
        schema,
        "--check-liveness-support",
        "--json-out",
        json_path.to_str().unwrap(),
        "examples/declarative/sequence_liveness.dsl",
    ]);
    let so = stdout_str(&out);
    let se = stderr_str(&out);
    assert!(
        matches!(out.status.code(), Some(0) | Some(1)),
        "meta --check-liveness-support exit={:?}\nstdout={so}\nstderr={se}",
        out.status.code()
    );
    assert!(
        so.contains("3 action(s) reachable"),
        "expected 3 reachable actions:\n{so}"
    );
    let liv_section = so
        .split("[meta] Liveness support:")
        .nth(1)
        .expect("missing [meta] Liveness support: section");
    let liv_section = liv_section
        .split("[meta] Groups:")
        .next()
        .unwrap_or(liv_section);
    assert!(
        liv_section.contains("step prepare: set prepared  [disable transition]"),
        "missing tx.prepare liveness-support mutant:\n{so}"
    );
    assert!(
        liv_section.contains("step commit: when prepared set committed  [disable transition]"),
        "missing tx.commit liveness-support mutant:\n{so}"
    );
    assert!(
        liv_section.contains(
            "action idle: tx.pc == done => unchanged(prepared, committed)  [guard -> false]"
        ),
        "missing idle liveness-support mutant:\n{so}"
    );
    assert_eq!(
        liv_section.lines().filter(|l| l.contains("liveness-support")).count(),
        3,
        "expected all 3 reachable actions to be tested under liveness support:\n{liv_section}"
    );
    assert!(
        so.contains("group sequence:tx: outcome=failed members=3"),
        "expected sequence:tx group to include 1 weakening + 2 liveness-support members:\n{so}"
    );

    let report = std::fs::read_to_string(&json_path).expect("read json report");
    assert!(
        report.contains("\"label\":\"sequence_liveness.dsl:12: step prepare: set prepared  [disable transition]\""),
        "json report missing tx.prepare:\n{report}"
    );
    assert!(
        report.contains("\"label\":\"sequence_liveness.dsl:13: step commit: when prepared set committed  [disable transition]\""),
        "json report missing tx.commit:\n{report}"
    );
    assert!(
        report.contains("\"group\":\"sequence:tx\""),
        "json report missing sequence:tx group metadata:\n{report}"
    );

    // Also verify arrow form, single-line sequence, and `# meta:allow-redundant` handling.
    let arrow_spec = dir.join("arrow_liveness.dsl");
    std::fs::write(
        &arrow_spec,
        r#"
mode ltl_complete
steps 4
var p
init not p
sequence tx { step go: not p => next.p }
action idle: true => unchanged(p)
weak_fair tx.go
eventually tx.pc == done
"#,
    )
    .unwrap();
    let out_arrow = run_xiryu(&[
        "meta",
        "--domain",
        schema,
        "--check-liveness-support",
        arrow_spec.to_str().unwrap(),
    ]);
    let so_arrow = stdout_str(&out_arrow);
    let se_arrow = stderr_str(&out_arrow);
    assert!(
        matches!(out_arrow.status.code(), Some(0) | Some(1)),
        "arrow meta exit={:?}\nstdout={so_arrow}\nstderr={se_arrow}",
        out_arrow.status.code()
    );
    assert!(
        so_arrow.contains(
            "PASS (liveness-supporting -> VIOLATION): 'arrow_liveness.dsl:6: step go: not p => next.p  [guard -> false]'"
        ),
        "missing arrow-form single-line sequence step mutant:\n{so_arrow}"
    );

    let allow_spec = dir.join("allow_liveness.dsl");
    std::fs::write(
        &allow_spec,
        r#"
mode ltl_complete
steps 4
var p
init not p
sequence tx {
  step skip_me: not p => next.p # meta:allow-redundant
}
action done_act: not p => next.p
action idle: true => unchanged(p)
weak_fair done_act
eventually p
"#,
    )
    .unwrap();
    let out_allow = run_xiryu(&[
        "meta",
        "--domain",
        schema,
        "--check-liveness-support",
        allow_spec.to_str().unwrap(),
    ]);
    let so_allow = stdout_str(&out_allow);
    let se_allow = stderr_str(&out_allow);
    let _ = std::fs::remove_dir_all(&dir);
    assert!(
        matches!(out_allow.status.code(), Some(0) | Some(1)),
        "allow meta exit={:?}\nstdout={so_allow}\nstderr={se_allow}",
        out_allow.status.code()
    );
    assert!(
        so_allow.contains("REDUNDANT (allowed): 'allow_liveness.dsl:7: step skip_me: not p => next.p  [guard -> false]'"),
        "expected meta:allow-redundant to be honored on sequence step:\n{so_allow}"
    );
}
