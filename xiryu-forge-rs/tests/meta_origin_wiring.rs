//! End-to-end integration tests for Issue #421 Phase C host wiring:
//! - Fail-closed `ANNOTATION ERROR` (exit 2) for invalid `x.meta.role`, `x.meta.group`,
//!   `x.frontend.origin`, and duplicate reserved keys in both `check` and `meta`.
//! - `[Q2]`/`[Q3]` punctuation tokens (`._:/-`) accepted unquoted by `annotations.rs`.
//! - Default `xiryu meta --domain` filtering of `synthetic` targets across weakening,
//!   property-strengthening, and liveness-support categories, plus `--include-synthetic`.
//! - Grouping by `x.meta.group` with worst-outcome rollup and `#: src:` surfacing.
//! - Tier 1 `Assurance` / `unmodeled` / `external_frontend` disclosure on `check` and `meta`
//!   without flipping `kernel_certified`.
//! - `[Q9]` preserving `frontend_origins` even when every mutable target is `synthetic`.
//! - Zero impact on handwritten `.dsl` specs (`order_safe.dsl`).

use std::path::{Path, PathBuf};
use std::process::{Command, Output};
use std::sync::atomic::{AtomicUsize, Ordering};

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
    let kernel_path = repo_root().join("xiryu-kernel/target/release/xiryu-kernel");
    if std::env::var_os("XIRYU_KERNEL").is_none() && kernel_path.exists() {
        cmd.env("XIRYU_KERNEL", kernel_path);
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

#[test]
fn include_synthetic_requires_domain() {
    let tmp = TempDir::new("xiryu-421-nodom");
    let spec = tmp.write(
        "s.xry",
        "mode bmc\nsteps 0\nvar a\ninit a\nforbid not a\n",
    );
    let out = run_xiryu(&["meta", "--include-synthetic", spec.to_str().unwrap()]);
    assert_eq!(code(&out), 2, "stderr={}", stderr_str(&out));
    assert!(
        stderr_str(&out).contains("--include-synthetic require --domain"),
        "stderr={}",
        stderr_str(&out)
    );
}

#[test]
fn invalid_origin_and_meta_annotations_fail_closed_with_exit_2() {
    let tmp = TempDir::new("xiryu-421-invalid");
    let schema = repo_root().join("examples/declarative/order_flow.toml");

    let cases = [
        ("#: x.meta.role: Synthetic\n", "invalid `x.meta.role`"),
        ("#: x.meta.role: helper\n", "invalid `x.meta.role`"),
        ("#: x.meta.group: .leading_dot\n", "invalid `x.meta.group`"),
        ("#: x.meta.group: \"has space\"\n", "invalid `x.meta.group`"),
        ("#: x.frontend.origin: -bad\n", "invalid `x.frontend.origin`"),
        (
            "#: x.meta.role: user\n#: x.meta.role: synthetic\n",
            "duplicate extension key",
        ),
    ];

    for (idx, (ann, needle)) in cases.iter().enumerate() {
        let body = format!(
            "mode bmc\nhorizon 2\nstates s0, s1\ninitial s0\nroles r\nflags ok\n{ann}transition go: s0 -> s1 by r set ok\nforbid_state s1 when not ok\n"
        );
        let spec = tmp.write(&format!("bad_{idx}.dsl"), &body);

        let chk = run_xiryu(&[
            "check",
            "--domain",
            schema.to_str().unwrap(),
            spec.to_str().unwrap(),
        ]);
        assert_eq!(code(&chk), 2, "case {idx} check stderr={}", stderr_str(&chk));
        assert!(
            stderr_str(&chk).contains("ANNOTATION ERROR") && stderr_str(&chk).contains(needle),
            "case {idx} check stderr={}",
            stderr_str(&chk)
        );

        let meta = run_xiryu(&[
            "meta",
            "--domain",
            schema.to_str().unwrap(),
            spec.to_str().unwrap(),
        ]);
        assert_eq!(code(&meta), 2, "case {idx} meta stderr={}", stderr_str(&meta));
        assert!(
            stderr_str(&meta).contains("ANNOTATION ERROR") && stderr_str(&meta).contains(needle),
            "case {idx} meta stderr={}",
            stderr_str(&meta)
        );
    }
}

#[test]
fn annotations_accept_all_punctuation_tokens_unquoted() {
    let tmp = TempDir::new("xiryu-421-punct");
    let schema = repo_root().join("examples/declarative/order_flow.toml");
    let body = r#"mode bmc
horizon 2
states s0, s1
initial s0
roles r
flags ok
#: x.meta.role: user
#: x.meta.group: api.v1/orders:create-01_a
#: x.frontend.origin: gen.v2/openapi:3.1-beta_0
#: src: spec/orders.yaml:14:2
transition go: s0 -> s1 by r set ok
forbid_state s1 when not ok
"#;
    let spec = tmp.write("punct.dsl", body);
    let out = run_xiryu(&[
        "check",
        "--json",
        "--evidence",
        "--domain",
        schema.to_str().unwrap(),
        spec.to_str().unwrap(),
    ]);
    assert_eq!(code(&out), 0, "stderr={}", stderr_str(&out));
    let j = parse_json(&stdout_str(&out)).expect("valid json");
    let res0 = &j.get("results").and_then(Json::as_array).unwrap()[0];
    let origins = res0.get("frontend_origins").and_then(Json::as_array).unwrap();
    assert_eq!(origins, &[Json::Str("gen.v2/openapi:3.1-beta_0".into())]);
    let ev = res0.get("evidence").unwrap();
    assert_eq!(ev.get("kernel_certified"), Some(&Json::Bool(true)));
    let ext = ev.get("external_frontend").unwrap();
    assert_eq!(ext.get("present"), Some(&Json::Bool(true)));
    assert_eq!(ext.get("translation_validated"), Some(&Json::Bool(false)));
    assert_eq!(
        ext.get("assumption"),
        Some(&Json::Str("external_frontend_lowering_unproved".into()))
    );
}

#[test]
fn example_generated_meta_origin_check_meta_and_diff() {
    let root = repo_root();
    let schema = root.join("examples/declarative/order_flow.toml");
    let example = root.join("examples/declarative/generated_meta_origin.dsl");
    let tmp = TempDir::new("xiryu-421-example");

    // 1. Text check discloses Tier 1 trusted boundary in Assurance and Scope/unmodeled.
    let chk_txt = run_xiryu(&[
        "check",
        "--domain",
        schema.to_str().unwrap(),
        example.to_str().unwrap(),
    ]);
    assert_eq!(code(&chk_txt), 0, "stderr={}", stderr_str(&chk_txt));
    let chk_stdout = stdout_str(&chk_txt);
    assert!(
        chk_stdout.contains("[xiryu] Assurance:")
            && chk_stdout.contains("external frontend origin: openapi-gen/3.1")
            && chk_stdout.contains("NOT independently translation-validated"),
        "stdout={chk_stdout}"
    );
    assert!(
        chk_stdout.contains("unmodeled:")
            && chk_stdout.contains("front-end lowering from openapi-gen/3.1 to .dsl is NOT independently translation-validated"),
        "stdout={chk_stdout}"
    );

    // 2. JSON + evidence check preserves kernel_certified while adding external_frontend.
    let chk_json = run_xiryu(&[
        "check",
        "--json",
        "--evidence",
        "--domain",
        schema.to_str().unwrap(),
        example.to_str().unwrap(),
    ]);
    assert_eq!(code(&chk_json), 0, "stderr={}", stderr_str(&chk_json));
    let parsed = parse_json(&stdout_str(&chk_json)).expect("valid json");
    let r0 = &parsed.get("results").and_then(Json::as_array).unwrap()[0];
    assert_eq!(r0.get("status"), Some(&Json::Str("VERIFIED".into())));
    assert_eq!(
        r0.get("frontend_origins").and_then(Json::as_array),
        Some([Json::Str("openapi-gen/3.1".into())].as_slice())
    );
    let ev = r0.get("evidence").unwrap();
    assert_eq!(ev.get("kernel_certified"), Some(&Json::Bool(true)));
    let assumptions = ev.get("assumptions").and_then(Json::as_array).unwrap();
    assert_eq!(
        assumptions
            .iter()
            .filter(|a| a.as_str() == Some("external_frontend_lowering_unproved"))
            .count(),
        1
    );

    // 3. Default meta filters synthetic `settle` guard (exit 0) and groups `pay` with src.
    let def_json_path = tmp.0.join("meta_def.json");
    let meta_def = run_xiryu(&[
        "meta",
        "--domain",
        schema.to_str().unwrap(),
        "--json-out",
        def_json_path.to_str().unwrap(),
        example.to_str().unwrap(),
    ]);
    assert_eq!(code(&meta_def), 0, "stdout={} stderr={}", stdout_str(&meta_def), stderr_str(&meta_def));
    let def_out = stdout_str(&meta_def);
    assert!(
        def_out.contains("Filtered out 1 synthetic target(s)"),
        "stdout={def_out}"
    );
    assert!(
        def_out.contains("group route/orders:pay: outcome=passed members=1")
            && def_out.contains("[src: api/orders.yaml:28]"),
        "stdout={def_out}"
    );
    let def_j = parse_json(&std::fs::read_to_string(&def_json_path).unwrap()).unwrap();
    assert_eq!(def_j.get("excluded_synthetic_count"), Some(&Json::Int(1)));
    assert_eq!(def_j.get("include_synthetic"), Some(&Json::Bool(false)));
    assert_eq!(
        def_j.get("weakening_mutants").and_then(Json::as_array).unwrap().len(),
        1
    );
    assert_eq!(
        def_j.get("groups").and_then(Json::as_array).unwrap().len(),
        1
    );

    // 4. --include-synthetic restores `settle` (redundant -> SURVIVED, exit 1).
    let inc_json_path = tmp.0.join("meta_inc.json");
    let meta_inc = run_xiryu(&[
        "meta",
        "--domain",
        schema.to_str().unwrap(),
        "--include-synthetic",
        "--json-out",
        inc_json_path.to_str().unwrap(),
        example.to_str().unwrap(),
    ]);
    assert_eq!(code(&meta_inc), 1, "stdout={} stderr={}", stdout_str(&meta_inc), stderr_str(&meta_inc));
    let inc_j = parse_json(&std::fs::read_to_string(&inc_json_path).unwrap()).unwrap();
    assert_eq!(inc_j.get("excluded_synthetic_count"), Some(&Json::Int(0)));
    assert_eq!(inc_j.get("include_synthetic"), Some(&Json::Bool(true)));
    assert_eq!(
        inc_j.get("weakening_mutants").and_then(Json::as_array).unwrap().len(),
        2
    );
    let groups = inc_j.get("groups").and_then(Json::as_array).unwrap();
    assert_eq!(groups.len(), 2);
    assert_eq!(groups[1].get("group_id"), Some(&Json::Str("gen/scaffolding:settle".into())));
    assert_eq!(groups[1].get("rollup_outcome"), Some(&Json::Str("failed".into())));

    // 5. Self-diff (text and --json) runs cleanly and discloses Tier 1 external frontend origin.
    let diff = run_xiryu(&[
        "diff",
        "--domain",
        schema.to_str().unwrap(),
        example.to_str().unwrap(),
        example.to_str().unwrap(),
    ]);
    assert_eq!(code(&diff), 0, "stderr={}", stderr_str(&diff));
    let diff_out = stdout_str(&diff);
    assert!(diff_out.contains("[xiryu] Result: MATCH"), "stdout={diff_out}");
    assert!(
        diff_out.contains("[xiryu] Assurance:")
            && diff_out.contains("external frontend origin: openapi-gen/3.1")
            && diff_out.contains("NOT independently translation-validated"),
        "stdout={diff_out}"
    );
    assert!(
        diff_out.contains("[xiryu] Scope:")
            && diff_out.contains("unmodeled:")
            && diff_out.contains("openapi-gen/3.1"),
        "stdout={diff_out}"
    );

    let diff_json = run_xiryu(&[
        "diff",
        "--json",
        "--domain",
        schema.to_str().unwrap(),
        example.to_str().unwrap(),
        example.to_str().unwrap(),
    ]);
    assert_eq!(code(&diff_json), 0, "stderr={}", stderr_str(&diff_json));
    let dj = parse_json(&stdout_str(&diff_json)).expect("valid diff json");
    assert_eq!(dj.get("status"), Some(&Json::Str("MATCH".into())));
    assert_eq!(
        dj.get("frontend_origins").and_then(Json::as_array),
        Some([Json::Str("openapi-gen/3.1".into())].as_slice())
    );
    assert!(
        dj.get("unmodeled")
            .and_then(Json::as_str)
            .is_some_and(|s| s.contains("openapi-gen/3.1") && s.contains("NOT independently translation-validated")),
        "diff json={}",
        stdout_str(&diff_json)
    );

    // 6. Self-refinement discloses Tier 1 external frontend origin.
    let id_map = tmp.write(
        "id_map.txt",
        "state := case (state == created) -> created | (state == reserved) -> reserved | (state == paid) -> paid | (state == settled) -> settled\ninventory_ok := inventory_ok\nattempts := attempts\n",
    );
    let refine = run_xiryu(&[
        "refine",
        "--domain",
        schema.to_str().unwrap(),
        example.to_str().unwrap(),
        example.to_str().unwrap(),
        id_map.to_str().unwrap(),
    ]);
    assert_eq!(
        code(&refine),
        0,
        "stdout={} stderr={}",
        stdout_str(&refine),
        stderr_str(&refine)
    );
    let refine_out = stdout_str(&refine);
    assert!(refine_out.contains("REFINES"), "stdout={refine_out}");
    assert!(
        refine_out.contains("[xiryu] Assurance:")
            && refine_out.contains("openapi-gen/3.1")
            && refine_out.contains("NOT independently translation-validated"),
        "stdout={refine_out}"
    );
    assert!(
        refine_out.contains("[xiryu] Scope:")
            && refine_out.contains("unmodeled:")
            && refine_out.contains("openapi-gen/3.1"),
        "stdout={refine_out}"
    );

    // 7. Structure audit spot-check discloses Tier 1 external frontend origin.
    let st = run_xiryu(&[
        "structure",
        "--domain",
        schema.to_str().unwrap(),
        example.to_str().unwrap(),
    ]);
    let st_out = stdout_str(&st);
    assert!(
        matches!(code(&st), 0 | 1),
        "stdout={st_out} stderr={}",
        stderr_str(&st)
    );
    assert!(
        st_out.contains("[xiryu] Assurance:")
            && st_out.contains("openapi-gen/3.1")
            && st_out.contains("NOT independently translation-validated"),
        "stdout={st_out}"
    );
    assert!(
        st_out.contains("[xiryu] Scope:")
            && st_out.contains("unmodeled:")
            && st_out.contains("openapi-gen/3.1"),
        "stdout={st_out}"
    );
}

#[test]
fn all_synthetic_spec_preserves_frontend_origins_q9() {
    let tmp = TempDir::new("xiryu-421-q9");
    let schema = repo_root().join("examples/declarative/order_flow.toml");
    let body = r#"mode bmc
horizon 3
states s0, s1
initial s0
roles r
flags ok
#: x.frontend.origin: synth-gen/1.0
#: x.meta.role: synthetic
transition go: s0 -> s1 by r when ok
#: x.frontend.origin: synth-gen/1.0
#: x.meta.role: synthetic
forbid_state s1 when not ok
"#;
    let spec = tmp.write("all_synth.dsl", body);
    let json_path = tmp.0.join("all_synth_meta.json");
    let meta = run_xiryu(&[
        "meta",
        "--domain",
        schema.to_str().unwrap(),
        "--json-out",
        json_path.to_str().unwrap(),
        spec.to_str().unwrap(),
    ]);
    assert_eq!(code(&meta), 1, "stdout={} stderr={}", stdout_str(&meta), stderr_str(&meta));
    let out = stdout_str(&meta);
    assert!(out.contains("Filtered out 1 synthetic target(s)"), "stdout={out}");
    assert!(
        out.contains("external frontend origin: synth-gen/1.0"),
        "stdout={out}"
    );
    let j = parse_json(&std::fs::read_to_string(&json_path).unwrap()).unwrap();
    assert_eq!(j.get("excluded_synthetic_count"), Some(&Json::Int(1)));
    assert_eq!(
        j.get("frontend_origins").and_then(Json::as_array),
        Some([Json::Str("synth-gen/1.0".into())].as_slice())
    );
    let ext = j.get("external_frontend").unwrap();
    assert_eq!(ext.get("present"), Some(&Json::Bool(true)));
    assert_eq!(ext.get("translation_validated"), Some(&Json::Bool(false)));
    assert!(j
        .get("assumptions")
        .and_then(Json::as_array)
        .unwrap()
        .iter()
        .any(|a| a.as_str() == Some("external_frontend_lowering_unproved")));
}

#[test]
fn handwritten_spec_has_zero_origin_overhead() {
    let root = repo_root();
    let schema = root.join("examples/declarative/order_flow.toml");
    let spec = root.join("examples/declarative/order_safe.dsl");
    let tmp = TempDir::new("xiryu-421-handwritten");

    let chk = run_xiryu(&[
        "check",
        "--json",
        "--evidence",
        "--domain",
        schema.to_str().unwrap(),
        spec.to_str().unwrap(),
    ]);
    assert_eq!(code(&chk), 0, "stderr={}", stderr_str(&chk));
    let j = parse_json(&stdout_str(&chk)).unwrap();
    let r0 = &j.get("results").and_then(Json::as_array).unwrap()[0];
    assert!(r0.get("frontend_origins").is_none());
    let ev = r0.get("evidence").unwrap();
    assert!(ev.get("external_frontend").is_none());
    assert!(!ev
        .get("assumptions")
        .and_then(Json::as_array)
        .unwrap()
        .iter()
        .any(|a| a.as_str() == Some("external_frontend_lowering_unproved")));

    let mpath = tmp.0.join("meta_hw.json");
    let meta = run_xiryu(&[
        "meta",
        "--domain",
        schema.to_str().unwrap(),
        "--json-out",
        mpath.to_str().unwrap(),
        spec.to_str().unwrap(),
    ]);
    assert!(matches!(code(&meta), 0 | 1), "stderr={}", stderr_str(&meta));
    let mj = parse_json(&std::fs::read_to_string(&mpath).unwrap()).unwrap();
    assert!(mj.get("frontend_origins").is_none());
    assert!(mj.get("external_frontend").is_none());
    assert!(mj.get("groups").is_none());
    assert!(mj.get("excluded_synthetic_count").is_none());
}

#[test]
fn synthetic_filtering_covers_property_strengthening_and_liveness_support() {
    let tmp = TempDir::new("xiryu-421-cats");
    let schema = repo_root().join("examples/declarative/order_flow.toml");
    let body = r#"mode ltl_complete
horizon 1
states s0, s1
initial s0
roles r
flags ok

#: x.meta.role: user
transition start: s0 -> s1 by r set ok

#: x.meta.role: synthetic
transition loop_s1: s1 -> s1 by r

weak_fair start
#: x.meta.role: synthetic
must_settle s0 -> s1
"#;
    let spec = tmp.write("cats.dsl", body);
    let def_path = tmp.0.join("cats_def.json");
    let inc_path = tmp.0.join("cats_inc.json");

    let meta_def = run_xiryu(&[
        "meta",
        "--domain",
        schema.to_str().unwrap(),
        "--check-properties",
        "--check-liveness-support",
        "--auto-steps",
        "6",
        "--json-out",
        def_path.to_str().unwrap(),
        spec.to_str().unwrap(),
    ]);
    assert_eq!(code(&meta_def), 1, "stdout={} stderr={}", stdout_str(&meta_def), stderr_str(&meta_def));
    let def_j = parse_json(&std::fs::read_to_string(&def_path).unwrap()).unwrap();
    let def_excl = def_j.get("excluded_synthetic_count").and_then(Json::as_i64).unwrap();
    assert_eq!(def_excl, 2, "expected synthetic ae + liveness targets excluded, got {def_excl}");
    assert_eq!(
        def_j.get("property_strengthening").and_then(Json::as_array).unwrap().len(),
        0
    );
    let def_liv = def_j.get("liveness_support").and_then(Json::as_array).unwrap();
    assert_eq!(def_liv.len(), 1);
    assert!(
        def_liv[0]
            .get("label")
            .and_then(Json::as_str)
            .unwrap()
            .contains("transition start:"),
        "def_liv={def_liv:?}"
    );

    let meta_inc = run_xiryu(&[
        "meta",
        "--domain",
        schema.to_str().unwrap(),
        "--check-properties",
        "--check-liveness-support",
        "--include-synthetic",
        "--auto-steps",
        "6",
        "--json-out",
        inc_path.to_str().unwrap(),
        spec.to_str().unwrap(),
    ]);
    assert_eq!(code(&meta_inc), 1, "stdout={} stderr={}", stdout_str(&meta_inc), stderr_str(&meta_inc));
    let inc_j = parse_json(&std::fs::read_to_string(&inc_path).unwrap()).unwrap();
    assert_eq!(inc_j.get("excluded_synthetic_count"), Some(&Json::Int(0)));
    assert_eq!(
        inc_j.get("property_strengthening").and_then(Json::as_array).unwrap().len(),
        1
    );
    assert_eq!(
        inc_j.get("liveness_support").and_then(Json::as_array).unwrap().len(),
        2
    );
}

#[test]
fn refine_mixed_tier2_and_tier1_fails_closed_with_tier_conflict() {
    let root = repo_root();
    let sqlm = root.join("examples/db/expand_contract_safe.sqlm");
    let dsl_schema = root.join("examples/declarative/order_flow.toml");
    let dsl = root.join("examples/declarative/generated_meta_origin.dsl");
    let tmp = TempDir::new("xiryu-r38-refine-conflict");
    let dummy_map = tmp.write("dummy.map", "");

    for args in [
        [
            "refine",
            "--design-domain",
            "sql_migration",
            "--req-domain",
            dsl_schema.to_str().unwrap(),
            sqlm.to_str().unwrap(),
            dsl.to_str().unwrap(),
            dummy_map.to_str().unwrap(),
        ],
        [
            "refine",
            "--design-domain",
            dsl_schema.to_str().unwrap(),
            "--req-domain",
            "sql_migration",
            dsl.to_str().unwrap(),
            sqlm.to_str().unwrap(),
            dummy_map.to_str().unwrap(),
        ],
    ] {
        let out = run_xiryu(&args);
        assert_eq!(
            code(&out),
            2,
            "stdout={} stderr={}",
            stdout_str(&out),
            stderr_str(&out)
        );
        let err = stderr_str(&out);
        assert!(
            err.contains("TIER CONFLICT")
                && err.contains("sql_migration")
                && err.contains("openapi-gen/3.1"),
            "stderr={err}"
        );
    }
}

#[test]
fn ambiguity_json_preserves_tier1_frontend_origins_and_disclosure() {
    let root = repo_root();
    let schema = root.join("examples/declarative/order_flow.toml");
    let example = root.join("examples/declarative/generated_meta_origin.dsl");

    let amb_json = run_xiryu(&[
        "ambiguity",
        "--domain",
        schema.to_str().unwrap(),
        "--input-actions",
        "pay,settle",
        "--internal-actions",
        "reserve,backorder",
        "--observe",
        "state,inventory_ok",
        "--json",
        example.to_str().unwrap(),
    ]);
    assert!(
        matches!(code(&amb_json), 0 | 1),
        "stdout={} stderr={}",
        stdout_str(&amb_json),
        stderr_str(&amb_json)
    );
    let aj = parse_json(&stdout_str(&amb_json)).expect("valid ambiguity json");
    assert_eq!(aj.get("schema"), Some(&Json::Str("xiryu-ambiguity/v1".into())));
    assert_eq!(
        aj.get("frontend_origins").and_then(Json::as_array),
        Some([Json::Str("openapi-gen/3.1".into())].as_slice())
    );
    assert!(
        aj.get("unmodeled")
            .and_then(Json::as_str)
            .is_some_and(|s| s.contains("openapi-gen/3.1")
                && s.contains("NOT independently translation-validated")),
        "ambiguity json={}",
        stdout_str(&amb_json)
    );
    assert!(
        aj.get("evidence")
            .and_then(Json::as_str)
            .is_some_and(|s| s.contains("openapi-gen/3.1")
                && s.contains("NOT independently translation-validated")),
        "ambiguity json={}",
        stdout_str(&amb_json)
    );

    let amb_txt = run_xiryu(&[
        "ambiguity",
        "--domain",
        schema.to_str().unwrap(),
        "--input-actions",
        "pay,settle",
        "--internal-actions",
        "reserve,backorder",
        "--observe",
        "state,inventory_ok",
        example.to_str().unwrap(),
    ]);
    assert!(
        matches!(code(&amb_txt), 0 | 1),
        "stdout={} stderr={}",
        stdout_str(&amb_txt),
        stderr_str(&amb_txt)
    );
    let txt = stdout_str(&amb_txt);
    assert!(
        txt.contains("[xiryu] Assurance:")
            && txt.contains("openapi-gen/3.1")
            && txt.contains("NOT independently translation-validated"),
        "stdout={txt}"
    );
}

#[test]
fn diff_dual_domain_early_exit_preserves_tier1_frontend_origins() {
    let root = repo_root();
    let accepting = root.join("examples/declarative/order_flow.toml");
    let rejecting = root.join("examples/declarative/sequence_flow.toml");
    let example = root.join("examples/declarative/generated_meta_origin.dsl");

    // OLD_ONLY_ACCEPTED --json
    let old_json = run_xiryu(&[
        "diff",
        "--old-domain",
        accepting.to_str().unwrap(),
        "--new-domain",
        rejecting.to_str().unwrap(),
        "--json",
        example.to_str().unwrap(),
    ]);
    assert_eq!(
        code(&old_json),
        1,
        "stdout={} stderr={}",
        stdout_str(&old_json),
        stderr_str(&old_json)
    );
    let oj = parse_json(&stdout_str(&old_json)).expect("valid diff json");
    assert_eq!(oj.get("status"), Some(&Json::Str("OLD_ONLY_ACCEPTED".into())));
    assert_eq!(
        oj.get("frontend_origins").and_then(Json::as_array),
        Some([Json::Str("openapi-gen/3.1".into())].as_slice())
    );
    assert!(
        oj.get("unmodeled")
            .and_then(Json::as_str)
            .is_some_and(|s| s.contains("openapi-gen/3.1")
                && s.contains("NOT independently translation-validated")),
        "diff json={}",
        stdout_str(&old_json)
    );

    // OLD_ONLY_ACCEPTED text
    let old_txt = run_xiryu(&[
        "diff",
        "--old-domain",
        accepting.to_str().unwrap(),
        "--new-domain",
        rejecting.to_str().unwrap(),
        example.to_str().unwrap(),
    ]);
    assert_eq!(
        code(&old_txt),
        1,
        "stdout={} stderr={}",
        stdout_str(&old_txt),
        stderr_str(&old_txt)
    );
    let txt = stdout_str(&old_txt);
    assert!(
        txt.contains("[xiryu] Result: OLD_ONLY_ACCEPTED")
            && txt.contains("[xiryu] Assurance:")
            && txt.contains("[xiryu] Scope:")
            && txt.contains("unmodeled:")
            && txt.contains("openapi-gen/3.1")
            && txt.contains("NOT independently translation-validated"),
        "stdout={txt}"
    );

    // NEW_ONLY_ACCEPTED --json
    let new_json = run_xiryu(&[
        "diff",
        "--old-domain",
        rejecting.to_str().unwrap(),
        "--new-domain",
        accepting.to_str().unwrap(),
        "--json",
        example.to_str().unwrap(),
    ]);
    assert_eq!(
        code(&new_json),
        1,
        "stdout={} stderr={}",
        stdout_str(&new_json),
        stderr_str(&new_json)
    );
    let nj = parse_json(&stdout_str(&new_json)).expect("valid diff json");
    assert_eq!(nj.get("status"), Some(&Json::Str("NEW_ONLY_ACCEPTED".into())));
    assert_eq!(
        nj.get("frontend_origins").and_then(Json::as_array),
        Some([Json::Str("openapi-gen/3.1".into())].as_slice())
    );
    assert!(
        nj.get("unmodeled")
            .and_then(Json::as_str)
            .is_some_and(|s| s.contains("openapi-gen/3.1")
                && s.contains("NOT independently translation-validated")),
        "diff json={}",
        stdout_str(&new_json)
    );
}

#[test]
fn decl_check_failure_preserves_frontend_origin_evidence() {
    let root = repo_root();
    let schema = root.join("examples/declarative/order_flow.toml");
    let spec_path = root.join("examples/declarative/generated_meta_origin.dsl");
    let spec_text = std::fs::read_to_string(&spec_path).expect("read example spec");

    let assert_origin_evidence = |ev: &Json, ctx: &str| {
        let ext = ev
            .get("external_frontend")
            .unwrap_or_else(|| panic!("missing external_frontend in {ctx}"));
        assert_eq!(ext.get("present"), Some(&Json::Bool(true)), "{ctx}");
        assert_eq!(
            ext.get("origins").and_then(Json::as_array),
            Some([Json::Str("openapi-gen/3.1".into())].as_slice()),
            "{ctx}"
        );
        assert_eq!(
            ext.get("translation_validated"),
            Some(&Json::Bool(false)),
            "{ctx}"
        );
        assert_eq!(
            ext.get("assumption"),
            Some(&Json::Str("external_frontend_lowering_unproved".into())),
            "{ctx}"
        );
        assert!(
            ev.get("assumptions")
                .and_then(Json::as_array)
                .is_some_and(|arr| arr
                    .iter()
                    .any(|v| v.as_str() == Some("external_frontend_lowering_unproved"))),
            "missing external_frontend_lowering_unproved in assumptions: {ctx}"
        );
        assert_eq!(
            ev.get("kernel_certified"),
            Some(&Json::Bool(false)),
            "{ctx}"
        );
    };

    // 1. CLI E2E: `--auto-steps` on a `mode bmc` spec passes annotation parsing and fails
    //    inside `verify_one_decl_with_evidence` (post-annotation failure via `handle_decl_check`).
    let cli_out = run_xiryu(&[
        "check",
        "--json",
        "--evidence",
        "--auto-steps",
        "10",
        "--domain",
        schema.to_str().unwrap(),
        spec_path.to_str().unwrap(),
    ]);
    let cli_stdout = stdout_str(&cli_out);
    let cli_stderr = stderr_str(&cli_out);
    assert_eq!(
        code(&cli_out),
        2,
        "stdout={cli_stdout} stderr={cli_stderr}"
    );
    let doc = parse_json(&cli_stdout).expect("valid check json");
    let r0 = &doc.get("results").and_then(Json::as_array).unwrap()[0];
    assert_eq!(r0.get("status"), Some(&Json::Str("ERROR".into())), "{cli_stdout}");
    assert_eq!(
        r0.get("frontend_origins").and_then(Json::as_array),
        Some([Json::Str("openapi-gen/3.1".into())].as_slice()),
        "{cli_stdout}"
    );
    let cli_ev = r0
        .get("evidence")
        .unwrap_or_else(|| panic!("missing evidence in {cli_stdout}"));
    assert_origin_evidence(cli_ev, &cli_stdout);

    // 2. Direct `handle_decl_check`: solver/kernel failure after annotation parsing also
    //    preserves `frontend_origins` and `external_frontend` evidence.
    let bad_cfg = xiryu_forge_rs::solver::SolverConfig {
        cadical: PathBuf::from("/nonexistent/cadical"),
        kernel: PathBuf::from("/nonexistent/xiryu-kernel"),
        threads: 1,
        skip_protocol_check: true,
        cancel: None,
        parent_cancel: None,
    };
    let payload = Json::Object(vec![
        (
            "schema_source".to_string(),
            Json::Str(schema.to_string_lossy().into_owned()),
        ),
        ("spec_text".to_string(), Json::Str(spec_text)),
        (
            "base_dir".to_string(),
            Json::Str(
                spec_path
                    .parent()
                    .unwrap()
                    .to_string_lossy()
                    .into_owned(),
            ),
        ),
        (
            "source_name".to_string(),
            Json::Str("generated_meta_origin.dsl".to_string()),
        ),
        ("include_evidence".to_string(), Json::Bool(true)),
    ]);
    let (ok, resp) = xiryu_forge_rs::decl::handle_decl_check(&bad_cfg, &payload);
    let resp_str = format!("{resp:?}");
    assert!(!ok, "expected failure from nonexistent kernel/cadical: {resp_str}");
    assert_eq!(
        resp.get("frontend_origins").and_then(Json::as_array),
        Some([Json::Str("openapi-gen/3.1".into())].as_slice()),
        "{resp_str}"
    );
    let ev = resp
        .get("evidence")
        .unwrap_or_else(|| panic!("missing evidence in {resp_str}"));
    assert_origin_evidence(ev, &resp_str);
}

#[test]
fn meta_strict_reachability_excludes_synthetic_action_by_default() {
    let tmp = TempDir::new("xiryu-r49-synth-action");
    let schema = tmp.write(
        "synth_action.toml",
        r#"
[domain]
name = "synth_action_test"
default_mode = "bmc"
allowed_modes = ["bmc"]
default_steps = 2

[features]
state_machine = false
actions = true
"#,
    );
    let spec = tmp.write(
        "synth_action.dsl",
        r#"
mode bmc
steps 2
var ok
var done
init not done
action go: when ok set done
#: x.meta.role: synthetic
action tick: when false set done
forbid done and not ok
"#,
    );

    // Default (include_synthetic = false): synthetic action `tick` is excluded from strict
    // reachability failures and counts.
    let out_def = run_xiryu(&[
        "meta",
        "--strict",
        "--domain",
        schema.to_str().unwrap(),
        spec.to_str().unwrap(),
    ]);
    let def_combined = format!("{}\n{}", stdout_str(&out_def), stderr_str(&out_def));
    assert_eq!(
        code(&out_def),
        0,
        "meta --strict should exclude synthetic action by default:\n{def_combined}"
    );
    assert!(
        !def_combined.contains("DEAD ACTION"),
        "default meta --strict must not emit DEAD ACTION for tick:\n{def_combined}"
    );
    assert!(
        def_combined.contains("(1 synthetic action(s) excluded)"),
        "expected synthetic action exclusion summary in reachability line:\n{def_combined}"
    );

    // With --include-synthetic: `tick` is checked and fails strict meta (exit 1).
    let out_inc = run_xiryu(&[
        "meta",
        "--strict",
        "--include-synthetic",
        "--domain",
        schema.to_str().unwrap(),
        spec.to_str().unwrap(),
    ]);
    let inc_combined = format!("{}\n{}", stdout_str(&out_inc), stderr_str(&out_inc));
    assert_eq!(
        code(&out_inc),
        1,
        "meta --strict --include-synthetic should fail on unreachable synthetic action:\n{inc_combined}"
    );
    assert!(
        inc_combined.contains("DEAD ACTION") && inc_combined.contains("tick"),
        "expected DEAD ACTION for tick with --include-synthetic:\n{inc_combined}"
    );
}

#[test]
fn meta_liveness_support_ignores_synthetic_ae_triggers_by_default() {
    let tmp = TempDir::new("xiryu-r49-synth-ae");
    let schema = repo_root().join("examples/declarative/order_flow.toml");
    let spec = tmp.write(
        "synth_ae.dsl",
        r#"
mode ltl_complete
horizon 1
states s0, s1, s2
initial s0
roles r

transition start: s0 -> s1 by r
transition helper: s1 -> s2 by r
transition loop_s1: s1 -> s1 by r

weak_fair start
must_settle s0 -> s1
#: x.meta.role: synthetic
must_settle s2 -> s2
"#,
    );

    let def_path = tmp.0.join("synth_ae_def.json");
    let out_def = run_xiryu(&[
        "meta",
        "--domain",
        schema.to_str().unwrap(),
        "--check-liveness-support",
        "--auto-steps",
        "6",
        "--json-out",
        def_path.to_str().unwrap(),
        spec.to_str().unwrap(),
    ]);
    let def_combined = format!("{}\n{}", stdout_str(&out_def), stderr_str(&out_def));
    assert_eq!(
        code(&out_def),
        1,
        "default meta --check-liveness-support should flag helper as redundant:\n{def_combined}"
    );
    let def_j = parse_json(&std::fs::read_to_string(&def_path).unwrap()).unwrap();
    let def_liv = def_j.get("liveness_support").and_then(Json::as_array).unwrap();
    let def_helper = def_liv
        .iter()
        .find(|row| {
            row.get("label")
                .and_then(Json::as_str)
                .is_some_and(|l| l.contains("transition helper:"))
        })
        .unwrap_or_else(|| panic!("missing helper row in def_liv: {def_liv:?}"));
    assert_eq!(
        def_helper.get("status").and_then(Json::as_str),
        Some("LIVENESS_REDUNDANT"),
        "helper must NOT be LIVENESS_TRIGGER_REQUIRED when synthetic AE trigger is excluded: {def_helper:?}"
    );
    assert!(
        !def_combined.contains("LIVENESS_TRIGGER_REQUIRED"),
        "default meta --check-liveness-support must not report LIVENESS_TRIGGER_REQUIRED for synthetic AE:\n{def_combined}"
    );

    let inc_path = tmp.0.join("synth_ae_inc.json");
    let out_inc = run_xiryu(&[
        "meta",
        "--domain",
        schema.to_str().unwrap(),
        "--check-liveness-support",
        "--include-synthetic",
        "--auto-steps",
        "6",
        "--json-out",
        inc_path.to_str().unwrap(),
        spec.to_str().unwrap(),
    ]);
    let inc_combined = format!("{}\n{}", stdout_str(&out_inc), stderr_str(&out_inc));
    let inc_j = parse_json(&std::fs::read_to_string(&inc_path).unwrap()).unwrap_or_else(|e| {
        panic!("missing inc json ({e}):\n{inc_combined}")
    });
    let inc_liv = inc_j.get("liveness_support").and_then(Json::as_array).unwrap();
    let inc_helper = inc_liv
        .iter()
        .find(|row| {
            row.get("label")
                .and_then(Json::as_str)
                .is_some_and(|l| l.contains("transition helper:"))
        })
        .unwrap_or_else(|| panic!("missing helper row in inc_liv: {inc_liv:?}"));
    assert_eq!(
        inc_helper.get("status").and_then(Json::as_str),
        Some("LIVENESS_TRIGGER_REQUIRED"),
        "helper MUST be LIVENESS_TRIGGER_REQUIRED when --include-synthetic includes synthetic AE trigger: {inc_helper:?}\n{inc_combined}"
    );
}

#[test]
fn meta_strict_reachability_excludes_synthetic_legacy_pool_and_grouped_actions() {
    let tmp = TempDir::new("xiryu-r50-synth-pool-grouped");
    let schema = tmp.write(
        "synth_pool_grouped.toml",
        r#"
[domain]
name = "synth_pool_grouped_test"
default_mode = "bmc"
allowed_modes = ["bmc"]
default_steps = 2

[features]
state_machine = false
actions = true
pools = true
"#,
    );
    let spec = tmp.write(
        "synth_pool_grouped.dsl",
        r#"
mode bmc
steps 2
var ok
var done
pool workers 2 {
  active: bool = false
}
init not done
action go: when ok set done
#: x.meta.role: synthetic
action tick(w in workers): when false set done
#: x.meta.role: synthetic
action a, b: when false set done
#: x.meta.role: synthetic
action c,d: when false set done
forbid done and not ok
"#,
    );

    // Default (include_synthetic = false): legacy pool instances `tick__0`, `tick__1`
    // and grouped actions `a`, `b`, `c`, `d` are all excluded from reachability.
    let out_def = run_xiryu(&[
        "meta",
        "--strict",
        "--domain",
        schema.to_str().unwrap(),
        spec.to_str().unwrap(),
    ]);
    let def_combined = format!("{}\n{}", stdout_str(&out_def), stderr_str(&out_def));
    assert_eq!(
        code(&out_def),
        0,
        "meta --strict should exclude synthetic pool and grouped actions by default:\n{def_combined}"
    );
    assert!(
        !def_combined.contains("DEAD ACTION"),
        "default meta --strict must not emit DEAD ACTION for synthetic pool/grouped actions:\n{def_combined}"
    );
    assert!(
        def_combined.contains("(6 synthetic action(s) excluded)"),
        "expected 6 synthetic actions excluded (tick__0, tick__1, a, b, c, d):\n{def_combined}"
    );

    // With --include-synthetic: all dead synthetic actions are reported and strict fails (exit 1).
    let out_inc = run_xiryu(&[
        "meta",
        "--strict",
        "--include-synthetic",
        "--domain",
        schema.to_str().unwrap(),
        spec.to_str().unwrap(),
    ]);
    let inc_combined = format!("{}\n{}", stdout_str(&out_inc), stderr_str(&out_inc));
    assert_eq!(
        code(&out_inc),
        1,
        "meta --strict --include-synthetic should fail on unreachable synthetic actions:\n{inc_combined}"
    );
    for expected in ["tick__0", "tick__1", " a ", " b ", " c ", " d "] {
        assert!(
            inc_combined.contains("DEAD ACTION") && inc_combined.contains(expected.trim()),
            "expected DEAD ACTION for {expected:?} with --include-synthetic:\n{inc_combined}"
        );
    }
    assert!(
        inc_combined.contains("DEAD ACTION (within 2 steps): tick__0"),
        "expected DEAD ACTION for tick__0:\n{inc_combined}"
    );
    assert!(
        inc_combined.contains("DEAD ACTION (within 2 steps): a never fires"),
        "expected DEAD ACTION for grouped action a:\n{inc_combined}"
    );
    assert!(
        inc_combined.contains("DEAD ACTION (within 2 steps): c never fires"),
        "expected DEAD ACTION for grouped action c:\n{inc_combined}"
    );
    assert!(
        inc_combined.contains("DEAD ACTION (within 2 steps): d never fires"),
        "expected DEAD ACTION for grouped action d:\n{inc_combined}"
    );
}
