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

fn trace(spec: &Spec, rows: &[Vec<Val>], kind: &str, loop_start: Option<usize>, full: bool) -> Json {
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
        ("format".into(), Json::Str(if full { "full" } else { "diff" }.into())),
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
                let kind = match (out.status, out.phase.as_str()) {
                    ("INCONCLUSIVE", "ltl_completeness") => "completeness_witness",
                    ("INCONCLUSIVE", _) => "cti",
                    _ => "counterexample",
                };
                witness = trace(spec, rows, kind, out.loop_start, full);
                // A CTI can start in an unreachable state. A completeness witness is not a violation.
                if kind != "completeness_witness" {
                    let cex = agent::format_trace(spec, rows, out.loop_start, "Counterexample Trace:", true);
                    let opts = CheckOptions {
                        fmt: Fmt::Cex,
                        expect_violation: false,
                        check_init: kind != "cti",
                    };
                    match check_trace(source.text, &cex, source.base_dir, source.name, opts) {
                        Ok(report) if report.get("status").and_then(Out::as_str) == Some("PROPERTY_VIOLATED") => {
                            violated = report.get("violated_properties").map_or(Json::Null, property_json);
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
    let (scope, unmodeled) = agent::scope_contract(status, mode, steps.unwrap_or_default(), phase, len);
    let mut advice = hint(status, mode, phase).map(str::to_owned);
    let warning = warning.map(|msg| {
        let next = advice.take().map_or(String::new(), |s| format!("; then {s}"));
        advice = Some(format!("fix the `#:` annotation first ({msg}), else `trace check --from-cex` stops with ANNOTATION ERROR{next}"));
        format!("[xiryu] WARNING: {label}: the violation is not attributed (`violated` is null): `#:` annotation error {msg}")
    });
    let optional = |s: &str| if s.is_empty() { Json::Null } else { Json::Str(s.into()) };
    let rec = Json::Object(vec![
        ("spec".into(), Json::Str(label.into())),
        ("status".into(), Json::Str(status.into())),
        ("exit_code".into(), Json::Int(check_exit_code(status).into())),
        ("mode".into(), optional(mode)),
        ("steps".into(), steps.map_or(Json::Null, |n| Json::Int(n as i64))),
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

pub fn document(records: Vec<Json>) -> Json {
    let code = records
        .iter()
        .map(|r| r.get("exit_code").and_then(Json::as_i64).unwrap_or(2))
        .max()
        .unwrap_or(0);
    Json::Object(vec![
        ("schema".into(), Json::Str("xiryu-check/v1".into())),
        ("exit_code".into(), Json::Int(code)),
        ("results".into(), Json::Array(records)),
    ])
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::cli::{run_single_xry_check, tools};
    use crate::json::parse_json;

    #[test]
    fn core_reports_match_pre_cutover_goldens() {
        if tools::find_cadical().is_err() || tools::find_kernel("XIRYU_KERNEL", "xiryu-kernel").is_err() {
            assert!(std::env::var_os("CI").is_none() && std::env::var_os("XIRYU_REQUIRE_CADICAL").is_none());
            return;
        }
        let cases = parse_json(include_str!("../../../tests/golden/check_json.cases.json")).unwrap();
        let golden = parse_json(include_str!("../../../tests/golden/check_json.golden.json")).unwrap();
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
            let Json::Object(inputs) = files else { panic!() };
            for (name, input) in inputs {
                std::fs::write(dir.join(name), input.get("text").unwrap().as_str().unwrap()).unwrap();
            }
            let mut records = Vec::new();
            for name in args.into_iter().filter(|a| a.ends_with(".xry")) {
                let text = files.get(name).unwrap().get("text").unwrap().as_str().unwrap();
                let src = Source {
                    text,
                    base_dir: Some(&dir),
                    name: Some(name),
                };
                let result = run_single_xry_check(&dir.join(name), auto);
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
            let report = document(records);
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
