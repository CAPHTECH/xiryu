use std::path::Path;
use xiryu_forge_rs::solver::SolverConfig;
use xiryu_forge_rs::sql_migration::{reference, translator, verify_sqlm};
use xiryu_forge_rs::tv::check_correspondence;
use xiryu_forge_rs::xry_parser::parse_xry_spec;

fn solver_cfg() -> Option<SolverConfig> {
    let repo = Path::new(env!("CARGO_MANIFEST_DIR")).parent()?;
    let exe = std::env::consts::EXE_SUFFIX;
    let kernel_name = format!("xiryu-kernel{exe}");
    let kernel = std::env::var_os("XIRYU_KERNEL")
        .filter(|s| !s.is_empty())
        .map(std::path::PathBuf::from)
        .unwrap_or_else(|| {
            let rel = repo
                .join("xiryu-kernel")
                .join("target")
                .join("release")
                .join(&kernel_name);
            if rel.is_file() {
                rel
            } else {
                repo.join("xiryu-kernel")
                    .join("target")
                    .join("debug")
                    .join(&kernel_name)
            }
        });
    let cadical_name = format!("cadical{exe}");
    let cadical = std::env::var_os("XIRYU_CADICAL")
        .filter(|s| !s.is_empty())
        .map(std::path::PathBuf::from)
        .or_else(|| {
            let path_var = std::env::var_os("PATH")?;
            std::env::split_paths(&path_var)
                .map(|d| d.join(&cadical_name))
                .find(|p| p.is_file())
        })?;
    if !kernel.is_file() || !cadical.is_file() {
        return None;
    }
    Some(SolverConfig {
        cadical,
        kernel,
        threads: 4,
        skip_protocol_check: false,
        cancel: None,
        parent_cancel: None,
    })
}

fn collect_sqlm(dir: &Path) -> Vec<std::path::PathBuf> {
    let mut out = Vec::new();
    let Ok(rd) = std::fs::read_dir(dir) else {
        return out;
    };
    for ent in rd.flatten() {
        let p = ent.path();
        if p.extension().and_then(|s| s.to_str()) == Some("sqlm") {
            out.push(p);
        }
    }
    out.sort();
    out
}

#[test]
fn all_repo_sqlm_examples_pass_correspondence_and_tv() {
    let repo = Path::new(env!("CARGO_MANIFEST_DIR")).parent().unwrap();
    let manifest_raw =
        std::fs::read_to_string(repo.join("domains/sql_migration/examples/manifest.json"))
            .unwrap();
    let manifest = xiryu_forge_rs::json::parse_json(&manifest_raw).unwrap();

    let domain_examples = repo.join("domains").join("sql_migration").join("examples");
    let mut files = collect_sqlm(&domain_examples);
    files.extend(collect_sqlm(&repo.join("examples").join("db")));
    assert!(
        files.len() >= 30,
        "expected >= 30 sqlm examples, got {}",
        files.len()
    );

    let cfg = solver_cfg();
    let mut checked = 0usize;
    for path in &files {
        let src = std::fs::read_to_string(path).unwrap();
        let name = path.strip_prefix(repo).unwrap().display().to_string();
        let fname = path.file_name().unwrap().to_str().unwrap();
        let xry = translator::translate(&src)
            .unwrap_or_else(|e| panic!("{name}: translate failed: {e}"));
        let spec =
            parse_xry_spec(&xry).unwrap_or_else(|e| panic!("{name}: parse_xry failed: {e}"));
        let sem =
            reference::semantics(&src).unwrap_or_else(|e| panic!("{name}: reference failed: {e}"));
        if let Some(fail) = check_correspondence(&sem, &spec) {
            panic!("{name}: correspondence failed: {} {}", fail.status, fail.reason);
        }
        if let Some(ref c) = cfg {
            let res = verify_sqlm(c, &src, &name);
            assert_eq!(
                res.tv_status, "PASS",
                "{name}: expected TV PASS, got {} ({})",
                res.tv_status, res.detail
            );
            if path.starts_with(&domain_examples) {
                let expected = manifest
                    .get(fname)
                    .and_then(|e| e.get("expected"))
                    .and_then(|e| e.as_str())
                    .unwrap_or_else(|| panic!("missing manifest entry for {fname}"));
                assert_eq!(
                    res.status, expected,
                    "{name}: expected {expected}, got {} ({})",
                    res.status, res.detail
                );
                let expected_exit = match expected {
                    "VERIFIED" => 0,
                    "VIOLATION" => 1,
                    "VACUOUS" | "INCONCLUSIVE" => 3,
                    "REJECTED" => 4,
                    _ => 2,
                };
                assert_eq!(res.exit_code(), expected_exit, "{name}: exit code mismatch");
            } else {
                // examples/db/*.sqlm naming convention
                let expected = if fname.contains("_safe") {
                    "VERIFIED"
                } else {
                    "VIOLATION"
                };
                assert_eq!(
                    res.status, expected,
                    "{name}: expected {expected}, got {} ({})",
                    res.status, res.detail
                );
            }
            checked += 1;
        }
    }
    if cfg.is_some() {
        assert_eq!(checked, files.len());
    }
}

#[test]
fn tv_catches_path_a_fault_injections_across_fault_families() {
    use xiryu_forge_rs::tv::validate_translation;

    let Some(cfg) = solver_cfg() else {
        panic!("xiryu-kernel / cadical required for fault-injection DRAT TV test");
    };

    const SPEC_LOCK_NULL_FRAME: &str = r#"
dialect postgres
table users {
    col id pk
    col email not_null
}
migration {
    add_column users.bio nullable
    set_not_null users.bio
}
check read_write_safety, backfill_safety, zero_downtime_lock
"#;

    const SPEC_FK: &str = r#"
dialect postgres
table users {
    col id pk
}
table orders {
    col id pk
    col user_id nullable
    fk user_id -> users.id on_delete restrict
}
migration {
    drop_column orders.user_id
    drop_column users.id
}
check fk_integrity
"#;

    const SPEC_SOFT_DELETE: &str = r#"
dialect postgres
table users {
    col id pk
    col deleted_at nullable soft_delete
}
table orders {
    col id pk
    col user_id nullable
    fk user_id -> users.id on_delete cascade
}
release v1 {
    reads: [users.id, users.deleted_at, orders.id, orders.user_id]
    soft_deletes: [users]
}
check soft_delete_integrity
"#;

    let cases: Vec<(&str, &str, &str, &str)> = vec![
        (
            "dropped_lock_check",
            SPEC_LOCK_NULL_FRAME,
            "(next.err_blocking_lock <-> (err_blocking_lock or (col_ex_5_users__bio and not (col_chknn_5_users__bio and col_chkval_5_users__bio))))",
            "(next.err_blocking_lock <-> err_blocking_lock)",
        ),
        (
            "dropped_null_check",
            SPEC_LOCK_NULL_FRAME,
            "(next.err_null_constraint <-> (err_null_constraint or (col_ex_5_users__bio and col_null_5_users__bio)))",
            "(next.err_null_constraint <-> err_null_constraint)",
        ),
        (
            "guard_inversion",
            SPEC_LOCK_NULL_FRAME,
            "action act_mig_0: mig_pc==0 =>",
            "action act_mig_0: mig_pc!=0 =>",
        ),
        (
            "missing_frame",
            SPEC_LOCK_NULL_FRAME,
            "next.mig_pc==1 and ",
            "next.mig_pc==1 and (next.col_nn_5_users__email or not next.col_nn_5_users__email) and ",
        ),
        (
            "dropped_fk_check",
            SPEC_FK,
            "(next.err_fk_integrity <-> (err_fk_integrity or fk_act_0))",
            "(next.err_fk_integrity <-> err_fk_integrity)",
        ),
        (
            "dropped_soft_delete_check",
            SPEC_SOFT_DELETE,
            "(next.err_soft_delete <-> (err_soft_delete or (col_ex_5_users__deleted_at and fk_act_0)))",
            "(next.err_soft_delete <-> err_soft_delete)",
        ),
    ];

    for (label, src, needle, repl) in cases {
        let xry = translator::translate(src)
            .unwrap_or_else(|e| panic!("{label}: translate failed: {e}"));
        let sem = reference::semantics(src)
            .unwrap_or_else(|e| panic!("{label}: reference failed: {e}"));

        // Baseline must PASS DRAT TV.
        let base_spec = parse_xry_spec(&xry)
            .unwrap_or_else(|e| panic!("{label}: base parse_xry failed: {e}"));
        let base_tv = validate_translation(&cfg, &sem, &base_spec)
            .unwrap_or_else(|e| panic!("{label}: base validate_translation error: {e:?}"));
        assert_eq!(base_tv.status, "PASS", "{label}: expected baseline TV PASS");
        assert!(base_tv.obligations_checked() > 0, "{label}: expected >0 TV obligations");

        // Mutated Path A must contain needle and be caught as FAIL by DRAT TV.
        assert!(
            xry.contains(needle),
            "{label}: needle not found in translated .xry:\nneedle={needle}\n{xry}"
        );
        let mutated_xry = xry.replacen(needle, repl, 1);
        let mut_spec = parse_xry_spec(&mutated_xry)
            .unwrap_or_else(|e| panic!("{label}: mutated parse_xry failed: {e}"));
        let mut_tv = validate_translation(&cfg, &sem, &mut_spec)
            .unwrap_or_else(|e| panic!("{label}: mutated validate_translation error: {e:?}"));
        assert_eq!(
            mut_tv.status, "FAIL",
            "{label}: expected DRAT TV FAIL on injected fault, got {} ({})",
            mut_tv.status, mut_tv.reason
        );
    }
}
