//! Compact core check reports (xiryu-check/v1, Issue #137 P5).
//! The caller controls when to publish a completed report and its diagnostics.
use super::{
    agent,
    tools::{check_exit_code, one_line, CliErr},
};
use crate::cnf::{Spec, Val};
use crate::json::Json;
use crate::trace_check::{check_trace, CheckOptions, Fmt, TraceError};
use crate::trace_json::Out;
use crate::verify::VerifyOutput;
use std::path::Path;

fn hint(status: &str, mode: &str, phase: &str) -> Option<&'static str> {
    Some(match status {
        "VERIFIED" => match mode {
            "bmc" => "bounded result: raise `steps`, or use `mode induction` for an unbounded proof",
            "ltl" => "bounded result: use `mode ltl_complete` (or raise `steps`) for an unbounded proof",
            _ => return None,
        },
        "VIOLATION" if matches!(mode, "ltl" | "ltl_complete") =>
            "the loop repeats forever without the goal: fix the actions so the goal is reached, or add fairness only if the environment guarantees it; replay with `trace check --from-cex`",
        "VIOLATION" => "fix the guard/effect of the transition into the last step, or the property if the run is legitimate; replay with `trace check --from-cex`",
        "INCONCLUSIVE" if phase == "ltl_completeness" => "raise `steps` or pass `--auto-steps`",
        "INCONCLUSIVE" => "add a helper `invariant` excluding the CTI's Step 0 (never as rule/assume), or raise `steps` / `--auto-steps`",
        "VACUOUS" if phase == "fair_run" => "fix fairness / deadlocks or raise `steps`: no fair infinite run exists, nothing was verified",
        "VACUOUS" => "fix the contradictory init / rule / assume lines: nothing was verified",
        "REJECTED" => "tool problem (kernel refused the certificate): report it, no conclusion either way",
        "SPEC ERROR" => "fix the spec at the reported file:line",
        _ => "fix the environment or arguments (see references/troubleshooting.md)",
    })
}

fn trace(
    spec: &Spec,
    rows: &[Vec<Val>],
    kind: &str,
    loop_start: Option<usize>,
    full: bool,
) -> Json {
    let state = |row: &[Val], prev: Option<&[Val]>| {
        Json::Object(
            spec.decls
                .iter()
                .zip(row)
                .enumerate()
                .filter(|(i, (_, v))| !prev.is_some_and(|p| p[*i] == **v))
                .map(|(_, (d, v))| (spec.public_name(&d.name).to_owned(), v.to_json()))
                .collect(),
        )
    };
    let mut fields = vec![
        ("kind".into(), Json::Str(kind.into())),
        (
            "format".into(),
            Json::Str(if full { "full" } else { "diff" }.into()),
        ),
        (
            "loop_start".into(),
            loop_start.map_or(Json::Null, |i| Json::Int(i as i64)),
        ),
    ];
    if full {
        fields.push((
            "states".into(),
            Json::Array(rows.iter().map(|r| state(r, None)).collect()),
        ));
    } else {
        fields.push(("initial".into(), state(&rows[0], None)));
        let changes = rows.windows(2).map(|w| state(&w[1], Some(&w[0]))).collect();
        fields.push(("changes".into(), Json::Array(changes)));
    }
    Json::Object(fields)
}

fn property_json(value: &Out) -> Json {
    match value {
        Out::Null => Json::Null,
        Out::Bool(v) => Json::Bool(*v),
        Out::Int(v) => Json::Int(*v),
        Out::Str(s) => Json::Str(s.clone()),
        Out::List(items) => Json::Array(items.iter().map(property_json).collect()),
        Out::Obj(fields) => Json::Object(
            fields
                .iter()
                .map(|(k, v)| ((*k).to_owned(), property_json(v)))
                .collect(),
        ),
    }
}

/// Source text is supplied by the caller so attribution can also replay a stream.
pub struct Source<'a> {
    pub text: &'a str,
    pub base_dir: Option<&'a Path>,
    pub name: Option<&'a str>,
}

/// Return the ordered record and any non-fatal annotation warning.
pub fn record(
    label: &str,
    result: Result<(&Spec, &VerifyOutput, Source<'_>), &CliErr>,
    full: bool,
) -> (Json, Option<String>) {
    let mut warning = None;
    let mut violated = Json::Null;
    let mut witness = Json::Null;
    let (status, mode, steps, phase, detail, error, len) = match result {
        Err(e) => {
            let (status, msg) = match e {
                CliErr::Spec(m) => ("SPEC ERROR", m),
                CliErr::Msg(m) => ("ERROR", m),
            };
            (status, "", None, "", "", Json::Str(one_line(msg)), None)
        }
        Ok((spec, out, source)) => {
            let rows = out.trace.as_deref().filter(|rows| !rows.is_empty());
            if let Some(rows) = rows {
                let kind = trace_kind(out.status, &out.phase);
                witness = trace(spec, rows, kind, out.loop_start, full);
                // A CTI can start in an unreachable state. A completeness witness is not a violation.
                if kind != "completeness_witness" {
                    let cex = agent::format_trace(
                        spec,
                        rows,
                        out.loop_start,
                        "Counterexample Trace:",
                        true,
                    );
                    let opts = CheckOptions {
                        fmt: Fmt::Cex,
                        expect_violation: false,
                        check_init: kind != "cti",
                    };
                    match check_trace(source.text, &cex, source.base_dir, source.name, opts) {
                        Ok(report)
                            if report.get("status").and_then(Out::as_str)
                                == Some("PROPERTY_VIOLATED") =>
                        {
                            violated = report
                                .get("violated_properties")
                                .map_or(Json::Null, property_json);
                        }
                        Err(TraceError::Annotation(e)) => warning = Some(one_line(&e.to_string())),
                        _ => {}
                    }
                }
            }
            (
                out.status,
                out.mode,
                Some(spec.steps),
                out.phase.as_str(),
                out.detail.as_str(),
                Json::Null,
                rows.map(<[_]>::len),
            )
        }
    };
    let (scope, unmodeled) =
        agent::scope_contract(status, mode, steps.unwrap_or_default(), phase, len);
    let mut advice = hint(status, mode, phase).map(str::to_owned);
    let warning = warning.map(|msg| {
        let next = advice.take().map_or(String::new(), |s| format!("; then {s}"));
        advice = Some(format!("fix the `#:` annotation first ({msg}), else `trace check --from-cex` stops with ANNOTATION ERROR{next}"));
        format!("[xiryu] WARNING: {label}: the violation is not attributed (`violated` is null): `#:` annotation error {msg}")
    });
    let optional = |s: &str| {
        if s.is_empty() {
            Json::Null
        } else {
            Json::Str(s.into())
        }
    };
    let rec = Json::Object(vec![
        ("spec".into(), Json::Str(label.into())),
        ("status".into(), Json::Str(status.into())),
        (
            "exit_code".into(),
            Json::Int(check_exit_code(status).into()),
        ),
        ("mode".into(), optional(mode)),
        (
            "steps".into(),
            steps.map_or(Json::Null, |n| Json::Int(n as i64)),
        ),
        ("phase".into(), optional(phase)),
        ("detail".into(), Json::Str(detail.into())),
        ("scope".into(), Json::Str(scope)),
        ("unmodeled".into(), Json::Str(unmodeled)),
        ("trace".into(), witness),
        ("violated".into(), violated),
        ("hint".into(), advice.map_or(Json::Null, Json::Str)),
        ("error".into(), error),
    ]);
    (rec, warning)
}

fn document(records: Vec<Json>, domain: Option<&str>) -> Json {
    let code = records
        .iter()
        .map(|r| r.get("exit_code").and_then(Json::as_i64).unwrap_or(2))
        .max()
        .unwrap_or(0);
    let schema = if domain.is_some() {
        "xiryu-domain-check/v1"
    } else {
        "xiryu-check/v1"
    };
    let mut fields = vec![
        ("schema".into(), Json::Str(schema.into())),
        ("exit_code".into(), Json::Int(code)),
    ];
    if let Some(name) = domain {
        fields.push((
            "domain".into(),
            Json::Str(super::tools::printable_str(name)),
        ));
    }
    fields.push(("results".into(), Json::Array(records)));
    Json::Object(fields)
}

fn domain_hint(
    status: &str,
    mode: &str,
    phase: &str,
    has_witness: bool,
    has_translator_trace: bool,
) -> Option<&'static str> {
    Some(match phase {
        "reference_budget" | "explicit_budget" => "no verdict: raise --reference-timeout (and --reference-memory for Python DSFLs) and rerun",
        "bounded_ltl_beyond_bound" => "raise `steps` or use `mode ltl_complete`: a fair counterexample exists beyond the bound",
        _ => match status {
            "VERIFIED" if matches!(mode, "bmc" | "ltl") => "bounded result: raise the spec's step bound (the DSFL's `steps` keyword, e.g. `horizon`), or use an unbounded mode if the DSFL offers one",
            "VIOLATION" if has_witness => "read the witness (domain terms): fix the spec so its last transition is not allowed, or the property if the run is legitimate; rerun",
            "VIOLATION" if has_translator_trace => "read translator_trace (translator-level .xry trace, not independently confirmed): fix the spec so its last transition is not allowed, or the property if the run is legitimate; rerun",
            "VIOLATION" => "fix the spec so the violated transition is not allowed, or the property if the run is legitimate; rerun",
            "DOMAIN MISMATCH" => "tool/DSFL problem: two independent implementations disagree; report it, no verdict either way",
            _ => return hint(status, mode, phase),
        }
    })
}

fn witness(rows: &[Json], title: &str, full: bool) -> Json {
    let loop_start = rows
        .iter()
        .position(|r| r.get("loop_start").and_then(Json::as_bool) == Some(true));
    let full = full || !agent::witness_diffable(rows);
    let mut fields = vec![
        ("title".into(), Json::Str(title.into())),
        (
            "format".into(),
            Json::Str(if full { "full" } else { "diff" }.into()),
        ),
        (
            "loop_start".into(),
            loop_start.map_or(Json::Null, |i| Json::Int(i as i64)),
        ),
    ];
    if full {
        fields.push(("steps".into(), Json::Array(rows.to_vec())));
    } else {
        fields.push(("initial".into(), rows[0].clone()));
        let changes = rows
            .windows(2)
            .map(|w| {
                let mut step: Vec<_> = agent::WITNESS_META_KEYS
                    .iter()
                    .chain(agent::WITNESS_DESCRIPTOR_KEYS.iter())
                    .filter_map(|k| w[1].get(k).map(|v| ((*k).to_owned(), v.clone())))
                    .collect();
                let set = agent::witness_state_items(&w[1])
                    .into_iter()
                    .filter(|(k, v)| w[0].get(k) != Some(*v))
                    .map(|(k, v)| (k.into(), v.clone()))
                    .collect();
                step.push(("set".into(), Json::Object(set)));
                Json::Object(step)
            })
            .collect();
        fields.push(("changes".into(), Json::Array(changes)));
    }
    Json::Object(fields)
}

pub(super) fn domain_record(
    label: &str,
    status: &str,
    resp: &Json,
    error: Option<&str>,
    full: bool,
    verbose: bool,
) -> Json {
    let field = |k| resp.get(k).and_then(Json::as_str).unwrap_or("");
    let array = |k| {
        resp.get(k)
            .and_then(Json::as_array)
            .filter(|a| !a.is_empty())
    };
    let mode = field("mode");
    let phase = field("phase");
    let steps = resp.get("steps").and_then(Json::as_i64);
    let assurance = field("assurance");
    let is_tier2_plugin = resp.get("frontend_plugin_mode").and_then(Json::as_str) == Some("tier2");
    let level = match assurance {
        "declarative_tv_explore" => "declarative+tv+explore",
        "declarative_tv" => "declarative+tv",
        "native_domain_tv_explore" => crate::verified_domain_spec::NATIVE_DOMAIN_ASSURANCE_TAG_EXPLORE,
        "native_domain_tv" => crate::verified_domain_spec::NATIVE_DOMAIN_ASSURANCE_TAG_TV_ONLY,
        other => other,
    };
    let w = array("reference_witness");
    let t = array("translator_trace");
    let (scope, unmodeled) = if error.is_some() {
        (
            "not a proof (no verdict)".to_owned(),
            "everything".to_owned(),
        )
    } else {
        let (sc, unm) = agent::domain_scope_contract_with_plugin(
            status,
            mode,
            steps.unwrap_or_default() as usize,
            phase,
            assurance,
            t.or(w).map(<[Json]>::len),
            is_tier2_plugin,
        );
        let unm = if let Some(dname) = resp
            .get("domain_name")
            .and_then(Json::as_str)
            .filter(|_| matches!(assurance, "native_domain_tv_explore" | "native_domain_tv"))
        {
            if is_tier2_plugin {
                format!(
                    "{unm}; residual correlated-misreading risk for external Tier 2 plugin {dname} (DRAT TV checks Path A == Path B on the parsed semantics, not against external runtime/specification intent)"
                )
            } else {
                let base_unm = agent::strip_generic_native_domain_risk(&unm);
                crate::verified_domain_registry::tier2_unmodeled_line(base_unm, dname)
            }
        } else {
            unm
        };
        (sc, unm)
    };
    let optional = |s: &str| {
        if s.is_empty() {
            Json::Null
        } else {
            Json::Str(s.into())
        }
    };
    let title = match field("witness_title") {
        "" => super::tools::REFERENCE_WITNESS_TITLE,
        s => s,
    };
    let translator_kind = resp
        .get("translator_trace_kind")
        .and_then(Json::as_str)
        .unwrap_or_else(|| trace_kind(status, phase));
    let translator = t.filter(|_| verbose || w.is_none()).map_or(Json::Null, |rows| {
        let mut fields = vec![
            ("kind".into(), Json::Str(translator_kind.into())),
            (
                "format".into(),
                Json::Str(if full { "full" } else { "diff" }.into()),
            ),
            (
                "loop_start".into(),
                resp.get("translator_loop_start")
                    .cloned()
                    .unwrap_or(Json::Null),
            ),
        ];
        if full {
            fields.push(("states".into(), Json::Array(rows.to_vec())));
        } else {
            fields.push(("initial".into(), rows[0].clone()));
            let changes = rows
                .windows(2)
                .map(|w| {
                    let Json::Object(pairs) = &w[1] else {
                        unreachable!()
                    };
                    Json::Object(
                        pairs
                            .iter()
                            .filter(|(k, v)| w[0].get(k) != Some(v))
                            .cloned()
                            .collect(),
                    )
                })
                .collect();
            fields.push(("changes".into(), Json::Array(changes)));
        }
        Json::Object(fields)
    });
    let frontend_origins: Vec<String> = resp
        .get("frontend_origins")
        .and_then(Json::as_array)
        .map(|arr| {
            arr.iter()
                .filter_map(Json::as_str)
                .map(str::to_owned)
                .collect()
        })
        .unwrap_or_default();
    let unmodeled = if error.is_some() {
        unmodeled
    } else {
        use crate::meta_origin_impl::DefaultMetaOriginPolicy;
        use crate::meta_origin_spec::MetaOriginPolicy;
        DefaultMetaOriginPolicy.apply_origin_to_unmodeled(&unmodeled, &frontend_origins)
    };
    let mut rec_fields = vec![
        ("spec".into(), Json::Str(label.into())),
        ("status".into(), Json::Str(status.into())),
        (
            "exit_code".into(),
            Json::Int(check_exit_code(status).into()),
        ),
        ("mode".into(), optional(mode)),
        ("steps".into(), steps.map_or(Json::Null, Json::Int)),
        ("phase".into(), optional(phase)),
        ("detail".into(), Json::Str(field("detail").into())),
        (
            "assurance".into(),
            if status == "REJECTED" {
                Json::Null
            } else {
                optional(level)
            },
        ),
        ("scope".into(), Json::Str(scope)),
        ("unmodeled".into(), Json::Str(unmodeled)),
        (
            "witness".into(),
            w.map_or(Json::Null, |rows| witness(rows, title, full)),
        ),
        ("translator_trace".into(), translator),
        (
            "hint".into(),
            domain_hint(status, mode, phase, w.is_some(), t.is_some())
                .map_or(Json::Null, |s| Json::Str(s.into())),
        ),
        (
            "error".into(),
            error.map_or(Json::Null, |s| Json::Str(s.into())),
        ),
    ];
    if is_tier2_plugin {
        let plugin_domain = resp
            .get("domain_name")
            .and_then(Json::as_str)
            .map_or(Json::Null, |d| Json::Str(d.into()));
        rec_fields.push((
            "frontend_plugin".into(),
            Json::Object(vec![
                (
                    "protocol".into(),
                    Json::Str(crate::frontend_plugin_spec::FRONTEND_PLUGIN_PROTOCOL.into()),
                ),
                ("mode".into(), Json::Str("tier2".into())),
                ("domain".into(), plugin_domain),
                ("sandboxed".into(), Json::Bool(false)),
                ("distinct_commands".into(), Json::Bool(true)),
            ]),
        ));
    }
    if !frontend_origins.is_empty() {
        rec_fields.push((
            "frontend_origins".into(),
            Json::Array(frontend_origins.into_iter().map(Json::Str).collect()),
        ));
    }
    Json::Object(rec_fields)
}

pub(crate) fn trace_kind(status: &str, phase: &str) -> &'static str {
    match (status, phase) {
        ("INCONCLUSIVE", "ltl_completeness") => "completeness_witness",
        ("INCONCLUSIVE", _) => "cti",
        _ => "counterexample",
    }
}

use crate::py_text::py_strerror;
use std::{fs, io::Read, process::ExitCode};

#[derive(Default)]
pub(super) struct Output<'a> {
    pub stdout: bool,
    pub file: Option<&'a str>,
    pub records: Vec<Json>,
}

impl Output<'_> {
    pub fn enabled(&self) -> bool {
        self.stdout || self.file.is_some()
    }

    pub fn probe(&self) -> Result<(), CliErr> {
        let Some(file) = self.file else { return Ok(()) };
        let path = Path::new(file);
        let dirs: Vec<_> = path
            .ancestors()
            .skip(1)
            .take_while(|d| !d.as_os_str().is_empty() && !d.exists())
            .collect();
        let existed = path.exists();
        let result = make_parent(file).and_then(|()| {
            fs::OpenOptions::new()
                .create(true)
                .append(true)
                .open(path)
                .map(|_| ())
                .map_err(|e| CliErr::msg(format!("cannot write {file}: {}", py_strerror(&e))))
        });
        if result.is_ok() && !existed && path.is_file() {
            let _ = fs::remove_file(path);
        }
        for d in dirs {
            let _ = fs::remove_dir(d);
        }
        result
    }

    pub fn finish(self, domain: Option<&str>, code: i32) -> ExitCode {
        if self.enabled() {
            let doc = document(self.records, domain);
            let payload = doc.to_json_string() + "\n";
            if let Some(file) = self.file {
                if let Err(e) = make_parent(file).and_then(|()| {
                    fs::write(file, &payload).map_err(|e| {
                        CliErr::msg(format!("cannot write {file}: {}", py_strerror(&e)))
                    })
                }) {
                    return e.print_and_exit();
                }
            }
            if self.stdout {
                print!("{payload}");
            }
        }
        ExitCode::from(code as u8)
    }
}

fn make_parent(file: &str) -> Result<(), CliErr> {
    if let Some(d) = Path::new(file)
        .parent()
        .filter(|p| !p.as_os_str().is_empty())
    {
        fs::create_dir_all(d).map_err(|e| {
            CliErr::msg(format!(
                "cannot write {file}: cannot create directory {}: {}",
                d.display(),
                py_strerror(&e)
            ))
        })?;
    }
    Ok(())
}

/// Attach an opt-in `evidence` object to a JSON result record (`--evidence`).
pub(super) fn push_evidence(rec: &mut Json, evidence: Json) {
    if let Json::Object(pairs) = rec {
        pairs.push(("evidence".into(), evidence));
    }
}

/// Attach `proof_bundle` metadata when exporting `--proof-bundle DIR` with JSON output.
pub(super) fn attach_proof_bundle(rec: &mut Json, summary: &crate::proof_bundle::BundleExportSummary) {
    if let Json::Object(pairs) = rec {
        pairs.push((
            "proof_bundle".into(),
            Json::Object(vec![
                ("schema".into(), Json::Str(summary.schema.into())),
                ("action".into(), Json::Str("export".into())),
                ("bundle_dir".into(), Json::Str(summary.bundle_dir.clone())),
                (
                    "manifest_sha256".into(),
                    Json::Str(summary.manifest_sha256.clone()),
                ),
                ("spec_sha256".into(), Json::Str(summary.spec_sha256.clone())),
                ("dependency_count".into(), Json::Int(summary.dep_count as i64)),
                (
                    "obligation_count".into(),
                    Json::Int(summary.obligation_count as i64),
                ),
                ("steps".into(), Json::Int(summary.steps as i64)),
            ]),
        ));
    }
}

/// Honest `(scope, unmodeled)` contract shared by `--recheck-bundle` human and JSON outputs.
pub(super) fn recheck_scope_contract(status: &str, steps: Option<usize>) -> (String, String) {
    match status {
        "VERIFIED" => {
            let n = steps.unwrap_or(0);
            let noun = if n == 1 { "step" } else { "steps" };
            (
                format!(
                    "bounded: saved BMC CNF/DRAT obligations for runs of <= {n} {noun} rechecked by xiryu-kernel against pinned manifest SHA-256 (kernel-certified), not a proof beyond {n} {noun} or of spec-to-CNF translation"
                ),
                format!(
                    "runs longer than {n} {noun}, spec-to-CNF translation soundness, initial-state non-vacuity, bundle producer authenticity, anything not declared in the spec"
                ),
            )
        }
        "REJECTED" => (
            "not a proof (no conclusion): xiryu-kernel rejected a saved proof bundle certificate"
                .to_owned(),
            "everything".to_owned(),
        ),
        _ => ("not a proof (no verdict)".to_owned(), "everything".to_owned()),
    }
}

/// Build one `xiryu-check/v1` result record for `--recheck-bundle`.
pub(super) fn recheck_record(
    bundle_label: &str,
    result: Result<&crate::proof_bundle::RecheckSummary, &CliErr>,
) -> Json {
    match result {
        Ok(sum) => {
            let rejected = sum.status == "REJECTED";
            let (scope, unmodeled) = recheck_scope_contract(sum.status, Some(sum.steps));
            let phase = if rejected {
                Json::Str(
                    sum.rejected_id
                        .clone()
                        .unwrap_or_else(|| "bmc".to_string()),
                )
            } else {
                Json::Null
            };
            let advice = if rejected {
                "tool problem (kernel refused saved DRAT proof): no conclusion; inspect bundle integrity"
            } else {
                "kernel rechecked saved CNF/DRAT proofs only; run `xiryu check SPEC.xry` to re-verify spec-to-CNF translation and non-vacuity"
            };
            Json::Object(vec![
                ("spec".into(), Json::Str(bundle_label.into())),
                ("status".into(), Json::Str(sum.status.into())),
                (
                    "exit_code".into(),
                    Json::Int(check_exit_code(sum.status).into()),
                ),
                ("mode".into(), Json::Str("bmc".into())),
                ("steps".into(), Json::Int(sum.steps as i64)),
                ("phase".into(), phase),
                ("detail".into(), Json::Str(sum.detail.clone())),
                ("scope".into(), Json::Str(scope)),
                ("unmodeled".into(), Json::Str(unmodeled)),
                ("trace".into(), Json::Null),
                ("violated".into(), Json::Null),
                ("hint".into(), Json::Str(advice.into())),
                ("error".into(), Json::Null),
                (
                    "proof_bundle".into(),
                    Json::Object(vec![
                        ("schema".into(), Json::Str(sum.schema.into())),
                        ("action".into(), Json::Str("recheck".into())),
                        ("bundle_dir".into(), Json::Str(bundle_label.into())),
                        (
                            "manifest_sha256".into(),
                            Json::Str(sum.manifest_sha256.clone()),
                        ),
                        ("spec_sha256".into(), Json::Str(sum.spec_sha256.clone())),
                        (
                            "spec_matched_live_input".into(),
                            sum.spec_matched_live_input
                                .map_or(Json::Null, Json::Bool),
                        ),
                        (
                            "obligation_count".into(),
                            Json::Int(sum.obligation_count as i64),
                        ),
                        (
                            "obligations_checked".into(),
                            Json::Int(sum.obligations_checked as i64),
                        ),
                        (
                            "drat_checked_obligations".into(),
                            Json::Int(sum.drat_checked_obligations as i64),
                        ),
                        (
                            "rejected_obligations".into(),
                            Json::Int(sum.rejected_obligations as i64),
                        ),
                        ("steps".into(), Json::Int(sum.steps as i64)),
                        ("rechecked_by_kernel_only".into(), Json::Bool(true)),
                    ]),
                ),
            ])
        }
        Err(e) => {
            let (status, msg) = match e {
                CliErr::Spec(m) => ("SPEC ERROR", one_line(m)),
                CliErr::Msg(m) => ("ERROR", one_line(m)),
            };
            let (scope, unmodeled) = recheck_scope_contract(status, None);
            Json::Object(vec![
                ("spec".into(), Json::Str(bundle_label.into())),
                ("status".into(), Json::Str(status.into())),
                ("exit_code".into(), Json::Int(2)),
                ("mode".into(), Json::Null),
                ("steps".into(), Json::Null),
                ("phase".into(), Json::Null),
                ("detail".into(), Json::Str(String::new())),
                ("scope".into(), Json::Str(scope)),
                ("unmodeled".into(), Json::Str(unmodeled)),
                ("trace".into(), Json::Null),
                ("violated".into(), Json::Null),
                (
                    "hint".into(),
                    hint(status, "", "").map_or(Json::Null, |s| Json::Str(s.into())),
                ),
                ("error".into(), Json::Str(msg)),
            ])
        }
    }
}

/// On argument refusal only, discard the last explicit report if its prefix identifies a check document.
pub(super) fn refused(args: &[String], err: CliErr) -> ExitCode {
    if !args
        .iter()
        .take_while(|a| a.as_str() != "--")
        .any(|a| matches!(super::split_flag(a).0, "--json" | "--json-out"))
    {
        return err.print_and_exit();
    }
    let mut path = None;
    for (i, a) in args.iter().take_while(|a| a.as_str() != "--").enumerate() {
        if let ("--json-out", inline) = super::split_flag(a) {
            path = inline.or_else(|| args.get(i + 1).map(String::as_str));
        }
    }
    if let Some(p) = path
        .filter(|s| !s.starts_with('-'))
        .map(Path::new)
        .filter(|p| p.is_file())
    {
        let mut head = [0u8; 40];
        if let Ok(n) = fs::File::open(p).and_then(|mut f| f.read(&mut head)) {
            if [
                r#"{"schema":"xiryu-check/v1","#,
                r#"{"schema":"xiryu-domain-check/v1","#,
            ]
            .iter()
            .any(|prefix| head[..n].starts_with(prefix.as_bytes()))
            {
                let _ = fs::remove_file(p);
            }
        }
    }
    let CliErr::Msg(msg) = err else {
        return err.print_and_exit();
    };
    if msg.starts_with("unrecognized arguments:") {
        eprint!("{}", super::trace_cmd::TOP_USAGE);
        eprintln!("xiryu: error: {msg}");
    } else {
        eprintln!(
            "usage: xiryu check [-h] [--auto-steps [MAX]] [--domain NAME]
                   [--frontend-plugin MANIFEST] [--emit-xry PATH] [-v]
                   [--no-cache] [--full-trace] [--json] [--json-out PATH]
                   [--evidence] [--proof-bundle DIR] [--recheck-bundle]
                   [--manifest-sha256 HEX] [--kernel PATH]
                   [--reference-timeout SECONDS] [--reference-memory MiB]
                   [--require-reference]
                   spec [spec ...]
xiryu check: error: {msg}"
        );
    }
    ExitCode::from(2)
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::cli::{run_single_xry_check, tools};
    use crate::json::parse_json;

    #[test]
    fn core_reports_match_pre_cutover_goldens() {
        if tools::find_cadical().is_err()
            || tools::find_kernel("XIRYU_KERNEL", "xiryu-kernel").is_err()
        {
            assert!(
                std::env::var_os("CI").is_none()
                    && std::env::var_os("XIRYU_REQUIRE_CADICAL").is_none()
            );
            return;
        }
        let cases =
            parse_json(include_str!("../../../tests/golden/check_json.cases.json")).unwrap();
        let golden =
            parse_json(include_str!("../../../tests/golden/check_json.golden.json")).unwrap();
        let dir = std::env::temp_dir().join(format!("xiryu-check-json-{}", std::process::id()));
        std::fs::create_dir_all(&dir).unwrap();
        for case in cases.get("cases").unwrap().as_array().unwrap() {
            let id = case.get("id").unwrap().as_str().unwrap();
            if id.starts_with("domain_") || id == "human_file" {
                continue;
            }
            let want = golden.get("cases").unwrap().get(id).unwrap();
            let args: Vec<_> = case
                .get("args")
                .unwrap()
                .as_array()
                .unwrap()
                .iter()
                .map(|a| a.as_str().unwrap())
                .collect();
            let full = args.contains(&"--full-trace");
            let auto = args
                .windows(2)
                .find(|w| w[0] == "--auto-steps")
                .map(|w| w[1].parse().unwrap());
            let files = case.get("files").unwrap();
            let Json::Object(inputs) = files else {
                panic!()
            };
            for (name, input) in inputs {
                std::fs::write(dir.join(name), input.get("text").unwrap().as_str().unwrap())
                    .unwrap();
            }
            let mut records = Vec::new();
            for name in args.into_iter().filter(|a| a.ends_with(".xry")) {
                let text = files
                    .get(name)
                    .unwrap()
                    .get("text")
                    .unwrap()
                    .as_str()
                    .unwrap();
                let src = Source {
                    text,
                    base_dir: Some(&dir),
                    name: Some(name),
                };
                let result = run_single_xry_check(&src, auto);
                let (rec, warning) = record(name, result.as_ref().map(|(s, v)| (s, v, src)), full);
                if id == "bad_annotation" {
                    assert_eq!(
                        warning.as_deref(),
                        want.get("stderr").unwrap().as_str().map(str::trim_end)
                    );
                } else {
                    assert_eq!(warning, None, "{id}");
                }
                records.push(rec);
            }
            let report = document(records, None);
            assert_eq!(report.get("exit_code"), want.get("rc"), "{id}");
            assert_eq!(
                report.to_json_string() + "\n",
                want.get("stdout").unwrap().as_str().unwrap(),
                "{id}"
            );
        }
        std::fs::remove_dir_all(dir).unwrap();
    }
}
