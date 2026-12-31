use super::summary_impl::{combine, consistent};
use super::summary_spec::CaseStatus;

const PASS: CaseStatus = ("PASS", None);
const SKIPPED: CaseStatus = ("NOT_RUN", None);
const PARTIAL: CaseStatus = ("INCOMPLETE", Some("UNDRIVEN_ENV"));
const FAILED: CaseStatus = ("CONFORMANCE_VIOLATED", Some("GUARD_FALSE"));
const ERROR: CaseStatus = ("CONFORMANCE_VIOLATED", Some("IMPLEMENTATION_ERROR"));
const INVALID: CaseStatus = ("INVALID_TRACE", Some("UNMAPPED_FIELD"));

#[test]
fn only_complete_passing_runs_can_claim_conformance_or_missing_coverage() {
    // [Q3] The host separately checks the requested coverage.
    for declared in ["CONFORMS", "COVERAGE_INSUFFICIENT"] {
        assert!(consistent(declared, false, &[PASS, PASS]));
        assert!(!consistent(declared, true, &[]));
        assert!(!consistent(declared, true, &[PASS, SKIPPED]));
        assert!(!consistent(declared, true, &[PARTIAL, PASS]));
        assert!(!consistent(declared, true, &[FAILED, PASS]));
    }
    for declared in [PARTIAL.0, FAILED.0, INVALID.0, "PASS"] {
        assert!(!consistent(declared, false, &[PASS]));
    }
    assert!(!consistent("CONFORMS", false, &[("RUNNING", None)]));
    assert!(!consistent(
        FAILED.0,
        true,
        &[(FAILED.0, Some("NEVER_APPLIED"))]
    ));
}

#[test]
fn stopped_runs_have_exactly_one_unexecuted_suffix() {
    // [Q3] Incomplete cases keep running even in default mode.
    assert!(consistent(PARTIAL.0, false, &[PASS, PARTIAL, PASS]));
    assert!(!consistent(PARTIAL.0, false, &[PARTIAL, SKIPPED]));
    assert!(consistent(FAILED.0, false, &[PARTIAL, FAILED]));
    assert!(consistent(FAILED.0, false, &[FAILED, SKIPPED, SKIPPED]));
    assert!(!consistent(FAILED.0, false, &[FAILED, SKIPPED, PASS]));
    assert!(!consistent(FAILED.0, false, &[SKIPPED, FAILED]));
    assert!(!consistent(FAILED.0, false, &[FAILED, FAILED]));
    assert!(consistent(FAILED.0, true, &[FAILED, PARTIAL, PASS, FAILED]));
    assert!(!consistent(FAILED.0, true, &[FAILED, SKIPPED]));
    assert!(!consistent(PARTIAL.0, true, &[FAILED, PARTIAL]));
}

#[test]
fn terminal_findings_stop_even_after_an_earlier_violation() {
    // [Q3] The terminal finding determines the declared run status.
    for terminal in [ERROR, INVALID] {
        assert!(consistent(terminal.0, true, &[FAILED, terminal, SKIPPED]));
        assert!(!consistent(terminal.0, true, &[terminal, PASS]));
        assert!(!consistent(terminal.0, false, &[FAILED, terminal]));
    }
    assert!(!consistent(FAILED.0, true, &[FAILED, INVALID]));
    assert!(!consistent(INVALID.0, true, &[FAILED, ERROR]));
}

#[test]
fn pair_priority_is_symmetric_for_runs_and_individual_cases() {
    // [Q4] A missing case or uncovered action can never establish success.
    for (a, b, expected) in [
        (PASS.0, PASS.0, "CONFORMS"),
        ("CONFORMS", "CONFORMS", "CONFORMS"),
        (PASS.0, SKIPPED.0, PARTIAL.0),
        (SKIPPED.0, SKIPPED.0, PARTIAL.0),
        ("CONFORMS", "COVERAGE_INSUFFICIENT", PARTIAL.0),
        (PARTIAL.0, PASS.0, PARTIAL.0),
        (FAILED.0, SKIPPED.0, FAILED.0),
        (FAILED.0, PARTIAL.0, FAILED.0),
        (FAILED.0, "CONFORMS", FAILED.0),
        (INVALID.0, FAILED.0, INVALID.0),
        (INVALID.0, SKIPPED.0, INVALID.0),
    ] {
        assert_eq!(combine(a, b), expected);
        assert_eq!(combine(b, a), expected);
    }
}
