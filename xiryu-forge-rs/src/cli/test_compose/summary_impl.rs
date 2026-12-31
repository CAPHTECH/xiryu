use super::summary_spec::CaseStatus;

pub(in crate::cli) fn consistent(
    declared: &str,
    continued: bool,
    cases: &[CaseStatus<'_>],
) -> bool {
    if cases.is_empty() {
        return false;
    }
    let mut stopped = false;
    let mut result = "CONFORMS";
    for &(status, reason) in cases {
        if reason == Some("NEVER_APPLIED") || stopped != (status == "NOT_RUN") {
            return false;
        }
        match status {
            "PASS" | "NOT_RUN" => continue,
            "INCOMPLETE" => {}
            "CONFORMANCE_VIOLATED" => {
                stopped = !continued || reason == Some("IMPLEMENTATION_ERROR")
            }
            "INVALID_TRACE" => stopped = true,
            _ => return false,
        }
        result = combine(result, status);
    }
    declared == result || (result == "CONFORMS" && declared == "COVERAGE_INSUFFICIENT")
}

pub(in crate::cli) fn combine(left: &str, right: &str) -> &'static str {
    match (left, right) {
        ("INVALID_TRACE", _) | (_, "INVALID_TRACE") => "INVALID_TRACE",
        ("CONFORMANCE_VIOLATED", _) | (_, "CONFORMANCE_VIOLATED") => "CONFORMANCE_VIOLATED",
        ("PASS", "PASS") | ("CONFORMS", "CONFORMS") => "CONFORMS",
        _ => "INCOMPLETE",
    }
}
