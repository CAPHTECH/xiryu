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
        so_guard.contains("\"affected_vars\":[\"committed\",\"tx.pc\"]"),
        "expected committed and tx.pc in affected_vars:\n{so_guard}"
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
        so_eff.contains("\"affected_vars\":[\"committed\",\"tx.pc\",\"untouched\"]"),
        "expected committed, tx.pc, and untouched in affected_vars:\n{so_eff}"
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

#[test]
fn meta_check_liveness_support_includes_expanded_step_macros_and_synthetic_role() {
    let dir = temp_dir("meta_liveness_step_macro");
    let schema_path = dir.join("macro_liveness.toml");
    std::fs::write(
        &schema_path,
        r#"
[domain]
name = "macro_liveness"
default_mode = "ltl_complete"
allowed_modes = ["bmc", "ltl", "ltl_complete"]
default_steps = 4

[features]
state_machine = false
sequences = true

[steps.deploy_pair]
params = [
  { name = "a", type = "flag" },
  { name = "b", type = "flag" },
]
distinct_params = [["a", "b"]]
steps = [
  { suffix = "main", clauses = "when not {a} set {a}" },
  { suffix = "audit", clauses = "when {a} and not {b} set {b}", role = "synthetic" },
]

[[examples]]
name = "ok"
expect = "VERIFIED"
spec = """
mode bmc
steps 3
var a
var b
init not a and not b
sequence deploy {
  apply roll: deploy_pair(a, b)
}
forbid b and not a
"""

[[examples]]
name = "reach_b"
expect = "VIOLATION"
spec = """
mode bmc
steps 3
var a
var b
init not a and not b
sequence deploy {
  apply roll: deploy_pair(a, b)
}
forbid b
"""
"#,
    )
    .expect("write macro schema");

    let spec_path = dir.join("macro_liveness.dsl");
    std::fs::write(
        &spec_path,
        r#"
mode ltl_complete
steps 4
var a
var b
init not a and not b
sequence deploy {
  apply roll: deploy_pair(a, b)
}
action idle: deploy.pc == done => unchanged(a, b)
weak_fair deploy.roll_main
weak_fair deploy.roll_audit
eventually deploy.pc == done
"#,
    )
    .expect("write macro spec");

    let json_default = dir.join("default.json");
    let out_default = run_xiryu(&[
        "meta",
        "--domain",
        schema_path.to_str().unwrap(),
        "--check-liveness-support",
        "--json-out",
        json_default.to_str().unwrap(),
        spec_path.to_str().unwrap(),
    ]);
    let so_def = stdout_str(&out_default);
    let se_def = stderr_str(&out_default);
    assert!(
        matches!(out_default.status.code(), Some(0) | Some(1)),
        "default macro liveness exit={:?}\nstdout={so_def}\nstderr={se_def}",
        out_default.status.code()
    );
    let liv_def = so_def
        .split("[meta] Liveness support:")
        .nth(1)
        .expect("missing [meta] Liveness support: section in default output");
    let liv_def = liv_def.split("[meta] Groups:").next().unwrap_or(liv_def);
    assert!(
        liv_def.contains("step roll_main: when not a set a  [disable transition]"),
        "default output missing user macro leaf liveness-support mutant:\n{so_def}"
    );
    assert!(
        !liv_def.contains("step roll_audit:"),
        "default output must exclude synthetic macro leaf from liveness support:\n{so_def}"
    );
    let report_def = std::fs::read_to_string(&json_default).expect("read default json report");
    assert!(
        report_def.contains("\"group\":\"step_macro:deploy:roll\""),
        "default json report missing step_macro:deploy:roll group:\n{report_def}"
    );
    let excluded_pos = report_def
        .find("\"excluded_synthetic_count\":")
        .expect("default json report missing excluded_synthetic_count");
    let excluded_rest = &report_def[excluded_pos + "\"excluded_synthetic_count\":".len()..];
    let excluded_digits: String = excluded_rest
        .chars()
        .take_while(|c| c.is_ascii_digit())
        .collect();
    let excluded_count: usize = excluded_digits.parse().expect("parse excluded_synthetic_count");
    assert!(
        excluded_count >= 1,
        "expected excluded_synthetic_count >= 1 in default report:\n{report_def}"
    );

    let json_inc = dir.join("include_synthetic.json");
    let out_inc = run_xiryu(&[
        "meta",
        "--domain",
        schema_path.to_str().unwrap(),
        "--check-liveness-support",
        "--include-synthetic",
        "--json-out",
        json_inc.to_str().unwrap(),
        spec_path.to_str().unwrap(),
    ]);
    let so_inc = stdout_str(&out_inc);
    let se_inc = stderr_str(&out_inc);
    assert!(
        matches!(out_inc.status.code(), Some(0) | Some(1)),
        "include-synthetic macro liveness exit={:?}\nstdout={so_inc}\nstderr={se_inc}",
        out_inc.status.code()
    );
    let liv_inc = so_inc
        .split("[meta] Liveness support:")
        .nth(1)
        .expect("missing [meta] Liveness support: section in --include-synthetic output");
    let liv_inc = liv_inc.split("[meta] Groups:").next().unwrap_or(liv_inc);
    assert!(
        liv_inc.contains("step roll_main: when not a set a  [disable transition]"),
        "--include-synthetic output missing user macro leaf:\n{so_inc}"
    );
    assert!(
        liv_inc.contains("step roll_audit: when a and not b set b  [disable transition]"),
        "--include-synthetic output missing synthetic macro leaf:\n{so_inc}"
    );
    let report_inc = std::fs::read_to_string(&json_inc).expect("read include-synthetic json report");
    let _ = std::fs::remove_dir_all(&dir);
    assert!(
        report_inc.contains("\"group\":\"step_macro:deploy:roll\""),
        "include-synthetic json report missing step_macro:deploy:roll group:\n{report_inc}"
    );
    assert!(
        report_inc.contains("\"role\":\"synthetic\""),
        "include-synthetic json report missing role=synthetic:\n{report_inc}"
    );
}

#[test]
fn meta_check_liveness_support_preserves_queue_effect_clauses() {
    let dir = temp_dir("meta_liveness_queue_clause");
    let schema_path = dir.join("queue_seq.toml");
    let schema_text = r#"
[domain]
name = "queue_seq"
extends = "cluster"
default_mode = "ltl_complete"
allowed_modes = ["bmc", "ltl", "ltl_complete"]
default_steps = 4

[features]
queues = true
sequences = true
"#;
    std::fs::write(&schema_path, schema_text).expect("write queue schema");

    let spec_path = dir.join("queue_seq.dsl");
    let spec_text = r#"
mode ltl_complete
steps 4
var ready
queue q cap 1 of (ev)
init ready
sequence tx {
  step put: when ready enqueue q ev
}
action idle: true => unchanged(ready)
weak_fair tx.put
eventually tx.pc == done and q.len == 1
"#;
    std::fs::write(&spec_path, spec_text).expect("write queue spec");

    // Directly assert the generated liveness-support mutant replaces only the guard
    // and keeps the `enqueue q ev` effect clause intact (would fail if queue clauses
    // were omitted from `allowed_kws`).
    let schema = xiryu_decl_ir::schema::load_declarative_schema_from_source(
        schema_path.to_str().unwrap(),
        None,
        Some(&repo_root().join("xiryu-forge/declarative_templates")),
    )
    .expect("load queue schema");
    let gen = xiryu_forge_rs::decl_meta::mutants(&schema, spec_text, None, Some("queue_seq.dsl"))
        .expect("generate mutants");
    let liv_mut = gen
        .each
        .iter()
        .find(|m| m.category == "liveness_support" && m.label.contains("step put:"))
        .expect("missing step put liveness_support mutant");
    assert!(
        liv_mut.text.contains("step put: when false enqueue q ev"),
        "expected queue effect clause to be preserved in mutant text:\n{}",
        liv_mut.text
    );

    let out = run_xiryu(&[
        "meta",
        "--domain",
        schema_path.to_str().unwrap(),
        "--check-liveness-support",
        spec_path.to_str().unwrap(),
    ]);
    let so = stdout_str(&out);
    let se = stderr_str(&out);
    let _ = std::fs::remove_dir_all(&dir);
    assert!(
        matches!(out.status.code(), Some(0) | Some(1)),
        "queue liveness meta exit={:?}\nstdout={so}\nstderr={se}",
        out.status.code()
    );
    assert!(
        !so.contains("SPEC ERROR"),
        "queue liveness-support mutant must not fail with SPEC ERROR:\n{so}"
    );
    let liv_section = so
        .split("[meta] Liveness support:")
        .nth(1)
        .expect("missing [meta] Liveness support: section");
    assert!(
        liv_section.contains(
            "PASS (liveness-supporting -> VIOLATION): 'queue_seq.dsl:8: step put: when ready enqueue q ev  [disable transition]'"
        ),
        "expected queue step liveness-support mutant to disable guard while preserving enqueue clause:\n{so}"
    );
}

#[test]
fn meta_normalizes_multiline_step_macro_clauses() {
    let dir = temp_dir("meta_multiline_step_macro");
    let schema_path = dir.join("macro_multiline.toml");
    std::fs::write(
        &schema_path,
        r#"
[domain]
name = "macro_multiline"
default_mode = "ltl_complete"
allowed_modes = ["bmc", "ltl", "ltl_complete"]
default_steps = 4

[features]
state_machine = false
sequences = true

[steps.deploy_pair]
params = [
  { name = "a", type = "flag" },
  { name = "b", type = "flag" },
]
distinct_params = [["a", "b"]]
steps = [
  { suffix = "main", clauses = "when not {a}\n  set {a}" },
  { suffix = "audit", clauses = "when {a} and not {b} set {b}" },
]

[[examples]]
name = "ok"
expect = "VERIFIED"
spec = """
mode bmc
steps 3
var a
var b
init not a and not b
sequence deploy {
  apply roll: deploy_pair(a, b)
}
forbid b and not a
"""

[[examples]]
name = "reach_b"
expect = "VIOLATION"
spec = """
mode bmc
steps 3
var a
var b
init not a and not b
sequence deploy {
  apply roll: deploy_pair(a, b)
}
forbid b
"""
"#,
    )
    .expect("write multiline macro schema");

    let spec_path = dir.join("macro_multiline.dsl");
    std::fs::write(
        &spec_path,
        r#"
mode ltl_complete
steps 4
var a
var b
init not a and not b
sequence deploy {
  apply roll: deploy_pair(a, b)
}
action idle: deploy.pc == done => unchanged(a, b)
weak_fair deploy.roll_main
weak_fair deploy.roll_audit
eventually deploy.pc == done
"#,
    )
    .expect("write multiline macro spec");

    let out_weak = run_xiryu(&[
        "meta",
        "--domain",
        schema_path.to_str().unwrap(),
        spec_path.to_str().unwrap(),
    ]);
    let so_weak = stdout_str(&out_weak);
    let se_weak = stderr_str(&out_weak);
    assert!(
        matches!(out_weak.status.code(), Some(0) | Some(1)),
        "default weakening meta exit={:?}\nstdout={so_weak}\nstderr={se_weak}",
        out_weak.status.code()
    );
    assert!(
        !so_weak.contains("SPEC ERROR") && !so_weak.contains("INCONCLUSIVE"),
        "default weakening must not produce SPEC ERROR/INCONCLUSIVE mutants:\n{so_weak}"
    );
    assert!(
        !so_weak.contains("\\u{a}"),
        "default weakening label must normalize embedded newlines:\n{so_weak}"
    );
    for expected in [
        "step roll_main: when not a set a  [drop when]",
        "step roll_audit: when a and not b set b  [drop when]",
        "step roll_audit: when a and not b set b  [drop guard conjunct: a]",
        "step roll_audit: when a and not b set b  [drop guard conjunct: not b]",
    ] {
        assert!(
            so_weak.contains(expected),
            "default weakening missing `{expected}`:\n{so_weak}"
        );
    }

    let json_path = dir.join("macro_multiline_liveness.json");
    let out_liv = run_xiryu(&[
        "meta",
        "--domain",
        schema_path.to_str().unwrap(),
        "--check-liveness-support",
        "--json-out",
        json_path.to_str().unwrap(),
        spec_path.to_str().unwrap(),
    ]);
    let so_liv = stdout_str(&out_liv);
    let se_liv = stderr_str(&out_liv);
    assert!(
        matches!(out_liv.status.code(), Some(0) | Some(1)),
        "liveness-support meta exit={:?}\nstdout={so_liv}\nstderr={se_liv}",
        out_liv.status.code()
    );
    assert!(
        !so_liv.contains("SPEC ERROR") && !so_liv.contains("INCONCLUSIVE"),
        "liveness-support must not produce SPEC ERROR/INCONCLUSIVE mutants:\n{so_liv}"
    );
    assert!(
        !so_liv.contains("\\u{a}"),
        "liveness-support label must normalize embedded newlines:\n{so_liv}"
    );
    let liv_section = so_liv
        .split("[meta] Liveness support:")
        .nth(1)
        .expect("missing [meta] Liveness support: section");
    let liv_section = liv_section.split("[meta] Groups:").next().unwrap_or(liv_section);
    for expected in [
        "step roll_main: when not a set a  [disable transition]",
        "step roll_audit: when a and not b set b  [disable transition]",
    ] {
        assert!(
            liv_section.contains(expected),
            "liveness-support missing `{expected}`:\n{so_liv}"
        );
    }

    let report = std::fs::read_to_string(&json_path).expect("read liveness json report");
    let _ = std::fs::remove_dir_all(&dir);
    assert!(
        !report.contains("SPEC ERROR"),
        "liveness json report must not contain SPEC ERROR:\n{report}"
    );
    assert!(
        report.contains("\"group\":\"step_macro:deploy:roll\""),
        "liveness json report missing step_macro:deploy:roll group:\n{report}"
    );
    assert!(
        report.contains("step roll_main: when not a set a  [disable transition]")
            && report.contains("step roll_audit: when a and not b set b  [disable transition]"),
        "liveness json report missing normalized expanded leaf entries:\n{report}"
    );
}

#[test]
fn e2e_sequence_transition_limit_excludes_generated_stutter() {
    let dir = temp_dir("seq_limit_stutter");
    let schema_for = |max_transitions: usize| {
        format!(
            r#"
[domain]
name = "seq_lim_stutter"
extends = "cluster"
default_mode = "bmc"
allowed_modes = ["bmc"]
default_steps = 2

[features]
sequences = true
stutter = true

[limits]
max_sequences = 1
max_sequence_steps = 2
max_transitions = {max_transitions}
"#
        )
    };
    let spec_text = r#"
mode bmc
steps 2
var p
init not p
action x1: true => next.p
sequence s1 {
  step a: set p
  step b: set p
}
forbid false
"#;
    let schema_3 = dir.join("lim3.toml");
    let schema_2 = dir.join("lim2.toml");
    let spec_path = dir.join("spec.dsl");
    std::fs::write(&schema_3, schema_for(3)).expect("write lim3.toml");
    std::fs::write(&schema_2, schema_for(2)).expect("write lim2.toml");
    std::fs::write(&spec_path, spec_text).expect("write spec.dsl");

    // 1 normal action + 2 sequence steps = 3 (generated stutter must NOT count).
    let out_ok = run_xiryu(&[
        "check",
        "--domain",
        schema_3.to_str().unwrap(),
        "--json",
        spec_path.to_str().unwrap(),
    ]);
    let so_ok = stdout_str(&out_ok);
    let se_ok = stderr_str(&out_ok);
    assert_eq!(
        out_ok.status.code(),
        Some(0),
        "max_transitions=3: expected VERIFIED (exit 0)\nstdout={so_ok}\nstderr={se_ok}"
    );
    assert!(
        so_ok.contains("\"status\":\"VERIFIED\""),
        "max_transitions=3: expected VERIFIED in {so_ok}"
    );

    // With max_transitions=2, 1 normal action + 2 sequence steps = 3 > 2 must fail closed.
    let out_err = run_xiryu(&[
        "check",
        "--domain",
        schema_2.to_str().unwrap(),
        spec_path.to_str().unwrap(),
    ]);
    let so_err = stdout_str(&out_err);
    let se_err = stderr_str(&out_err);
    let _ = std::fs::remove_dir_all(&dir);
    assert_eq!(
        out_err.status.code(),
        Some(2),
        "max_transitions=2: expected exit 2\nstdout={so_err}\nstderr={se_err}"
    );
    assert!(
        se_err.contains("exceed limit (2)"),
        "max_transitions=2: expected `exceed limit (2)` in stderr\nstdout={so_err}\nstderr={se_err}"
    );
}

#[test]
fn e2e_sequence_trace_refine_metadata_matches_emitted_xry() {
    let dir = temp_dir("seq_trace_refine");
    let obs_path = dir.join("obs.toml");
    let trace_path = dir.join("trace.jsonl");
    std::fs::write(
        &obs_path,
        r#"schema = "xiryu-obs/v1"

[map]
prepared = "$.prepared"
committed = "$.committed"
heartbeat = "$.heartbeat"
"tx.pc" = "$.tx_pc"
"#,
    )
    .expect("write obs.toml");
    std::fs::write(
        &trace_path,
        concat!(
            r#"{"state": {"prepared": false, "committed": false, "heartbeat": false, "tx_pc": "at_prepare"}}"#,
            "\n",
            r#"{"action": "tx.prepare", "state": {"prepared": true, "committed": false, "heartbeat": false, "tx_pc": "at_commit"}}"#,
            "\n",
            r#"{"action": "tick", "state": {"prepared": true, "committed": false, "heartbeat": true, "tx_pc": "at_commit"}}"#,
            "\n",
            r#"{"action": "tx.commit", "state": {"prepared": true, "committed": true, "heartbeat": true, "tx_pc": "done"}}"#,
            "\n",
        ),
    )
    .expect("write trace.jsonl");

    let mut cmd = Command::new(xiryu_bin());
    cmd.args([
        "trace",
        "refine",
        "--domain",
        "examples/declarative/sequence_flow.toml",
        "--jsonl",
        "examples/declarative/sequence_safe.dsl",
        obs_path.to_str().unwrap(),
        trace_path.to_str().unwrap(),
    ]);
    cmd.current_dir(repo_root());
    cmd.env("XIRYU_FORGE", env!("CARGO_BIN_EXE_xiryu-forge"));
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
    let out = cmd.output().expect("spawn xiryu trace refine");
    let so = stdout_str(&out);
    let se = stderr_str(&out);
    let _ = std::fs::remove_dir_all(&dir);
    assert!(
        !se.contains("declarative variables/actions do not match the emitted")
            && !se.contains("declarative variables do not match the emitted")
            && !se.contains("declarative actions do not match the emitted"),
        "trace refine metadata mismatch:\nstdout={so}\nstderr={se}"
    );
    assert_eq!(
        out.status.code(),
        Some(0),
        "trace refine expected CONFORMS (exit 0), got {:?}\nstdout={so}\nstderr={se}",
        out.status.code()
    );
    assert!(
        so.contains("CONFORMS"),
        "trace refine expected CONFORMS in stdout:\nstdout={so}\nstderr={se}"
    );
}

#[test]
fn e2e_sequence_trace_check_accepts_sequence_pc_and_steps() {
    let dir = temp_dir("seq_trace_check");
    let trace_path = dir.join("trace.jsonl");
    std::fs::write(
        &trace_path,
        concat!(
            r#"{"state": {"prepared": false, "committed": false, "heartbeat": false, "tx.pc": "at_prepare"}}"#,
            "\n",
            r#"{"action": "tx.prepare", "state": {"prepared": true, "committed": false, "heartbeat": false, "tx.pc": "at_commit"}}"#,
            "\n",
            r#"{"action": "tick", "state": {"prepared": true, "committed": false, "heartbeat": true, "tx.pc": "at_commit"}}"#,
            "\n",
            r#"{"action": "tx.commit", "state": {"prepared": true, "committed": true, "heartbeat": true, "tx.pc": "done"}}"#,
            "\n",
        ),
    )
    .expect("write trace.jsonl");

    let out = run_xiryu(&[
        "trace",
        "check",
        "--domain",
        "examples/declarative/sequence_flow.toml",
        "--jsonl",
        "examples/declarative/sequence_safe.dsl",
        trace_path.to_str().unwrap(),
    ]);
    let so = stdout_str(&out);
    let se = stderr_str(&out);
    let _ = std::fs::remove_dir_all(&dir);
    assert!(
        !se.contains("declarative variables do not match")
            && !se.contains("declarative actions do not match"),
        "trace check metadata mismatch:\nstdout={so}\nstderr={se}"
    );
    assert_eq!(
        out.status.code(),
        Some(0),
        "trace check expected exit 0, got {:?}\nstdout={so}\nstderr={se}",
        out.status.code()
    );
    assert!(
        so.contains("CONFORMS"),
        "trace check expected CONFORMS in stdout:\nstdout={so}\nstderr={se}"
    );
}

#[test]
fn e2e_sequence_diff_json_preserves_sequence_pc_in_trace_states() {
    let schema = "examples/declarative/sequence_flow.toml";
    let dir = temp_dir("diff_seq_pc_states");
    let old_spec = dir.join("old.dsl");
    let new_spec = dir.join("new.dsl");
    std::fs::write(
        &old_spec,
        "mode bmc\nsteps 4\nvar prepared\nvar committed\nvar untouched\ninit not prepared and not committed and not untouched\nsequence tx {\n  step prepare: set prepared\n  step commit: set committed\n}\nforbid committed and not prepared\n",
    )
    .expect("write old.dsl");
    std::fs::write(
        &new_spec,
        "mode bmc\nsteps 4\nvar prepared\nvar committed\nvar untouched\ninit not prepared and not committed and not untouched\nsequence tx {\n  step prepare: set prepared\n  step commit: set untouched\n}\nforbid committed and not prepared\n",
    )
    .expect("write new.dsl");

    let out = run_xiryu(&[
        "diff",
        "--domain",
        schema,
        "--json",
        old_spec.to_str().unwrap(),
        new_spec.to_str().unwrap(),
    ]);
    let so = stdout_str(&out);
    let se = stderr_str(&out);
    let _ = std::fs::remove_dir_all(&dir);

    assert_eq!(
        out.status.code(),
        Some(1),
        "diff expected CHANGED (exit 1), got {:?}\nstdout={so}\nstderr={se}",
        out.status.code()
    );
    let doc = xiryu_forge_rs::json::parse_json(&so)
        .unwrap_or_else(|e| panic!("invalid diff JSON: {e}\nstdout={so}\nstderr={se}"));
    assert_eq!(
        doc.get("status").and_then(|v| v.as_str()),
        Some("CHANGED"),
        "expected CHANGED status:\n{so}"
    );

    for trace_key in ["old_trace", "new_trace"] {
        let trace = doc
            .get(trace_key)
            .and_then(|v| v.as_array())
            .unwrap_or_else(|| panic!("missing {trace_key} array:\n{so}"));
        assert!(
            trace.len() >= 3,
            "expected at least 3 trace entries in {trace_key}, got {}:\n{so}",
            trace.len()
        );
        let mut pcs = Vec::new();
        for (idx, entry) in trace.iter().enumerate() {
            let state = entry
                .get("state")
                .unwrap_or_else(|| panic!("{trace_key}[{idx}] missing state:\n{so}"));
            let pc = state
                .get("tx.pc")
                .and_then(|v| v.as_str())
                .unwrap_or_else(|| panic!("{trace_key}[{idx}].state missing tx.pc:\n{so}"));
            assert!(
                !pc.starts_with("ev_"),
                "{trace_key}[{idx}].state.tx.pc leaked encoded enum value `{pc}`:\n{so}"
            );
            assert!(
                matches!(pc, "at_prepare" | "at_commit" | "done"),
                "{trace_key}[{idx}].state.tx.pc unexpected value `{pc}`:\n{so}"
            );
            pcs.push(pc);
        }
        assert_eq!(
            pcs,
            vec!["at_prepare", "at_commit", "done"],
            "{trace_key} did not advance tx.pc as expected:\n{so}"
        );
    }
}

#[test]
fn e2e_sequence_lowering_error_returns_spec_error_without_panic() {
    let schema = "examples/declarative/sequence_flow.toml";
    let dir = temp_dir("seq_lowering_err");
    let spec = dir.join("bad_iff_next.dsl");
    std::fs::write(
        &spec,
        "mode bmc\nsteps 2\nvar p\ninit not p\nsequence tx {\n  step a: set p\n}\naction normal: true => (next.p <-> tx.pc == done)\nforbid false\n",
    )
    .expect("write bad_iff_next.dsl");
    let spec_str = spec.to_str().unwrap();

    let commands: &[(&str, &[&str])] = &[
        ("check", &["check", "--domain", schema, spec_str]),
        ("diff", &["diff", "--domain", schema, spec_str, spec_str]),
        (
            "capability",
            &[
                "capability",
                "--domain",
                schema,
                "--capability",
                "tx.a -> normal",
                spec_str,
            ],
        ),
        ("structure", &["structure", "--domain", schema, spec_str]),
    ];

    for (label, args) in commands {
        let out = run_xiryu(args);
        let so = stdout_str(&out);
        let se = stderr_str(&out);
        assert_eq!(
            out.status.code(),
            Some(2),
            "{label}: expected exit 2, got {:?}\nstdout={so}\nstderr={se}",
            out.status.code()
        );
        let combined = format!("{so}\n{se}");
        assert!(
            !combined.contains("internal error"),
            "{label}: unexpected internal error:\n{combined}"
        );
        assert!(
            !combined.contains("panicked"),
            "{label}: unexpected panic:\n{combined}"
        );
        assert!(
            !combined.contains("validated DeclarativeSpec sequence lowering failed"),
            "{label}: unexpected emit_xry panic message:\n{combined}"
        );
        assert!(
            se.contains("[xiryu] SPEC ERROR:") || combined.contains("SPEC ERROR"),
            "{label}: expected spec error output, got stdout={so}\nstderr={se}"
        );
    }

    let _ = std::fs::remove_dir_all(&dir);
}

#[test]
fn e2e_sequence_diff_json_affected_vars_includes_sequence_pc() {
    let schema = "examples/declarative/sequence_flow.toml";
    let old_rel = "examples/declarative/sequence_safe.dsl";
    let old_src = std::fs::read_to_string(repo_root().join(old_rel)).expect("read sequence_safe.dsl");
    assert!(
        old_src.contains("when prepared"),
        "sequence_safe.dsl no longer contains `when prepared`:\n{old_src}"
    );
    let new_src = old_src.replacen("when prepared", "when heartbeat", 1);
    let dir = temp_dir("diff_seq_aff_pc");
    let new_spec = dir.join("new.dsl");
    std::fs::write(&new_spec, new_src).expect("write new.dsl");

    let out = run_xiryu(&[
        "diff",
        "--domain",
        schema,
        "--json",
        old_rel,
        new_spec.to_str().unwrap(),
    ]);
    let so = stdout_str(&out);
    let se = stderr_str(&out);
    let _ = std::fs::remove_dir_all(&dir);

    assert_eq!(
        out.status.code(),
        Some(1),
        "diff expected REMOVED (exit 1), got {:?}\nstdout={so}\nstderr={se}",
        out.status.code()
    );
    let doc = xiryu_forge_rs::json::parse_json(&so)
        .unwrap_or_else(|e| panic!("invalid diff JSON: {e}\nstdout={so}\nstderr={se}"));
    assert_eq!(
        doc.get("status").and_then(|v| v.as_str()),
        Some("REMOVED"),
        "expected REMOVED status:\n{so}"
    );

    let affected_actions: Vec<&str> = doc
        .get("affected_actions")
        .and_then(|v| v.as_array())
        .unwrap_or_else(|| panic!("missing affected_actions array:\n{so}"))
        .iter()
        .filter_map(|v| v.as_str())
        .collect();
    assert!(
        affected_actions.contains(&"tx.commit"),
        "expected tx.commit in affected_actions, got {affected_actions:?}:\n{so}"
    );

    let affected_vars: Vec<&str> = doc
        .get("affected_vars")
        .and_then(|v| v.as_array())
        .unwrap_or_else(|| panic!("missing affected_vars array:\n{so}"))
        .iter()
        .filter_map(|v| v.as_str())
        .collect();
    assert!(
        affected_vars.contains(&"committed"),
        "expected committed in affected_vars, got {affected_vars:?}:\n{so}"
    );
    assert!(
        affected_vars.contains(&"tx.pc"),
        "expected tx.pc in affected_vars, got {affected_vars:?}:\n{so}"
    );
}

#[test]
fn e2e_sequence_meta_preceding_allow_redundant_waiver() {
    let schema = "examples/declarative/sequence_flow.toml";
    let base_src =
        std::fs::read_to_string(repo_root().join("examples/declarative/sequence_safe.dsl"))
            .expect("read sequence_safe.dsl");
    let target = "  step commit: when prepared set committed";
    assert!(
        base_src.contains(target),
        "sequence_safe.dsl no longer contains `{target}`:\n{base_src}"
    );

    let dir = temp_dir("meta_seq_preceding_waiver");
    let inline_path = dir.join("inline.dsl");
    let preceding_path = dir.join("preceding.dsl");
    let separated_path = dir.join("separated.dsl");

    std::fs::write(
        &inline_path,
        base_src.replacen(
            target,
            "  step commit: when prepared set committed  # meta:allow-redundant:all",
            1,
        ),
    )
    .expect("write inline.dsl");
    std::fs::write(
        &preceding_path,
        base_src.replacen(
            target,
            "  # meta:allow-redundant:all\n  step commit: when prepared set committed",
            1,
        ),
    )
    .expect("write preceding.dsl");
    std::fs::write(
        &separated_path,
        base_src.replacen(
            target,
            "  # meta:allow-redundant:all\n\n  step commit: when prepared set committed",
            1,
        ),
    )
    .expect("write separated.dsl");

    let out_inline = run_xiryu(&["meta", "--domain", schema, inline_path.to_str().unwrap()]);
    let out_prec = run_xiryu(&[
        "meta",
        "--domain",
        schema,
        preceding_path.to_str().unwrap(),
    ]);
    let out_sep = run_xiryu(&[
        "meta",
        "--domain",
        schema,
        separated_path.to_str().unwrap(),
    ]);
    let _ = std::fs::remove_dir_all(&dir);

    let so_inline = stdout_str(&out_inline);
    let se_inline = stderr_str(&out_inline);
    assert_eq!(
        out_inline.status.code(),
        Some(0),
        "inline waiver failed:\nstdout={so_inline}\nstderr={se_inline}"
    );
    assert!(
        so_inline.contains("REDUNDANT (allowed)"),
        "inline waiver missing REDUNDANT (allowed):\n{so_inline}"
    );

    let so_prec = stdout_str(&out_prec);
    let se_prec = stderr_str(&out_prec);
    assert_eq!(
        out_prec.status.code(),
        Some(0),
        "preceding waiver failed:\nstdout={so_prec}\nstderr={se_prec}"
    );
    assert!(
        so_prec.contains("REDUNDANT (allowed)"),
        "preceding waiver missing REDUNDANT (allowed):\n{so_prec}"
    );

    let so_sep = stdout_str(&out_sep);
    let se_sep = stderr_str(&out_sep);
    assert_eq!(
        out_sep.status.code(),
        Some(1),
        "blank-line-separated waiver should not apply:\nstdout={so_sep}\nstderr={se_sep}"
    );
    assert!(
        so_sep.contains("WARN (survived"),
        "blank-line-separated waiver missing WARN (survived):\n{so_sep}"
    );
}

#[test]
fn e2e_sequence_refine_violation_uses_step_action_label() {
    let schema = "examples/declarative/sequence_flow.toml";
    let after_src =
        std::fs::read_to_string(repo_root().join("examples/declarative/sequence_after.dsl"))
            .expect("read sequence_after.dsl");
    assert!(
        after_src.contains("set prepared"),
        "sequence_after.dsl missing `set prepared`:\n{after_src}"
    );

    let dir = temp_dir("refine_step_label");
    let broken_after = dir.join("sequence_after_broken.dsl");
    std::fs::write(
        &broken_after,
        after_src.replacen("set prepared", "clear prepared", 1),
    )
    .expect("write broken sequence_after.dsl");

    let out = run_xiryu(&[
        "refine",
        "--domain",
        schema,
        broken_after.to_str().unwrap(),
        "examples/declarative/sequence_before.dsl",
        "examples/declarative/sequence_step_insert_map.txt",
    ]);
    let _ = std::fs::remove_dir_all(&dir);

    let so = stdout_str(&out);
    let se = stderr_str(&out);
    assert_eq!(
        out.status.code(),
        Some(1),
        "expected refine violation exit 1\nstdout={so}\nstderr={se}"
    );
    assert!(
        so.contains("REFINEMENT VIOLATION"),
        "missing REFINEMENT VIOLATION:\n{so}"
    );
    assert!(
        so.contains("tx.prepare"),
        "expected human-readable step action label tx.prepare:\n{so}"
    );
    assert!(
        !so.contains("sq_2_tx__prepare"),
        "raw internal sequence action name leaked:\n{so}"
    );
}

#[test]
fn e2e_sequence_user_var_named_like_generated_pc_xry_name() {
    let dir = temp_dir("user_var_pc_xry_name");
    let spec = dir.join("user_var_seq_2_tx_pc.dsl");
    std::fs::write(
        &spec,
        r#"
mode bmc
steps 4
var prepared
var seq_2_tx_pc
init not prepared and not seq_2_tx_pc
sequence tx {
  step prepare: set prepared
}
action tick: when not seq_2_tx_pc set seq_2_tx_pc
forbid tx.pc == done and not prepared
"#,
    )
    .expect("write spec");

    let out = run_xiryu(&["check", "--domain", "cluster", "--json", spec.to_str().unwrap()]);
    let _ = std::fs::remove_dir_all(&dir);

    let so = stdout_str(&out);
    let se = stderr_str(&out);
    assert_eq!(
        out.status.code(),
        Some(0),
        "expected VERIFIED exit 0\nstdout={so}\nstderr={se}"
    );
    assert!(
        so.contains("\"status\":\"VERIFIED\""),
        "expected VERIFIED in json output:\n{so}"
    );
    assert!(
        so.contains("\"assurance\":\"declarative+tv+explore\""),
        "expected declarative+tv+explore in json output:\n{so}"
    );
}

#[test]
fn sequence_pc_conditions_work_in_capability_structure_and_ambiguity() {
    let schema = "examples/declarative/sequence_flow.toml";
    let spec = "examples/declarative/sequence_safe.dsl";

    let cap = run_xiryu(&[
        "capability",
        "--domain",
        schema,
        "--must-enable",
        "tx.commit when tx.pc == at_commit",
        spec,
    ]);
    let cap_so = stdout_str(&cap);
    let cap_se = stderr_str(&cap);
    assert!(
        !cap_se.contains("no entry found for key"),
        "capability failed with missing key:\nstdout={cap_so}\nstderr={cap_se}"
    );
    assert_eq!(
        cap.status.code(),
        Some(0),
        "capability expected SATISFIED (exit 0), got {:?}\nstdout={cap_so}\nstderr={cap_se}",
        cap.status.code()
    );
    assert!(
        cap_so.contains("SATISFIED"),
        "capability expected SATISFIED in stdout:\nstdout={cap_so}\nstderr={cap_se}"
    );

    let st = run_xiryu(&[
        "structure",
        "--domain",
        schema,
        "--checks",
        "coverage",
        "--terminal",
        "tx.pc == done",
        spec,
    ]);
    let st_so = stdout_str(&st);
    let st_se = stderr_str(&st);
    assert!(
        !st_se.contains("no entry found for key"),
        "structure failed with missing key:\nstdout={st_so}\nstderr={st_se}"
    );
    assert_eq!(
        st.status.code(),
        Some(0),
        "structure expected exit 0, got {:?}\nstdout={st_so}\nstderr={st_se}",
        st.status.code()
    );

    let amb = run_xiryu(&[
        "ambiguity",
        "--domain",
        schema,
        "--input-actions",
        "tick",
        "--internal-actions",
        "tx.prepare",
        "--internal-actions",
        "tx.commit",
        "--observe",
        "committed",
        "--compare-when",
        "tx.pc == done",
        "--depth",
        "1",
        spec,
    ]);
    let amb_so = stdout_str(&amb);
    let amb_se = stderr_str(&amb);
    assert!(
        !amb_se.contains("no entry found for key"),
        "ambiguity failed with missing key:\nstdout={amb_so}\nstderr={amb_se}"
    );
    assert_eq!(
        amb.status.code(),
        Some(0),
        "ambiguity expected exit 0, got {:?}\nstdout={amb_so}\nstderr={amb_se}",
        amb.status.code()
    );
}
