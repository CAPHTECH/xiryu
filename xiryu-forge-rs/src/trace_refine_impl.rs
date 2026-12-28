//! Volatile BoDD Phase B implementation stub for [`crate::trace_refine_spec::TraceRefineEngine`]
//! (Issue #457 Step 1: native serial `xiryu trace refine`).
//!
//! Phase A intentionally leaves every method as an empty `todo!()` Hole stub.
//! Implement from scratch in Phase B against `trace_refine_spec.rs` and
//! `tests/trace_refine_conformance.rs`.

use crate::trace_refine_spec::{
    DispatchDecision, KernelCertifier, RefineRequest, ReportSink, SpecLoader, TraceRefineEngine,
    TraceRefineError, TraceRefineReport,
};

/// Default implementation of [`TraceRefineEngine`].
#[derive(Debug, Clone, Copy, Default)]
pub struct DefaultTraceRefineEngine;

impl TraceRefineEngine for DefaultTraceRefineEngine {
    fn classify_dispatch(&self, _argv: &[String]) -> DispatchDecision {
        todo!("ASSUMPTION_NEEDED: Phase B implementation of CPython argparse dispatch and --concurrent routing")
    }

    fn run(
        &self,
        _req: &RefineRequest,
        _loader: &dyn SpecLoader,
        _certifier: &dyn KernelCertifier,
        _sink: &dyn ReportSink,
    ) -> Result<TraceRefineReport, TraceRefineError> {
        todo!("ASSUMPTION_NEEDED: Phase B implementation of serial trace refinement engine")
    }

    fn format_text_report(&self, _report: &TraceRefineReport) -> String {
        todo!("ASSUMPTION_NEEDED: Phase B implementation of trace refine text report formatter")
    }

    fn render_json(&self, _report: &TraceRefineReport, _compact: bool) -> String {
        todo!("ASSUMPTION_NEEDED: Phase B implementation of xiryu-trace-refine/v1 JSON renderer")
    }
}
