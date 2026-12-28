//! Disposable BoDD Phase B implementation stub for
//! [`crate::trace_concurrent_spec::ConcurrentTraceEngine`] (Issue #457 Step 3/3: native Rust
//! `xiryu trace refine --concurrent`).
//!
//! Phase A contains empty Hole stubs only. Implement from scratch in Phase B against the frozen
//! `trace_concurrent_spec.rs` and `tests/trace_concurrent_conformance.rs`.

use crate::trace_concurrent_spec::{
    ConcurrentDispatch, ConcurrentError, ConcurrentKernelCertifier, ConcurrentReport,
    ConcurrentReportSink, ConcurrentRequest, ConcurrentSpecLoader, ConcurrentTraceEngine,
};

/// Default implementation of [`ConcurrentTraceEngine`].
#[derive(Debug, Clone, Copy, Default)]
pub struct DefaultConcurrentTraceEngine;

impl ConcurrentTraceEngine for DefaultConcurrentTraceEngine {
    fn classify_dispatch(&self, _argv: &[String]) -> ConcurrentDispatch {
        todo!("ASSUMPTION_NEEDED: Phase B implementation")
    }

    fn run(
        &self,
        _req: &ConcurrentRequest,
        _loader: &dyn ConcurrentSpecLoader,
        _certifier: &dyn ConcurrentKernelCertifier,
        _sink: &dyn ConcurrentReportSink,
    ) -> Result<ConcurrentReport, ConcurrentError> {
        todo!("ASSUMPTION_NEEDED: Phase B implementation")
    }

    fn format_text_report(&self, _report: &ConcurrentReport) -> String {
        todo!("ASSUMPTION_NEEDED: Phase B implementation")
    }

    fn render_json(&self, _report: &ConcurrentReport, _compact: bool) -> String {
        todo!("ASSUMPTION_NEEDED: Phase B implementation")
    }
}
