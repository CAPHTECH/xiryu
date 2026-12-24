//! Declarative projection (`xiryu-trace-map/v1`) from structured JSON / JSONL logs to
//! `xiryu trace check` (Issue #364). Reuses `conformance::Obs` so field coverage, `ignore`,
//! `object(...)`, `[ghost]`, static type/range validation, and fail-closed `MAP_NOT_TOTAL` /
//! `UNMAPPED_FIELD` errors share one implementation with `trace refine` and `conformance`.
//!
//! Hidden variables and `rank` are intentionally rejected: every declared variable of the spec
//! must be mapped. Use `xiryu trace refine` with `obs.toml` when variables are unobserved.

use std::collections::{BTreeSet, HashMap};

use xiryu_decl_ir::toml::{parse_toml, TomlVal};

use crate::conformance::expr::{self, Allow, Env, Expr, JPath, Root, Seg, MAX_AGGREGATE_STEPS};
use crate::conformance::value::{Fault, V};
use crate::conformance::{ConfErr, Ghosts, Miss, Names, Obs, Target};
use crate::py_text::PyInt;
use crate::trace_check::{projection_invalid_report, CheckOptions, Fmt, TraceError};
use crate::trace_input::{int_literal, ParsedTrace, RawStep, R};
use crate::trace_json::{jrepr, loads, Out, PyVal};

pub const TRACE_MAP_SCHEMA: &str = "xiryu-trace-map/v1";

const TOP_KEYS: [&str; 12] = [
    "schema",
    "records",
    "partition_by",
    "action",
    "init_action",
    "actions",
    "unmapped_fields",
    "ignore",
    "map",
    "ghost",
    "hidden",
    "rank",
];

fn conf_err_text(e: ConfErr) -> String {
    match e {
        ConfErr::Msg(m) | ConfErr::Limit(_, m) | ConfErr::Unsupported(m) | ConfErr::Annotation(m) => m,
        ConfErr::Cli(crate::cli::tools::CliErr::Spec(m) | crate::cli::tools::CliErr::Msg(m)) => m,
    }
}

pub struct TraceMap {
    obs: Obs,
    records: Option<JPath>,
    partition_by: Option<JPath>,
    action: Option<Expr>,
    init_action: Option<String>,
    actions: Option<HashMap<String, String>>,
}

impl TraceMap {
    pub fn load(text: &str, source: &str, names: &Names) -> Result<Self, TraceError> {
        let doc = parse_toml(text.strip_prefix('\u{feff}').unwrap_or(text))
            .map_err(|e| TraceError::Error(format!("{source}: invalid TOML ({} at line {})", e.msg, e.line)))?;
        let top = doc.as_table().unwrap_or(&[]);
        let extra: BTreeSet<&str> = top
            .iter()
            .map(|e| e.0.as_str())
            .filter(|k| !TOP_KEYS.contains(k) && *k != "@rank")
            .collect();
        if !extra.is_empty() {
            let shown: Vec<&str> = extra.into_iter().collect();
            return Err(TraceError::Error(format!(
                "{source}: unknown top-level key(s) {}",
                shown.join(", ")
            )));
        }
        if doc.get("schema").and_then(TomlVal::as_str) != Some(TRACE_MAP_SCHEMA) {
            return Err(TraceError::Error(format!(
                "{source}: `schema = \"{TRACE_MAP_SCHEMA}\"` is required"
            )));
        }

        let mut extra_cover: Vec<Vec<Seg>> = Vec::new();
        let records = match doc.get("records") {
            None => None,
            Some(v) => {
                let Some(src) = v.as_str() else {
                    return Err(TraceError::Error(format!("{source}: `records` must be a JSON path string")));
                };
                match expr::parse(src, &format!("{source} records"), Allow::default())
                    .map_err(TraceError::Error)?
                {
                    Expr::Path(p) if p.root == Root::Cur && !p.segs.is_empty() => Some(p),
                    _ => {
                        return Err(TraceError::Error(format!(
                            "{source}: `records` must be a `$.field...` path (not `$` itself)"
                        )));
                    }
                }
            }
        };

        let partition_by = match doc.get("partition_by") {
            None => None,
            Some(v) => {
                let Some(src) = v.as_str() else {
                    return Err(TraceError::Error(format!("{source}: `partition_by` must be a JSON path string")));
                };
                match expr::parse(src, &format!("{source} partition_by"), Allow::default())
                    .map_err(TraceError::Error)?
                {
                    Expr::Path(p) if p.root == Root::Cur && !p.segs.is_empty() => {
                        extra_cover.push(p.segs.clone());
                        Some(p)
                    }
                    _ => {
                        return Err(TraceError::Error(format!(
                            "{source}: `partition_by` must be a `$.field...` path (not `$` itself)"
                        )));
                    }
                }
            }
        };

        let action = match doc.get("action") {
            None => None,
            Some(v) => {
                let Some(src) = v.as_str() else {
                    return Err(TraceError::Error(format!("{source}: `action` must be an expression string")));
                };
                let parsed = expr::parse(src, &format!("{source} action"), Allow::default())
                    .map_err(TraceError::Error)?;
                for node in parsed.walk() {
                    if let Expr::Path(JPath { root: Root::Cur, segs, .. }) = node {
                        extra_cover.push(segs.clone());
                    }
                }
                Some(parsed)
            }
        };

        let init_action = match doc.get("init_action") {
            None => None,
            Some(v) => {
                if action.is_none() {
                    return Err(TraceError::Error(format!(
                        "{source}: `init_action` requires `action` to be specified"
                    )));
                }
                let Some(s) = v.as_str() else {
                    return Err(TraceError::Error(format!("{source}: `init_action` must be a string")));
                };
                Some(s.to_owned())
            }
        };

        let actions = match doc.get("actions") {
            None => None,
            Some(v) => {
                if action.is_none() {
                    return Err(TraceError::Error(format!(
                        "{source}: `[actions]` requires `action` to be specified"
                    )));
                }
                let Some(tbl) = v.as_table() else {
                    return Err(TraceError::Error(format!("{source}: `[actions]` must be a table")));
                };
                let mut map = HashMap::with_capacity(tbl.len());
                for (raw_act, val) in tbl {
                    let Some(target) = val.as_str() else {
                        return Err(TraceError::Error(format!(
                            "{source} [actions] {}: target must be a string",
                            jrepr(raw_act)
                        )));
                    };
                    let Some(&idx) = names.action_in.get(target) else {
                        return Err(TraceError::Error(format!(
                            "{source} [actions] {}: undeclared spec action {}",
                            jrepr(raw_act),
                            jrepr(target)
                        )));
                    };
                    map.insert(raw_act.clone(), names.actions[idx].clone());
                }
                Some(map)
            }
        };

        let obs = Obs::load_from_doc(&doc, source, names, false, extra_cover)
            .map_err(|e| TraceError::Error(conf_err_text(e)))?;

        Ok(Self { obs, records, partition_by, action, init_action, actions })
    }

    /// Parse raw JSON / JSONL records and run projection + `check_fn` per trace/partition.
    pub fn check_with<F>(
        &self,
        trace_text: &str,
        names: &Names,
        ltl: bool,
        opts: CheckOptions,
        check_fn: F,
    ) -> Result<Out, TraceError>
    where
        F: Fn(&ParsedTrace, CheckOptions) -> R<Out>,
    {
        let (records, loop_start) = match self.parse_raw_records(trace_text, opts.fmt)? {
            RawInput::Records(recs, ls) => (recs, ls),
            RawInput::Invalid { reason, step, detail } => {
                return Ok(projection_invalid_report(reason, step, detail, opts.check_init, ltl));
            }
        };

        if let Some(ref part_path) = self.partition_by {
            if loop_start.is_some() {
                return Err(TraceError::Error(
                    "trace JSON: `loop_start` cannot be combined with `partition_by`".to_owned(),
                ));
            }
            let partitions = match split_partitions(records, part_path) {
                Ok(ps) => ps,
                Err((reason, step, detail)) => {
                    return Ok(projection_invalid_report(reason, step, detail, opts.check_init, ltl));
                }
            };
            let raw_opts = CheckOptions { expect_violation: false, ..opts };
            let mut results: Vec<(String, Out)> = Vec::with_capacity(partitions.len());
            for (pid, recs) in partitions {
                let rep = self.check_one_sequence(&recs, None, names, ltl, raw_opts, &check_fn, Some(&pid))?;
                results.push((pid, rep));
            }
            return Ok(aggregate_partitions(results, opts.expect_violation));
        }

        self.check_one_sequence(&records, loop_start, names, ltl, opts, &check_fn, None)
    }

    fn parse_raw_records(&self, trace_text: &str, fmt: Fmt) -> Result<RawInput, TraceError> {
        match fmt {
            Fmt::Jsonl => {
                let mut records = Vec::new();
                for (lineno, line) in trace_text.lines().enumerate() {
                    if line.trim().is_empty() {
                        continue;
                    }
                    let val = loads(line).map_err(|e| {
                        TraceError::Error(e.message(&format!("trace JSONL line {}", lineno + 1)))
                    })?;
                    if !matches!(val, PyVal::Dict(_)) {
                        return Err(TraceError::Error(format!(
                            "trace JSONL line {}: record must be a JSON object",
                            lineno + 1
                        )));
                    }
                    records.push(val);
                }
                if records.is_empty() {
                    return Err(TraceError::Error("trace JSONL: trace must contain at least 1 record".to_owned()));
                }
                Ok(RawInput::Records(records, None))
            }
            Fmt::Json => {
                let doc = loads(trace_text).map_err(|e| TraceError::Error(e.message("trace JSON")))?;
                if let Some(ref rec_path) = self.records {
                    let work = std::cell::Cell::new(MAX_AGGREGATE_STEPS);
                    let env = Env { cur: &doc, prev: None, ghosts: &[], elems: vec![], work: &work };
                    let Ok(target) = env.resolve(rec_path) else {
                        return Ok(RawInput::Invalid {
                            reason: "MAP_NOT_TOTAL",
                            step: 0,
                            detail: format!("`records` path {} is missing", rec_path.text),
                        });
                    };
                    let PyVal::List(items) = target else {
                        return Ok(RawInput::Invalid {
                            reason: "MAP_NOT_TOTAL",
                            step: 0,
                            detail: format!(
                                "`records` path {} must be a JSON array, got {}",
                                rec_path.text,
                                V::from(target).kind()
                            ),
                        });
                    };
                    if items.is_empty() {
                        return Err(TraceError::Error(format!(
                            "trace JSON: `records` at {} must contain at least 1 record",
                            rec_path.text
                        )));
                    }
                    for (idx, item) in items.iter().enumerate() {
                        if !matches!(item, PyVal::Dict(_)) {
                            return Err(TraceError::Error(format!(
                                "trace JSON: record {idx} at {} must be a JSON object",
                                rec_path.text
                            )));
                        }
                    }
                    return Ok(RawInput::Records(items.clone(), None));
                }
                match &doc {
                    PyVal::List(items) => {
                        if items.is_empty() {
                            return Err(TraceError::Error("trace JSON: trace must contain at least 1 record".to_owned()));
                        }
                        for (idx, item) in items.iter().enumerate() {
                            if !matches!(item, PyVal::Dict(_)) {
                                return Err(TraceError::Error(format!(
                                    "trace JSON: record {idx} must be a JSON object"
                                )));
                            }
                        }
                        Ok(RawInput::Records(items.clone(), None))
                    }
                    PyVal::Dict(entries) => {
                        let extra: BTreeSet<&str> = entries
                            .iter()
                            .map(|(k, _)| k.as_str())
                            .filter(|k| *k != "steps" && *k != "loop_start")
                            .collect();
                        if !extra.is_empty() {
                            let shown: Vec<&str> = extra.into_iter().collect();
                            return Err(TraceError::Error(format!(
                                "trace JSON: unknown top-level key(s) {} (use `records = \"$.path\"` in the map file for custom wrappers)",
                                shown.join(", ")
                            )));
                        }
                        let mut steps_val = None;
                        let mut loop_start = None;
                        for (k, v) in entries {
                            match k.as_str() {
                                "steps" => steps_val = Some(v),
                                "loop_start" => match v {
                                    PyVal::Null => loop_start = None,
                                    PyVal::Int(n) => loop_start = Some(n.clone()),
                                    other => {
                                        return Err(TraceError::Error(format!(
                                            "trace JSON `loop_start`: expected integer, got {}",
                                            other.type_name()
                                        )));
                                    }
                                },
                                _ => {}
                            }
                        }
                        let Some(PyVal::List(items)) = steps_val else {
                            return Err(TraceError::Error("trace JSON: `steps` must be a non-empty list".to_owned()));
                        };
                        if items.is_empty() {
                            return Err(TraceError::Error("trace JSON: trace must contain at least 1 record".to_owned()));
                        }
                        for (idx, item) in items.iter().enumerate() {
                            if !matches!(item, PyVal::Dict(_)) {
                                return Err(TraceError::Error(format!(
                                    "trace JSON: record {idx} must be a JSON object"
                                )));
                            }
                        }
                        Ok(RawInput::Records(items.clone(), loop_start))
                    }
                    _ => Err(TraceError::Error(
                        "trace JSON: top-level value must be an array of objects or an object with `steps`".to_owned(),
                    )),
                }
            }
            Fmt::Cex => Err(TraceError::Error("--map cannot be used with --from-cex".to_owned())),
        }
    }

    #[allow(clippy::too_many_arguments)]
    fn check_one_sequence<F>(
        &self,
        records: &[PyVal],
        loop_start: Option<PyInt>,
        names: &Names,
        ltl: bool,
        opts: CheckOptions,
        check_fn: &F,
        partition_id: Option<&str>,
    ) -> Result<Out, TraceError>
    where
        F: Fn(&ParsedTrace, CheckOptions) -> R<Out>,
    {
        let mut steps = Vec::with_capacity(records.len());
        let mut prev_state: Option<(&PyVal, Ghosts)> = None;
        for (t, raw) in records.iter().enumerate() {
            let at = match partition_id {
                Some(pid) => format!("partition {} step {t}", jrepr(pid)),
                None => format!("step {t}"),
            };
            let prev_ref = prev_state.as_ref().map(|(p, g)| (*p, g));
            let image = match self.obs.project(raw, prev_ref, names, &at) {
                Ok(img) => img,
                Err(Miss::Step(reason, detail)) => {
                    return Ok(projection_invalid_report(
                        reason,
                        t,
                        format!("{at}: {detail}"),
                        opts.check_init,
                        ltl,
                    ));
                }
                Err(Miss::Error(detail)) => return Err(TraceError::Error(detail)),
            };
            let action = match self.project_action(raw, t, names, &at)? {
                ActionProj::Ok(a) => a,
                ActionProj::Invalid(reason, detail) => {
                    return Ok(projection_invalid_report(
                        reason,
                        t,
                        format!("{at}: {detail}"),
                        opts.check_init,
                        ltl,
                    ));
                }
            };
            let state = image_to_raw_state(&image.state, names);
            prev_state = Some((raw, image.ghosts));
            steps.push(RawStep { state, action });
        }
        let parsed = ParsedTrace { steps, loop_start };
        check_fn(&parsed, opts).map_err(TraceError::from)
    }

    fn project_action(&self, raw: &PyVal, t: usize, names: &Names, at: &str) -> Result<ActionProj, TraceError> {
        let Some(ref act_expr) = self.action else {
            return Ok(ActionProj::Ok(None));
        };
        let work = std::cell::Cell::new(MAX_AGGREGATE_STEPS);
        let mut env = Env { cur: raw, prev: None, ghosts: &[], elems: vec![], work: &work };
        let val = match act_expr {
            Expr::Path(p) => match env.resolve(p) {
                Ok(v) => V::from(v),
                Err(Fault::Undefined(_)) => V::Null,
                Err(f) => return Err(TraceError::Error(format!("{at}: action: {}", fault_text(f)))),
            },
            _ => expr::eval(act_expr, &mut env)
                .map_err(|f| TraceError::Error(format!("{at}: action: {}", fault_text(f))))?,
        };
        match val {
            V::Null => Ok(ActionProj::Ok(None)),
            V::Str(s) => {
                if t == 0 {
                    if self.init_action.as_deref() == Some(s.as_ref()) {
                        return Ok(ActionProj::Ok(None));
                    }
                    return Ok(ActionProj::Invalid(
                        "UNEXPECTED_INIT_ACTION",
                        format!("unexpected action {} at step 0 (set `init_action` in map file if intentional)", jrepr(s.as_ref())),
                    ));
                }
                if let Some(ref tbl) = self.actions {
                    match tbl.get(s.as_ref()) {
                        Some(canon) => Ok(ActionProj::Ok(Some(canon.clone()))),
                        None => Ok(ActionProj::Invalid(
                            "UNMAPPED_ACTION",
                            format!("unmapped action {} (not listed in `[actions]`)", jrepr(s.as_ref())),
                        )),
                    }
                } else {
                    match names.action_in.get(s.as_ref()) {
                        Some(&i) => Ok(ActionProj::Ok(Some(names.actions[i].clone()))),
                        None => Ok(ActionProj::Invalid(
                            "UNMAPPED_ACTION",
                            format!("undeclared action {}", jrepr(s.as_ref())),
                        )),
                    }
                }
            }
            other => Ok(ActionProj::Invalid(
                "MAP_NOT_TOTAL",
                format!("`action` must evaluate to string or null, got {}", other.kind()),
            )),
        }
    }
}

enum RawInput {
    Records(Vec<PyVal>, Option<PyInt>),
    Invalid { reason: &'static str, step: usize, detail: String },
}

enum ActionProj {
    Ok(Option<String>),
    Invalid(&'static str, String),
}

fn fault_text(f: Fault) -> String {
    match f {
        Fault::Undefined(p) => format!("JSON path {p} is undefined (guard it with exists()/coalesce())"),
        Fault::Type(e) => format!("type error: {e}"),
        Fault::NotTotal(e) | Fault::Limit(e) => e,
    }
}

fn image_to_raw_state(state: &[u32], names: &Names) -> Vec<(String, PyVal)> {
    names
        .vars
        .iter()
        .zip(&names.targets)
        .zip(state)
        .map(|((var, target), &val)| {
            let pv = match target {
                Target::Bool => PyVal::Bool(val == 1),
                Target::Int(lo, _) => {
                    let n = lo + i64::from(val);
                    PyVal::Int(int_literal(&n.to_string()).unwrap_or(PyInt { neg: false, digits: String::new() }))
                }
                Target::Enum { shown, .. } => PyVal::Str(shown[val as usize].clone()),
            };
            (var.clone(), pv)
        })
        .collect()
}

fn split_partitions(
    records: Vec<PyVal>,
    path: &JPath,
) -> Result<Vec<(String, Vec<PyVal>)>, (&'static str, usize, String)> {
    let mut order: Vec<String> = Vec::new();
    let mut by_id: HashMap<String, Vec<PyVal>> = HashMap::new();
    for (idx, rec) in records.into_iter().enumerate() {
        let work = std::cell::Cell::new(MAX_AGGREGATE_STEPS);
        let env = Env { cur: &rec, prev: None, ghosts: &[], elems: vec![], work: &work };
        let Ok(v) = env.resolve(path) else {
            return Err((
                "MAP_NOT_TOTAL",
                idx,
                format!("record {idx}: `partition_by` path {} is missing", path.text),
            ));
        };
        let key = match v {
            PyVal::Str(s) => s.clone(),
            PyVal::Int(n) => {
                if n.digits.is_empty() {
                    "0".to_owned()
                } else if n.neg {
                    format!("-{}", n.digits)
                } else {
                    n.digits.clone()
                }
            }
            PyVal::Bool(b) => b.to_string(),
            other => {
                return Err((
                    "MAP_NOT_TOTAL",
                    idx,
                    format!(
                        "record {idx}: `partition_by` path {} must be string, integer, or boolean, got {}",
                        path.text,
                        other.type_name()
                    ),
                ));
            }
        };
        if !by_id.contains_key(&key) {
            order.push(key.clone());
        }
        by_id.entry(key).or_default().push(rec);
    }
    Ok(order.into_iter().map(|k| { let v = by_id.remove(&k).unwrap_or_default(); (k, v) }).collect())
}

fn aggregate_partitions(results: Vec<(String, Out)>, expect_violation: bool) -> Out {
    let total = results.len() as i64;
    let first_invalid = results.iter().find(|(_, r)| r.get("status").and_then(Out::as_str) == Some("INVALID_TRACE"));
    let first_violated = results.iter().find(|(_, r)| r.get("status").and_then(Out::as_str) == Some("PROPERTY_VIOLATED"));

    let (chosen_idx, exit_code, failed_partition) = if let Some((pid, _)) = first_invalid {
        let idx = results.iter().position(|(k, _)| k == pid).unwrap_or(0);
        (idx, 5i64, Some(pid.clone()))
    } else if let Some((pid, _)) = first_violated {
        let idx = results.iter().position(|(k, _)| k == pid).unwrap_or(0);
        (idx, if expect_violation { 0i64 } else { 1i64 }, Some(pid.clone()))
    } else {
        (0, if expect_violation { 1i64 } else { 0i64 }, None)
    };

    let summaries: Vec<Out> = results
        .iter()
        .map(|(pid, r)| {
            let n_steps = match r.get("steps") {
                Some(Out::List(xs)) => xs.len() as i64,
                _ => 0,
            };
            let inv = match r.get("invalid_step") {
                Some(Out::Int(i)) => Out::Int(*i),
                _ => Out::Null,
            };
            let reason = match r.get("reason_code") {
                Some(Out::Str(s)) => Out::Str(s.clone()),
                _ => Out::Null,
            };
            Out::Obj(vec![
                ("id", Out::Str(pid.clone())),
                ("status", Out::Str(r.get("status").and_then(Out::as_str).unwrap_or("").to_owned())),
                ("exit_code", Out::Int(r.get("exit_code").and_then(|v| match v { Out::Int(i) => Some(*i), _ => None }).unwrap_or(2))),
                ("steps", Out::Int(n_steps)),
                ("invalid_step", inv),
                ("reason_code", reason),
            ])
        })
        .collect();

    let mut base = results.into_iter().nth(chosen_idx).map(|(_, r)| r).unwrap_or(Out::Obj(vec![]));
    if let Out::Obj(items) = &mut base {
        if let Some((_, slot)) = items.iter_mut().find(|(k, _)| *k == "exit_code") {
            *slot = Out::Int(exit_code);
        }
        items.push(("partition_count", Out::Int(total)));
        items.push(("failed_partition", Out::opt_str(failed_partition.as_deref())));
        items.push(("partitions", Out::List(summaries)));
    }
    base
}
