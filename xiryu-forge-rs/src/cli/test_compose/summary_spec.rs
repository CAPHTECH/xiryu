//! M23. The host checks the plan, case identities, reason shapes, coverage
//! setting and exit code. This policy is only for generated strict probes.
//!
//! [Q3] `consistent(declared, continued, cases)` checks one ordered, nonempty
//! run. Each tuple is (status, reason). INCOMPLETE permits the next reset.
//! A violation stops unless continued. IMPLEMENTATION_ERROR and INVALID_TRACE
//! always stop. Exactly the suffix after a stop must be NOT_RUN. A strict
//! probe cannot produce NEVER_APPLIED. Reject unknown statuses.
//!
//! INVALID_TRACE takes precedence over violations, then INCOMPLETE. Only
//! an all-PASS run may declare CONFORMS or COVERAGE_INSUFFICIENT.
//!
//! [Q4] `combine(left, right)` takes two validated run statuses or two
//! validated case statuses. Return the stronger finding in the same order,
//! treating NOT_RUN and COVERAGE_INSUFFICIENT as INCOMPLETE. Only paired
//! PASS or paired CONFORMS gives CONFORMS.
pub(in crate::cli) type CaseStatus<'a> = (&'a str, Option<&'a str>);
