//! Compare finite histories on a shared declarative schema. Enumerate Path B
//! and replay each reported witness against both Path A translations.
use super::*;
use crate::cnf::Val;
use crate::explore::{fold, models, subst, ExploreError, Layer};
use crate::tv::{eval_b, BExpr, BSemantics};
use std::collections::{BTreeMap, BTreeSet};
use xiryu_decl_ir::{DeclarativeSpec, VarValues};

type State = Vec<usize>;
type Search<T> = Result<T, ExploreError>;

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

impl Model {
    fn load(
        cfg: &SolverConfig,
        path: &Path,
        schema: &xiryu_decl_ir::DeclarativeSchema,
    ) -> Result<Self, CliErr> {
        let (spec, decl, sem) =
            refine_cmd::validated(cfg, path, schema, crate::tv::TvScope::IncludeTransitions)?;
        if sem.transitions.is_empty() {
            return Err(CliErr::msg("diff requires named operations"));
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
            return Err(CliErr::msg("ambiguous state correspondence"));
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
            let values = node
                .state
                .iter()
                .enumerate()
                .map(|(j, &v)| self.sem.vars[j].values[v].clone())
                .collect::<Vec<_>>();
            let cur = refine_cmd::atoms(&self.spec, &values)?;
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

fn difference(
    models: [&Model; 2],
    queue: &[Node],
    parent: Option<usize>,
    action: &str,
    targets: [Option<State>; 2],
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
    Ok(Outcome {
        status,
        reason: format!("first divergence at step {}", prefix.len()),
        old,
        new,
    })
}

fn search(old: &Model, new: &Model, depth: Option<usize>, cap: usize) -> Search<Outcome> {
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
        return difference(
            [old, new],
            &[],
            None,
            "",
            [a.get(s).cloned(), b.get(s).cloned()],
        );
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
    let mut i = 0;
    while i < queue.len() {
        let d = queue[i].depth;
        if depth == Some(d) {
            return Ok(Outcome::plain(
                "INCOMPLETE",
                &format!("no difference within {d} steps (depth limit)"),
            ));
        }
        for label in old.actions.keys() {
            let s = &queue[i].state;
            let x = old.successor(s, label, cap)?;
            let y = new.successor(s, label, cap)?;
            if x != y {
                return difference([old, new], &queue, Some(i), label, [x, y]);
            }
            if let Some(state) = x {
                if seen.insert(state.clone()) {
                    if seen.len() > cap {
                        return Err(ExploreError::Budget(format!(
                            "more than {cap} reachable states"
                        )));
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
    Ok(Outcome::plain(
        "MATCH",
        &format!("complete exploration of {} reachable states", seen.len()),
    ))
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

fn run(args: &[String]) -> Result<u8, CliErr> {
    let (mut files, mut domain, mut depth, mut json) = (vec![], None, None, false);
    let mut cap = crate::decl::DEFAULT_EXPLICIT_MAX_STATES;
    let mut i = 0;
    while i < args.len() {
        let (flag, inline) = split_flag(&args[i]);
        match flag {
            "--domain" => domain = Some(take_opt_val(args, &mut i, inline, flag)?),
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
    let old = Model::load(&cfg, Path::new(left), &schema)?;
    let new = Model::load(&cfg, Path::new(right), &schema)?;
    if old.decl.decls != new.decl.decls || old.actions.keys().ne(new.actions.keys()) {
        return Err(CliErr::msg(
            "unsupported state or operation schema mismatch",
        ));
    }
    let changes = changes(&old.decl, &new.decl);
    let out = match search(&old, &new, depth, cap) {
        Ok(r) => r,
        Err(ExploreError::Budget(m)) => Outcome::plain("INCOMPLETE", &m),
        Err(ExploreError::Tool(m)) => return Err(CliErr::msg(m)),
    };
    let scope = "finite named executions under each model's assumptions. Property and fairness equivalence unchecked";
    let evidence = "1-step DRAT translation validation on both sides. Explicit comparison with no diff certificate";
    if json {
        let step = match (&out.old, &out.new) {
            (Json::Array(t), _) | (_, Json::Array(t)) => Json::Int((t.len() - 1) as i64),
            _ => Json::Null,
        };
        println!(
            "{}",
            Json::Object(vec![
                ("schema".into(), Json::Str("xiryu-diff/v1".into())),
                ("status".into(), Json::Str(out.status.into())),
                ("detail".into(), Json::Str(out.reason)),
                ("scope".into(), Json::Str(scope.into())),
                ("evidence".into(), Json::Str(evidence.into())),
                (
                    "changes".into(),
                    Json::Array(changes.iter().map(|s| Json::Str(s.to_string())).collect())
                ),
                ("step".into(), step),
                ("old_trace".into(), out.old),
                ("new_trace".into(), out.new)
            ])
            .to_json_string()
        );
    } else {
        println!("[xiryu] Result: {}", out.status);
        println!("[xiryu] Detail: {}", out.reason);
        println!("[xiryu] Scope: {scope}\n[xiryu] Evidence: {evidence}\n[xiryu] Changed declarations: {changes:?}");
        for (side, trace) in [("old", out.old), ("new", out.new)] {
            if let Json::Array(steps) = trace {
                for (i, s) in steps.iter().enumerate() {
                    println!("{side} step {i}: {}", s.to_json_string())
                }
            }
        }
    }
    Ok(match out.status {
        "MATCH" => 0,
        "INCOMPLETE" => 3,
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
}
