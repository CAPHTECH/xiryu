
#[test]
fn unit() {
    let mut p = Payment {phase:"received", retries:0, limit:2};
    p.reset();
    assert!(p.step("submit_payment"));
    assert!(!p.step("retry_gateway_timeout"));
    assert!(p.step("dispatch_async_checks"));
    assert!(p.step("retry_gateway_timeout"));
    assert_eq!(p.snapshot()["auth_retries"], 1);
    if std::env::var_os("STRONG").is_some() {
        assert!(p.step("retry_gateway_timeout"));
        assert!(!p.step("retry_gateway_timeout"));
        assert_eq!(p.snapshot()["auth_retries"], 2);
    }
    if std::env::var_os("RESET_TEST").is_some() { p.reset(); assert_eq!(p.snapshot()["auth_retries"], 0); }
}
