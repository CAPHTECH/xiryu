#[test]
fn plan() {
    let suite = xiryu_testing::Suite::new();
    for id in ["order","reuse","duplicates","purge"] {
        suite.check(&std::env::var("BRIDGE").unwrap(), &std::env::var("SUITE").unwrap(),
                    &[env!("CARGO_BIN_EXE_driver")], id);
    }
}
