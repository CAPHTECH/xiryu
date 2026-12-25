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

const TOP_KEYS: [&str; 13] = [
    "schema",
    "records",
    "partition_by",
    "action",
    "init_action",
    "actions",
    "require_actions",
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

#[derive(Default, Clone)]
struct ProjectionStats {
    input_records: usize,
    projected_records: usize,
    skipped_records: usize,
    action_mapped: bool,
    transition_records: usize,
    matched_action_records: usize,
    unmatched_action_records: usize,
    partition_count: Option<usize>,
}

impl ProjectionStats {
    fn to_out(&self) -> Out {
        Out::Obj(vec![
            ("input_records", Out::Int(self.input_records as i64)),
            ("projected_records", Out::Int(self.projected_records as i64)),
            ("skipped_records", Out::Int(self.skipped_records as i64)),
            ("action_mapped", Out::Bool(self.action_mapped)),
            ("transition_records", Out::Int(self.transition_records as i64)),
            ("matched_action_records", Out::Int(self.matched_action_records as i64)),
            ("unmatched_action_records", Out::Int(self.unmatched_action_records as i64)),
            ("partition_count", Out::opt_int(self.partition_count)),
        ])
    }
}

#[derive(Clone)]
struct CoverageStats {
    declared_actions: Vec<String>,
    observed_actions: BTreeSet<String>,
    inferred_action_steps: usize,
    required_actions: Vec<String>,
    declared_states: Option<Vec<String>>,
    observed_states: BTreeSet<String>,
}

impl CoverageStats {
    fn empty(names: &Names, required_actions: &[String]) -> Self {
        let declared_states = names.vars.iter().position(|v| v == "state").and_then(|i| match &names.targets[i] {
            Target::Enum { shown, .. } => Some(shown.clone()),
            _ => None,
        });
        Self {
            declared_actions: names.actions.clone(),
            observed_actions: BTreeSet::new(),
            inferred_action_steps: 0,
            required_actions: required_actions.to_vec(),
            declared_states,
            observed_states: BTreeSet::new(),
        }
    }

    fn merge(&mut self, other: &Self) {
        self.observed_actions.extend(other.observed_actions.iter().cloned());
        self.inferred_action_steps += other.inferred_action_steps;
        self.observed_states.extend(other.observed_states.iter().cloned());
    }

    fn unobserved_actions(&self) -> Vec<String> {
        self.declared_actions
            .iter()
            .filter(|a| !self.observed_actions.contains(*a))
            .cloned()
            .collect()
    }

    fn observed_actions_ordered(&self) -> Vec<String> {
        self.declared_actions
            .iter()
            .filter(|a| self.observed_actions.contains(*a))
            .cloned()
            .collect()
    }

    fn missing_required_actions(&self) -> Vec<String> {
        self.required_actions
            .iter()
            .filter(|a| !self.observed_actions.contains(*a))
            .cloned()
            .collect()
    }

    fn to_out(&self) -> Out {
        let str_list = |xs: &[String]| Out::List(xs.iter().map(|s| Out::Str(s.clone())).collect());
        let (obs_states, unobs_states) = match &self.declared_states {
            Some(declared) => {
                let obs: Vec<String> = declared.iter().filter(|s| self.observed_states.contains(*s)).cloned().collect();
                let unobs: Vec<String> = declared.iter().filter(|s| !self.observed_states.contains(*s)).cloned().collect();
                (str_list(&obs), str_list(&unobs))
            }
            None => (Out::Null, Out::Null),
        };
        Out::Obj(vec![
            ("declared_actions", str_list(&self.declared_actions)),
            ("observed_actions", str_list(&self.observed_actions_ordered())),
            ("unobserved_actions", str_list(&self.unobserved_actions())),
            ("inferred_action_steps", Out::Int(self.inferred_action_steps as i64)),
            ("required_actions", str_list(&self.required_actions)),
            ("missing_required_actions", str_list(&self.missing_required_actions())),
            ("observed_states", obs_states),
            ("unobserved_states", unobs_states),
        ])
    }
}

pub struct TraceMap {
    obs: Obs,
    records: Option<JPath>,
    partition_by: Option<JPath>,
    action: Option<Expr>,
    init_action: Option<String>,
    actions: Option<HashMap<String, String>>,
    require_actions: Vec<String>,
}

impl TraceMap {
    pub fn load(text: &str, source: &str, names: &Names, cli_require_actions: &[String]) -> Result<Self, TraceError> {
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

        let mut require_actions: Vec<String> = Vec::new();
        let mut add_required = |raw: &str, origin: &str| -> Result<(), TraceError> {
            let Some(&idx) = names.action_in.get(raw) else {
                return Err(TraceError::Error(format!(
                    "{origin}: undeclared spec action {}",
                    jrepr(raw)
                )));
            };
            let canon = &names.actions[idx];
            if !require_actions.contains(canon) {
                require_actions.push(canon.clone());
            }
            Ok(())
        };
        if let Some(v) = doc.get("require_actions") {
            let Some(arr) = v.as_array() else {
                return Err(TraceError::Error(format!(
                    "{source}: `require_actions` must be an array of action name strings"
                )));
            };
            for (i, item) in arr.iter().enumerate() {
                let Some(s) = item.as_str() else {
                    return Err(TraceError::Error(format!(
                        "{source}: `require_actions[{i}]` must be a string"
                    )));
                };
                add_required(s, &format!("{source}: `require_actions`"))?;
            }
        }
        for raw in cli_require_actions {
            add_required(raw, "--require-action")?;
        }

        let obs = Obs::load_from_doc(&doc, source, names, false, extra_cover)
            .map_err(|e| TraceError::Error(conf_err_text(e)))?;

        Ok(Self { obs, records, partition_by, action, init_action, actions, require_actions })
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
                let mut rep = projection_invalid_report(reason, step, detail, opts.check_init, ltl);
                let proj = ProjectionStats { action_mapped: self.action.is_some(), ..ProjectionStats::default() };
                let cov = CoverageStats::empty(names, &self.require_actions);
                attach_projection_and_coverage(&mut rep, &proj, &cov);
                return Ok(rep);
            }
        };

        if let Some(ref part_path) = self.partition_by {
            if loop_start.is_some() {
                return Err(TraceError::Error(
                    "trace JSON: `loop_start` cannot be combined with `partition_by`".to_owned(),
                ));
            }
            let total_input = records.len();
            let partitions = match split_partitions(records, part_path) {
                Ok(ps) => ps,
                Err((reason, step, detail)) => {
                    let mut rep = projection_invalid_report(reason, step, detail, opts.check_init, ltl);
                    let proj = ProjectionStats {
                        input_records: total_input,
                        skipped_records: total_input,
                        action_mapped: self.action.is_some(),
                        partition_count: Some(0),
                        ..ProjectionStats::default()
                    };
                    let cov = CoverageStats::empty(names, &self.require_actions);
                    attach_projection_and_coverage(&mut rep, &proj, &cov);
                    return Ok(rep);
                }
            };
            let raw_opts = CheckOptions { expect_violation: false, ..opts };
            let mut results: Vec<(String, Out, ProjectionStats, CoverageStats)> =
                Vec::with_capacity(partitions.len());
            for (pid, recs) in partitions {
                let (rep, proj, cov) =
                    self.check_one_sequence(&recs, None, names, ltl, raw_opts, &check_fn, Some(&pid), false)?;
                results.push((pid, rep, proj, cov));
            }
            return Ok(aggregate_partitions(
                results,
                opts.expect_violation,
                names,
                &self.require_actions,
                self.action.is_some(),
            ));
        }

        let (mut rep, proj, cov) =
            self.check_one_sequence(&records, loop_start, names, ltl, opts, &check_fn, None, true)?;
        attach_projection_and_coverage(&mut rep, &proj, &cov);
        Ok(rep)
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
        check_required: bool,
    ) -> Result<(Out, ProjectionStats, CoverageStats), TraceError>
    where
        F: Fn(&ParsedTrace, CheckOptions) -> R<Out>,
    {
        let mut proj = ProjectionStats {
            input_records: records.len(),
            projected_records: 0,
            skipped_records: 0,
            action_mapped: self.action.is_some(),
            transition_records: records.len().saturating_sub(1),
            matched_action_records: 0,
            unmatched_action_records: 0,
            partition_count: None,
        };
        let mut cov = CoverageStats::empty(names, &self.require_actions);
        let state_var_idx = names.vars.iter().position(|v| v == "state").filter(|&i| {
            matches!(names.targets[i], Target::Enum { .. })
        });
        let mut step_states: Vec<String> = Vec::with_capacity(if state_var_idx.is_some() { records.len() } else { 0 });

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
                    proj.skipped_records = proj.input_records.saturating_sub(proj.projected_records);
                    record_valid_states(&mut cov, &step_states, proj.projected_records);
                    let rep = projection_invalid_report(
                        reason,
                        t,
                        format!("{at}: {detail}"),
                        opts.check_init,
                        ltl,
                    );
                    return Ok((rep, proj, cov));
                }
                Err(Miss::Error(detail)) => return Err(TraceError::Error(detail)),
            };
            let action = match self.project_action(raw, t, names, &at)? {
                ActionProj::Ok(a) => a,
                ActionProj::Invalid(reason, detail) => {
                    proj.skipped_records = proj.input_records.saturating_sub(proj.projected_records);
                    record_valid_states(&mut cov, &step_states, proj.projected_records);
                    let rep = projection_invalid_report(
                        reason,
                        t,
                        format!("{at}: {detail}"),
                        opts.check_init,
                        ltl,
                    );
                    return Ok((rep, proj, cov));
                }
            };
            if t >= 1 && self.action.is_some() {
                if action.is_some() {
                    proj.matched_action_records += 1;
                } else {
                    proj.unmatched_action_records += 1;
                }
            }
            if let Some(si) = state_var_idx {
                if let Target::Enum { shown, .. } = &names.targets[si] {
                    if let Some(label) = shown.get(image.state[si] as usize) {
                        step_states.push(label.clone());
                    }
                }
            }
            proj.projected_records += 1;
            let state = image_to_raw_state(&image.state, names);
            prev_state = Some((raw, image.ghosts));
            steps.push(RawStep { state, action });
        }
        let parsed = ParsedTrace { steps, loop_start };
        let mut rep = check_fn(&parsed, opts).map_err(TraceError::from)?;
        let invalid_at = rep.get("invalid_step").and_then(|v| match v {
            Out::Int(i) if *i >= 0 => Some(*i as usize),
            _ => None,
        });
        let valid_state_count = invalid_at.map_or(proj.projected_records, |inv| inv.min(proj.projected_records));
        record_valid_states(&mut cov, &step_states, valid_state_count);
        record_valid_actions(&mut cov, &rep, invalid_at, self.action.is_some());

        // Fail closed on 0 matched action events when `action` is explicitly mapped (schema drift).
        if self.action.is_some()
            && rep.get("status").and_then(Out::as_str) == Some("CONFORMS")
            && proj.transition_records > 0
            && proj.matched_action_records == 0
        {
            let detail = match partition_id {
                Some(pid) => format!(
                    "partition {}: 0 of {} transition record(s) matched a declared action (possible log field rename or schema drift)",
                    jrepr(pid),
                    proj.transition_records
                ),
                None => format!(
                    "0 of {} transition record(s) matched a declared action (possible log field rename or schema drift)",
                    proj.transition_records
                ),
            };
            override_invalid_report(&mut rep, "NO_MATCHED_EVENTS", Some(1), detail);
        } else if check_required && rep.get("status").and_then(Out::as_str) == Some("CONFORMS") {
            let missing = cov.missing_required_actions();
            if !missing.is_empty() {
                override_invalid_report(
                    &mut rep,
                    "MISSING_REQUIRED_ACTION",
                    None,
                    format!("required action(s) not observed: {}", missing.join(", ")),
                );
            }
        }
        Ok((rep, proj, cov))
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

fn record_valid_states(cov: &mut CoverageStats, step_states: &[String], valid_count: usize) {
    if cov.declared_states.is_none() {
        return;
    }
    for st in step_states.iter().take(valid_count) {
        cov.observed_states.insert(st.clone());
    }
}

fn record_valid_actions(
    cov: &mut CoverageStats,
    rep: &Out,
    invalid_at: Option<usize>,
    action_mapped: bool,
) {
    let Some(Out::List(steps)) = rep.get("steps") else { return };
    for st in steps {
        let Some(Out::Int(idx)) = st.get("index") else { continue };
        if *idx < 1 {
            continue;
        }
        if invalid_at.is_some_and(|inv| (*idx as usize) >= inv) {
            continue;
        }
        let inferred = matches!(st.get("inferred"), Some(Out::Bool(true)));
        if inferred {
            cov.inferred_action_steps += 1;
        }
        // When `action` is explicitly mapped in the map file, only explicitly matched
        // actions count as observed (silently inferred actions from dropped fields do not).
        if inferred && action_mapped {
            continue;
        }
        if let Some(act) = st.get("action").and_then(Out::as_str) {
            cov.observed_actions.insert(act.to_owned());
        }
    }
}

fn override_invalid_report(rep: &mut Out, reason_code: &'static str, invalid_step: Option<usize>, detail: String) {
    let Out::Obj(items) = rep else { return };
    let set = |items: &mut Vec<(&'static str, Out)>, key: &'static str, val: Out| {
        if let Some((_, slot)) = items.iter_mut().find(|(k, _)| *k == key) {
            *slot = val;
        }
    };
    set(items, "status", Out::Str("INVALID_TRACE".to_owned()));
    set(items, "exit_code", Out::Int(5));
    set(items, "reason_code", Out::Str(reason_code.to_owned()));
    set(items, "invalid_step", Out::opt_int(invalid_step));
    set(
        items,
        "diagnostic",
        Out::Obj(vec![
            ("detail", Out::Str(detail)),
            ("guard_holds", Out::Null),
            ("fireable", Out::Null),
        ]),
    );
}

fn attach_projection_and_coverage(rep: &mut Out, proj: &ProjectionStats, cov: &CoverageStats) {
    if let Out::Obj(items) = rep {
        items.push(("projection", proj.to_out()));
        items.push(("coverage", cov.to_out()));
    }
}

fn aggregate_partitions(
    results: Vec<(String, Out, ProjectionStats, CoverageStats)>,
    expect_violation: bool,
    names: &Names,
    required_actions: &[String],
    action_mapped: bool,
) -> Out {
    let total = results.len();
    let mut agg_proj = ProjectionStats {
        action_mapped,
        partition_count: Some(total),
        ..ProjectionStats::default()
    };
    let mut agg_cov = CoverageStats::empty(names, required_actions);
    for (_, _, p, c) in &results {
        agg_proj.input_records += p.input_records;
        agg_proj.projected_records += p.projected_records;
        agg_proj.skipped_records += p.skipped_records;
        agg_proj.transition_records += p.transition_records;
        agg_proj.matched_action_records += p.matched_action_records;
        agg_proj.unmatched_action_records += p.unmatched_action_records;
        agg_cov.merge(c);
    }

    let first_invalid = results.iter().find(|(_, r, _, _)| r.get("status").and_then(Out::as_str) == Some("INVALID_TRACE"));
    let first_violated = results.iter().find(|(_, r, _, _)| r.get("status").and_then(Out::as_str) == Some("PROPERTY_VIOLATED"));
    let missing_req = agg_cov.missing_required_actions();

    let (chosen_idx, exit_code, failed_partition, missing_override) = if let Some((pid, _, _, _)) = first_invalid {
        let idx = results.iter().position(|(k, _, _, _)| k == pid).unwrap_or(0);
        (idx, 5i64, Some(pid.clone()), false)
    } else if let Some((pid, _, _, _)) = first_violated {
        let idx = results.iter().position(|(k, _, _, _)| k == pid).unwrap_or(0);
        (idx, if expect_violation { 0i64 } else { 1i64 }, Some(pid.clone()), false)
    } else if !missing_req.is_empty() {
        (0, 5i64, None, true)
    } else {
        (0, if expect_violation { 1i64 } else { 0i64 }, None, false)
    };

    let summaries: Vec<Out> = results
        .iter()
        .map(|(pid, r, _, _)| {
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

    let mut base = results.into_iter().nth(chosen_idx).map(|(_, r, _, _)| r).unwrap_or(Out::Obj(vec![]));
    if missing_override {
        override_invalid_report(
            &mut base,
            "MISSING_REQUIRED_ACTION",
            None,
            format!("required action(s) not observed across {total} partition(s): {}", missing_req.join(", ")),
        );
    }
    if let Out::Obj(items) = &mut base {
        if let Some((_, slot)) = items.iter_mut().find(|(k, _)| *k == "exit_code") {
            *slot = Out::Int(exit_code);
        }
        items.push(("partition_count", Out::Int(total as i64)));
        items.push(("failed_partition", Out::opt_str(failed_partition.as_deref())));
        items.push(("partitions", Out::List(summaries)));
        items.push(("projection", agg_proj.to_out()));
        items.push(("coverage", agg_cov.to_out()));
    }
    base
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::cnf::{ActionSpec, BoolAst, Decl, DeclKind, Mode, Spec, Val};

    fn make_spec_and_names() -> (Spec, Names) {
        let spec = Spec {
            mode: Mode::Bmc,
            steps: 3,
            decls: vec![Decl {
                name: "state".to_owned(),
                kind: DeclKind::Enum,
                values: vec![Val::Enum("idle".to_owned()), Val::Enum("done".to_owned())],
                atom_slots: vec![0, 1],
            }],
            num_atoms: 2,
            inits: vec![],
            rules: vec![],
            transitions: vec![],
            actions: vec![
                ActionSpec { name: "go".to_owned(), guard: BoolAst::Const(true), effect: BoolAst::Const(true) },
                ActionSpec { name: "reset".to_owned(), guard: BoolAst::Const(true), effect: BoolAst::Const(true) },
            ],
            forbids: vec![],
            eventuallies: vec![],
            always_eventuallies: vec![],
            justices: vec![],
            compassions: vec![],
            maps: vec![],
            public_names: std::collections::BTreeMap::new(),
            action_origins: std::collections::BTreeMap::new(),
            init_origins: vec![],
            used_havoc_or_unchanged: false,
        };
        let names = Names::xry(&spec);
        (spec, names)
    }

    #[test]
    fn load_rejects_bad_require_actions() {
        let (_, names) = make_spec_and_names();
        let bad_type = "schema = \"xiryu-trace-map/v1\"\nrequire_actions = \"go\"\n[map]\nstate = \"$.s\"\n";
        assert!(TraceMap::load(bad_type, "m.toml", &names, &[]).is_err());

        let bad_elem = "schema = \"xiryu-trace-map/v1\"\nrequire_actions = [1]\n[map]\nstate = \"$.s\"\n";
        assert!(TraceMap::load(bad_elem, "m.toml", &names, &[]).is_err());

        let bad_act = "schema = \"xiryu-trace-map/v1\"\nrequire_actions = [\"missing\"]\n[map]\nstate = \"$.s\"\n";
        let err = TraceMap::load(bad_act, "m.toml", &names, &[]).err().unwrap();
        assert!(matches!(err, TraceError::Error(ref m) if m.contains("undeclared spec action")));

        let bad_cli = "schema = \"xiryu-trace-map/v1\"\n[map]\nstate = \"$.s\"\n";
        let err = TraceMap::load(bad_cli, "m.toml", &names, &["missing".to_owned()]).err().unwrap();
        assert!(matches!(err, TraceError::Error(ref m) if m.contains("--require-action")));
    }

    #[test]
    fn detects_zero_matched_events_and_missing_required_action() {
        let (_, names) = make_spec_and_names();
        let map_toml = "schema = \"xiryu-trace-map/v1\"\naction = \"$.event\"\nunmapped_fields = \"allow\"\n[map]\nstate = \"$.s\"\n";
        let map = TraceMap::load(map_toml, "m.toml", &names, &[]).unwrap();
        let drifted = "{\"s\":\"idle\"}\n{\"evt\":\"go\",\"s\":\"done\"}\n";
        let opts = CheckOptions { fmt: Fmt::Jsonl, expect_violation: false, check_init: true };
        let rep = map
            .check_with(drifted, &names, false, opts, |parsed, _| {
                Ok(Out::Obj(vec![
                    ("status", Out::Str("CONFORMS".to_owned())),
                    ("exit_code", Out::Int(0)),
                    ("reason_code", Out::Null),
                    ("invalid_step", Out::Null),
                    ("diagnostic", Out::Null),
                    (
                        "steps",
                        Out::List(
                            parsed
                                .steps
                                .iter()
                                .enumerate()
                                .map(|(i, s)| {
                                    Out::Obj(vec![
                                        ("index", Out::Int(i as i64)),
                                        ("action", Out::opt_str(s.action.as_deref().or(if i == 0 { None } else { Some("go") }))),
                                        ("inferred", Out::Bool(i > 0 && s.action.is_none())),
                                    ])
                                })
                                .collect(),
                        ),
                    ),
                ]))
            })
            .unwrap();
        assert_eq!(rep.get("status").and_then(Out::as_str), Some("INVALID_TRACE"));
        assert_eq!(rep.get("reason_code").and_then(Out::as_str), Some("NO_MATCHED_EVENTS"));
        let proj = rep.get("projection").unwrap();
        assert_eq!(proj.get("matched_action_records"), Some(&Out::Int(0)));
        assert_eq!(proj.get("unmatched_action_records"), Some(&Out::Int(1)));
        let cov = rep.get("coverage").unwrap();
        assert_eq!(cov.get("observed_actions"), Some(&Out::List(vec![])));
        assert_eq!(cov.get("inferred_action_steps"), Some(&Out::Int(1)));

        let req_map = TraceMap::load(map_toml, "m.toml", &names, &["reset".to_owned()]).unwrap();
        let ok_trace = "{\"s\":\"idle\"}\n{\"event\":\"go\",\"s\":\"done\"}\n";
        let rep2 = req_map
            .check_with(ok_trace, &names, false, opts, |parsed, _| {
                Ok(Out::Obj(vec![
                    ("status", Out::Str("CONFORMS".to_owned())),
                    ("exit_code", Out::Int(0)),
                    ("reason_code", Out::Null),
                    ("invalid_step", Out::Null),
                    ("diagnostic", Out::Null),
                    (
                        "steps",
                        Out::List(
                            parsed
                                .steps
                                .iter()
                                .enumerate()
                                .map(|(i, s)| {
                                    Out::Obj(vec![
                                        ("index", Out::Int(i as i64)),
                                        ("action", Out::opt_str(s.action.as_deref())),
                                        ("inferred", Out::Bool(false)),
                                    ])
                                })
                                .collect(),
                        ),
                    ),
                ]))
            })
            .unwrap();
        assert_eq!(rep2.get("status").and_then(Out::as_str), Some("INVALID_TRACE"));
        assert_eq!(rep2.get("reason_code").and_then(Out::as_str), Some("MISSING_REQUIRED_ACTION"));
        assert_eq!(
            rep2.get("coverage").unwrap().get("missing_required_actions"),
            Some(&Out::List(vec![Out::Str("reset".to_owned())]))
        );
    }
}
