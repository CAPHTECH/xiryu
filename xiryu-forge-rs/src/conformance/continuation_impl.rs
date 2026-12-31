use super::continuation_spec::{Decision, Mode};

pub(super) fn decide(mode: Mode, previous: Option<&str>, status: &str, reason: &str) -> Decision {
    let stop = reason == "IMPLEMENTATION_ERROR"
        || match mode {
            Mode::Default => status != "INCOMPLETE",
            Mode::Pbt => true,
            Mode::Continue => !matches!(status, "CONFORMANCE_VIOLATED" | "INCOMPLETE"),
        };
    Decision {
        stop,
        replace: stop || previous != Some("CONFORMANCE_VIOLATED"),
    }
}
