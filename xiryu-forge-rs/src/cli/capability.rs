//! Check declarative action-sequence capabilities and conditional enabledness (`must_enable`).
//! Validates translation via 1-step DRAT TV (including transitions), certifies negative claims
//! with `xiryu-kernel` DRAT proofs, and replays every reported witness/counterexample on both
//! Path A (`.xry`) and Path B (`BSemantics`).
use super::*;
use crate::cnf::{
    build_action_sequence_cnf, build_state_action_successor_cnf, eval_ast, sanity_cnf, BoolAst,
    Val,
};
use crate::explore::{fold, models, subst, ExploreError, Layer};
use crate::solver::{solve_and_certify, SolveOutcome};
use crate::tv::{eval_b, BExpr, BSemantics};
use crate::xry_parser::StateExpr;
use std::collections::{BTreeMap, BTreeSet, HashMap};
use xiryu_decl_ir::{DeclarativeSchema, DeclarativeSpec, VarValues};

type State = Vec<usize>;

const SCOPE: &str = "model-level finite executions and reachable states under declared assumptions; sequence existence does not guarantee completion regardless of environment";
const EVIDENCE_BOTH: &str = "1-step DRAT translation validation (including transitions); SAT/DRAT kernel-certified capability and no-successor checks; Path A and Path B trace replay; explicit BFS closure for must_enable";
const EVIDENCE_CAP_ONLY: &str = "1-step DRAT translation validation (including transitions); exact SAT/DRAT kernel-certified sequence checks; Path A and Path B trace replay";

pub(super) struct Model {
    pub(super) spec: Spec,
    pub(super) decl: DeclarativeSpec,
    pub(super) sem: BSemantics,
    pub(super) sem_by_label: BTreeMap<String, usize>,
    pub(super) spec_by_sem: Vec<usize>,
    pub(super) var_by_name: HashMap<String, usize>,
    pub(super) trans_by_name: HashMap<String, usize>,
}

enum LoadErr {
    Cli(CliErr),
    Rejected(String),
}

impl From<CliErr> for LoadErr {
    fn from(e: CliErr) -> Self {
        Self::Cli(e)
    }
}

fn load_validated_for_capability(
    cfg: &SolverConfig,
    path: &Path,
    schema: &DeclarativeSchema,
) -> Result<(Spec, DeclarativeSpec, BSemantics, Vec<String>), LoadErr> {
    use xiryu_decl_ir::parser::{parse_declarative_spec, ParseOptions};
    let (base, _) = include_base_for_path(path);
    let (_, source) = refine_source(path);
    let opts = ParseOptions {
        base_dir: base.as_deref(),
        source_name: source.as_deref(),
        needs_steps: true,
        ..Default::default()
    };
    let text = read_utf8_file(path)?;
    let decl = parse_declarative_spec(schema, &text, &opts)
        .map_err(|e| CliErr::spec(e.message))?;
    let xry = xiryu_decl_xry::emit_xry_checked(&decl).map_err(|e| CliErr::spec(e.message))?;
    let spec = crate::xry_parser::parse_xry_spec(&xry).map_err(CliErr::spec)?;
    let sem = xiryu_decl_semantics::build_semantics(&decl).map_err(|e| CliErr::spec(e.message))?;
    let (sem, _) = crate::decl::sem_object_to_tv(&sem).map_err(CliErr::msg)?;
    let tv = crate::tv::validate_translation_for(
        cfg,
        &sem,
        &spec,
        crate::tv::TvScope::IncludeTransitions,
    )
    .map_err(|e| CliErr::msg(e.message()))?;
    if tv.status != "PASS" {
        if tv.has_rejected() {
            return Err(LoadErr::Rejected(format!(
                "xiryu-kernel rejected 1-step translation validation proof on {} (declarative domain '{}'): {}",
                path.display(),
                schema.name,
                tv.reason
            )));
        }
        return Err(LoadErr::Cli(CliErr::msg(format!(
            "DOMAIN MISMATCH: 1-step translation validation failed on {} (declarative domain '{}'): {}",
            path.display(),
            schema.name,
            tv.reason
        ))));
    }
    let frontend_origins = tools::extract_dsl_frontend_origins(
        &text,
        schema,
        base.as_deref(),
        source.as_deref(),
    )?;
    Ok((spec, decl, sem, frontend_origins))
}

impl Model {
    fn load(
        cfg: &SolverConfig,
        path: &Path,
        schema: &DeclarativeSchema,
    ) -> Result<(Self, Vec<String>), LoadErr> {
        let (spec, decl, sem, frontend_origins) = load_validated_for_capability(cfg, path, schema)?;
        Ok((
            Self::from_validated(spec, decl, sem, "capability")?,
            frontend_origins,
        ))
    }

    pub(super) fn from_validated(
        spec: Spec,
        decl: DeclarativeSpec,
        sem: BSemantics,
        caller: &str,
    ) -> Result<Self, CliErr> {
        if sem.transitions.is_empty() {
            return Err(CliErr::msg(format!(
                "{caller} requires a model with named transitions/actions"
            )));
        }
        if spec
            .decls
            .iter()
            .map(|d| &d.name)
            .ne(sem.vars.iter().map(|d| &d.name))
        {
            return Err(CliErr::msg("ambiguous state correspondence"));
        }
        let mut sem_by_label = BTreeMap::new();
        let mut trans_by_name = HashMap::with_capacity(sem.transitions.len());
        let mut spec_by_sem = Vec::with_capacity(sem.transitions.len());
        for (i, tr) in sem.transitions.iter().enumerate() {
            if sem_by_label.insert(tr.label.clone(), i).is_some() {
                return Err(CliErr::msg(format!(
                    "duplicate action label {:?}",
                    tr.label
                )));
            }
            trans_by_name.insert(tr.name.clone(), i);
            let spec_idx = spec
                .actions
                .iter()
                .position(|a| a.name == tr.name)
                .ok_or_else(|| {
                    CliErr::msg(format!(
                        "DOMAIN MISMATCH: semantics transition {:?} missing from lowered .xry",
                        tr.name
                    ))
                })?;
            spec_by_sem.push(spec_idx);
        }
        let var_by_name = sem
            .vars
            .iter()
            .enumerate()
            .map(|(i, v)| (v.name.clone(), i))
            .collect();
        Ok(Self {
            spec,
            decl,
            sem,
            sem_by_label,
            spec_by_sem,
            var_by_name,
            trans_by_name,
        })
    }

    pub(super) fn state_to_vals(&self, s: &[usize]) -> Vec<Val> {
        s.iter()
            .enumerate()
            .map(|(j, &v)| self.sem.vars[j].values[v].clone())
            .collect()
    }

    pub(super) fn vals_to_state(&self, vals: &[Val]) -> Result<State, String> {
        if vals.len() != self.sem.vars.len() {
            return Err("decoded state length mismatch".into());
        }
        vals.iter()
            .enumerate()
            .map(|(i, val)| {
                self.sem.vars[i]
                    .values
                    .iter()
                    .position(|v| v == val)
                    .ok_or_else(|| {
                        format!("decoded invalid value {val:?} for {}", self.sem.vars[i].name)
                    })
            })
            .collect()
    }

    pub(super) fn state_json(&self, s: &[usize]) -> Json {
        Json::Object(
            self.decl
                .effective_decls()
                .iter()
                .enumerate()
                .map(|(i, d)| {
                    let value = match &self.sem.vars[i].values[s[i]] {
                        Val::Bool(b) => Json::Bool(*b),
                        Val::Int(n) => Json::Int(*n),
                        Val::Enum(encoded) => {
                            let label = match (&d.values, &d.xry_values) {
                                (VarValues::Strings(labels), VarValues::Strings(xvals)) => xvals
                                    .iter()
                                    .position(|xv| xv == encoded)
                                    .and_then(|pos| labels.get(pos))
                                    .cloned()
                                    .unwrap_or_else(|| encoded.clone()),
                                _ => encoded.clone(),
                            };
                            Json::Str(label)
                        }
                    };
                    (decl_expr::display_name(d), value)
                })
                .collect(),
        )
    }

    pub(super) fn trace_json(&self, steps: &[(Option<usize>, State)]) -> Json {
        Json::Array(
            steps
                .iter()
                .map(|(act, st)| {
                    let mut fields = vec![("state".into(), self.state_json(st))];
                    if let Some(ai) = act {
                        fields.push((
                            "action".into(),
                            Json::Str(self.sem.transitions[*ai].label.clone()),
                        ));
                    }
                    Json::Object(fields)
                })
                .collect(),
        )
    }

    /// Replay a trace from `init` against BOTH Path A (`.xry`) and Path B (`BSemantics`).
    pub(super) fn replay(&self, steps: &[(Option<usize>, State)]) -> Result<(), String> {
        if steps.is_empty() || steps[0].0.is_some() {
            return Err("invalid trace shape".into());
        }
        let mut prev_bits: Option<Vec<bool>> = None;
        let mut prev_state: Option<&[usize]> = None;
        for (i, (act, st)) in steps.iter().enumerate() {
            let vals = self.state_to_vals(st);
            let bits = refine_cmd::atoms(&self.spec, &vals)?;
            let legal_a = match (&prev_bits, act) {
                (None, None) => refine_cmd::holds(&self.spec.inits, &bits, None)?,
                (Some(pbits), Some(ai)) => {
                    let name = &self.sem.transitions[*ai].name;
                    refine_cmd::step(&self.spec, pbits, &bits, Some(name))?
                }
                _ => return Err(format!("malformed trace step {i}")),
            };
            if !legal_a || !refine_cmd::holds(&self.spec.rules, &bits, None)? {
                return Err(format!(
                    "DOMAIN MISMATCH: Path A rejected trace at step {i}"
                ));
            }
            let legal_b = match (prev_state, act) {
                (None, None) => {
                    eval_b(&self.sem.init, st, None, None, &self.sem.transitions)?
                }
                (Some(pst), Some(ai)) => eval_b(
                    &self.sem.transitions[*ai].rel,
                    pst,
                    Some(st),
                    None,
                    &self.sem.transitions,
                )?,
                _ => return Err(format!("malformed trace step {i}")),
            };
            if !legal_b || !eval_b(&self.sem.assume, st, None, None, &self.sem.transitions)? {
                return Err(format!(
                    "DOMAIN MISMATCH: Path B rejected trace at step {i}"
                ));
            }
            prev_bits = Some(bits);
            prev_state = Some(st.as_slice());
        }
        Ok(())
    }

    pub(super) fn available_actions(&self) -> String {
        self.sem_by_label
            .keys()
            .cloned()
            .collect::<Vec<_>>()
            .join(", ")
    }
}

pub(super) enum RawReq {
    Capability {
        name: String,
        explicit_name: bool,
        loc: String,
        spec_text: String,
        actions: Vec<String>,
    },
    MustEnable {
        name: String,
        explicit_name: bool,
        loc: String,
        spec_text: String,
        action: String,
        cond: String,
    },
}

pub(super) struct CompiledCapability {
    pub(super) name: String,
    pub(super) spec_text: String,
    pub(super) sem_actions: Vec<usize>,
    pub(super) spec_actions: Vec<usize>,
}

pub(super) struct CompiledMustEnable {
    pub(super) name: String,
    pub(super) spec_text: String,
    pub(super) action_sem: usize,
    pub(super) action_spec: usize,
    pub(super) cond_ast: BoolAst,
    pub(super) cond_b: BExpr,
}

enum ReqItem {
    Cap(usize),
    MustEnable(usize),
}

fn is_label_ident(s: &str) -> bool {
    let bytes = s.as_bytes();
    if bytes.is_empty() {
        return false;
    }
    if !(bytes[0].is_ascii_alphabetic() || bytes[0] == b'_') {
        return false;
    }
    bytes[1..]
        .iter()
        .all(|&b| b.is_ascii_alphanumeric() || b == b'_' || b == b'-')
}

fn split_optional_name<'a>(
    raw: &'a str,
    prefix: &str,
    counter: &mut usize,
    loc: &str,
) -> Result<(String, bool, &'a str), CliErr> {
    let trimmed = raw.trim();
    if trimmed.starts_with(':') {
        return Err(CliErr::spec(format!("{loc}: empty requirement name")));
    }
    if let Some((lhs, rhs)) = trimmed.split_once(':') {
        let cand = lhs.trim();
        if is_label_ident(cand) {
            return Ok((cand.to_string(), true, rhs.trim()));
        }
    }
    *counter += 1;
    Ok((format!("{prefix}{counter}"), false, trimmed))
}

fn parse_action_label(raw: &str, loc: &str, context: &str) -> Result<String, CliErr> {
    let err = || {
        CliErr::spec(format!(
            "{loc}: invalid action {raw:?} in {context} (expected `<action>` or `<action> by <user>`)"
        ))
    };
    let s = raw.trim();
    if s.is_empty() {
        return Err(err());
    }
    let mut tokens: Vec<&str> = Vec::new();
    let mut depth: i32 = 0;
    let mut tok_start: Option<usize> = None;
    for (idx, ch) in s.char_indices() {
        match ch {
            '(' => {
                if tok_start.is_none() {
                    return Err(err());
                }
                depth += 1;
            }
            ')' => {
                if depth == 0 {
                    return Err(err());
                }
                depth -= 1;
            }
            c if c.is_whitespace() && depth == 0 => {
                if let Some(st) = tok_start.take() {
                    tokens.push(&s[st..idx]);
                }
            }
            _ => {
                if tok_start.is_none() {
                    tok_start = Some(idx);
                }
            }
        }
    }
    if depth != 0 {
        return Err(err());
    }
    if let Some(st) = tok_start {
        tokens.push(&s[st..]);
    }
    match tokens.as_slice() {
        [single] if *single != "by" => Ok((*single).to_string()),
        [action, "by", user]
            if *action != "by" && *user != "by" && !user.contains('(') && !user.contains(')') =>
        {
            Ok(format!("{action} by {user}"))
        }
        _ => Err(err()),
    }
}

fn find_when_split(body: &str) -> Option<(&str, &str)> {
    let bytes = body.as_bytes();
    let mut i = 0;
    let mut depth: i32 = 0;
    while i < bytes.len() {
        let ch = body[i..].chars().next().unwrap();
        if ch == '(' {
            depth += 1;
            i += 1;
            continue;
        }
        if ch == ')' {
            depth = (depth - 1).max(0);
            i += 1;
            continue;
        }
        if depth == 0 && body[i..].starts_with("when") {
            let before_ws = i > 0 && body[..i].chars().next_back().is_some_and(char::is_whitespace);
            let after_idx = i + 4;
            let after_ws = after_idx < bytes.len()
                && body[after_idx..]
                    .chars()
                    .next()
                    .is_some_and(char::is_whitespace);
            if before_ws && after_ws {
                return Some((body[..i].trim(), body[after_idx..].trim()));
            }
        }
        i += ch.len_utf8();
    }
    None
}

pub(super) fn parse_capability_body(
    raw: &str,
    loc: &str,
    counter: &mut usize,
) -> Result<RawReq, CliErr> {
    let (name, explicit_name, body) = split_optional_name(raw, "C", counter, loc)?;
    if body.is_empty() {
        return Err(CliErr::spec(format!(
            "{loc}: capability requires at least one action"
        )));
    }
    let mut actions = Vec::new();
    for seg in body.split("->") {
        let trimmed = seg.trim();
        if trimmed.is_empty() {
            return Err(CliErr::spec(format!(
                "{loc}: empty action in capability sequence {body:?}"
            )));
        }
        actions.push(parse_action_label(trimmed, loc, "capability sequence")?);
    }
    Ok(RawReq::Capability {
        name,
        explicit_name,
        loc: loc.to_string(),
        spec_text: actions.join(" -> "),
        actions,
    })
}

pub(super) fn parse_must_enable_body(
    raw: &str,
    loc: &str,
    counter: &mut usize,
) -> Result<RawReq, CliErr> {
    let (name, explicit_name, body) = split_optional_name(raw, "M", counter, loc)?;
    let usage = || {
        CliErr::spec(format!(
            "{loc}: expected `must_enable [name:] <action> when <condition>`"
        ))
    };
    let (action_raw, cond) = find_when_split(body).ok_or_else(usage)?;
    if action_raw.is_empty() || cond.is_empty() {
        return Err(usage());
    }
    let action = parse_action_label(action_raw, loc, "must_enable")?;
    Ok(RawReq::MustEnable {
        name,
        explicit_name,
        loc: loc.to_string(),
        spec_text: format!("{action} when {cond}"),
        action,
        cond: cond.to_string(),
    })
}

fn parse_req_file(
    path: &Path,
    cap_counter: &mut usize,
    me_counter: &mut usize,
    out: &mut Vec<RawReq>,
) -> Result<(), CliErr> {
    let text = read_utf8_file(path)?;
    let label = py_path_str(path);
    for (idx, raw_line) in text.trim_start_matches('\u{feff}').lines().enumerate() {
        let line_no = idx + 1;
        let line = raw_line.split('#').next().unwrap_or("").trim();
        if line.is_empty() {
            continue;
        }
        let loc = format!("{label}:{line_no}");
        let mut parts = line.splitn(2, char::is_whitespace);
        let head = parts.next().unwrap_or("");
        let rest = parts.next().unwrap_or("").trim();
        match head {
            "capability" => out.push(parse_capability_body(rest, &loc, cap_counter)?),
            "must_enable" => out.push(parse_must_enable_body(rest, &loc, me_counter)?),
            _ => {
                return Err(CliErr::spec(format!(
                    "{loc}: unknown directive {head:?} (expected `capability` or `must_enable`)"
                )));
            }
        }
    }
    Ok(())
}

pub(super) fn shift_cur_to_next(e: &BExpr) -> Result<BExpr, String> {
    Ok(match e {
        BExpr::Const(b) => BExpr::Const(*b),
        BExpr::Cur(vi, vali) => BExpr::Next(*vi, *vali),
        BExpr::Next(_, _) => return Err("unexpected next-state reference in assume".into()),
        BExpr::Action(_) => return Err("unexpected action reference in assume".into()),
        BExpr::Not(sub) => BExpr::Not(Box::new(shift_cur_to_next(sub)?)),
        BExpr::And(items) => BExpr::And(
            items
                .iter()
                .map(shift_cur_to_next)
                .collect::<Result<Vec<_>, _>>()?,
        ),
        BExpr::Or(items) => BExpr::Or(
            items
                .iter()
                .map(shift_cur_to_next)
                .collect::<Result<Vec<_>, _>>()?,
        ),
    })
}

enum PrefixRes {
    Sat(Vec<(Option<usize>, State)>),
    UnsatCertified,
    Rejected(String),
}

fn check_action_prefix(
    cfg: &SolverConfig,
    model: &Model,
    sem_actions: &[usize],
    spec_actions: &[usize],
) -> Result<PrefixRes, CliErr> {
    let cnf = build_action_sequence_cnf(&model.spec, spec_actions).map_err(CliErr::msg)?;
    match solve_and_certify(cfg, &cnf).map_err(|e| CliErr::msg(e.message()))? {
        SolveOutcome::Sat(assignment) => {
            let (vals_trace, _) = cnf
                .decode_trace(&model.spec.decls, &assignment)
                .map_err(CliErr::msg)?;
            let mut steps = Vec::with_capacity(vals_trace.len());
            for (i, vals) in vals_trace.iter().enumerate() {
                let st = model.vals_to_state(vals).map_err(CliErr::msg)?;
                let act = if i == 0 { None } else { Some(sem_actions[i - 1]) };
                steps.push((act, st));
            }
            model.replay(&steps).map_err(CliErr::msg)?;
            Ok(PrefixRes::Sat(steps))
        }
        SolveOutcome::Unsat(_) => Ok(PrefixRes::UnsatCertified),
        SolveOutcome::Rejected(detail) => Ok(PrefixRes::Rejected(detail)),
    }
}

pub(super) enum StepSuccRes {
    Sat(State),
    UnsatCertified,
    Rejected(String),
}

pub(super) fn check_one_step_successor(
    cfg: &SolverConfig,
    model: &Model,
    state: &[usize],
    state_bits: &[bool],
    action_sem: usize,
    action_spec: usize,
) -> Result<StepSuccRes, CliErr> {
    let cnf = build_state_action_successor_cnf(&model.spec, state_bits, action_spec)
        .map_err(CliErr::msg)?;
    match solve_and_certify(cfg, &cnf).map_err(|e| CliErr::msg(e.message()))? {
        SolveOutcome::Sat(assignment) => {
            let next_vals = cnf
                .decode_state(&model.spec.decls, &assignment, 1)
                .map_err(CliErr::msg)?;
            let next_state = model.vals_to_state(&next_vals).map_err(CliErr::msg)?;
            let next_bits = refine_cmd::atoms(&model.spec, &next_vals).map_err(CliErr::msg)?;
            let tr = &model.sem.transitions[action_sem];
            let ok_a = refine_cmd::step(&model.spec, state_bits, &next_bits, Some(&tr.name))
                .map_err(CliErr::msg)?
                && refine_cmd::holds(&model.spec.rules, &next_bits, None).map_err(CliErr::msg)?;
            let ok_b = eval_b(
                &tr.rel,
                state,
                Some(&next_state),
                None,
                &model.sem.transitions,
            )
            .map_err(CliErr::msg)?
                && eval_b(
                    &model.sem.assume,
                    &next_state,
                    None,
                    None,
                    &model.sem.transitions,
                )
                .map_err(CliErr::msg)?;
            if !ok_a || !ok_b {
                return Err(CliErr::msg(
                    "DOMAIN MISMATCH: successor SAT witness did not replay on Path A and Path B",
                ));
            }
            Ok(StepSuccRes::Sat(next_state))
        }
        SolveOutcome::Unsat(_) => Ok(StepSuccRes::UnsatCertified),
        SolveOutcome::Rejected(detail) => Ok(StepSuccRes::Rejected(detail)),
    }
}

pub(super) struct CheckReport {
    pub(super) kind: &'static str,
    pub(super) name: String,
    pub(super) spec_text: String,
    pub(super) status: &'static str,
    pub(super) detail: String,
    pub(super) matched_states: Option<usize>,
    pub(super) witness: Json,
    pub(super) counterexample: Json,
    pub(super) ground: Json,
}

impl CheckReport {
    pub(super) fn to_json(&self) -> Json {
        let mut fields = vec![
            ("kind".into(), Json::Str(self.kind.into())),
            ("name".into(), Json::Str(self.name.clone())),
            ("spec".into(), Json::Str(self.spec_text.clone())),
            ("status".into(), Json::Str(self.status.into())),
            ("detail".into(), Json::Str(self.detail.clone())),
        ];
        if let Some(m) = self.matched_states {
            fields.push(("matched_states".into(), Json::Int(m as i64)));
        }
        fields.push(("witness".into(), self.witness.clone()));
        fields.push(("counterexample".into(), self.counterexample.clone()));
        fields.push(("ground".into(), self.ground.clone()));
        Json::Object(fields)
    }
}

pub(super) fn evaluate_capability(
    cfg: &SolverConfig,
    model: &Model,
    init_witness: &State,
    cap: &CompiledCapability,
) -> Result<CheckReport, CliErr> {
    let k = cap.sem_actions.len();
    match check_action_prefix(cfg, model, &cap.sem_actions, &cap.spec_actions)? {
        PrefixRes::Sat(trace) => Ok(CheckReport {
            kind: "capability",
            name: cap.name.clone(),
            spec_text: cap.spec_text.clone(),
            status: "SATISFIED",
            detail: format!(
                "concrete {k}-step execution witness replayed on Path A and Path B"
            ),
            matched_states: None,
            witness: model.trace_json(&trace),
            counterexample: Json::Null,
            ground: Json::Null,
        }),
        PrefixRes::Rejected(detail) => Ok(CheckReport {
            kind: "capability",
            name: cap.name.clone(),
            spec_text: cap.spec_text.clone(),
            status: "REJECTED",
            detail: format!(
                "xiryu-kernel rejected UNSAT proof: {} (impossibility not established)",
                tools::one_line(&detail)
            ),
            matched_states: None,
            witness: Json::Null,
            counterexample: Json::Null,
            ground: Json::Object(vec![
                ("kind".into(), Json::Str("proof_rejected".into())),
                (
                    "summary".into(),
                    Json::Str(format!(
                        "xiryu-kernel rejected UNSAT proof: {}",
                        tools::one_line(&detail)
                    )),
                ),
            ]),
        }),
        PrefixRes::UnsatCertified => {
            // Binary search the longest realizable prefix in 0..k to localize the first failing step.
            let mut lo = 0usize;
            let mut hi = k;
            let mut best_prefix: Vec<(Option<usize>, State)> = vec![(None, init_witness.clone())];
            while lo + 1 < hi {
                let mid = lo + (hi - lo) / 2;
                match check_action_prefix(
                    cfg,
                    model,
                    &cap.sem_actions[..mid],
                    &cap.spec_actions[..mid],
                )? {
                    PrefixRes::Sat(trace) => {
                        lo = mid;
                        best_prefix = trace;
                    }
                    PrefixRes::UnsatCertified => {
                        hi = mid;
                    }
                    PrefixRes::Rejected(detail) => {
                        return Ok(CheckReport {
                            kind: "capability",
                            name: cap.name.clone(),
                            spec_text: cap.spec_text.clone(),
                            status: "REJECTED",
                            detail: format!(
                                "xiryu-kernel rejected UNSAT proof while localizing step {}: {} (impossibility not established)",
                                mid,
                                tools::one_line(&detail)
                            ),
                            matched_states: None,
                            witness: Json::Null,
                            counterexample: Json::Null,
                            ground: Json::Object(vec![
                                ("kind".into(), Json::Str("proof_rejected".into())),
                                (
                                    "summary".into(),
                                    Json::Str(format!(
                                        "xiryu-kernel rejected UNSAT proof: {}",
                                        tools::one_line(&detail)
                                    )),
                                ),
                            ]),
                        });
                    }
                }
            }
            let failing_step = hi;
            let failing_action = model.sem.transitions[cap.sem_actions[hi - 1]].label.clone();
            let summary = format!(
                "DRAT-certified UNSAT by xiryu-kernel: no execution from init completes step {failing_step} ({failing_action})"
            );
            Ok(CheckReport {
                kind: "capability",
                name: cap.name.clone(),
                spec_text: cap.spec_text.clone(),
                status: "UNSATISFIED",
                detail: format!(
                    "impossible at step {failing_step} ({failing_action}); longest realizable prefix: {lo}/{k} step(s)"
                ),
                matched_states: None,
                witness: Json::Null,
                counterexample: Json::Null,
                ground: Json::Object(vec![
                    ("kind".into(), Json::Str("drat_unsat".into())),
                    ("failing_step".into(), Json::Int(failing_step as i64)),
                    ("failing_action".into(), Json::Str(failing_action)),
                    ("realizable_prefix_steps".into(), Json::Int(lo as i64)),
                    ("prefix_witness".into(), model.trace_json(&best_prefix)),
                    ("summary".into(), Json::Str(summary)),
                ]),
            })
        }
    }
}

#[derive(Clone)]
struct BfsNode {
    state: State,
    parent: Option<usize>,
    action: Option<usize>,
    depth: usize,
}

fn reconstruct_path(queue: &[BfsNode], idx: usize) -> Vec<(Option<usize>, State)> {
    let mut rev = Vec::new();
    let mut cur = Some(idx);
    while let Some(i) = cur {
        rev.push((queue[i].action, queue[i].state.clone()));
        cur = queue[i].parent;
    }
    rev.reverse();
    rev
}

enum MustEnableState {
    Searching,
    Violated {
        counterexample: Vec<(Option<usize>, State)>,
        guard_held: Option<bool>,
    },
    Rejected(String),
}

struct MustEnableTracker {
    state: MustEnableState,
    matched_states: usize,
    first_witness: Option<Vec<(Option<usize>, State)>>,
}

pub(super) struct MustEnableRun {
    pub(super) reports: Vec<CheckReport>,
    pub(super) explored_states: usize,
    pub(super) complete: bool,
}

pub(super) fn evaluate_must_enables(
    cfg: &SolverConfig,
    model: &Model,
    rules: &[CompiledMustEnable],
    depth_limit: Option<usize>,
    cap: usize,
    mut test_paths: Option<&mut Vec<Json>>,
) -> Result<MustEnableRun, CliErr> {
    let assume_next = shift_cur_to_next(&model.sem.assume).map_err(CliErr::msg)?;
    let rel_with_post: Vec<BExpr> = model
        .sem
        .transitions
        .iter()
        .map(|tr| fold(&BExpr::And(vec![tr.rel.clone(), assume_next.clone()])))
        .collect();

    let mut trackers: Vec<MustEnableTracker> = rules
        .iter()
        .map(|_| MustEnableTracker {
            state: MustEnableState::Searching,
            matched_states: 0,
            first_witness: None,
        })
        .collect();

    let init_expr = fold(&BExpr::And(vec![
        model.sem.init.clone(),
        model.sem.assume.clone(),
    ]));
    let mut truncated: Option<String> = None;
    let init_set: BTreeSet<State> = match models(&model.sem, &init_expr, Layer::Cur, cap, None) {
        Ok(list) => list.into_iter().collect(),
        Err(ExploreError::Budget(m)) => {
            truncated = Some(format!("initial-state enumeration exceeded budget: {m}"));
            BTreeSet::new()
        }
        Err(ExploreError::Tool(m)) => return Err(CliErr::msg(m)),
    };

    let mut queue: Vec<BfsNode> = Vec::with_capacity(init_set.len());
    let mut seen: BTreeSet<State> = BTreeSet::new();
    for s in init_set {
        seen.insert(s.clone());
        queue.push(BfsNode {
            state: s,
            parent: None,
            action: None,
            depth: 0,
        });
    }

    let mut path_budget = 100_000usize;
    let mut depth_hit = false;
    let mut stopped_early = false;
    let mut qi = 0usize;
    while truncated.is_none() && qi < queue.len() {
        let cur_state = queue[qi].state.clone();
        let cur_depth = queue[qi].depth;
        let cur_vals = model.state_to_vals(&cur_state);
        let cur_bits = refine_cmd::atoms(&model.spec, &cur_vals).map_err(CliErr::msg)?;

        // Check every still-searching must_enable rule on this reachable state.
        let mut any_searching = false;
        for (ri, rule) in rules.iter().enumerate() {
            if !matches!(trackers[ri].state, MustEnableState::Searching) {
                continue;
            }
            let cond_a = eval_ast(&rule.cond_ast, &cur_bits, None, None).map_err(CliErr::msg)?;
            let cond_b = eval_b(
                &rule.cond_b,
                &cur_state,
                None,
                None,
                &model.sem.transitions,
            )
            .map_err(CliErr::msg)?;
            if cond_a != cond_b {
                return Err(CliErr::msg(format!(
                    "DOMAIN MISMATCH: condition of must_enable {:?} differed between Path A ({cond_a}) and Path B ({cond_b})",
                    rule.name
                )));
            }
            if cond_a {
                trackers[ri].matched_states += 1;
                // Record only the prefix. The implementation chooses its own legal successor.
                if let Some(paths) = test_paths.as_deref_mut() {
                    path_budget = path_budget
                        .checked_sub(cur_depth + 1)
                        .ok_or_else(|| CliErr::msg("--test-paths exceeds 100000 total steps"))?;
                    let prefix = reconstruct_path(&queue, qi);
                    model.replay(&prefix).map_err(CliErr::msg)?;
                    let mut actions: Vec<Json> = prefix
                        .iter()
                        .filter_map(|(a, _)| {
                            a.map(|i| Json::Str(model.sem.transitions[i].label.clone()))
                        })
                        .collect();
                    actions.push(Json::Str(
                        model.sem.transitions[rule.action_sem].label.clone(),
                    ));
                    paths.push(Json::Object(vec![
                        ("name".into(), Json::Str(rule.name.clone())),
                        ("actions".into(), Json::Array(actions)),
                        ("before".into(), model.state_json(&cur_state)),
                    ]));
                }
                let rel_s = subst(
                    &rel_with_post[rule.action_sem],
                    Some(Layer::Cur),
                    &cur_state,
                );
                let fast_succ = match models(&model.sem, &rel_s, Layer::Next, cap, None) {
                    Ok(mut succs) if !succs.is_empty() => {
                        succs.sort();
                        Some(succs.into_iter().next().unwrap())
                    }
                    Ok(_) | Err(ExploreError::Budget(_)) => None,
                    Err(ExploreError::Tool(m)) => return Err(CliErr::msg(m)),
                };
                if let Some(next_st) = fast_succ {
                    if trackers[ri].first_witness.is_none() {
                        let mut path = reconstruct_path(&queue, qi);
                        path.push((Some(rule.action_sem), next_st));
                        model.replay(&path).map_err(CliErr::msg)?;
                        trackers[ri].first_witness = Some(path);
                    }
                    any_searching = true;
                } else {
                    match check_one_step_successor(
                        cfg,
                        model,
                        &cur_state,
                        &cur_bits,
                        rule.action_sem,
                        rule.action_spec,
                    )? {
                        StepSuccRes::Sat(next_st) => {
                            if trackers[ri].first_witness.is_none() {
                                let mut path = reconstruct_path(&queue, qi);
                                path.push((Some(rule.action_sem), next_st));
                                model.replay(&path).map_err(CliErr::msg)?;
                                trackers[ri].first_witness = Some(path);
                            }
                            any_searching = true;
                        }
                        StepSuccRes::UnsatCertified => {
                            let path = reconstruct_path(&queue, qi);
                            model.replay(&path).map_err(CliErr::msg)?;
                            let guard_held = eval_ast(
                                &model.spec.actions[rule.action_spec].guard,
                                &cur_bits,
                                None,
                                None,
                            )
                            .ok();
                            trackers[ri].state = MustEnableState::Violated {
                                counterexample: path,
                                guard_held,
                            };
                        }
                        StepSuccRes::Rejected(detail) => {
                            trackers[ri].state = MustEnableState::Rejected(detail);
                        }
                    }
                }
            } else {
                any_searching = true;
            }
        }

        if !any_searching {
            stopped_early = true;
            break;
        }
        if depth_limit == Some(cur_depth) {
            depth_hit = true;
            qi += 1;
            continue;
        }

        // Expand all legal successors across all actions (including nondeterministic branches).
        'expand: for ai in 0..model.sem.transitions.len() {
            let rel_s = subst(&rel_with_post[ai], Some(Layer::Cur), &cur_state);
            let mut succs = match models(&model.sem, &rel_s, Layer::Next, cap, None) {
                Ok(list) => list,
                Err(ExploreError::Budget(m)) => {
                    truncated = Some(format!(
                        "successor enumeration for {} exceeded budget: {m}",
                        model.sem.transitions[ai].label
                    ));
                    break 'expand;
                }
                Err(ExploreError::Tool(m)) => return Err(CliErr::msg(m)),
            };
            succs.sort();
            for next_st in succs {
                if seen.insert(next_st.clone()) {
                    if seen.len() > cap {
                        truncated = Some(format!(
                            "state budget of {cap} reachable states exceeded"
                        ));
                        break 'expand;
                    }
                    queue.push(BfsNode {
                        state: next_st,
                        parent: Some(qi),
                        action: Some(ai),
                        depth: cur_depth + 1,
                    });
                }
            }
        }
        qi += 1;
    }

    if truncated.is_none() && depth_hit {
        truncated = Some(format!(
            "depth limit of {} step(s) reached",
            depth_limit.unwrap()
        ));
    }

    let explored = seen.len();
    let complete = truncated.is_none() && !stopped_early;
    let mut reports = Vec::with_capacity(rules.len());
    for (ri, rule) in rules.iter().enumerate() {
        let act_label = &model.sem.transitions[rule.action_sem].label;
        let matched = trackers[ri].matched_states;
        let report = match &trackers[ri].state {
            MustEnableState::Rejected(detail) => CheckReport {
                kind: "must_enable",
                name: rule.name.clone(),
                spec_text: rule.spec_text.clone(),
                status: "REJECTED",
                detail: format!(
                    "xiryu-kernel rejected UNSAT proof for no-successor check: {} (violation not established)",
                    tools::one_line(detail)
                ),
                matched_states: Some(matched),
                witness: Json::Null,
                counterexample: Json::Null,
                ground: Json::Object(vec![
                    ("kind".into(), Json::Str("proof_rejected".into())),
                    (
                        "summary".into(),
                        Json::Str(format!(
                            "xiryu-kernel rejected UNSAT proof: {}",
                            tools::one_line(detail)
                        )),
                    ),
                ]),
            },
            MustEnableState::Violated {
                counterexample,
                guard_held,
            } => {
                let step = counterexample.len().saturating_sub(1);
                let (gkind, detail_reason, summary) = match guard_held {
                    Some(false) => (
                        "guard_false",
                        "guard false",
                        format!(
                            "guard of {act_label} is false at the counterexample state (DRAT-certified UNSAT for legal successor)"
                        ),
                    ),
                    Some(true) => (
                        "no_legal_successor",
                        "guard true but no legal successor",
                        format!(
                            "guard of {act_label} holds at the counterexample state, but no post-state satisfies effect, frame, transition constraints, and post-state assumptions (DRAT-certified UNSAT)"
                        ),
                    ),
                    None => (
                        "no_legal_successor",
                        "no legal successor",
                        format!(
                            "no post-state satisfies guard, effect, frame, transition constraints, and post-state assumptions for {act_label} (DRAT-certified UNSAT)"
                        ),
                    ),
                };
                CheckReport {
                    kind: "must_enable",
                    name: rule.name.clone(),
                    spec_text: rule.spec_text.clone(),
                    status: "UNSATISFIED",
                    detail: format!(
                        "reachable state at step {step} satisfies condition but {act_label} has no legal successor ({detail_reason})"
                    ),
                    matched_states: Some(matched),
                    witness: Json::Null,
                    counterexample: model.trace_json(counterexample),
                    ground: Json::Object(vec![
                        ("kind".into(), Json::Str(gkind.into())),
                        ("action".into(), Json::Str(act_label.clone())),
                        (
                            "guard_held".into(),
                            guard_held.map_or(Json::Null, Json::Bool),
                        ),
                        ("summary".into(), Json::Str(summary)),
                    ]),
                }
            }
            MustEnableState::Searching => {
                if let Some(reason) = &truncated {
                    let note = if matched == 0 {
                        "condition not reached before cutoff; not claiming unreachable or satisfied"
                    } else {
                        "all matching states seen before cutoff had legal successors; not a complete proof"
                    };
                    CheckReport {
                        kind: "must_enable",
                        name: rule.name.clone(),
                        spec_text: rule.spec_text.clone(),
                        status: "INCOMPLETE",
                        detail: format!(
                            "search stopped before closure ({reason}); explored {explored} state(s), matched {matched} state(s); {note}"
                        ),
                        matched_states: Some(matched),
                        witness: Json::Null,
                        counterexample: Json::Null,
                        ground: Json::Object(vec![
                            ("kind".into(), Json::Str("search_cutoff".into())),
                            ("reason".into(), Json::Str(reason.clone())),
                            ("explored_states".into(), Json::Int(explored as i64)),
                            ("summary".into(), Json::Str(format!("{reason}; {note}"))),
                        ]),
                    }
                } else if matched == 0 {
                    let summary = format!(
                        "complete exploration of {explored} reachable state(s) found 0 states satisfying condition"
                    );
                    CheckReport {
                        kind: "must_enable",
                        name: rule.name.clone(),
                        spec_text: rule.spec_text.clone(),
                        status: "UNREACHABLE",
                        detail: format!(
                            "condition is unreachable across all {explored} reachable state(s)"
                        ),
                        matched_states: Some(0),
                        witness: Json::Null,
                        counterexample: Json::Null,
                        ground: Json::Object(vec![
                            ("kind".into(), Json::Str("condition_unreachable".into())),
                            ("explored_states".into(), Json::Int(explored as i64)),
                            ("summary".into(), Json::Str(summary)),
                        ]),
                    }
                } else {
                    let witness_steps = trackers[ri]
                        .first_witness
                        .as_ref()
                        .expect("matched_states > 0 implies witness recorded");
                    CheckReport {
                        kind: "must_enable",
                        name: rule.name.clone(),
                        spec_text: rule.spec_text.clone(),
                        status: "SATISFIED",
                        detail: format!(
                            "every reachable matching state ({matched} of {explored} reachable state(s)) has a legal successor for {act_label}"
                        ),
                        matched_states: Some(matched),
                        witness: model.trace_json(witness_steps),
                        counterexample: Json::Null,
                        ground: Json::Null,
                    }
                }
            }
        };
        reports.push(report);
    }

    Ok(MustEnableRun {
        reports,
        explored_states: explored,
        complete,
    })
}

fn summarize(reports: &[CheckReport]) -> (&'static str, u8, String) {
    let mut n_sat = 0usize;
    let mut n_unsat = 0usize;
    let mut n_unreach = 0usize;
    let mut n_incomp = 0usize;
    let mut n_rej = 0usize;
    for r in reports {
        match r.status {
            "SATISFIED" => n_sat += 1,
            "UNSATISFIED" => n_unsat += 1,
            "UNREACHABLE" => n_unreach += 1,
            "INCOMPLETE" => n_incomp += 1,
            "REJECTED" => n_rej += 1,
            _ => {}
        }
    }
    let total = reports.len();
    let (status, code) = if n_rej > 0 {
        ("REJECTED", 4)
    } else if n_unsat > 0 {
        ("UNSATISFIED", 1)
    } else if n_incomp > 0 {
        ("INCOMPLETE", 3)
    } else if n_unreach > 0 {
        ("UNREACHABLE", 3)
    } else {
        ("SATISFIED", 0)
    };
    let mut parts = vec![format!("{n_sat}/{total} satisfied")];
    if n_unsat > 0 {
        parts.push(format!("{n_unsat} unsatisfied"));
    }
    if n_unreach > 0 {
        parts.push(format!("{n_unreach} unreachable"));
    }
    if n_incomp > 0 {
        parts.push(format!("{n_incomp} incomplete"));
    }
    if n_rej > 0 {
        parts.push(format!("{n_rej} rejected"));
    }
    (status, code, parts.join(", "))
}

enum CliReqArg<'a> {
    File(&'a str),
    Cap(&'a str),
    MustEnable(&'a str),
}

macro_rules! outln {
    ($out:expr, $($part:tt)*) => {{
        use std::fmt::Write;
        let _ = writeln!($out, $($part)*);
    }};
}

/// The exit code, with what to print in `out`.
pub(super) fn run(args: &[String], out: &mut String) -> Result<u8, CliErr> {
    run_with_registry(
        args,
        out,
        &crate::verified_domain_registry::default_verified_domain_registry(),
    )
}

pub(super) fn run_with_registry(
    args: &[String],
    out: &mut String,
    registry: &crate::verified_domain_impl::DefaultVerifiedDomainRegistry,
) -> Result<u8, CliErr> {
    let mut files: Vec<&String> = Vec::new();
    let mut domain: Option<&str> = None;
    let mut frontend_plugin: Option<&str> = None;
    let mut cli_reqs: Vec<CliReqArg<'_>> = Vec::new();
    let mut depth: Option<usize> = None;
    let mut cap = crate::decl::DEFAULT_EXPLICIT_MAX_STATES;
    let mut json = false;
    let mut test_paths = None;
    let mut i = 0;
    while i < args.len() {
        let (flag, inline) = split_flag(&args[i]);
        match flag {
            "--domain" => domain = Some(take_opt_val(args, &mut i, inline, flag)?),
            "--frontend-plugin" => frontend_plugin = Some(take_opt_val(args, &mut i, inline, flag)?),
            "--req" => cli_reqs.push(CliReqArg::File(take_opt_val(args, &mut i, inline, flag)?)),
            "--capability" => {
                cli_reqs.push(CliReqArg::Cap(take_opt_val(args, &mut i, inline, flag)?))
            }
            "--must-enable" => cli_reqs.push(CliReqArg::MustEnable(take_opt_val(
                args, &mut i, inline, flag,
            )?)),
            "--depth" | "--max-states" => {
                let n = take_opt_val(args, &mut i, inline, flag)?
                    .parse::<usize>()
                    .map_err(|_| CliErr::msg(format!("invalid {flag}")))?;
                if flag == "--depth" {
                    depth = Some(n);
                } else {
                    cap = n;
                }
            }
            "--json" if inline.is_none() => json = true,
            "--test-paths" if inline.is_none() => test_paths = Some(Vec::new()),
            "--" if inline.is_none() => {
                files.extend(args[i + 1..].iter());
                break;
            }
            _ if flag.starts_with('-') => {
                return Err(CliErr::msg(format!("unknown option {flag}")));
            }
            _ => files.push(&args[i]),
        }
        i += 1;
    }
    if test_paths.is_some() && !json {
        return Err(CliErr::msg("--test-paths requires --json"));
    }
    let [spec_path] = files.as_slice() else {
        return Err(CliErr::msg("capability requires exactly one SPEC"));
    };
    if cap == 0 {
        return Err(CliErr::msg("--max-states must be positive"));
    }
    if domain.is_some() && frontend_plugin.is_some() {
        return Err(CliErr::msg("--domain and --frontend-plugin cannot be used together"));
    }
    if domain.is_none() && frontend_plugin.is_none() {
        return Err(CliErr::msg(
            "capability requires --domain DOMAIN_OR_TOML or --frontend-plugin MANIFEST",
        ));
    }

    let mut raw_reqs = Vec::new();
    let mut cap_counter = 0usize;
    let mut me_counter = 0usize;
    let mut cli_cap_n = 0usize;
    let mut cli_me_n = 0usize;
    for arg in &cli_reqs {
        match arg {
            CliReqArg::File(rf) => {
                parse_req_file(Path::new(rf), &mut cap_counter, &mut me_counter, &mut raw_reqs)?
            }
            CliReqArg::Cap(raw) => {
                cli_cap_n += 1;
                raw_reqs.push(parse_capability_body(
                    raw,
                    &format!("--capability #{cli_cap_n}"),
                    &mut cap_counter,
                )?);
            }
            CliReqArg::MustEnable(raw) => {
                cli_me_n += 1;
                raw_reqs.push(parse_must_enable_body(
                    raw,
                    &format!("--must-enable #{cli_me_n}"),
                    &mut me_counter,
                )?);
            }
        }
    }
    if raw_reqs.is_empty() {
        return Err(CliErr::msg(
            "capability requires at least one --req, --capability or --must-enable requirement",
        ));
    }

    let mut explicit_names = BTreeSet::new();
    for r in &raw_reqs {
        let (name, explicit, loc) = match r {
            RawReq::Capability {
                name,
                explicit_name,
                loc,
                ..
            }
            | RawReq::MustEnable {
                name,
                explicit_name,
                loc,
                ..
            } => (name, *explicit_name, loc),
        };
        if explicit && !explicit_names.insert(name.clone()) {
            return Err(CliErr::spec(format!(
                "{loc}: duplicate requirement name {name:?}"
            )));
        }
    }

    let vdom = if frontend_plugin.is_none() {
        crate::verified_domain_registry::resolve_verified_domain(
            registry,
            domain,
            Some(Path::new(spec_path)),
        )
    } else {
        None
    };
    let (schema, cfg, model, tier2_domain, tier1_origins) = if let Some(mp) = frontend_plugin {
        let manifest = crate::frontend_plugin_stdio::load_manifest(Path::new(mp))
            .map_err(|e| CliErr::msg(e.to_string()))?;
        let cfg = check_solver()?;
        let text = read_utf8_file(Path::new(spec_path))?;
        match manifest {
            crate::frontend_plugin_stdio::PluginManifest::Tier1 { .. } => {
                let compiled = crate::frontend_plugin_stdio::compile_tier1_manifest(
                    &manifest, &text, spec_path,
                )
                .map_err(|e| CliErr::msg(e.to_string()))?;
                let schema = xiryu_decl_ir::schema::load_declarative_schema_from_source(
                    &compiled.schema_path.to_string_lossy(),
                    None,
                    None,
                )
                .map_err(|e| CliErr::msg(format!("capability requires a declarative domain: {}", e.message)))?;
                let (model, mut origins) = match Model::load(&cfg, &compiled.dsl_path, &schema) {
                    Ok(m) => m,
                    Err(LoadErr::Cli(e)) => return Err(e),
                    Err(LoadErr::Rejected(msg)) => {
                        let evidence = "1-step DRAT translation validation rejected by xiryu-kernel";
                        if json {
                            outln!(
                                out,
                                "{}",
                                Json::Object(vec![
                                    ("schema".into(), Json::Str("xiryu-capability/v1".into())),
                                    ("status".into(), Json::Str("REJECTED".into())),
                                    ("detail".into(), Json::Str(msg)),
                                    ("scope".into(), Json::Str(SCOPE.into())),
                                    ("evidence".into(), Json::Str(evidence.into())),
                                    ("explored_states".into(), Json::Null),
                                    ("complete".into(), Json::Null),
                                    ("checks".into(), Json::Array(vec![])),
                                ])
                                .to_json_string()
                            );
                        } else {
                            outln!(out, "[xiryu] Result: REJECTED");
                            outln!(out, "[xiryu] Detail: {msg}");
                            outln!(out, "[xiryu] Scope: {SCOPE}");
                            outln!(out, "[xiryu] Evidence: {evidence}");
                        }
                        return Ok(4);
                    }
                };
                origins.push(compiled.result.origin);
                origins.sort();
                origins.dedup();
                (Some(schema), cfg, model, None, origins)
            }
            crate::frontend_plugin_stdio::PluginManifest::Tier2 { .. } => {
                let loaded = match crate::frontend_plugin_stdio::compile_tier2_manifest(
                    &manifest,
                    &text,
                    spec_path,
                    crate::tv::TvScope::IncludeTransitions,
                    &cfg,
                ) {
                    Ok(m) => m,
                    Err(crate::frontend_plugin_spec::FrontendPluginError::KernelRejected { .. }) => {
                        let msg = format!(
                            "REJECTED: kernel rejected DRAT proof during TV on {spec_path}"
                        );
                        let evidence = "1-step DRAT translation validation rejected by xiryu-kernel";
                        if json {
                            outln!(
                                out,
                                "{}",
                                Json::Object(vec![
                                    ("schema".into(), Json::Str("xiryu-capability/v1".into())),
                                    ("status".into(), Json::Str("REJECTED".into())),
                                    ("detail".into(), Json::Str(msg)),
                                    ("scope".into(), Json::Str(SCOPE.into())),
                                    ("evidence".into(), Json::Str(evidence.into())),
                                    ("explored_states".into(), Json::Null),
                                    ("complete".into(), Json::Null),
                                    ("checks".into(), Json::Array(vec![])),
                                ])
                                .to_json_string()
                            );
                        } else {
                            outln!(out, "[xiryu] Result: REJECTED");
                            outln!(out, "[xiryu] Detail: {msg}");
                            outln!(out, "[xiryu] Scope: {SCOPE}");
                            outln!(out, "[xiryu] Evidence: {evidence}");
                        }
                        return Ok(4);
                    }
                    Err(e) => return Err(CliErr::msg(e.to_string())),
                };
                let schema =
                    crate::frontend_plugin_stdio::load_schema_from_toml(&loaded.schema_toml)
                        .map_err(|e| CliErr::msg(e.to_string()))?;
                let dname = loaded.domain_name.clone();
                let model = Model::from_validated(loaded.spec, loaded.decl, loaded.sem, "capability")?;
                (Some(schema), cfg, model, Some(dname), Vec::new())
            }
        }
    } else if let Some(dom) = vdom {
        let cfg = check_solver()?;
        let text = read_utf8_file(Path::new(spec_path))?;
        let loaded = match crate::verified_domain_registry::load_verified_domain_model(
            registry,
            crate::verified_domain_spec::VerifiedDomainCommand::Capability,
            dom.name(),
            &text,
            spec_path,
            &cfg,
        ) {
            Ok(m) => m,
            Err(crate::verified_domain_spec::VerifiedDomainError::KernelRejected { .. }) => {
                let msg = format!(
                    "REJECTED: kernel rejected DRAT proof during TV on {spec_path} (native domain {:?})",
                    dom.name()
                );
                let evidence = "1-step DRAT translation validation rejected by xiryu-kernel";
                if json {
                    outln!(
                        out,
                        "{}",
                        Json::Object(vec![
                            ("schema".into(), Json::Str("xiryu-capability/v1".into())),
                            ("status".into(), Json::Str("REJECTED".into())),
                            ("detail".into(), Json::Str(msg)),
                            ("scope".into(), Json::Str(SCOPE.into())),
                            ("evidence".into(), Json::Str(evidence.into())),
                            ("explored_states".into(), Json::Null),
                            ("complete".into(), Json::Null),
                            ("checks".into(), Json::Array(vec![])),
                        ])
                        .to_json_string()
                    );
                } else {
                    outln!(out, "[xiryu] Result: REJECTED");
                    outln!(out, "[xiryu] Detail: {msg}");
                    outln!(out, "[xiryu] Scope: {SCOPE}");
                    outln!(out, "[xiryu] Evidence: {evidence}");
                }
                return Ok(4);
            }
            Err(e) => return Err(CliErr::msg(e.to_string())),
        };
        let dname = loaded.domain_name.clone();
        let model = Model::from_validated(loaded.spec, loaded.bundle.decl, loaded.sem, "capability")?;
        (None, cfg, model, Some(dname), Vec::new())
    } else {
        let domain_name = domain.expect("domain checked above");
        let schema = xiryu_decl_ir::schema::load_declarative_schema_from_source(
            &resolve_schema_source_arg(domain_name),
            domains_dir_if_present().as_deref(),
            templates_dir_if_present().as_deref(),
        )
        .map_err(|e| CliErr::msg(format!("capability requires a declarative domain: {}", e.message)))?;
        let cfg = check_solver()?;
        let (model, origins) = match Model::load(&cfg, Path::new(spec_path), &schema) {
            Ok(m) => m,
            Err(LoadErr::Cli(e)) => return Err(e),
            Err(LoadErr::Rejected(msg)) => {
                let evidence = "1-step DRAT translation validation rejected by xiryu-kernel";
                if json {
                    outln!(
                        out,
                        "{}",
                        Json::Object(vec![
                            ("schema".into(), Json::Str("xiryu-capability/v1".into())),
                            ("status".into(), Json::Str("REJECTED".into())),
                            ("detail".into(), Json::Str(msg)),
                            ("scope".into(), Json::Str(SCOPE.into())),
                            ("evidence".into(), Json::Str(evidence.into())),
                            ("explored_states".into(), Json::Null),
                            ("complete".into(), Json::Null),
                            ("checks".into(), Json::Array(vec![])),
                        ])
                        .to_json_string()
                    );
                } else {
                    outln!(out, "[xiryu] Result: REJECTED");
                    outln!(out, "[xiryu] Detail: {msg}");
                    outln!(out, "[xiryu] Scope: {SCOPE}");
                    outln!(out, "[xiryu] Evidence: {evidence}");
                }
                return Ok(4);
            }
        };
        (Some(schema), cfg, model, None, origins)
    };
    let tier1_origin = (!tier1_origins.is_empty()).then(|| tier1_origins.join(", "));

    // Compile all requirements against the validated model.
    let mut compiled_caps = Vec::new();
    let mut compiled_mes = Vec::new();
    let mut order = Vec::with_capacity(raw_reqs.len());
    let var_refs: HashMap<&str, usize> = model
        .var_by_name
        .iter()
        .map(|(k, &v)| (k.as_str(), v))
        .collect();
    let trans_refs: HashMap<&str, usize> = model
        .trans_by_name
        .iter()
        .map(|(k, &v)| (k.as_str(), v))
        .collect();

    for req in raw_reqs {
        match req {
            RawReq::Capability {
                name,
                loc,
                spec_text,
                actions,
                ..
            } => {
                let mut sem_actions = Vec::with_capacity(actions.len());
                let mut spec_actions = Vec::with_capacity(actions.len());
                for act in &actions {
                    let &sem_i = model.sem_by_label.get(act).ok_or_else(|| {
                        CliErr::spec(format!(
                            "{loc}: unknown action {act:?} (available: {})",
                            model.available_actions()
                        ))
                    })?;
                    sem_actions.push(sem_i);
                    spec_actions.push(model.spec_by_sem[sem_i]);
                }
                order.push(ReqItem::Cap(compiled_caps.len()));
                compiled_caps.push(CompiledCapability {
                    name,
                    spec_text,
                    sem_actions,
                    spec_actions,
                });
            }
            RawReq::MustEnable {
                name,
                loc,
                spec_text,
                action,
                cond,
                ..
            } => {
                let &action_sem = model.sem_by_label.get(&action).ok_or_else(|| {
                    CliErr::spec(format!(
                        "{loc}: unknown action {action:?} (available: {})",
                        model.available_actions()
                    ))
                })?;
                let action_spec = model.spec_by_sem[action_sem];
                let bool_expr =
                    decl_expr::parse_state_bool_expr_opt(&model.decl, schema.as_ref(), &cond)
                        .map_err(|e| CliErr::spec(format!("{loc}: {e}")))?;
                let lowered_decl = decl_expr::with_sequence_pc_decls(&model.decl);
                let xry_expr = xiryu_decl_xry::expr_to_xry(&bool_expr, &lowered_decl);
                let cond_ast = StateExpr::new(&model.spec, "must_enable", Some(&loc))
                    .boolean(&xry_expr, 1)
                    .map_err(CliErr::spec)?;
                let sem_expr = xiryu_decl_semantics::expr_to_b(&bool_expr, &lowered_decl)
                    .map_err(|e| CliErr::spec(format!("{loc}: {}", e.message)))?;
                let cond_b = crate::decl::sem_expr_to_bexpr(
                    &sem_expr,
                    &var_refs,
                    &model.sem.vars,
                    &trans_refs,
                )
                .map_err(CliErr::msg)?;
                order.push(ReqItem::MustEnable(compiled_mes.len()));
                compiled_mes.push(CompiledMustEnable {
                    name,
                    spec_text,
                    action_sem,
                    action_spec,
                    cond_ast,
                    cond_b,
                });
            }
        }
    }

    // Check legal initial set non-emptiness with DRAT certification.
    let sanity = sanity_cnf(&model.spec).map_err(CliErr::msg)?;
    let init_witness = match solve_and_certify(&cfg, &sanity).map_err(|e| CliErr::msg(e.message()))?
    {
        SolveOutcome::Sat(assignment) => {
            let vals = sanity
                .decode_state(&model.spec.decls, &assignment, 0)
                .map_err(CliErr::msg)?;
            let st = model.vals_to_state(&vals).map_err(CliErr::msg)?;
            model.replay(&[(None, st.clone())]).map_err(CliErr::msg)?;
            st
        }
        SolveOutcome::Unsat(_) => {
            return Err(CliErr::msg(
                "vacuous model: no legal initial state (init and assume/rule are inconsistent)",
            ));
        }
        SolveOutcome::Rejected(detail) => {
            let msg = format!(
                "xiryu-kernel rejected UNSAT proof for initial-state sanity check: {}",
                tools::one_line(&detail)
            );
            if json {
                outln!(
                    out,
                    "{}",
                    Json::Object(vec![
                        ("schema".into(), Json::Str("xiryu-capability/v1".into())),
                        ("status".into(), Json::Str("REJECTED".into())),
                        ("detail".into(), Json::Str(msg)),
                        ("scope".into(), Json::Str(SCOPE.into())),
                        ("evidence".into(), Json::Str(EVIDENCE_BOTH.into())),
                        ("explored_states".into(), Json::Null),
                        ("complete".into(), Json::Null),
                        ("checks".into(), Json::Array(vec![])),
                    ])
                    .to_json_string()
                );
            } else {
                outln!(out, "[xiryu] Result: REJECTED");
                outln!(out, "[xiryu] Detail: {msg}");
                outln!(out, "[xiryu] Scope: {SCOPE}");
            }
            return Ok(4);
        }
    };

    let mut cap_reports = Vec::with_capacity(compiled_caps.len());
    for c in &compiled_caps {
        cap_reports.push(evaluate_capability(&cfg, &model, &init_witness, c)?);
    }

    let me_run = if compiled_mes.is_empty() {
        None
    } else {
        Some(evaluate_must_enables(
            &cfg,
            &model,
            &compiled_mes,
            depth,
            cap,
            test_paths.as_mut(),
        )?)
    };

    let mut cap_opts: Vec<Option<CheckReport>> = cap_reports.into_iter().map(Some).collect();
    let (mut me_opts, explored_states, complete) = match me_run {
        Some(run) => (
            run.reports.into_iter().map(Some).collect::<Vec<_>>(),
            Json::Int(run.explored_states as i64),
            Json::Bool(run.complete),
        ),
        None => (Vec::new(), Json::Null, Json::Null),
    };

    let mut ordered_reports = Vec::with_capacity(order.len());
    for item in order {
        match item {
            ReqItem::Cap(idx) => ordered_reports.push(cap_opts[idx].take().unwrap()),
            ReqItem::MustEnable(idx) => ordered_reports.push(me_opts[idx].take().unwrap()),
        }
    }

    let (status, exit_code, detail) = summarize(&ordered_reports);
    let evidence = if compiled_mes.is_empty() {
        EVIDENCE_CAP_ONLY
    } else {
        EVIDENCE_BOTH
    };

    if json {
        let scope_val = if let Some(ref dname) = tier2_domain {
            format!(
                "{SCOPE}; unmodeled: {}",
                crate::verified_domain_registry::tier2_unmodeled_line("", dname)
            )
        } else if let Some(ref origin) = tier1_origin {
            format!(
                "{SCOPE}; unmodeled: {}",
                crate::frontend_plugin_stdio::tier1_unmodeled_line("", origin)
            )
        } else {
            SCOPE.into()
        };
        let mut fields = vec![
            ("schema".into(), Json::Str("xiryu-capability/v1".into())),
            ("status".into(), Json::Str(status.into())),
            ("detail".into(), Json::Str(detail)),
            ("scope".into(), Json::Str(scope_val)),
            ("evidence".into(), Json::Str(evidence.into())),
            ("explored_states".into(), explored_states),
            ("complete".into(), complete),
            (
                "checks".into(),
                Json::Array(ordered_reports.iter().map(CheckReport::to_json).collect()),
            ),
        ];
        if let Some(ref dname) = tier2_domain {
            fields.push((
                "assurance".into(),
                Json::Str(
                    crate::verified_domain_spec::NATIVE_DOMAIN_ASSURANCE_TAG_TV_ONLY.into(),
                ),
            ));
            fields.push(("domain".into(), Json::Str(dname.clone())));
        } else if !tier1_origins.is_empty() {
            fields.push((
                "frontend_origins".into(),
                Json::Array(tier1_origins.iter().cloned().map(Json::Str).collect()),
            ));
        }
        if let Some(paths) = test_paths {
            fields.push(("test_paths".into(), Json::Array(paths)));
        }
        outln!(out, "{}", Json::Object(fields).to_json_string());
    } else {
        outln!(out, "[xiryu] Result: {status}");
        if let Some(ref dname) = tier2_domain {
            outln!(
                out,
                "[xiryu] Assurance: {}",
                crate::verified_domain_registry::tier2_assurance_line(
                    dname,
                    crate::verified_domain_spec::Tier2Assurance::NativeDomainTv
                )
            );
            outln!(
                out,
                "[xiryu] Scope: {SCOPE}; unmodeled: {}",
                crate::verified_domain_registry::tier2_unmodeled_line("", dname)
            );
        } else if let Some(ref origin) = tier1_origin {
            outln!(
                out,
                "[xiryu] Assurance: {}",
                crate::frontend_plugin_stdio::tier1_assurance_line(origin)
            );
            outln!(
                out,
                "[xiryu] Scope: {SCOPE}; unmodeled: {}",
                crate::frontend_plugin_stdio::tier1_unmodeled_line("", origin)
            );
        } else {
            outln!(out, "[xiryu] Scope: {SCOPE}");
        }
        outln!(out, "[xiryu] Detail: {detail}");
        outln!(out, "[xiryu] Evidence: {evidence}");
        for r in &ordered_reports {
            outln!(
                    out,
                "[{}] {} ({}): {} — {}",
                r.kind, r.name, r.spec_text, r.status, r.detail
            );
            if let Json::Array(steps) = &r.witness {
                for (si, st) in steps.iter().enumerate() {
                    outln!(out, "  witness step {si}: {}", st.to_json_string());
                }
            }
            if let Json::Array(steps) = &r.counterexample {
                for (si, st) in steps.iter().enumerate() {
                    outln!(out, "  counterexample step {si}: {}", st.to_json_string());
                }
            }
            if let Some(summary) = r.ground.get("summary").and_then(Json::as_str) {
                outln!(out, "  ground: {summary}");
            }
            if let Some(Json::Array(steps)) = r.ground.get("prefix_witness") {
                for (si, st) in steps.iter().enumerate() {
                    outln!(out, "  realizable prefix step {si}: {}", st.to_json_string());
                }
            }
        }
    }

    Ok(exit_code)
}

    pub(super) fn cmd_capability_with_registry(
    args: &[String],
    registry: &crate::verified_domain_impl::DefaultVerifiedDomainRegistry,
) -> ExitCode {
    if let Some(code) = help_scan::gate(args, &help_scan::CAPABILITY) {
        return code;
    }
    let mut out = String::new();
    match run_with_registry(args, &mut out, registry) {
        Ok(code) => super::trace_cmd::write_stdout(&out).map_or_else(|e| e, |()| ExitCode::from(code)),
        Err(e) => e.print_and_exit(),
    }
}

/// Result returned to `xiryu check --audit` when reusing an already-validated model.
pub(super) struct AuditCapabilityOutput {
    pub(super) exit_code: u8,
    pub(super) status: String,
    pub(super) assurance: Option<String>,
    pub(super) scope: String,
    pub(super) unmodeled: String,
    pub(super) detail: String,
    pub(super) report: Json,
}

/// Evaluate `--req` files against an already-parsed, lowered, and 1-step-TV-validated model
/// (zero re-parsing, zero re-TV).
#[allow(clippy::too_many_arguments)]
pub(super) fn run_for_audit(
    cfg: &SolverConfig,
    schema: &DeclarativeSchema,
    spec: Spec,
    decl: DeclarativeSpec,
    sem: BSemantics,
    req_files: &[PathBuf],
    tier2_domain: Option<&str>,
    tier1_origins: &[String],
) -> Result<AuditCapabilityOutput, CliErr> {
    let mut raw_reqs = Vec::new();
    let mut cap_counter = 0usize;
    let mut me_counter = 0usize;
    for rf in req_files {
        parse_req_file(rf, &mut cap_counter, &mut me_counter, &mut raw_reqs)?;
    }
    if raw_reqs.is_empty() {
        return Err(CliErr::msg(
            "check --audit --audit-req requires at least one capability or must_enable requirement",
        ));
    }
    let mut explicit_names = BTreeSet::new();
    for r in &raw_reqs {
        let (name, explicit, loc) = match r {
            RawReq::Capability {
                name,
                explicit_name,
                loc,
                ..
            }
            | RawReq::MustEnable {
                name,
                explicit_name,
                loc,
                ..
            } => (name, *explicit_name, loc),
        };
        if explicit && !explicit_names.insert(name.clone()) {
            return Err(CliErr::spec(format!(
                "{loc}: duplicate requirement name {name:?}"
            )));
        }
    }

    let model = Model::from_validated(spec, decl, sem, "capability")?;
    let mut compiled_caps = Vec::new();
    let mut compiled_mes = Vec::new();
    let mut order = Vec::with_capacity(raw_reqs.len());
    let var_refs: HashMap<&str, usize> = model
        .var_by_name
        .iter()
        .map(|(k, &v)| (k.as_str(), v))
        .collect();
    let trans_refs: HashMap<&str, usize> = model
        .trans_by_name
        .iter()
        .map(|(k, &v)| (k.as_str(), v))
        .collect();

    for req in raw_reqs {
        match req {
            RawReq::Capability {
                name,
                loc,
                spec_text,
                actions,
                ..
            } => {
                let mut sem_actions = Vec::with_capacity(actions.len());
                let mut spec_actions = Vec::with_capacity(actions.len());
                for act in &actions {
                    let &sem_i = model.sem_by_label.get(act).ok_or_else(|| {
                        CliErr::spec(format!(
                            "{loc}: unknown action {act:?} (available: {})",
                            model.available_actions()
                        ))
                    })?;
                    sem_actions.push(sem_i);
                    spec_actions.push(model.spec_by_sem[sem_i]);
                }
                order.push(ReqItem::Cap(compiled_caps.len()));
                compiled_caps.push(CompiledCapability {
                    name,
                    spec_text,
                    sem_actions,
                    spec_actions,
                });
            }
            RawReq::MustEnable {
                name,
                loc,
                spec_text,
                action,
                cond,
                ..
            } => {
                let &action_sem = model.sem_by_label.get(&action).ok_or_else(|| {
                    CliErr::spec(format!(
                        "{loc}: unknown action {action:?} (available: {})",
                        model.available_actions()
                    ))
                })?;
                let action_spec = model.spec_by_sem[action_sem];
                let bool_expr =
                    decl_expr::parse_state_bool_expr_opt(&model.decl, Some(schema), &cond)
                        .map_err(|e| CliErr::spec(format!("{loc}: {e}")))?;
                let lowered_decl = decl_expr::with_sequence_pc_decls(&model.decl);
                let xry_expr = xiryu_decl_xry::expr_to_xry(&bool_expr, &lowered_decl);
                let cond_ast = StateExpr::new(&model.spec, "must_enable", Some(&loc))
                    .boolean(&xry_expr, 1)
                    .map_err(CliErr::spec)?;
                let sem_expr = xiryu_decl_semantics::expr_to_b(&bool_expr, &lowered_decl)
                    .map_err(|e| CliErr::spec(format!("{loc}: {}", e.message)))?;
                let cond_b = crate::decl::sem_expr_to_bexpr(
                    &sem_expr,
                    &var_refs,
                    &model.sem.vars,
                    &trans_refs,
                )
                .map_err(CliErr::msg)?;
                order.push(ReqItem::MustEnable(compiled_mes.len()));
                compiled_mes.push(CompiledMustEnable {
                    name,
                    spec_text,
                    action_sem,
                    action_spec,
                    cond_ast,
                    cond_b,
                });
            }
        }
    }

    let sanity = sanity_cnf(&model.spec).map_err(CliErr::msg)?;
    let init_witness = match solve_and_certify(cfg, &sanity).map_err(|e| CliErr::msg(e.message()))? {
        SolveOutcome::Sat(assignment) => {
            let vals = sanity
                .decode_state(&model.spec.decls, &assignment, 0)
                .map_err(CliErr::msg)?;
            let st = model.vals_to_state(&vals).map_err(CliErr::msg)?;
            model.replay(&[(None, st.clone())]).map_err(CliErr::msg)?;
            st
        }
        SolveOutcome::Unsat(_) => {
            return Err(CliErr::msg(
                "vacuous model: no legal initial state (init and assume/rule are inconsistent)",
            ));
        }
        SolveOutcome::Rejected(detail) => {
            let msg = format!(
                "xiryu-kernel rejected UNSAT proof for initial-state sanity check: {}",
                tools::one_line(&detail)
            );
            let report = Json::Object(vec![
                ("schema".into(), Json::Str("xiryu-capability/v1".into())),
                ("status".into(), Json::Str("REJECTED".into())),
                ("detail".into(), Json::Str(msg.clone())),
                ("scope".into(), Json::Str(SCOPE.into())),
                ("evidence".into(), Json::Str(EVIDENCE_BOTH.into())),
                ("explored_states".into(), Json::Null),
                ("complete".into(), Json::Null),
                ("checks".into(), Json::Array(vec![])),
            ]);
            return Ok(AuditCapabilityOutput {
                exit_code: 4,
                status: "REJECTED".to_owned(),
                assurance: Some(EVIDENCE_BOTH.to_owned()),
                scope: SCOPE.to_owned(),
                unmodeled: "initial-state sanity check rejected by xiryu-kernel".to_owned(),
                detail: msg,
                report,
            });
        }
    };

    let mut cap_reports = Vec::with_capacity(compiled_caps.len());
    for c in &compiled_caps {
        cap_reports.push(evaluate_capability(cfg, &model, &init_witness, c)?);
    }
    let me_run = if compiled_mes.is_empty() {
        None
    } else {
        Some(evaluate_must_enables(
            cfg,
            &model,
            &compiled_mes,
            None,
            crate::decl::DEFAULT_EXPLICIT_MAX_STATES,
            None,
        )?)
    };

    let mut cap_opts: Vec<Option<CheckReport>> = cap_reports.into_iter().map(Some).collect();
    let (mut me_opts, explored_states, complete) = match me_run {
        Some(run) => (
            run.reports.into_iter().map(Some).collect::<Vec<_>>(),
            Json::Int(run.explored_states as i64),
            Json::Bool(run.complete),
        ),
        None => (Vec::new(), Json::Null, Json::Null),
    };

    let mut ordered_reports = Vec::with_capacity(order.len());
    for item in order {
        match item {
            ReqItem::Cap(idx) => ordered_reports.push(cap_opts[idx].take().unwrap()),
            ReqItem::MustEnable(idx) => ordered_reports.push(me_opts[idx].take().unwrap()),
        }
    }

    let (status, exit_code, detail) = summarize(&ordered_reports);
    let evidence = if compiled_mes.is_empty() {
        EVIDENCE_CAP_ONLY
    } else {
        EVIDENCE_BOTH
    };
    let tier1_origin = (!tier1_origins.is_empty()).then(|| tier1_origins.join(", "));
    let unmodeled = if let Some(dname) = tier2_domain {
        crate::verified_domain_registry::tier2_unmodeled_line(
            "sequence existence does not guarantee completion regardless of environment",
            dname,
        )
    } else if let Some(ref origin) = tier1_origin {
        crate::frontend_plugin_stdio::tier1_unmodeled_line(
            "sequence existence does not guarantee completion regardless of environment",
            origin,
        )
    } else {
        "behaviors outside declared capability/must_enable requirements and environment fairness"
            .to_owned()
    };
    let mut fields = vec![
        ("schema".into(), Json::Str("xiryu-capability/v1".into())),
        ("status".into(), Json::Str(status.into())),
        ("detail".into(), Json::Str(detail.clone())),
        ("scope".into(), Json::Str(SCOPE.into())),
        ("evidence".into(), Json::Str(evidence.into())),
        ("explored_states".into(), explored_states),
        ("complete".into(), complete),
        (
            "checks".into(),
            Json::Array(ordered_reports.iter().map(CheckReport::to_json).collect()),
        ),
    ];
    if let Some(dname) = tier2_domain {
        fields.push((
            "assurance".into(),
            Json::Str(crate::verified_domain_spec::NATIVE_DOMAIN_ASSURANCE_TAG_TV_ONLY.into()),
        ));
        fields.push(("domain".into(), Json::Str(dname.to_owned())));
    } else if !tier1_origins.is_empty() {
        fields.push((
            "frontend_origins".into(),
            Json::Array(tier1_origins.iter().cloned().map(Json::Str).collect()),
        ));
    }
    Ok(AuditCapabilityOutput {
        exit_code,
        status: status.to_owned(),
        assurance: Some(evidence.to_owned()),
        scope: SCOPE.to_owned(),
        unmodeled,
        detail,
        report: Json::Object(fields),
    })
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn parse_named_and_unnamed_requirements() {
        let mut cc = 0;
        let mut mc = 0;
        let c1 = parse_capability_body("a -> b -> c", "t:1", &mut cc).unwrap();
        match c1 {
            RawReq::Capability { name, actions, .. } => {
                assert_eq!(name, "C1");
                assert_eq!(actions, vec!["a", "b", "c"]);
            }
            _ => panic!("expected capability"),
        }
        let c2 = parse_capability_body("retry_twice: a -> b", "t:2", &mut cc).unwrap();
        match c2 {
            RawReq::Capability { name, actions, .. } => {
                assert_eq!(name, "retry_twice");
                assert_eq!(actions, vec!["a", "b"]);
            }
            _ => panic!("expected capability"),
        }
        let m1 = parse_must_enable_body("go when forall(n in nodes: n.ok)", "t:3", &mut mc)
            .unwrap();
        match m1 {
            RawReq::MustEnable {
                name, action, cond, ..
            } => {
                assert_eq!(name, "M1");
                assert_eq!(action, "go");
                assert_eq!(cond, "forall(n in nodes: n.ok)");
            }
            _ => panic!("expected must_enable"),
        }
        let m2 = parse_must_enable_body(
            "retry_ok: retry when state == s0 and c < 2",
            "t:4",
            &mut mc,
        )
        .unwrap();
        match m2 {
            RawReq::MustEnable {
                name, action, cond, ..
            } => {
                assert_eq!(name, "retry_ok");
                assert_eq!(action, "retry");
                assert_eq!(cond, "state == s0 and c < 2");
            }
            _ => panic!("expected must_enable"),
        }
        let c3 = parse_capability_body(
            "tenant_flow: create_doc by tenant_a -> get_doc_authorized by tenant_a",
            "t:5",
            &mut cc,
        )
        .unwrap();
        match c3 {
            RawReq::Capability { name, actions, .. } => {
                assert_eq!(name, "tenant_flow");
                assert_eq!(
                    actions,
                    vec!["create_doc by tenant_a", "get_doc_authorized by tenant_a"]
                );
            }
            _ => panic!("expected capability"),
        }
        let m3 = parse_must_enable_body(
            "owner_read: get_doc_authorized by tenant_a when state == active and doc_owner == tenant_a",
            "t:6",
            &mut mc,
        )
        .unwrap();
        match m3 {
            RawReq::MustEnable {
                name, action, cond, ..
            } => {
                assert_eq!(name, "owner_read");
                assert_eq!(action, "get_doc_authorized by tenant_a");
                assert_eq!(cond, "state == active and doc_owner == tenant_a");
            }
            _ => panic!("expected must_enable"),
        }
        let c4 = parse_capability_body(
            "grant(alice, doc1) -> grant(bob, doc2) by ops",
            "t:7",
            &mut cc,
        )
        .unwrap();
        match c4 {
            RawReq::Capability { actions, .. } => {
                assert_eq!(
                    actions,
                    vec!["grant(alice, doc1)", "grant(bob, doc2) by ops"]
                );
            }
            _ => panic!("expected capability"),
        }
        let m4 = parse_must_enable_body(
            "grant(alice, doc1) by ops when not perm[alice, doc1]",
            "t:8",
            &mut mc,
        )
        .unwrap();
        match m4 {
            RawReq::MustEnable { action, cond, .. } => {
                assert_eq!(action, "grant(alice, doc1) by ops");
                assert_eq!(cond, "not perm[alice, doc1]");
            }
            _ => panic!("expected must_enable"),
        }
    }

    #[test]
    fn reject_malformed_requirements() {
        let mut cc = 0;
        let mut mc = 0;
        assert!(parse_capability_body("", "t:1", &mut cc).is_err());
        assert!(parse_capability_body("a ->", "t:1", &mut cc).is_err());
        assert!(parse_capability_body("-> a", "t:1", &mut cc).is_err());
        assert!(parse_capability_body("a b", "t:1", &mut cc).is_err());
        assert!(parse_capability_body("grant(alice, doc1", "t:1", &mut cc).is_err());
        assert!(parse_capability_body("grant (alice, doc1)", "t:1", &mut cc).is_err());
        assert!(parse_capability_body("grant(alice, doc1) extra", "t:1", &mut cc).is_err());
        assert!(parse_capability_body(": a", "t:1", &mut cc).is_err());
        assert!(parse_must_enable_body("a", "t:1", &mut mc).is_err());
        assert!(parse_must_enable_body("a when", "t:1", &mut mc).is_err());
        assert!(parse_must_enable_body("a when_not x", "t:1", &mut mc).is_err());
        assert!(parse_must_enable_body("a b when x", "t:1", &mut mc).is_err());
    }
}
