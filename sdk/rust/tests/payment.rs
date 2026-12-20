static SUITE: xiryu_testing::Suite = xiryu_testing::Suite::new();

fn check(config: &str, id: &str) {
    SUITE.check("../bridge.py", config, &[env!("CARGO_BIN_EXE_payment")], id);
}
include!(concat!(env!("OUT_DIR"), "/cases.rs"));
