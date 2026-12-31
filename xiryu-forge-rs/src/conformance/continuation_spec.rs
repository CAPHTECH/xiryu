//! M22. Decide what to do after a case halts with a verdict.
//! The caller records the case itself regardless of this decision. Errors
//! without a verdict and the run-wide NEVER_APPLIED check stay outside it.

#[derive(Clone, Copy, Debug)]
pub(super) enum Mode {
    /// [Q1] Stop at the first violation. Continue past an incomplete case,
    /// keeping its report until a later case halts.
    Default,
    /// [Q1] Generated property tests stop even on INCOMPLETE.
    Pbt,
    /// [Q2] Fixed plan only. Start the next case from reset after an
    /// ordinary violation or INCOMPLETE. Keep the first violation, or
    /// the last incomplete case if no violation has occurred.
    Continue,
}

/// `decide(mode, previous, status, reason)` receives the status of the
/// current top-level finding (if any) and the incoming case's status and
/// reason. [Q3] INVALID_TRACE and IMPLEMENTATION_ERROR always stop and
/// take precedence over any earlier finding, even in Continue mode.
#[derive(Debug, PartialEq, Eq)]
pub(super) struct Decision {
    /// End the run instead of starting another episode.
    pub stop: bool,
    /// Use this case as the top-level finding.
    pub replace: bool,
}
