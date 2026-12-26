use std::path::Path;
use xiryu_forge_rs::solver::SolverConfig;
use xiryu_forge_rs::sql_migration::{reference, translator, verify_sqlm};
use xiryu_forge_rs::tv::check_correspondence;
use xiryu_forge_rs::xry_parser::parse_xry_spec;

fn solver_cfg() -> Option<SolverConfig> {
    let repo = Path::new(env!("CARGO_MANIFEST_DIR")).parent()?;
    let kernel = repo.join("xiryu-kernel/target/release/xiryu-kernel");
    let cadical = std::env::var_os("XIRYU_CADICAL")
        .filter(|s| !s.is_empty())
        .map(std::path::PathBuf::from)
        .or_else(|| {
            let path_var = std::env::var_os("PATH")?;
            std::env::split_paths(&path_var)
                .map(|d| d.join(if cfg!(windows) { "cadical.exe" } else { "cadical" }))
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

    let mut files = collect_sqlm(&repo.join("domains/sql_migration/examples"));
    files.extend(collect_sqlm(&repo.join("examples/db")));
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
            if path.starts_with(repo.join("domains/sql_migration/examples")) {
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
