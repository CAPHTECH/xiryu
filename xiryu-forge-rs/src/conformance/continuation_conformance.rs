use super::continuation_impl::decide;
use super::continuation_spec::{Decision, Mode};

const FAILED: &str = "CONFORMANCE_VIOLATED";
const PARTIAL: &str = "INCOMPLETE";
const STOP: Decision = Decision { stop: true, replace: true };
const RECORD: Decision = Decision { stop: false, replace: true };
const KEEP: Decision = Decision { stop: false, replace: false };

#[test]
fn existing_modes_preserve_their_stopping_points() {
    // [Q1] Only a non-PBT run can pass an incomplete case.
    assert_eq!(decide(Mode::Default, None, PARTIAL, "UNDRIVEN_ENV"), RECORD);
    assert_eq!(decide(Mode::Default, Some(PARTIAL), PARTIAL, "PATH_NOT_REACHED"), RECORD);
    assert_eq!(decide(Mode::Default, None, FAILED, "GUARD_FALSE"), STOP);
    assert_eq!(decide(Mode::Default, Some(PARTIAL), FAILED, "ENABLED_REJECTED"), STOP);
    assert_eq!(decide(Mode::Pbt, None, PARTIAL, "PROPERTY_UNCERTAIN"), STOP);
    assert_eq!(decide(Mode::Pbt, None, FAILED, "FORBID_REACHED"), STOP);
}

#[test]
fn continued_cases_keep_the_first_violation_or_last_incomplete() {
    // [Q2] A failure at reset is local to the case, just like a step failure.
    use Mode::Continue;
    assert_eq!(decide(Continue, None, PARTIAL, "PATH_NOT_REACHED"), RECORD);
    assert_eq!(decide(Continue, Some(PARTIAL), PARTIAL, "PROPERTY_UNCERTAIN"), RECORD);
    for reason in ["INIT_VIOLATED", "GUARD_FALSE", "ENABLED_REJECTED", "FORBID_REACHED"] {
        assert_eq!(decide(Continue, None, FAILED, reason), RECORD);
        assert_eq!(decide(Continue, Some(PARTIAL), FAILED, reason), RECORD);
        assert_eq!(decide(Continue, Some(FAILED), FAILED, reason), KEEP);
    }
    assert_eq!(decide(Continue, Some(FAILED), PARTIAL, "UNDRIVEN_ENV"), KEEP);
}

#[test]
fn terminal_findings_override_earlier_failures() {
    // [Q3] No further reset is allowed after either terminal finding.
    for previous in [None, Some(PARTIAL), Some(FAILED)] {
        assert_eq!(decide(Mode::Continue, previous, FAILED, "IMPLEMENTATION_ERROR"), STOP);
        assert_eq!(decide(Mode::Continue, previous, "INVALID_TRACE", "MAP_NOT_TOTAL"), STOP);
        assert_eq!(decide(Mode::Continue, previous, "INVALID_TRACE", "UNMAPPED_FIELD"), STOP);
    }
}
