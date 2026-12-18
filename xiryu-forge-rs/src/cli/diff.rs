//! Compare finite histories on a shared declarative schema. Enumerate Path B
//! and replay each reported witness against both Path A translations. With
//! `--allow`, filter declared first-divergence changes without modifying model
//! assumptions and DRAT-certify the absence of out-of-scope first divergences.
mod allow;
mod certify;

use super::*;
use crate::cnf::Val;
use crate::explore::{fold, models, subst, ExploreError, Layer};
use crate::tv::{eval_b, BExpr, BSemantics};
use allow::{load_allowances, matches_rule, Allowance, Direction};
use certify::{
    certify_bounded_bmc, certify_inductive_closure, check_spec_atom_alignment, CertOutcome,
};
use std::collections::{BTreeMap, BTreeSet, HashMap};
use xiryu_decl_ir::{BoolExpr, DeclarativeSpec, EnumOperand, IntExpr, VarValues};

type State = Vec<usize>;
type Search<T> = Result<T, ExploreError>;

enum LoadErr {
    Cli(CliErr),
    Rejected(String),
}

impl From<CliErr> for LoadErr {
    fn from(e: CliErr) -> Self {
        LoadErr::Cli(e)
    }
}

struct Model {
    spec: Spec,
    decl: DeclarativeSpec,
    sem: BSemantics,
    actions: BTreeMap<String, usize>,
}

// Mirror trace refine's name resolution. An alias may repeat for the same
// item, but must never refer to two different items in its namespace.
fn check_aliases<const N: usize>(
    kind: &str,
    groups: impl Iterator<Item = [String; N]>,
) -> Result<(), CliErr> {
    let mut seen = BTreeMap::new();
    for (i, names) in groups.enumerate() {
        for name in names {
            if seen.insert(name.clone(), i).is_some_and(|prev| prev != i) {
                return Err(CliErr::msg(format!(
                    "ambiguous {kind} name {name:?} for trace replay"
                )));
            }
        }
    }
    Ok(())
}

fn load_validated_for_diff(
    cfg: &SolverConfig,
    path: &Path,
    schema: &xiryu_decl_ir::DeclarativeSchema,
) -> Result<(Spec, DeclarativeSpec, BSemantics), LoadErr> {
    use xiryu_decl_ir::parser::{parse_declarative_spec, ParseOptions};
    let (base, _) = include_base_for_path(path);
    let (_, source) = refine_source(path);
    let opts = ParseOptions {
        base_dir: base.as_deref(),
        source_name: source.as_deref(),
        ..Default::default()
    };
    let decl = parse_declarative_spec(schema, &read_utf8_file(path)?, &opts)
        .map_err(|e| CliErr::spec(e.message))?;
    let spec = crate::xry_parser::parse_xry_spec(&xiryu_decl_xry::emit_xry(&decl))
        .map_err(CliErr::spec)?;
    let sem = xiryu_decl_semantics::build_semantics(&decl).map_err(|e| CliErr::spec(e.message))?;
    let (sem, _) = crate::decl::sem_object_to_tv(&sem).map_err(CliErr::msg)?;
    let tv = crate::tv::validate_translation_for(cfg, &sem, &spec, crate::tv::TvScope::IncludeTransitions)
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
    Ok((spec, decl, sem))
}

impl Model {
    fn load(
        cfg: &SolverConfig,
        path: &Path,
        schema: &xiryu_decl_ir::DeclarativeSchema,
    ) -> Result<Self, LoadErr> {
        let (spec, decl, sem) = load_validated_for_diff(cfg, path, schema)?;
        if sem.transitions.is_empty() {
            return Err(CliErr::msg("diff requires named operations").into());
        }
        check_aliases(
            "action",
            sem.transitions
                .iter()
                .map(|t| [t.label.clone(), t.name.clone()]),
        )?;
        let actions = sem
            .transitions
            .iter()
            .enumerate()
            .map(|(i, t)| (t.label.clone(), i))
            .collect();
        check_aliases(
            "variable",
            decl.decls.iter().map(|d| {
                [
                    decl_expr::display_name(d),
                    d.domain_name.clone(),
                    d.xry_name.clone(),
                ]
            }),
        )?;
        for d in &decl.decls {
            if let (VarValues::Strings(labels), VarValues::Strings(names)) =
                (&d.values, &d.xry_values)
            {
                check_aliases(
                    "enum value",
                    labels
                        .iter()
                        .zip(names)
                        .map(|(l, n)| [l.clone(), n.clone()]),
                )?;
            }
        }
        if spec
            .decls
            .iter()
            .map(|d| &d.name)
            .ne(sem.vars.iter().map(|d| &d.name))
        {
            return Err(CliErr::msg("ambiguous state correspondence").into());
        }
        Ok(Self {
            spec,
            decl,
            sem,
            actions,
        })
    }

    fn initial(&self, cap: usize) -> Search<BTreeSet<State>> {
        let init = fold(&BExpr::And(vec![
            self.sem.init.clone(),
            self.sem.assume.clone(),
        ]));
        Ok(models(&self.sem, &init, Layer::Cur, cap, None)?
            .into_iter()
            .collect())
    }

    fn successor(&self, state: &State, label: &str, cap: usize) -> Search<Option<State>> {
        let tr = &self.sem.transitions[self.actions[label]];
        let rel = subst(&tr.rel, Some(Layer::Cur), state);
        let mut result = None;
        for next in models(&self.sem, &rel, Layer::Next, cap, None)? {
            if eval_b(&self.sem.assume, &next, None, None, &self.sem.transitions)
                .map_err(ExploreError::Tool)?
            {
                if result.is_some() {
                    return Err(ExploreError::Tool(format!(
                        "unsupported nondeterministic operation {label}"
                    )));
                }
                result = Some(next);
            }
        }
        Ok(result)
    }

    fn state_bits(&self, s: &State) -> Result<Vec<bool>, String> {
        let values = s
            .iter()
            .enumerate()
            .map(|(j, &v)| self.sem.vars[j].values[v].clone())
            .collect::<Vec<_>>();
        refine_cmd::atoms(&self.spec, &values)
    }

    fn state_json(&self, s: &State) -> Json {
        Json::Object(
            self.decl
                .decls
                .iter()
                .enumerate()
                .map(|(i, d)| {
                    let value = match &self.sem.vars[i].values[s[i]] {
                        Val::Bool(b) => Json::Bool(*b),
                        Val::Int(n) => Json::Int(*n),
                        Val::Enum(_) => {
                            let VarValues::Strings(labels) = &d.values else {
                                unreachable!()
                            };
                            Json::Str(labels[s[i]].clone())
                        }
                    };
                    (decl_expr::display_name(d), value)
                })
                .collect(),
        )
    }

    // Return the first illegal step, including the initial condition and
    // post-state assumptions. Use the action name even for equal endpoints.
    fn replay(&self, path: &[Node]) -> Result<Option<usize>, String> {
        let mut prev: Option<Vec<bool>> = None;
        for (i, node) in path.iter().enumerate() {
            let cur = self.state_bits(&node.state)?;
            let legal = match &prev {
                None => refine_cmd::holds(&self.spec.inits, &cur, None)?,
                Some(bits) => {
                    let name = &self.sem.transitions[self.actions[&node.action]].name;
                    refine_cmd::step(&self.spec, bits, &cur, Some(name))?
                }
            };
            if !legal || !refine_cmd::holds(&self.spec.rules, &cur, None)? {
                return Ok(Some(i));
            }
            prev = Some(cur);
        }
        Ok(None)
    }
}

#[derive(Clone)]
struct Node {
    state: State,
    parent: Option<usize>,
    action: String,
    depth: usize,
}

struct Outcome {
    status: &'static str,
    reason: String,
    old: Json,
    new: Json,
}

impl Outcome {
    fn plain(status: &'static str, reason: &str) -> Self {
        Self {
            status,
            reason: reason.into(),
            old: Json::Null,
            new: Json::Null,
        }
    }
}

struct SearchReport {
    outcome: Outcome,
    seen_states: Vec<State>,
    explored_states: usize,
    max_common_depth: usize,
    checked_steps: Option<usize>,
    cutoff: Option<&'static str>,
    matched_counts: Vec<usize>,
}

fn difference(
    models: [&Model; 2],
    queue: &[Node],
    parent: Option<usize>,
    action: &str,
    targets: [Option<State>; 2],
    has_allowances: bool,
    allowed_divergences: usize,
) -> Search<Outcome> {
    let mut prefix = vec![];
    let mut cursor = parent;
    while let Some(i) = cursor {
        prefix.push(queue[i].clone());
        cursor = queue[i].parent;
    }
    prefix.reverse();
    let status = match (&targets[0], &targets[1]) {
        (Some(_), None) => "REMOVED",
        (None, Some(_)) => "ADDED",
        _ => "CHANGED",
    };
    let mut traces = [Json::Null, Json::Null];
    for (side, target) in targets.into_iter().enumerate() {
        let Some(state) = target else { continue };
        let depth = prefix.len();
        prefix.push(Node {
            state,
            parent,
            action: action.into(),
            depth,
        });
        for (j, m) in models.iter().enumerate() {
            let rejected = m.replay(&prefix).map_err(ExploreError::Tool)?;
            if rejected != (j != side).then_some(depth) {
                return Err(ExploreError::Tool(
                    "DOMAIN MISMATCH: witness replay failed".into(),
                ));
            }
        }
        traces[side] = Json::Array(
            prefix
                .iter()
                .map(|n| {
                    let mut fields = vec![("state".into(), models[side].state_json(&n.state))];
                    if n.depth != 0 {
                        fields.push(("action".into(), Json::Str(n.action.clone())))
                    }
                    Json::Object(fields)
                })
                .collect(),
        );
        prefix.pop();
    }
    let [old, new] = traces;
    let reason = if has_allowances {
        if allowed_divergences > 0 {
            format!(
                "first disallowed divergence at step {} ({allowed_divergences} allowed divergence(s) matched on other paths)",
                prefix.len()
            )
        } else {
            format!("first disallowed divergence at step {}", prefix.len())
        }
    } else {
        format!("first divergence at step {}", prefix.len())
    };
    Ok(Outcome {
        status,
        reason,
        old,
        new,
    })
}

fn search(
    old: &Model,
    new: &Model,
    depth: Option<usize>,
    cap: usize,
    allowances: &[Allowance],
) -> Search<SearchReport> {
    let has_allow = !allowances.is_empty();
    let mut matched_counts = vec![0usize; allowances.len()];
    let mut allowed_divergences = 0usize;

    let a = old.initial(cap)?;
    let b = new.initial(cap)?;
    for (side, states) in [("old", &a), ("new", &b)] {
        if states.is_empty() {
            return Err(ExploreError::Tool(format!(
                "empty legal initial set in {side} model"
            )));
        }
    }
    if let Some(s) = a.symmetric_difference(&b).next() {
        let outcome = difference(
            [old, new],
            &[],
            None,
            "",
            [a.get(s).cloned(), b.get(s).cloned()],
            has_allow,
            0,
        )?;
        return Ok(SearchReport {
            outcome,
            seen_states: vec![],
            explored_states: 0,
            max_common_depth: 0,
            checked_steps: Some(0),
            cutoff: None,
            matched_counts,
        });
    }
    // Before the first difference both states are identical. The first
    // prefix reaching each such state suffices for every outgoing label.
    let mut queue: Vec<_> = a
        .iter()
        .map(|s| Node {
            state: s.clone(),
            parent: None,
            action: String::new(),
            depth: 0,
        })
        .collect();
    let mut seen = a;
    let mut max_common_depth = 0usize;
    let mut i = 0;
    while i < queue.len() {
        let d = queue[i].depth;
        if d > max_common_depth {
            max_common_depth = d;
        }
        if depth == Some(d) {
            let unused = matched_counts.iter().filter(|&&c| c == 0).count();
            let reason = if has_allow {
                if unused > 0 {
                    format!(
                        "no out-of-scope difference within {d} steps (depth limit); {allowed_divergences} allowed divergence(s) matched, {unused} allowance(s) never matched within explored bound"
                    )
                } else {
                    format!(
                        "no out-of-scope difference within {d} steps (depth limit); {allowed_divergences} allowed divergence(s) matched"
                    )
                }
            } else {
                format!("no difference within {d} steps (depth limit)")
            };
            return Ok(SearchReport {
                outcome: Outcome::plain("INCOMPLETE", &reason),
                seen_states: seen.iter().cloned().collect(),
                explored_states: seen.len(),
                max_common_depth,
                checked_steps: Some(d),
                cutoff: Some("depth_limit"),
                matched_counts,
            });
        }
        for label in old.actions.keys() {
            let s = &queue[i].state;
            let x = old.successor(s, label, cap)?;
            let y = new.successor(s, label, cap)?;
            if x != y {
                if has_allow {
                    let allowed_dir = match (&x, &y) {
                        (Some(post), None) => Some((Direction::Removed, old, post)),
                        (None, Some(post)) => Some((Direction::Added, new, post)),
                        _ => None, // CHANGED is never exempted by removed/added allowances
                    };
                    if let Some((dir, post_model, post_state)) = allowed_dir {
                        let pre_bits = old.state_bits(s).map_err(ExploreError::Tool)?;
                        let post_bits = post_model
                            .state_bits(post_state)
                            .map_err(ExploreError::Tool)?;
                        let mut any_match = false;
                        for (idx, rule) in allowances.iter().enumerate() {
                            if matches_rule(rule, dir, label, &pre_bits, &post_bits)
                                .map_err(ExploreError::Tool)?
                            {
                                matched_counts[idx] += 1;
                                any_match = true;
                            }
                        }
                        if any_match {
                            allowed_divergences += 1;
                            // Continue searching other actions and paths (AC 3); do not
                            // enqueue the diverged post-state as a common prefix state.
                            continue;
                        }
                    }
                }
                let outcome = difference(
                    [old, new],
                    &queue,
                    Some(i),
                    label,
                    [x, y],
                    has_allow,
                    allowed_divergences,
                )?;
                return Ok(SearchReport {
                    outcome,
                    seen_states: seen.iter().cloned().collect(),
                    explored_states: seen.len(),
                    max_common_depth,
                    checked_steps: Some(d + 1),
                    cutoff: None,
                    matched_counts,
                });
            }
            if let Some(state) = x {
                if seen.insert(state.clone()) {
                    if seen.len() > cap {
                        return Ok(SearchReport {
                            outcome: Outcome::plain(
                                "INCOMPLETE",
                                &format!("more than {cap} reachable states"),
                            ),
                            seen_states: vec![],
                            explored_states: cap,
                            max_common_depth,
                            checked_steps: None,
                            cutoff: Some("state_budget"),
                            matched_counts,
                        });
                    }
                    queue.push(Node {
                        state,
                        parent: Some(i),
                        action: label.clone(),
                        depth: d + 1,
                    });
                }
            }
        }
        i += 1;
    }
    let unused = matched_counts.iter().filter(|&&c| c == 0).count();
    let (status, reason) = if has_allow {
        if allowed_divergences > 0 {
            let msg = if unused > 0 {
                format!(
                    "complete exploration of {} reachable common states ({allowed_divergences} allowed divergence(s) matched, 0 disallowed; {unused} allowance(s) never matched)",
                    seen.len()
                )
            } else {
                format!(
                    "complete exploration of {} reachable common states ({allowed_divergences} allowed divergence(s) matched, 0 disallowed)",
                    seen.len()
                )
            };
            ("ALLOWED", msg)
        } else {
            (
                "MATCH",
                format!(
                    "complete exploration of {} reachable common states (0 differences; {unused} allowance(s) never matched)",
                    seen.len()
                ),
            )
        }
    } else {
        (
            "MATCH",
            format!("complete exploration of {} reachable states", seen.len()),
        )
    };
    Ok(SearchReport {
        outcome: Outcome::plain(status, &reason),
        seen_states: seen.iter().cloned().collect(),
        explored_states: seen.len(),
        max_common_depth,
        checked_steps: Some(max_common_depth + 1),
        cutoff: None,
        matched_counts,
    })
}

fn decl_display_map(decl: &DeclarativeSpec) -> HashMap<String, String> {
    let mut map = HashMap::with_capacity(decl.decls.len() * 2);
    for d in &decl.decls {
        let disp = decl_expr::display_name(d);
        map.insert(d.domain_name.clone(), disp.clone());
        map.insert(d.xry_name.clone(), disp);
    }
    map
}

fn resolve_display<'a>(names: &'a HashMap<String, String>, raw: &'a str) -> &'a str {
    names.get(raw).map(String::as_str).unwrap_or(raw)
}

fn format_int_expr(e: &IntExpr, names: &HashMap<String, String>) -> String {
    match e {
        IntExpr::Const(n) => n.to_string(),
        IntExpr::Var { name, is_next } => {
            let disp = resolve_display(names, name);
            if *is_next {
                format!("next.{disp}")
            } else {
                disp.to_string()
            }
        }
        IntExpr::SymLookup(lk) => lk.display.clone(),
        IntExpr::Neg(sub) => format!("(-{})", format_int_expr(sub, names)),
        IntExpr::Bin { op, lhs, rhs } => {
            format!(
                "({} {op} {})",
                format_int_expr(lhs, names),
                format_int_expr(rhs, names)
            )
        }
    }
}

fn format_bool_expr(e: &BoolExpr, names: &HashMap<String, String>) -> String {
    let pfx = |is_next: bool| if is_next { "next." } else { "" };
    match e {
        BoolExpr::Const(b) => b.to_string(),
        BoolExpr::StateEq {
            state,
            positive,
            is_next,
        } => {
            let op = if *positive { "==" } else { "!=" };
            format!("{}state {op} {state}", pfx(*is_next))
        }
        BoolExpr::BoolRef {
            name,
            positive,
            is_next,
        } => {
            let disp = resolve_display(names, name);
            if *positive {
                format!("{}{disp}", pfx(*is_next))
            } else {
                format!("not {}{disp}", pfx(*is_next))
            }
        }
        BoolExpr::SymBoolRef { lookup } => lookup.display.clone(),
        BoolExpr::EnumEq {
            var,
            value,
            positive,
            is_next,
        } => {
            let disp = resolve_display(names, var);
            let op = if *positive { "==" } else { "!=" };
            format!("{}{disp} {op} {value}", pfx(*is_next))
        }
        BoolExpr::SymEnumEq {
            lookup,
            value,
            positive,
        } => {
            let op = if *positive { "==" } else { "!=" };
            format!("{} {op} {value}", lookup.display)
        }
        BoolExpr::EnumEqEnum {
            var1,
            var2,
            positive,
            is_next1,
            is_next2,
        } => {
            let d1 = resolve_display(names, var1);
            let d2 = resolve_display(names, var2);
            let op = if *positive { "==" } else { "!=" };
            format!("{}{d1} {op} {}{d2}", pfx(*is_next1), pfx(*is_next2))
        }
        BoolExpr::SymEnumEqOp { lhs, rhs, positive } => {
            let fmt_op = |op: &EnumOperand| match op {
                EnumOperand::Var { name, is_next } => {
                    format!("{}{}", pfx(*is_next), resolve_display(names, name))
                }
                EnumOperand::Sym(lk) => lk.display.clone(),
            };
            let op = if *positive { "==" } else { "!=" };
            format!("{} {op} {}", fmt_op(lhs), fmt_op(rhs))
        }
        BoolExpr::RecEqUser {
            slot,
            user,
            positive,
            is_next,
        } => {
            let disp = resolve_display(names, slot);
            let op = if *positive { "==" } else { "!=" };
            format!("{}{disp} {op} {user}", pfx(*is_next))
        }
        BoolExpr::RecEqRec {
            slot1,
            slot2,
            positive,
            is_next1,
            is_next2,
        } => {
            let d1 = resolve_display(names, slot1);
            let d2 = resolve_display(names, slot2);
            let op = if *positive { "==" } else { "!=" };
            format!("{}{d1} {op} {}{d2}", pfx(*is_next1), pfx(*is_next2))
        }
        BoolExpr::RecHasRole {
            slot,
            role,
            positive,
            is_next,
        } => {
            let disp = resolve_display(names, slot);
            let body = format!("{}{disp} has_role {role}", pfx(*is_next));
            if *positive { body } else { format!("not ({body})") }
        }
        BoolExpr::ActorEqSlot { slot, positive } => {
            let disp = resolve_display(names, slot);
            let op = if *positive { "==" } else { "!=" };
            format!("actor {op} {disp}")
        }
        BoolExpr::IntCmp { op, lhs, rhs } => {
            format!(
                "{} {op} {}",
                format_int_expr(lhs, names),
                format_int_expr(rhs, names)
            )
        }
        BoolExpr::Unchanged(vs) => format!(
            "unchanged({})",
            vs.iter()
                .map(|v| resolve_display(names, v))
                .collect::<Vec<_>>()
                .join(", ")
        ),
        BoolExpr::Not(sub) => format!("not ({})", format_bool_expr(sub, names)),
        BoolExpr::And(xs) => xs
            .iter()
            .map(|x| format_bool_expr(x, names))
            .collect::<Vec<_>>()
            .join(" and "),
        BoolExpr::Or(xs) => format!(
            "({})",
            xs.iter()
                .map(|x| format_bool_expr(x, names))
                .collect::<Vec<_>>()
                .join(" or ")
        ),
        BoolExpr::Imp(a, b) => format!(
            "({} -> {})",
            format_bool_expr(a, names),
            format_bool_expr(b, names)
        ),
        BoolExpr::Iff(a, b) => format!(
            "({} <-> {})",
            format_bool_expr(a, names),
            format_bool_expr(b, names)
        ),
    }
}

fn changes(a: &DeclarativeSpec, b: &DeclarativeSpec) -> Vec<&'static str> {
    [
        (
            "requirements",
            a.forbids != b.forbids
                || a.eventuallies != b.eventuallies
                || a.always_eventuallies != b.always_eventuallies,
        ),
        ("assumptions", a.assumes != b.assumes),
        (
            "fairness",
            a.fairs != b.fairs || a.weak_fairs != b.weak_fairs || a.strong_fairs != b.strong_fairs,
        ),
        ("mode", a.mode != b.mode),
        ("horizon", a.steps != b.steps),
    ]
    .into_iter()
    .filter_map(|(k, changed)| changed.then_some(k))
    .collect()
}

fn cert_json(cert: &CertOutcome) -> Json {
    match cert {
        CertOutcome::Accepted {
            kind,
            checked_steps,
            obligations,
            detail,
        } => Json::Object(vec![
            ("status".into(), Json::Str("ACCEPTED".into())),
            ("kind".into(), Json::Str((*kind).into())),
            (
                "checked_steps".into(),
                checked_steps
                    .map(|n| Json::Int(n as i64))
                    .unwrap_or(Json::Null),
            ),
            ("obligations".into(), Json::Int(*obligations as i64)),
            ("detail".into(), Json::Str(detail.clone())),
        ]),
        CertOutcome::Rejected { kind, detail } => Json::Object(vec![
            ("status".into(), Json::Str("REJECTED".into())),
            ("kind".into(), Json::Str((*kind).into())),
            ("checked_steps".into(), Json::Null),
            ("obligations".into(), Json::Int(0)),
            ("detail".into(), Json::Str(detail.clone())),
        ]),
        CertOutcome::NotRun { detail } => Json::Object(vec![
            ("status".into(), Json::Str("NOT_RUN".into())),
            ("kind".into(), Json::Str("none".into())),
            ("checked_steps".into(), Json::Null),
            ("obligations".into(), Json::Int(0)),
            ("detail".into(), Json::Str(detail.clone())),
        ]),
    }
}

fn emit_tv_rejected(json: bool, detail: &str) -> u8 {
    let scope = "no verdict (1-step translation validation proof rejected by xiryu-kernel)";
    let evidence = "1-step DRAT translation validation rejected by xiryu-kernel";
    let cert = CertOutcome::Rejected {
        kind: "translation_validation",
        detail: detail.to_string(),
    };
    if json {
        println!(
            "{}",
            Json::Object(vec![
                ("schema".into(), Json::Str("xiryu-diff/v1".into())),
                ("status".into(), Json::Str("REJECTED".into())),
                ("detail".into(), Json::Str(detail.into())),
                ("scope".into(), Json::Str(scope.into())),
                ("evidence".into(), Json::Str(evidence.into())),
                ("changes".into(), Json::Array(vec![])),
                ("step".into(), Json::Null),
                ("old_trace".into(), Json::Null),
                ("new_trace".into(), Json::Null),
                (
                    "bounds".into(),
                    Json::Object(vec![
                        ("complete".into(), Json::Bool(false)),
                        ("cutoff".into(), Json::Null),
                        ("checked_steps".into(), Json::Null),
                        ("depth_limit".into(), Json::Null),
                        ("max_states".into(), Json::Null),
                        ("explored_states".into(), Json::Int(0)),
                    ]),
                ),
                (
                    "assumptions".into(),
                    Json::Object(vec![
                        ("old_count".into(), Json::Int(0)),
                        ("new_count".into(), Json::Int(0)),
                        ("changed".into(), Json::Bool(false)),
                        ("old".into(), Json::Array(vec![])),
                        ("new".into(), Json::Array(vec![])),
                    ]),
                ),
                ("kernel_proof".into(), cert_json(&cert)),
                ("allowances".into(), Json::Array(vec![])),
                ("unused_allowances".into(), Json::Array(vec![])),
            ])
            .to_json_string()
        );
    } else {
        println!("[xiryu] Result: REJECTED");
        println!("[xiryu] Detail: {detail}");
        println!("[xiryu] Scope: {scope}");
        println!("[xiryu] Evidence: {evidence}");
        println!("[xiryu] Kernel proof: REJECTED (translation_validation)");
    }
    4
}

fn run(args: &[String]) -> Result<u8, CliErr> {
    let (mut files, mut domain, mut depth, mut json) = (vec![], None, None, false);
    let mut allow_files: Vec<&str> = vec![];
    let mut cap = crate::decl::DEFAULT_EXPLICIT_MAX_STATES;
    let mut i = 0;
    while i < args.len() {
        let (flag, inline) = split_flag(&args[i]);
        match flag {
            "--domain" => domain = Some(take_opt_val(args, &mut i, inline, flag)?),
            "--allow" => {
                let val = take_opt_val(args, &mut i, inline, flag)?;
                if inline.is_none() && val.starts_with('-') && val != "-" {
                    return Err(CliErr::msg(format!("argument {flag}: expected one argument")));
                }
                allow_files.push(val);
            }
            "--depth" | "--max-states" => {
                let n = take_opt_val(args, &mut i, inline, flag)?
                    .parse::<usize>()
                    .map_err(|_| CliErr::msg(format!("invalid {flag}")))?;
                if flag == "--depth" {
                    depth = Some(n)
                } else {
                    cap = n
                }
            }
            "--json" if inline.is_none() => json = true,
            "--" if inline.is_none() => {
                files.extend(args[i + 1..].iter());
                break;
            }
            _ if flag.starts_with('-') => {
                return Err(CliErr::msg(format!("unknown option {flag}")))
            }
            _ => files.push(&args[i]),
        }
        i += 1;
    }
    let [left, right] = files.as_slice() else {
        return Err(CliErr::msg("diff requires OLD NEW"));
    };
    if cap == 0 {
        return Err(CliErr::msg("--max-states must be positive"));
    }
    let name = domain.ok_or_else(|| CliErr::msg("diff requires --domain DOMAIN_OR_TOML"))?;
    let schema = xiryu_decl_ir::schema::load_declarative_schema_from_source(
        &resolve_schema_source_arg(name),
        domains_dir_if_present().as_deref(),
        templates_dir_if_present().as_deref(),
    )
    .map_err(|e| CliErr::msg(format!("diff requires a declarative domain: {}", e.message)))?;
    let cfg = check_solver()?;
    let old = match Model::load(&cfg, Path::new(left), &schema) {
        Ok(m) => m,
        Err(LoadErr::Rejected(detail)) => return Ok(emit_tv_rejected(json, &detail)),
        Err(LoadErr::Cli(e)) => return Err(e),
    };
    let new = match Model::load(&cfg, Path::new(right), &schema) {
        Ok(m) => m,
        Err(LoadErr::Rejected(detail)) => return Ok(emit_tv_rejected(json, &detail)),
        Err(LoadErr::Cli(e)) => return Err(e),
    };
    if old.decl.decls != new.decl.decls || old.actions.keys().ne(new.actions.keys()) {
        return Err(CliErr::msg(
            "unsupported state or operation schema mismatch",
        ));
    }
    check_spec_atom_alignment(&old.spec, &new.spec).map_err(CliErr::msg)?;
    let allowances = load_allowances(&allow_files, &schema, &old, &new)?;
    let has_allow = !allowances.is_empty();
    let decl_changes = changes(&old.decl, &new.decl);

    let mut report = match search(&old, &new, depth, cap, &allowances) {
        Ok(r) => r,
        Err(ExploreError::Budget(m)) => SearchReport {
            outcome: Outcome::plain("INCOMPLETE", &m),
            seen_states: vec![],
            explored_states: 0,
            max_common_depth: 0,
            checked_steps: None,
            cutoff: Some("state_budget"),
            matched_counts: vec![0; allowances.len()],
        },
        Err(ExploreError::Tool(m)) => return Err(CliErr::msg(m)),
    };

    let cert = if has_allow {
        match (report.outcome.status, report.cutoff) {
            ("MATCH" | "ALLOWED", None) => {
                let common_bits: Vec<Vec<bool>> = report
                    .seen_states
                    .iter()
                    .map(|s| old.state_bits(s))
                    .collect::<Result<_, _>>()
                    .map_err(CliErr::msg)?;
                certify_inductive_closure(
                    &cfg,
                    &old,
                    &new,
                    &allowances,
                    &common_bits,
                    report.checked_steps.unwrap_or(0),
                )
                .map_err(CliErr::msg)?
            }
            ("INCOMPLETE", Some("depth_limit")) => {
                let d = report.checked_steps.unwrap_or(0);
                certify_bounded_bmc(&cfg, &old, &new, &allowances, d).map_err(CliErr::msg)?
            }
            ("INCOMPLETE", Some("state_budget")) => CertOutcome::NotRun {
                detail: "search stopped by --max-states budget before closure".into(),
            },
            _ => CertOutcome::NotRun {
                detail: "disallowed difference witness found and replayed on both translated models"
                    .into(),
            },
        }
    } else {
        CertOutcome::NotRun {
            detail: "explicit comparison without diff certificate".into(),
        }
    };

    if let CertOutcome::Rejected { detail, .. } = &cert {
        report.outcome = Outcome::plain("REJECTED", detail);
    }

    let scope = if has_allow {
        "first divergence along common finite named execution prefixes under each model's assumptions; continuations after an allowed divergence are unchecked. Property and fairness equivalence unchecked"
    } else {
        "finite named executions under each model's assumptions. Property and fairness equivalence unchecked"
    };
    let evidence = if !has_allow {
        "1-step DRAT translation validation on both sides. Explicit comparison with no diff certificate".to_string()
    } else {
        match &cert {
            CertOutcome::Accepted {
                kind: "inductive_closure",
                ..
            } => "1-step DRAT translation validation on both sides. Explicit common-prefix search plus DRAT-certified inductive closure proof (xiryu-kernel accepted)".to_string(),
            CertOutcome::Accepted {
                kind: "bounded_bmc",
                checked_steps: Some(d),
                ..
            } => format!(
                "1-step DRAT translation validation on both sides. Explicit common-prefix search plus DRAT-certified bounded proof through {d} steps (xiryu-kernel accepted)"
            ),
            CertOutcome::Accepted { .. } => "1-step DRAT translation validation on both sides. DRAT-certified out-of-scope check (xiryu-kernel accepted)".to_string(),
            CertOutcome::Rejected { .. } => "1-step DRAT translation validation on both sides. Out-of-scope difference proof rejected by xiryu-kernel".to_string(),
            CertOutcome::NotRun { .. } if matches!(report.outcome.status, "REMOVED" | "ADDED" | "CHANGED") => {
                "1-step DRAT translation validation on both sides. Disallowed witness replayed on both translated models".to_string()
            }
            CertOutcome::NotRun { detail } => {
                format!("1-step DRAT translation validation on both sides. Explicit comparison with no diff certificate ({detail})")
            }
        }
    };

    let old_names = decl_display_map(&old.decl);
    let new_names = decl_display_map(&new.decl);
    let old_assumes: Vec<String> = old
        .decl
        .assumes
        .iter()
        .map(|e| format_bool_expr(e, &old_names))
        .collect();
    let new_assumes: Vec<String> = new
        .decl
        .assumes
        .iter()
        .map(|e| format_bool_expr(e, &new_names))
        .collect();
    let assumes_changed = old.decl.assumes != new.decl.assumes;
    let complete = report.cutoff.is_none()
        && matches!(report.outcome.status, "MATCH" | "ALLOWED");

    let unused_ids: Vec<String> = allowances
        .iter()
        .zip(&report.matched_counts)
        .filter_map(|(r, &c)| (c == 0).then(|| r.id.clone()))
        .collect();

    if json {
        let step = match (&report.outcome.old, &report.outcome.new) {
            (Json::Array(t), _) | (_, Json::Array(t)) => Json::Int((t.len() - 1) as i64),
            _ => Json::Null,
        };
        let allowances_json = allowances
            .iter()
            .zip(&report.matched_counts)
            .map(|(r, &matched)| {
                Json::Object(vec![
                    ("id".into(), Json::Str(r.id.clone())),
                    ("direction".into(), Json::Str(r.direction.as_str().into())),
                    ("action".into(), Json::Str(r.action.clone())),
                    ("pre".into(), Json::Str(r.pre_raw.clone())),
                    ("pre_version".into(), Json::Str("common".into())),
                    ("post".into(), Json::Str(r.post_raw.clone())),
                    (
                        "post_version".into(),
                        Json::Str(r.direction.post_version().into()),
                    ),
                    ("reason".into(), Json::Str(r.reason.clone())),
                    ("matched".into(), Json::Int(matched as i64)),
                ])
            })
            .collect();
        println!(
            "{}",
            Json::Object(vec![
                ("schema".into(), Json::Str("xiryu-diff/v1".into())),
                ("status".into(), Json::Str(report.outcome.status.into())),
                ("detail".into(), Json::Str(report.outcome.reason)),
                ("scope".into(), Json::Str(scope.into())),
                ("evidence".into(), Json::Str(evidence)),
                (
                    "changes".into(),
                    Json::Array(
                        decl_changes
                            .iter()
                            .map(|s| Json::Str(s.to_string()))
                            .collect()
                    )
                ),
                ("step".into(), step),
                ("old_trace".into(), report.outcome.old),
                ("new_trace".into(), report.outcome.new),
                (
                    "bounds".into(),
                    Json::Object(vec![
                        ("complete".into(), Json::Bool(complete)),
                        (
                            "cutoff".into(),
                            report
                                .cutoff
                                .map(|c| Json::Str(c.into()))
                                .unwrap_or(Json::Null),
                        ),
                        (
                            "checked_steps".into(),
                            report
                                .checked_steps
                                .map(|n| Json::Int(n as i64))
                                .unwrap_or(Json::Null),
                        ),
                        (
                            "depth_limit".into(),
                            depth.map(|n| Json::Int(n as i64)).unwrap_or(Json::Null),
                        ),
                        ("max_states".into(), Json::Int(cap as i64)),
                        (
                            "explored_states".into(),
                            Json::Int(report.explored_states as i64),
                        ),
                    ]),
                ),
                (
                    "assumptions".into(),
                    Json::Object(vec![
                        ("old_count".into(), Json::Int(old_assumes.len() as i64)),
                        ("new_count".into(), Json::Int(new_assumes.len() as i64)),
                        ("changed".into(), Json::Bool(assumes_changed)),
                        (
                            "old".into(),
                            Json::Array(old_assumes.into_iter().map(Json::Str).collect()),
                        ),
                        (
                            "new".into(),
                            Json::Array(new_assumes.into_iter().map(Json::Str).collect()),
                        ),
                    ]),
                ),
                ("kernel_proof".into(), cert_json(&cert)),
                ("allowances".into(), Json::Array(allowances_json)),
                (
                    "unused_allowances".into(),
                    Json::Array(unused_ids.into_iter().map(Json::Str).collect()),
                ),
            ])
            .to_json_string()
        );
    } else {
        println!("[xiryu] Result: {}", report.outcome.status);
        println!("[xiryu] Detail: {}", report.outcome.reason);
        println!("[xiryu] Scope: {scope}\n[xiryu] Evidence: {evidence}\n[xiryu] Changed declarations: {decl_changes:?}");
        if has_allow {
            let bounds_line = match report.cutoff {
                None if complete => format!(
                    "complete closure across {} common state(s) (max prefix depth {}, checked through step {}; --max-states {cap})",
                    report.explored_states,
                    report.max_common_depth,
                    report.checked_steps.unwrap_or(0)
                ),
                Some("depth_limit") => format!(
                    "depth cutoff at {} step(s) across {} common state(s) (paths > {} steps unchecked; --max-states {cap})",
                    report.checked_steps.unwrap_or(0),
                    report.explored_states,
                    report.checked_steps.unwrap_or(0)
                ),
                Some("state_budget") => {
                    format!("state budget cutoff (--max-states {cap}; incomplete exploration)")
                }
                _ => format!(
                    "stopped on disallowed witness at step {} (explored {} common state(s); --max-states {cap})",
                    report.checked_steps.unwrap_or(0),
                    report.explored_states
                ),
            };
            println!("[xiryu] Bounds: {bounds_line}");
            println!(
                "[xiryu] Assumptions: old={} new={} ({})",
                old_assumes.len(),
                new_assumes.len(),
                if assumes_changed { "changed" } else { "unchanged" }
            );
            match &cert {
                CertOutcome::Accepted {
                    kind,
                    checked_steps,
                    obligations,
                    ..
                } => match checked_steps {
                    Some(d) if *kind == "bounded_bmc" => println!(
                        "[xiryu] Kernel proof: ACCEPTED ({kind}, steps 0..={d}, {obligations} obligation(s))"
                    ),
                    _ => println!(
                        "[xiryu] Kernel proof: ACCEPTED ({kind}, {obligations} obligation(s))"
                    ),
                },
                CertOutcome::Rejected { kind, detail } => {
                    println!("[xiryu] Kernel proof: REJECTED ({kind}: {detail})");
                }
                CertOutcome::NotRun { detail } => {
                    println!("[xiryu] Kernel proof: NOT_RUN ({detail})");
                }
            }
            let summary: Vec<String> = allowances
                .iter()
                .zip(&report.matched_counts)
                .map(|(r, &c)| {
                    format!(
                        "{} ({} {}, post@{}): {} match(es)",
                        r.id,
                        r.direction.as_str(),
                        r.action,
                        r.direction.post_version(),
                        c
                    )
                })
                .collect();
            let matched_rules = report.matched_counts.iter().filter(|&&c| c > 0).count();
            println!(
                "[xiryu] Allowances: {matched_rules}/{} matched [{}]",
                allowances.len(),
                summary.join("; ")
            );
            if !unused_ids.is_empty() {
                println!("[xiryu] Unused allowances (never matched): {unused_ids:?}");
            }
            if !decl_changes.is_empty() {
                println!(
                    "[xiryu] Warning: declaration changes outside action-sequence comparison are not approved by --allow: {decl_changes:?}"
                );
            }
        }
        for (side, trace) in [("old", report.outcome.old), ("new", report.outcome.new)] {
            if let Json::Array(steps) = trace {
                for (i, s) in steps.iter().enumerate() {
                    println!("{side} step {i}: {}", s.to_json_string())
                }
            }
        }
    }
    Ok(match report.outcome.status {
        "MATCH" | "ALLOWED" => 0,
        "INCOMPLETE" => 3,
        "REJECTED" => 4,
        _ => 1,
    })
}

pub(super) fn cmd_diff(args: &[String]) -> ExitCode {
    if let Some(code) = help_scan::gate(args, &help_scan::DIFF) {
        return code;
    }
    match run(args) {
        Ok(code) => ExitCode::from(code),
        Err(e) => e.print_and_exit(),
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::tv::{validate_translation, validate_translation_for, TvScope};

    #[test]
    fn zero_horizon_still_checks_the_transition_for_diff() {
        let Ok(cfg) = check_solver() else {
            eprintln!("requires CaDiCaL and the kernel");
            return;
        };
        let sem = BSemantics::from_json(
            &crate::json::parse_json(
                r#"{
            "mode":"bmc","horizon":0,"vars":[{"name":"x","kind":"bool"}],
            "eventuallies":[],"always_eventuallies":[],"justices":[],"compassions":[],
            "init":["cur","x",false],"assume":["const",true],"bad":["const",false],
            "transitions":[{"name":"go","label":"go","rel":["next","x",true]}]
        }"#,
            )
            .unwrap(),
        )
        .unwrap();
        // Only the effect differs. Ordinary BMC at depth zero never uses it.
        let spec = crate::xry_parser::parse_xry_spec(
            "mode bmc\nsteps 0\nvar x\ninit not x\naction go: true => not next.x\nforbid false\n",
        )
        .unwrap();
        assert_eq!(
            validate_translation(&cfg, &sem, &spec).unwrap().status,
            "PASS"
        );
        let diff =
            validate_translation_for(&cfg, &sem, &spec, TvScope::IncludeTransitions).unwrap();
        assert_eq!(diff.status, "FAIL", "{}", diff.reason);
    }

    #[test]
    fn certify_rejects_changed_even_when_removed_and_added_both_match() {
        let Ok(cfg) = check_solver() else {
            eprintln!("requires CaDiCaL and the kernel");
            return;
        };
        let schema = xiryu_decl_ir::schema::load_declarative_schema_from_source(
            "protocol",
            domains_dir_if_present().as_deref(),
            templates_dir_if_present().as_deref(),
        )
        .unwrap();
        let dir = std::env::temp_dir().join(format!("xiryu-diff-unit-{}", std::process::id()));
        let _ = std::fs::create_dir_all(&dir);
        let old_p = dir.join("old.dsl");
        let new_p = dir.join("new.dsl");
        let allow_p = dir.join("allow.toml");
        std::fs::write(
            &old_p,
            "mode bmc\nsteps 2\nint x 0..2\ninit x == 0\naction go: x == 0 => next.x == 1\nforbid false\n",
        )
        .unwrap();
        std::fs::write(
            &new_p,
            "mode bmc\nsteps 2\nint x 0..2\ninit x == 0\naction go: x == 0 => next.x == 2\nforbid false\n",
        )
        .unwrap();
        std::fs::write(
            &allow_p,
            "schema = \"xiryu-diff-allow/v1\"\n[[allow]]\ndirection = \"removed\"\naction = \"go\"\npre = \"x == 0\"\npost = \"x == 1\"\n[[allow]]\ndirection = \"added\"\naction = \"go\"\npre = \"x == 0\"\npost = \"x == 2\"\n",
        )
        .unwrap();
        let Ok(old) = Model::load(&cfg, &old_p, &schema) else {
            panic!("old load failed");
        };
        let Ok(new) = Model::load(&cfg, &new_p, &schema) else {
            panic!("new load failed");
        };
        let rules = load_allowances(&[allow_p.to_str().unwrap()], &schema, &old, &new).unwrap();
        // Explicit search catches CHANGED.
        let rep = search(&old, &new, None, 100, &rules).unwrap();
        assert_eq!(rep.outcome.status, "CHANGED");
        // SAT/DRAT certification also detects SAT (out-of-scope CHANGED) rather than UNSAT.
        let init_bits = old.state_bits(&vec![0]).unwrap();
        let cert_err = certify_inductive_closure(&cfg, &old, &new, &rules, &[init_bits], 1)
            .expect_err("CHANGED must be SAT in OutOfScopeDiff");
        assert!(cert_err.contains("OutOfScopeDiff"), "{cert_err}");
        let _ = std::fs::remove_dir_all(&dir);
    }
}
