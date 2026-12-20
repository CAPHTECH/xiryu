use std::{env, fs, path::PathBuf};
fn main() {
    println!("cargo:rerun-if-env-changed=XIRYU_SUITE");
    let config = env::var("XIRYU_SUITE").unwrap_or_else(|_| "../contracts/payment.json".into());
    let path = PathBuf::from(&config);
    let cfg: serde_json::Value = serde_json::from_slice(&fs::read(&path).unwrap()).unwrap();
    let plan = path.parent().unwrap().join(cfg["plan"].as_str().unwrap());
    println!("cargo:rerun-if-changed={config}");
    println!("cargo:rerun-if-changed={}", plan.display());
    let data: serde_json::Value = serde_json::from_slice(&fs::read(plan).unwrap()).unwrap();
    let cases = data["cases"].as_array().unwrap();
    assert!(!cases.is_empty());
    let mut tests = String::new();
    for (i, case) in cases.iter().enumerate() {
        let id = case["id"].as_str().unwrap();
        let label: String = id
            .chars()
            .map(|c| if c.is_ascii_alphanumeric() { c } else { '_' })
            .collect();
        tests.push_str(&format!(
            "#[test] #[allow(non_snake_case)] fn case_{i}_{label}() {{ check({config:?},{id:?}); }}\n"
        ));
    }
    if cfg["require_action_coverage"] == true {
        tests.push_str(&format!(
            "#[test] fn action_coverage() {{ check({config:?}, \"xiryu:action-coverage\"); }}\n"
        ));
    }
    fs::write(
        PathBuf::from(env::var("OUT_DIR").unwrap()).join("cases.rs"),
        tests,
    )
    .unwrap();
}
