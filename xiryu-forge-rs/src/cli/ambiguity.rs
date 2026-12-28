//! Search a single finite-state safety model for pairs of requirement-satisfying
//! executions that share the exact same initial state and external input sequence
//! yet diverge in observable outcomes at aligned comparison points (Issue #162).
use super::*;
use crate::cnf::{self, eval_ast, make_and, make_or, BoolAst, DeclKind, Mode, Spec, Val};
use crate::explore::{fold, models, subst, ExploreError, Layer};
use crate::sql_extract::py_repr;
use crate::tv::{eval_b, BExpr, BSemantics, BTransition, BVar};
use crate::xry_parser::StateExpr;
use std::collections::{BTreeMap, BTreeSet, HashSet, VecDeque};
use xiryu_decl_ir::{DeclarativeSchema, DeclarativeSpec, VarValues};

type State = Vec<usize>;
type Search<T> = Result<T, ExploreError>;

const ADVISORY_NOTE: &str = "observational divergence is decision material, not automatically a defect; confirm with humans before constraining intentional nondeterminism";

#[derive(Clone, Copy, PartialEq, Eq, Debug)]
enum ActionKind {
    Input,
    Env,
    Internal,
}

impl ActionKind {
    fn as_str(self) -> &'static str {
        match self {
            ActionKind::Input => "input",
            ActionKind::Env => "env",
            ActionKind::Internal => "internal",
        }
    }

    fn is_external(self) -> bool {
        matches!(self, ActionKind::Input | ActionKind::Env)
    }
}

struct Model {
    spec: Spec,
    domain: Option<(DeclarativeSpec, Option<DeclarativeSchema>)>,
    sem: BSemantics,
    var_names: Vec<String>,
    /// Internal-transition indices filtered from `sem.transitions`.
    action_labels: Vec<String>,
    /// Path A action names corresponding 1:1 with `sem.transitions`.
    action_xry_names: Vec<String>,
    /// Pre-parsed comparison predicate (Path A AST + Path B BExpr), if `--compare-when` was given.
    compare_when: Option<(BoolAst, BExpr, String)>,
}

fn split_top_level(raw: &str) -> Option<Vec<&str>> {
    let mut parts = vec![];
    let mut open = vec![];
    let mut start = 0;
    for (i, ch) in raw.char_indices() {
        match ch {
            '(' => open.push(')'),
            '[' => open.push(']'),
            ')' | ']' => {
                if open.pop() != Some(ch) {
                    return None;
                }
            }
            ',' if open.is_empty() => {
                parts.push(&raw[start..i]);
                start = i + 1;
            }
            _ => {}
        }
    }
    if !open.is_empty() {
        return None;
    }
    parts.push(&raw[start..]);
    Some(parts)
}

fn check_aliases<const N: usize>(
    kind: &str,
    groups: impl Iterator<Item = [String; N]>,
) -> Result<(), CliErr> {
    let mut seen = BTreeMap::new();
    for (i, names) in groups.enumerate() {
        for name in names {
            if seen.insert(name.clone(), i).is_some_and(|prev| prev != i) {
                return Err(CliErr::msg(format!(
                    "ambiguous {kind} name {name:?} for witness replay"
                )));
            }
        }
    }
    Ok(())
}

pub(super) fn ast_to_bexpr(
    e: &BoolAst,
    vars: &[BVar],
    slots: &[(usize, usize)],
    shift: bool,
) -> Result<BExpr, CliErr> {
    let rec = |a| ast_to_bexpr(a, vars, slots, shift);
    let not = |a| BExpr::Not(Box::new(a));
    Ok(match e {
        BoolAst::Const(v) => BExpr::Const(*v),
        BoolAst::Lit {
            positive,
            is_next,
            atom_idx,
        } => {
            let (i, j) = slots[*atom_idx];
            let boolean = vars[i].kind == DeclKind::Bool;
            let k = if boolean { usize::from(!positive) } else { j };
            let v = if shift || *is_next {
                BExpr::Next(i, k)
            } else {
                BExpr::Cur(i, k)
            };
            if boolean || *positive {
                v
            } else {
                not(v)
            }
        }
        BoolAst::Not(x) => not(rec(x)?),
        BoolAst::And(xs) => BExpr::And(xs.iter().map(rec).collect::<Result<_, _>>()?),
        BoolAst::Or(xs) => BExpr::Or(xs.iter().map(rec).collect::<Result<_, _>>()?),
        BoolAst::Imp(x, y) => BExpr::Or(vec![not(rec(x)?), rec(y)?]),
        BoolAst::Iff { lhs, rhs, negated } => {
            let (x, y) = (rec(lhs)?, rec(rhs)?);
            let eq = BExpr::Or(vec![
                BExpr::And(vec![x.clone(), y.clone()]),
                BExpr::And(vec![not(x), not(y)]),
            ]);
            if *negated {
                not(eq)
            } else {
                eq
            }
        }
        BoolAst::ActionTaken { .. } => {
            return Err(CliErr::msg(
                "unexpected action-taken predicate in state expression",
            ));
        }
    })
}

pub(super) fn spec_to_bsemantics(spec: &Spec) -> Result<(BSemantics, Vec<(usize, usize)>), CliErr> {
    let mut slots = vec![(0, 0); spec.num_atoms];
    let vars: Vec<BVar> = spec
        .decls
        .iter()
        .enumerate()
        .map(|(i, d)| {
            for (j, &k) in d.atom_slots.iter().enumerate() {
                slots[k] = (i, j);
            }
            BVar {
                name: d.name.clone(),
                kind: d.kind,
                values: if d.kind == DeclKind::Bool {
                    vec![Val::Bool(true), Val::Bool(false)]
                } else {
                    d.values.clone()
                },
            }
        })
        .collect();
    let rule_start: usize = spec
        .decls
        .iter()
        .filter(|d| d.kind != DeclKind::Bool)
        .map(|d| {
            let n = d.values.len();
            1 + n * (n - 1) / 2
        })
        .sum();
    if rule_start > spec.rules.len() {
        return Err(CliErr::msg("ambiguity: invalid domain rules"));
    }
    let user_rules = make_and(spec.rules[rule_start..].to_vec());
    let cv = |x: &BoolAst| ast_to_bexpr(x, &vars, &slots, false);
    let next_rules = fold(&ast_to_bexpr(&user_rules, &vars, &slots, true)?);
    let base_trans = cv(&make_and(spec.transitions.clone()))?;
    let mut transitions = Vec::with_capacity(spec.actions.len());
    for act in &spec.actions {
        transitions.push(BTransition {
            name: act.name.clone(),
            label: spec.public_name(&act.name).to_owned(),
            rel: fold(&BExpr::And(vec![
                base_trans.clone(),
                cv(&act.guard)?,
                cv(&act.effect)?,
                next_rules.clone(),
            ])),
        });
    }
    let init = fold(&cv(&make_and(spec.inits.clone()))?);
    let assume = fold(&cv(&user_rules)?);
    let bad = fold(&cv(&make_or(spec.forbids.clone()))?);
    Ok((
        BSemantics {
            mode: spec.mode,
            horizon: spec.steps,
            vars,
            init,
            assume,
            bad,
            transitions,
            eventuallies: vec![],
            always_eventuallies: vec![],
            justices: vec![],
            compassions: vec![],
        },
        slots,
    ))
}

impl Model {
    fn load(
        path: &Path,
        domain_arg: Option<&str>,
        compare_when_raw: &[String],
        registry: &crate::verified_domain_impl::DefaultVerifiedDomainRegistry,
    ) -> Result<(Self, Option<String>, Vec<String>), CliErr> {
        let mut verified_domain = None;
        let mut frontend_origins = Vec::new();
        let (spec, domain, mut sem, var_names, slots) = if let Some(vdom) =
            crate::verified_domain_registry::resolve_verified_domain(
                registry,
                domain_arg,
                Some(path),
            )
        {
            let cfg = check_solver()?;
            let text = read_utf8_file(path)?;
            let src_name = path.display().to_string();
            let loaded = crate::verified_domain_registry::load_verified_domain_model(
                registry,
                crate::verified_domain_spec::VerifiedDomainCommand::Ambiguity,
                vdom.name(),
                &text,
                &src_name,
                &cfg,
            )
            .map_err(|e| CliErr::msg(e.to_string()))?;
            let spec = loaded.spec;
            let decl = loaded.bundle.decl;
            let mut sem = loaded.sem;
            let stutter_names: HashSet<&str> = decl
                .actions
                .iter()
                .filter(|a| a.is_stutter)
                .map(|a| a.xry_name.as_str())
                .collect();
            sem.transitions
                .retain(|t| !stutter_names.contains(t.name.as_str()));
            if spec
                .decls
                .iter()
                .map(|v| &v.name)
                .ne(sem.vars.iter().map(|v| &v.name))
            {
                return Err(CliErr::msg("ambiguous state correspondence"));
            }
            check_aliases(
                "action",
                sem.transitions
                    .iter()
                    .map(|t| [t.label.clone(), t.name.clone()]),
            )?;
            let eff_decls = decl.effective_decls();
            check_aliases(
                "variable",
                eff_decls.iter().map(|v| {
                    [
                        decl_expr::display_name(v),
                        v.domain_name.clone(),
                        v.xry_name.clone(),
                    ]
                }),
            )?;
            for v in &eff_decls {
                if let (VarValues::Strings(labels), VarValues::Strings(names)) =
                    (&v.values, &v.xry_values)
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
            let var_names: Vec<String> = eff_decls.iter().map(decl_expr::display_name).collect();
            let mut slots = vec![(0, 0); spec.num_atoms];
            for (i, d) in spec.decls.iter().enumerate() {
                for (j, &k) in d.atom_slots.iter().enumerate() {
                    slots[k] = (i, j);
                }
            }
            verified_domain = Some(loaded.domain_name);
            (spec, Some((decl, None)), sem, var_names, slots)
        } else if let Some(d) = domain_arg {
            if !tools::looks_like_schema_path(d) && tools::is_python_domain_dir(d) {
                return Err(CliErr::msg(format!(
                    "domain {d:?} is a Python DSFL; `xiryu ambiguity --domain` supports declarative .toml DSFLs only. \
                     Emit the translated .xry and run `xiryu ambiguity out.xry` after `xiryu check --domain {d} --emit-xry out.xry SPEC`"
                )));
            }
            if !tools::is_declarative_domain_arg(d) {
                return Err(tools::unknown_domain_err(d));
            }
            let schema = xiryu_decl_ir::schema::load_declarative_schema_from_source(
                &resolve_schema_source_arg(d),
                domains_dir_if_present().as_deref(),
                templates_dir_if_present().as_deref(),
            )
            .map_err(|e| CliErr::msg(format!("ambiguity requires a declarative domain: {}", e.message)))?;
            let cfg = check_solver()?;
            let (spec, decl, mut sem) =
                refine_cmd::validated(&cfg, path, &schema, crate::tv::TvScope::IncludeTransitions)?;
            let text = read_utf8_file(path)?;
            let (base, _) = include_base_for_path(path);
            let (_, source) = refine_source(path);
            frontend_origins = tools::extract_dsl_frontend_origins(
                &text,
                &schema,
                base.as_deref(),
                source.as_deref(),
            )?;
            // Exclude implicit stutter transitions after 1-step DRAT TV.
            let stutter_names: HashSet<&str> = decl
                .actions
                .iter()
                .filter(|a| a.is_stutter)
                .map(|a| a.xry_name.as_str())
                .collect();
            sem.transitions
                .retain(|t| !stutter_names.contains(t.name.as_str()));
            if spec
                .decls
                .iter()
                .map(|v| &v.name)
                .ne(sem.vars.iter().map(|v| &v.name))
            {
                return Err(CliErr::msg("ambiguous state correspondence"));
            }
            check_aliases(
                "action",
                sem.transitions
                    .iter()
                    .map(|t| [t.label.clone(), t.name.clone()]),
            )?;
            let eff_decls = decl.effective_decls();
            check_aliases(
                "variable",
                eff_decls.iter().map(|v| {
                    [
                        decl_expr::display_name(v),
                        v.domain_name.clone(),
                        v.xry_name.clone(),
                    ]
                }),
            )?;
            for v in &eff_decls {
                if let (VarValues::Strings(labels), VarValues::Strings(names)) =
                    (&v.values, &v.xry_values)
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
            let var_names: Vec<String> = eff_decls.iter().map(decl_expr::display_name).collect();
            let mut slots = vec![(0, 0); spec.num_atoms];
            for (i, d) in spec.decls.iter().enumerate() {
                for (j, &k) in d.atom_slots.iter().enumerate() {
                    slots[k] = (i, j);
                }
            }
            (spec, Some((decl, Some(schema))), sem, var_names, slots)
        } else {
            let spec = parse_xry_file_as(path, structure_source(path))?;
            let (sem, slots) = spec_to_bsemantics(&spec)?;
            let var_names: Vec<String> = spec
                .decls
                .iter()
                .map(|d| spec.public_name(&d.name).to_owned())
                .collect();
            (spec, None, sem, var_names, slots)
        };

        if !matches!(spec.mode, Mode::Bmc | Mode::Induction)
            || !spec.eventuallies.is_empty()
            || !spec.always_eventuallies.is_empty()
            || !spec.justices.is_empty()
            || !spec.compassions.is_empty()
        {
            return Err(CliErr::msg(
                "ambiguity currently supports finite-length safety models (`mode bmc` or `mode induction`) only; liveness and fairness requirements are not supported",
            ));
        }
        if sem.transitions.is_empty() {
            return Err(CliErr::msg("ambiguity requires named actions"));
        }

        let action_labels: Vec<String> = sem.transitions.iter().map(|t| t.label.clone()).collect();
        let action_xry_names: Vec<String> =
            sem.transitions.iter().map(|t| t.name.clone()).collect();

        // Parse `--compare-when` predicates (repeatable, disjoined).
        let compare_when = if compare_when_raw.is_empty() {
            None
        } else {
            let parser = StateExpr::new(&spec, "--compare-when", None);
            let mut asts = Vec::with_capacity(compare_when_raw.len());
            let mut cleaned = Vec::with_capacity(compare_when_raw.len());
            for raw in compare_when_raw {
                let s = crate::py_text::py_strip(raw);
                if s.is_empty() {
                    return Err(CliErr::spec("--compare-when: empty expression"));
                }
                let xry_expr = match &domain {
                    Some((decl, schema)) => {
                        decl_expr::to_xry_expr_opt(decl, schema.as_ref(), s, false)
                            .map_err(CliErr::spec)?
                    }
                    None => {
                        if !spec.public_names.is_empty() {
                            if let Some(name) = cnf::find_internal_name(s) {
                                return Err(CliErr::spec(format!(
                                    "--compare-when: '{name}' is an internal name and cannot be written in an expression"
                                )));
                            }
                        }
                        s.to_owned()
                    }
                };
                let ast = parser.boolean(&xry_expr, 1).map_err(|e| {
                    CliErr::spec(if domain.is_none() {
                        cnf::publicize_text(&e, &spec.public_names)
                    } else {
                        e
                    })
                })?;
                asts.push(ast);
                cleaned.push(s.to_owned());
            }
            let combined_ast = make_or(asts);
            let combined_bexpr = fold(&ast_to_bexpr(&combined_ast, &sem.vars, &slots, false)?);
            let desc = cleaned.join(" or ");
            Some((combined_ast, combined_bexpr, desc))
        };

        // Ensure deterministic transition ordering isn't disturbed while keeping sem aligned.
        sem.horizon = spec.steps;

        Ok((
            Self {
                spec,
                domain,
                sem,
                var_names,
                action_labels,
                action_xry_names,
                compare_when,
            },
            verified_domain,
            frontend_origins,
        ))
    }

    fn val_json(&self, var_idx: usize, val_idx: usize) -> Json {
        match &self.sem.vars[var_idx].values[val_idx] {
            Val::Bool(b) => Json::Bool(*b),
            Val::Int(n) => Json::Int(*n),
            Val::Enum(encoded) => {
                if let Some((decl, _)) = &self.domain {
                    let eff = decl.effective_decls();
                    if let (VarValues::Strings(labels), VarValues::Strings(xvals)) =
                        (&eff[var_idx].values, &eff[var_idx].xry_values)
                    {
                        if let Some(label) = xvals
                            .iter()
                            .position(|xv| xv == encoded)
                            .and_then(|pos| labels.get(pos))
                        {
                            return Json::Str(label.clone());
                        }
                    }
                }
                Json::Str(encoded.clone())
            }
        }
    }

    fn state_json(&self, s: &State) -> Json {
        let mut fields: BTreeMap<&str, Json> = BTreeMap::new();
        for (i, &vi) in s.iter().enumerate() {
            fields.insert(&self.var_names[i], self.val_json(i, vi));
        }
        Json::Object(
            fields
                .into_iter()
                .map(|(k, v)| (k.to_owned(), v))
                .collect(),
        )
    }

    fn obs_json(&self, s: &State, obs_vars: &[usize]) -> Json {
        let mut fields: BTreeMap<&str, Json> = BTreeMap::new();
        for &vi in obs_vars {
            fields.insert(&self.var_names[vi], self.val_json(vi, s[vi]));
        }
        Json::Object(
            fields
                .into_iter()
                .map(|(k, v)| (k.to_owned(), v))
                .collect(),
        )
    }

    fn legal_successors(&self, state: &State, act_idx: usize, cap: usize) -> Search<Vec<State>> {
        let tr = &self.sem.transitions[act_idx];
        let rel = subst(&tr.rel, Some(Layer::Cur), state);
        let mut out = Vec::new();
        for next in models(&self.sem, &rel, Layer::Next, cap, None)? {
            if eval_b(&self.sem.assume, &next, None, None, &self.sem.transitions)
                .map_err(ExploreError::Tool)?
            {
                out.push(next);
            }
        }
        out.sort();
        out.dedup();
        Ok(out)
    }

    fn safe_successors(&self, state: &State, act_idx: usize, cap: usize) -> Search<Vec<State>> {
        let legal = self.legal_successors(state, act_idx, cap)?;
        let mut safe = Vec::with_capacity(legal.len());
        for next in legal {
            let is_bad = eval_b(&self.sem.bad, &next, None, None, &self.sem.transitions)
                .map_err(ExploreError::Tool)?;
            if !is_bad {
                safe.push(next);
            }
        }
        Ok(safe)
    }

    fn is_compare_point(
        &self,
        state: &State,
        internal_actions: &[usize],
        cap: usize,
    ) -> Search<bool> {
        if let Some((_, bexpr, _)) = &self.compare_when {
            return eval_b(bexpr, state, None, None, &self.sem.transitions)
                .map_err(ExploreError::Tool);
        }
        // Default: internal quiescence — no internal action has a legal assumption-satisfying successor.
        for &act_idx in internal_actions {
            if !self.legal_successors(state, act_idx, cap)?.is_empty() {
                return Ok(false);
            }
        }
        Ok(true)
    }

    fn state_to_atoms(&self, state: &State) -> Result<Vec<bool>, String> {
        let values: Vec<Val> = state
            .iter()
            .enumerate()
            .map(|(j, &v)| self.sem.vars[j].values[v].clone())
            .collect();
        refine_cmd::atoms(&self.spec, &values)
    }

    /// Independently replay a single trace on Path A (`Spec`) checking init, assumptions,
    /// named action transitions, and EVERY safety requirement (`forbid`) at EVERY step.
    fn replay_safe_path(&self, path: &[StepNode]) -> Result<(), String> {
        if path.is_empty() {
            return Err("empty witness trace".into());
        }
        let mut prev_atoms: Option<Vec<bool>> = None;
        for (i, node) in path.iter().enumerate() {
            let cur = self.state_to_atoms(&node.state)?;
            match &prev_atoms {
                None => {
                    if node.action.is_some() {
                        return Err("initial trace step must not carry an action".into());
                    }
                    if !refine_cmd::holds(&self.spec.inits, &cur, None)? {
                        return Err("initial state violates init".into());
                    }
                }
                Some(prev) => {
                    let Some(act_idx) = node.action else {
                        return Err(format!("missing action at step {i}"));
                    };
                    let xry_name = &self.action_xry_names[act_idx];
                    if !refine_cmd::step(&self.spec, prev, &cur, Some(xry_name))? {
                        return Err(format!("illegal transition {xry_name} at step {i}"));
                    }
                }
            }
            if !refine_cmd::holds(&self.spec.rules, &cur, None)? {
                return Err(format!("assumption violated at step {i}"));
            }
            for f in &self.spec.forbids {
                if eval_ast(f, &cur, None, None)? {
                    return Err(format!("safety requirement violated at step {i}"));
                }
            }
            prev_atoms = Some(cur);
        }
        Ok(())
    }

    /// Independently check comparison-point satisfaction on Path A (`Spec`).
    fn replay_compare_point(
        &self,
        state: &State,
        internal_actions: &[usize],
        cap: usize,
    ) -> Result<bool, String> {
        let cur = self.state_to_atoms(state)?;
        if let Some((ast, _, _)) = &self.compare_when {
            return eval_ast(ast, &cur, None, None);
        }
        // Internal quiescence: verify no internal action has a legal successor in Path B,
        // and double-check via Path A guard evaluation where possible.
        for &act_idx in internal_actions {
            let succs = self
                .legal_successors(state, act_idx, cap)
                .map_err(|e| e.message().to_owned())?;
            if !succs.is_empty() {
                return Ok(false);
            }
        }
        Ok(true)
    }
}

#[derive(Clone)]
struct StepNode {
    state: State,
    parent: Option<usize>,
    action: Option<usize>,
}

struct ActionPartition {
    kinds: Vec<ActionKind>,
    inputs: Vec<usize>,
    envs: Vec<usize>,
    internals: Vec<usize>,
    externals: Vec<usize>,
}

fn resolve_action_group(
    model: &Model,
    entries: &[String],
    flag: &str,
) -> Result<Vec<usize>, CliErr> {
    let mut requested = Vec::new();
    for entry in entries {
        let parts = split_top_level(entry).ok_or_else(|| {
            CliErr::msg(format!(
                "invalid {flag} entry {}: unbalanced brackets",
                py_repr(entry)
            ))
        })?;
        for part in parts {
            let p = crate::py_text::py_strip(part);
            if p.is_empty() {
                return Err(CliErr::msg(format!(
                    "invalid {flag} entry {}: action names must be non-empty",
                    py_repr(entry)
                )));
            }
            requested.push(p.to_owned());
        }
    }
    let pub_names = &model.spec.public_names;
    let to_internal: BTreeMap<&str, &str> = pub_names
        .iter()
        .map(|(k, v)| (v.as_str(), k.as_str()))
        .collect();
    let mut out = Vec::new();
    for r in &requested {
        let internal_target = (!pub_names.contains_key(r))
            .then(|| *to_internal.get(r.as_str()).unwrap_or(&r.as_str()));
        let mut matched = false;
        for (i, label) in model.action_labels.iter().enumerate() {
            let xry = &model.action_xry_names[i];
            let hit = if model.domain.is_none() {
                internal_target == Some(xry.as_str()) || label == r
            } else {
                xry == r
                    || label == r
                    || label.starts_with(&format!("{r} by "))
                    || label.starts_with(&format!("{r}__"))
            };
            if hit {
                matched = true;
                if !out.contains(&i) {
                    out.push(i);
                }
            }
        }
        if !matched {
            let declared: Vec<&str> = model
                .action_labels
                .iter()
                .take(12)
                .map(String::as_str)
                .collect();
            return Err(CliErr::msg(format!(
                "unknown action {} in {flag} (declared: {})",
                py_repr(r),
                declared.join(", ")
            )));
        }
    }
    Ok(out)
}

fn build_partition(
    model: &Model,
    input_args: &[String],
    env_args: &[String],
    internal_args: &[String],
) -> Result<ActionPartition, CliErr> {
    let inputs = resolve_action_group(model, input_args, "--input-actions")?;
    let envs = resolve_action_group(model, env_args, "--env-actions")?;
    let internals = resolve_action_group(model, internal_args, "--internal-actions")?;

    let mut assigned: Vec<Option<ActionKind>> = vec![None; model.action_labels.len()];
    for (kind, list) in [
        (ActionKind::Input, &inputs),
        (ActionKind::Env, &envs),
        (ActionKind::Internal, &internals),
    ] {
        for &idx in list {
            if let Some(prev) = assigned[idx] {
                return Err(CliErr::msg(format!(
                    "action {:?} is classified as both {} and {}",
                    model.action_labels[idx],
                    prev.as_str(),
                    kind.as_str()
                )));
            }
            assigned[idx] = Some(kind);
        }
    }
    let missing: Vec<&str> = assigned
        .iter()
        .enumerate()
        .filter_map(|(i, k)| k.is_none().then_some(model.action_labels[i].as_str()))
        .collect();
    if !missing.is_empty() {
        return Err(CliErr::msg(format!(
            "unclassified action(s): {} (classify every action with --input-actions, --env-actions, or --internal-actions)",
            missing.join(", ")
        )));
    }
    let kinds: Vec<ActionKind> = assigned.into_iter().map(Option::unwrap).collect();
    let mut externals: Vec<usize> = inputs.iter().chain(envs.iter()).copied().collect();
    externals.sort_by(|&a, &b| model.action_labels[a].cmp(&model.action_labels[b]));
    let mut inputs_sorted = inputs;
    inputs_sorted.sort_by(|&a, &b| model.action_labels[a].cmp(&model.action_labels[b]));
    let mut envs_sorted = envs;
    envs_sorted.sort_by(|&a, &b| model.action_labels[a].cmp(&model.action_labels[b]));
    let mut internals_sorted = internals;
    internals_sorted.sort_by(|&a, &b| model.action_labels[a].cmp(&model.action_labels[b]));

    Ok(ActionPartition {
        kinds,
        inputs: inputs_sorted,
        envs: envs_sorted,
        internals: internals_sorted,
        externals,
    })
}

fn resolve_observe(model: &Model, entries: &[String]) -> Result<Vec<usize>, CliErr> {
    if entries.is_empty() {
        return Err(CliErr::msg(
            "ambiguity requires --observe VAR1,VAR2,... to specify observed items",
        ));
    }
    let mut out = Vec::new();
    let parser = StateExpr::new(&model.spec, "--observe", None);
    for entry in entries {
        let parts = split_top_level(entry).ok_or_else(|| {
            CliErr::msg(format!(
                "invalid --observe entry {}: unbalanced brackets",
                py_repr(entry)
            ))
        })?;
        for raw in parts {
            let name = crate::py_text::py_strip(raw);
            if name.is_empty() {
                return Err(CliErr::msg(format!(
                    "invalid --observe entry {}: variable names must be non-empty",
                    py_repr(entry)
                )));
            }
            if model.domain.is_none() && !model.spec.public_names.is_empty() {
                if let Some(internal) = cnf::find_internal_name(name) {
                    return Err(CliErr::msg(format!(
                        "--observe: '{internal}' is an internal name and cannot be written directly"
                    )));
                }
            }
            let found = if let Some((decl, _)) = &model.domain {
                decl.effective_decls()
                    .iter()
                    .position(|d| decl_expr::display_name(d) == name || d.domain_name == name)
            } else {
                model
                    .var_names
                    .iter()
                    .position(|v| v == name)
                    .or_else(|| {
                        if !model.spec.maps.is_empty() {
                            if let Ok(Some(cell)) = parser.map_cell(name, 1) {
                                return model.spec.decls.iter().position(|d| d.name == cell);
                            }
                        }
                        None
                    })
            };
            let Some(idx) = found else {
                let declared: Vec<&str> = model
                    .var_names
                    .iter()
                    .take(12)
                    .map(String::as_str)
                    .collect();
                return Err(CliErr::msg(format!(
                    "unknown observed variable {} in --observe (declared: {})",
                    py_repr(name),
                    declared.join(", ")
                )));
            };
            if !out.contains(&idx) {
                out.push(idx);
            }
        }
    }
    Ok(out)
}

fn resolve_fixed_inputs(
    model: &Model,
    part: &ActionPartition,
    raw: &str,
) -> Result<Vec<usize>, CliErr> {
    let trimmed = crate::py_text::py_strip(raw);
    if trimmed.is_empty() {
        return Ok(vec![]);
    }
    let parts = split_top_level(trimmed).ok_or_else(|| {
        CliErr::msg(format!(
            "invalid --inputs {}: unbalanced brackets",
            py_repr(raw)
        ))
    })?;
    let pub_names = &model.spec.public_names;
    let to_internal: BTreeMap<&str, &str> = pub_names
        .iter()
        .map(|(k, v)| (v.as_str(), k.as_str()))
        .collect();
    let mut seq = Vec::with_capacity(parts.len());
    for item in parts {
        let name = crate::py_text::py_strip(item);
        if name.is_empty() {
            return Err(CliErr::msg(format!(
                "invalid --inputs {}: action names must be non-empty",
                py_repr(raw)
            )));
        }
        let internal_target = (!pub_names.contains_key(name))
            .then(|| *to_internal.get(name).unwrap_or(&name));
        let matches: Vec<usize> = model
            .action_labels
            .iter()
            .enumerate()
            .filter_map(|(i, label)| {
                let xry = &model.action_xry_names[i];
                let hit = if model.domain.is_none() {
                    internal_target == Some(xry.as_str()) || label == name
                } else {
                    label == name || xry == name
                };
                hit.then_some(i)
            })
            .collect();
        let idx = match matches.as_slice() {
            [only] => *only,
            [] => {
                let declared: Vec<&str> = part
                    .externals
                    .iter()
                    .take(12)
                    .map(|&i| model.action_labels[i].as_str())
                    .collect();
                return Err(CliErr::msg(format!(
                    "unknown action {} in --inputs (external actions: {})",
                    py_repr(name),
                    if declared.is_empty() {
                        "<none>".to_owned()
                    } else {
                        declared.join(", ")
                    }
                )));
            }
            _ => {
                return Err(CliErr::msg(format!(
                    "ambiguous action {} in --inputs; use the exact expanded action label",
                    py_repr(name)
                )));
            }
        };
        if !part.kinds[idx].is_external() {
            return Err(CliErr::msg(format!(
                "action {} in --inputs is classified as internal, not input or env",
                py_repr(&model.action_labels[idx])
            )));
        }
        seq.push(idx);
    }
    Ok(seq)
}

fn reconstruct_path(arena: &[StepNode], mut cursor: usize) -> Vec<StepNode> {
    let mut path = Vec::new();
    loop {
        let node = &arena[cursor];
        path.push(node.clone());
        match node.parent {
            Some(p) => cursor = p,
            None => break,
        }
    }
    path.reverse();
    path
}

fn extract_external_seq(path: &[StepNode], part: &ActionPartition) -> Vec<usize> {
    path.iter()
        .filter_map(|n| n.action.filter(|&a| part.kinds[a].is_external()))
        .collect()
}

fn extract_obs(state: &State, obs_vars: &[usize]) -> Vec<usize> {
    obs_vars.iter().map(|&vi| state[vi]).collect()
}

fn close_internal(
    model: &Model,
    part: &ActionPartition,
    arena: &mut Vec<StepNode>,
    seeds: &[usize],
    max_internal_steps: Option<usize>,
    cap: usize,
) -> Search<(Vec<usize>, bool)> {
    // Map State -> node_id in arena (first seen = minimum internal steps in this round).
    let mut visited: BTreeMap<State, usize> = BTreeMap::new();
    let mut queue: VecDeque<(usize, usize)> = VecDeque::new();
    for &nid in seeds {
        let st = arena[nid].state.clone();
        if visited.insert(st, nid).is_none() {
            queue.push_back((nid, 0));
        }
    }
    let mut truncated = false;
    while let Some((nid, int_depth)) = queue.pop_front() {
        let cur_state = arena[nid].state.clone();
        for &act_idx in &part.internals {
            let succs = model.safe_successors(&cur_state, act_idx, cap)?;
            for next in succs {
                if visited.contains_key(&next) {
                    continue;
                }
                if let Some(limit) = max_internal_steps {
                    if int_depth >= limit {
                        truncated = true;
                        continue;
                    }
                }
                if arena.len() >= cap {
                    return Err(ExploreError::Budget(format!(
                        "more than {cap} search nodes"
                    )));
                }
                let next_id = arena.len();
                arena.push(StepNode {
                    state: next.clone(),
                    parent: Some(nid),
                    action: Some(act_idx),
                });
                visited.insert(next, next_id);
                queue.push_back((next_id, int_depth + 1));
            }
        }
    }
    // BTreeMap iteration yields canonical state-sorted node IDs.
    let closed_nodes: Vec<usize> = visited.into_values().collect();
    Ok((closed_nodes, truncated))
}

struct WitnessPair {
    initial_state: State,
    common_inputs: Vec<usize>,
    path_a: Vec<StepNode>,
    path_b: Vec<StepNode>,
}

struct SearchOutcome {
    status: &'static str,
    detail: String,
    witness: Option<WitnessPair>,
    findings: Vec<WitnessPair>,
    findings_capped: bool,
    beyond_horizon: bool,
}

impl SearchOutcome {
    fn plain(status: &'static str, detail: String, beyond_horizon: bool) -> Self {
        Self {
            status,
            detail,
            witness: None,
            findings: Vec::new(),
            findings_capped: false,
            beyond_horizon,
        }
    }
}

type DivergenceKey = (State, Vec<usize>, Vec<usize>, Vec<usize>);

fn divergence_key(w: &WitnessPair, obs_vars: &[usize]) -> DivergenceKey {
    let oa = extract_obs(&w.path_a.last().unwrap().state, obs_vars);
    let ob = extract_obs(&w.path_b.last().unwrap().state, obs_vars);
    let (lo, hi) = if oa <= ob { (oa, ob) } else { (ob, oa) };
    (w.initial_state.clone(), w.common_inputs.clone(), lo, hi)
}

#[allow(clippy::too_many_arguments)]
fn build_verified_witness(
    model: &Model,
    part: &ActionPartition,
    obs_vars: &[usize],
    arena: &[StepNode],
    nid_a: usize,
    nid_b: usize,
    expected_fixed: Option<&[usize]>,
    cap: usize,
) -> Search<SearchOutcome> {
    let path_a = reconstruct_path(arena, nid_a);
    let path_b = reconstruct_path(arena, nid_b);

    let fail = |why: String| {
        ExploreError::Tool(format!(
            "DOMAIN MISMATCH: ambiguity witness replay failed ({why})"
        ))
    };

    model.replay_safe_path(&path_a).map_err(fail)?;
    model.replay_safe_path(&path_b).map_err(fail)?;

    if path_a[0].state != path_b[0].state {
        return Err(fail("initial states differ".into()));
    }
    let ext_a = extract_external_seq(&path_a, part);
    let ext_b = extract_external_seq(&path_b, part);
    if ext_a != ext_b {
        return Err(fail("external input sequences differ".into()));
    }
    if let Some(fixed) = expected_fixed {
        if ext_a.as_slice() != fixed {
            return Err(fail("external input sequence does not match --inputs".into()));
        }
    }
    let end_a = &path_a.last().unwrap().state;
    let end_b = &path_b.last().unwrap().state;
    if !model
        .replay_compare_point(end_a, &part.internals, cap)
        .map_err(fail)?
    {
        return Err(fail("execution A does not end at a comparison point".into()));
    }
    if !model
        .replay_compare_point(end_b, &part.internals, cap)
        .map_err(fail)?
    {
        return Err(fail("execution B does not end at a comparison point".into()));
    }
    if extract_obs(end_a, obs_vars) == extract_obs(end_b, obs_vars) {
        return Err(fail("observations do not diverge".into()));
    }

    let detail = format!(
        "observational divergence after {} external action(s) (both executions satisfy all safety requirements)",
        ext_a.len()
    );
    Ok(SearchOutcome {
        status: "DIVERGENT",
        detail,
        witness: Some(WitnessPair {
            initial_state: path_a[0].state.clone(),
            common_inputs: ext_a.clone(),
            path_a: path_a.clone(),
            path_b: path_b.clone(),
        }),
        findings: vec![WitnessPair {
            initial_state: path_a[0].state.clone(),
            common_inputs: ext_a,
            path_a,
            path_b,
        }],
        findings_capped: false,
        beyond_horizon: false,
    })
}

fn check_closed_for_divergence(
    model: &Model,
    part: &ActionPartition,
    obs_vars: &[usize],
    arena: &[StepNode],
    closed_nodes: &[usize],
    expected_fixed: Option<&[usize]>,
    cap: usize,
    max_findings: usize,
    seen_keys: &mut BTreeSet<DivergenceKey>,
    findings: &mut Vec<WitnessPair>,
) -> Search<(bool, bool)> {
    let mut saw_compare = false;
    let mut obs_nodes: Vec<(Vec<usize>, usize)> = Vec::new();
    let mut seen_obs: BTreeSet<Vec<usize>> = BTreeSet::new();
    for &nid in closed_nodes {
        let st = &arena[nid].state;
        if !model.is_compare_point(st, &part.internals, cap)? {
            continue;
        }
        saw_compare = true;
        let obs = extract_obs(st, obs_vars);
        if seen_obs.insert(obs.clone()) {
            obs_nodes.push((obs, nid));
        }
    }
    if obs_nodes.len() < 2 {
        return Ok((saw_compare, false));
    }
    for i in 0..obs_nodes.len() {
        for j in (i + 1)..obs_nodes.len() {
            let nid_a = obs_nodes[i].1;
            let nid_b = obs_nodes[j].1;
            let outcome = build_verified_witness(
                model,
                part,
                obs_vars,
                arena,
                nid_a,
                nid_b,
                expected_fixed,
                cap,
            )?;
            let Some(w) = outcome.witness else {
                continue;
            };
            let key = divergence_key(&w, obs_vars);
            if !seen_keys.insert(key) {
                continue;
            }
            if findings.len() >= max_findings {
                return Ok((saw_compare, true));
            }
            findings.push(w);
            if max_findings == 1 {
                return Ok((saw_compare, false));
            }
        }
    }
    Ok((saw_compare, false))
}

fn load_safe_initials(model: &Model, cap: usize) -> Search<Result<Vec<State>, &'static str>> {
    let init_formula = fold(&BExpr::And(vec![
        model.sem.init.clone(),
        model.sem.assume.clone(),
    ]));
    let raw = models(&model.sem, &init_formula, Layer::Cur, cap, None)?;
    if raw.is_empty() {
        return Ok(Err("no legal initial state satisfies init and assumptions"));
    }
    let mut safe = BTreeSet::new();
    for s in raw {
        let is_bad =
            eval_b(&model.sem.bad, &s, None, None, &model.sem.transitions).map_err(ExploreError::Tool)?;
        if !is_bad {
            safe.insert(s);
        }
    }
    if safe.is_empty() {
        return Ok(Err(
            "every legal initial state violates safety requirements",
        ));
    }
    Ok(Ok(safe.into_iter().collect()))
}

enum SearchMode<'a> {
    Fixed(&'a [usize]),
    Depth(usize),
}

fn finalize_divergent(
    mut findings: Vec<WitnessPair>,
    capped: bool,
    max_findings: usize,
    beyond_horizon: bool,
) -> SearchOutcome {
    let detail = if max_findings == 1 {
        format!(
            "observational divergence after {} external action(s) (both executions satisfy all safety requirements)",
            findings[0].common_inputs.len()
        )
    } else if capped {
        format!(
            "found {} distinct observational divergence(s) (both executions satisfy all safety requirements), capped at --max-findings={max_findings}",
            findings.len()
        )
    } else {
        format!(
            "found {} distinct observational divergence(s) (both executions satisfy all safety requirements)",
            findings.len()
        )
    };
    let witness = findings.first().map(|w| WitnessPair {
        initial_state: w.initial_state.clone(),
        common_inputs: w.common_inputs.clone(),
        path_a: w.path_a.clone(),
        path_b: w.path_b.clone(),
    });
    if max_findings == 1 {
        findings.truncate(1);
    }
    SearchOutcome {
        status: "DIVERGENT",
        detail,
        witness,
        findings,
        findings_capped: capped,
        beyond_horizon,
    }
}

fn run_search(
    model: &Model,
    part: &ActionPartition,
    obs_vars: &[usize],
    mode: SearchMode<'_>,
    max_internal_steps: Option<usize>,
    cap: usize,
    max_findings: usize,
) -> Search<SearchOutcome> {
    let safe_inits = match load_safe_initials(model, cap)? {
        Ok(s) => s,
        Err(reason) => return Ok(SearchOutcome::plain("UNEXECUTABLE", reason.into(), false)),
    };

    let mut arena: Vec<StepNode> = Vec::new();
    let mut any_truncated = false;
    let mut trunc_reason = String::new();
    let mut any_compare = false;
    let mut seen_keys: BTreeSet<DivergenceKey> = BTreeSet::new();
    let mut findings: Vec<WitnessPair> = Vec::new();
    let mut capped = false;

    match mode {
        SearchMode::Fixed(seq) => {
            let mut any_finished_inputs = false;
            for s0 in safe_inits {
                if arena.len() >= cap {
                    return Err(ExploreError::Budget(format!(
                        "more than {cap} search nodes"
                    )));
                }
                let root_id = arena.len();
                arena.push(StepNode {
                    state: s0,
                    parent: None,
                    action: None,
                });
                let (mut closed, trunc) =
                    close_internal(model, part, &mut arena, &[root_id], max_internal_steps, cap)?;
                if trunc {
                    any_truncated = true;
                    trunc_reason = format!(
                        "internal step limit (--max-internal-steps={}) reached",
                        max_internal_steps.unwrap()
                    );
                }
                let mut completed_seq = true;
                for &act_idx in seq {
                    let mut next_by_state: BTreeMap<State, usize> = BTreeMap::new();
                    for &nid in &closed {
                        let st = arena[nid].state.clone();
                        for succ in model.safe_successors(&st, act_idx, cap)? {
                            if next_by_state.contains_key(&succ) {
                                continue;
                            }
                            if arena.len() >= cap {
                                return Err(ExploreError::Budget(format!(
                                    "more than {cap} search nodes"
                                )));
                            }
                            let next_id = arena.len();
                            arena.push(StepNode {
                                state: succ.clone(),
                                parent: Some(nid),
                                action: Some(act_idx),
                            });
                            next_by_state.insert(succ, next_id);
                        }
                    }
                    if next_by_state.is_empty() {
                        completed_seq = false;
                        break;
                    }
                    let seeds: Vec<usize> = next_by_state.into_values().collect();
                    let (next_closed, next_trunc) = close_internal(
                        model,
                        part,
                        &mut arena,
                        &seeds,
                        max_internal_steps,
                        cap,
                    )?;
                    if next_trunc {
                        any_truncated = true;
                        trunc_reason = format!(
                            "internal step limit (--max-internal-steps={}) reached",
                            max_internal_steps.unwrap()
                        );
                    }
                    closed = next_closed;
                }
                if completed_seq {
                    any_finished_inputs = true;
                    let (saw, hit_cap) = check_closed_for_divergence(
                        model,
                        part,
                        obs_vars,
                        &arena,
                        &closed,
                        Some(seq),
                        cap,
                        max_findings,
                        &mut seen_keys,
                        &mut findings,
                    )?;
                    any_compare |= saw;
                    capped |= hit_cap;
                    if (max_findings == 1 && !findings.is_empty()) || hit_cap {
                        return Ok(finalize_divergent(findings, capped, max_findings, false));
                    }
                }
            }
            if !findings.is_empty() {
                return Ok(finalize_divergent(findings, capped, max_findings, false));
            }
            if any_truncated {
                return Ok(SearchOutcome::plain("INCOMPLETE", trunc_reason, false));
            }
            if !any_compare {
                let reason = if !any_finished_inputs {
                    "fixed external input sequence cannot be executed safely from any legal initial state"
                } else {
                    "fixed external input sequence executed safely, but no branch reached a comparison point"
                };
                return Ok(SearchOutcome::plain("UNEXECUTABLE", reason.into(), false));
            }
            Ok(SearchOutcome::plain(
                "NO_DIVERGENCE",
                format!(
                    "no observational divergence for fixed external input sequence (length {}) across all safe executions",
                    seq.len()
                ),
                false,
            ))
        }
        SearchMode::Depth(depth) => {
            struct Frontier {
                ext_len: usize,
                closed: Vec<usize>,
            }
            let mut seen_frontiers: HashSet<Vec<State>> = HashSet::new();
            let mut queue: VecDeque<Frontier> = VecDeque::new();
            let mut has_beyond_horizon = false;

            for s0 in safe_inits {
                if arena.len() >= cap {
                    return Err(ExploreError::Budget(format!(
                        "more than {cap} search nodes"
                    )));
                }
                let root_id = arena.len();
                arena.push(StepNode {
                    state: s0,
                    parent: None,
                    action: None,
                });
                let (closed, trunc) =
                    close_internal(model, part, &mut arena, &[root_id], max_internal_steps, cap)?;
                if trunc {
                    any_truncated = true;
                    trunc_reason = format!(
                        "internal step limit (--max-internal-steps={}) reached",
                        max_internal_steps.unwrap()
                    );
                }
                let (saw, hit_cap) = check_closed_for_divergence(
                    model,
                    part,
                    obs_vars,
                    &arena,
                    &closed,
                    None,
                    cap,
                    max_findings,
                    &mut seen_keys,
                    &mut findings,
                )?;
                any_compare |= saw;
                capped |= hit_cap;
                if (max_findings == 1 && !findings.is_empty()) || hit_cap {
                    return Ok(finalize_divergent(findings, capped, max_findings, false));
                }
                let key: Vec<State> = closed.iter().map(|&id| arena[id].state.clone()).collect();
                if trunc || seen_frontiers.insert(key) {
                    if seen_frontiers.len() > cap {
                        return Err(ExploreError::Budget(format!(
                            "more than {cap} frontier subsets"
                        )));
                    }
                    queue.push_back(Frontier { ext_len: 0, closed });
                }
            }

            while let Some(item) = queue.pop_front() {
                if item.ext_len == depth {
                    if !has_beyond_horizon {
                        'peek: for &act_idx in &part.externals {
                            for &nid in &item.closed {
                                match model.safe_successors(&arena[nid].state, act_idx, cap) {
                                    Ok(v) if !v.is_empty() => {
                                        has_beyond_horizon = true;
                                        break 'peek;
                                    }
                                    Ok(_) => {}
                                    Err(ExploreError::Budget(_)) => {
                                        has_beyond_horizon = true;
                                        break 'peek;
                                    }
                                    Err(e) => return Err(e),
                                }
                            }
                        }
                    }
                    continue;
                }
                for &act_idx in &part.externals {
                    let mut next_by_state: BTreeMap<State, usize> = BTreeMap::new();
                    for &nid in &item.closed {
                        let st = arena[nid].state.clone();
                        for succ in model.safe_successors(&st, act_idx, cap)? {
                            if next_by_state.contains_key(&succ) {
                                continue;
                            }
                            if arena.len() >= cap {
                                return Err(ExploreError::Budget(format!(
                                    "more than {cap} search nodes"
                                )));
                            }
                            let next_id = arena.len();
                            arena.push(StepNode {
                                state: succ.clone(),
                                parent: Some(nid),
                                action: Some(act_idx),
                            });
                            next_by_state.insert(succ, next_id);
                        }
                    }
                    if next_by_state.is_empty() {
                        continue;
                    }
                    let seeds: Vec<usize> = next_by_state.into_values().collect();
                    let (closed, trunc) = close_internal(
                        model,
                        part,
                        &mut arena,
                        &seeds,
                        max_internal_steps,
                        cap,
                    )?;
                    if trunc {
                        any_truncated = true;
                        trunc_reason = format!(
                            "internal step limit (--max-internal-steps={}) reached",
                            max_internal_steps.unwrap()
                        );
                    }
                    let (saw, hit_cap) = check_closed_for_divergence(
                        model,
                        part,
                        obs_vars,
                        &arena,
                        &closed,
                        None,
                        cap,
                        max_findings,
                        &mut seen_keys,
                        &mut findings,
                    )?;
                    any_compare |= saw;
                    capped |= hit_cap;
                    if (max_findings == 1 && !findings.is_empty()) || hit_cap {
                        return Ok(finalize_divergent(findings, capped, max_findings, has_beyond_horizon));
                    }
                    let key: Vec<State> =
                        closed.iter().map(|&id| arena[id].state.clone()).collect();
                    if trunc || seen_frontiers.insert(key) {
                        if seen_frontiers.len() > cap {
                            return Err(ExploreError::Budget(format!(
                                "more than {cap} frontier subsets"
                            )));
                        }
                        queue.push_back(Frontier {
                            ext_len: item.ext_len + 1,
                            closed,
                        });
                    }
                }
            }

            if !findings.is_empty() {
                return Ok(finalize_divergent(findings, capped, max_findings, has_beyond_horizon));
            }
            if !findings.is_empty() {
                return Ok(finalize_divergent(findings, capped, max_findings, has_beyond_horizon));
            }
            if any_truncated {
                return Ok(SearchOutcome::plain("INCOMPLETE", trunc_reason, has_beyond_horizon));
            }
            if !any_compare {
                return Ok(SearchOutcome::plain(
                    "UNEXECUTABLE",
                    format!(
                        "no safe execution reaches a comparison point within external depth <= {depth}"
                    ),
                    has_beyond_horizon,
                ));
            }
            let detail = if has_beyond_horizon {
                format!(
                    "no observational divergence within external depth <= {depth} (longer external sequences unchecked)"
                )
            } else {
                format!(
                    "no observational divergence within external depth <= {depth} (all reachable external sequences explored)"
                )
            };
            Ok(SearchOutcome::plain(
                "NO_DIVERGENCE",
                detail,
                has_beyond_horizon,
            ))
        }
    }
}

fn trace_json(model: &Model, part: &ActionPartition, path: &[StepNode]) -> Json {
    Json::Array(
        path.iter()
            .map(|n| {
                let mut fields = vec![("state".to_owned(), model.state_json(&n.state))];
                if let Some(act_idx) = n.action {
                    fields.push((
                        "action".to_owned(),
                        Json::Str(model.action_labels[act_idx].clone()),
                    ));
                    fields.push((
                        "kind".to_owned(),
                        Json::Str(part.kinds[act_idx].as_str().to_owned()),
                    ));
                }
                Json::Object(fields)
            })
            .collect(),
    )
}

fn inputs_json(model: &Model, part: &ActionPartition, seq: &[usize]) -> Json {
    Json::Array(
        seq.iter()
            .map(|&act_idx| {
                Json::Object(vec![
                    (
                        "action".to_owned(),
                        Json::Str(model.action_labels[act_idx].clone()),
                    ),
                    (
                        "kind".to_owned(),
                        Json::Str(part.kinds[act_idx].as_str().to_owned()),
                    ),
                ])
            })
            .collect(),
    )
}

fn run(
    args: &[String],
    registry: &crate::verified_domain_impl::DefaultVerifiedDomainRegistry,
) -> Result<u8, CliErr> {
    let mut domain: Option<String> = None;
    let mut frontend_plugin: Option<String> = None;
    let mut input_actions: Vec<String> = Vec::new();
    let mut env_actions: Vec<String> = Vec::new();
    let mut internal_actions: Vec<String> = Vec::new();
    let mut observe: Vec<String> = Vec::new();
    let mut compare_when: Vec<String> = Vec::new();
    let mut fixed_inputs: Option<String> = None;
    let mut depth: Option<usize> = None;
    let mut max_internal_steps: Option<usize> = None;
    let mut cap: usize = crate::decl::DEFAULT_EXPLICIT_MAX_STATES;
    let mut max_findings: usize = 1;
    let mut json = false;
    let mut files: Vec<&str> = Vec::new();

    let mut i = 0;
    while i < args.len() {
        let (flag, inline) = split_flag(&args[i]);
        match flag {
            "--domain" => domain = Some(take_opt_val(args, &mut i, inline, flag)?.to_owned()),
            "--frontend-plugin" => {
                frontend_plugin = Some(take_opt_val(args, &mut i, inline, flag)?.to_owned())
            }
            "--input-actions" => {
                input_actions.push(take_opt_val(args, &mut i, inline, flag)?.to_owned())
            }
            "--env-actions" => {
                env_actions.push(take_opt_val(args, &mut i, inline, flag)?.to_owned())
            }
            "--internal-actions" => {
                internal_actions.push(take_opt_val(args, &mut i, inline, flag)?.to_owned())
            }
            "--observe" => observe.push(take_opt_val(args, &mut i, inline, flag)?.to_owned()),
            "--compare-when" => {
                compare_when.push(take_opt_val(args, &mut i, inline, flag)?.to_owned())
            }
            "--inputs" => {
                if fixed_inputs.is_some() {
                    return Err(CliErr::msg("--inputs may be specified at most once"));
                }
                fixed_inputs = Some(take_opt_val(args, &mut i, inline, flag)?.to_owned());
            }
            "--depth" | "--max-internal-steps" | "--max-states" | "--max-findings" => {
                let raw = take_opt_val(args, &mut i, inline, flag)?;
                let n = raw
                    .parse::<usize>()
                    .map_err(|_| CliErr::msg(format!("invalid {flag}: {raw:?}")))?;
                match flag {
                    "--depth" => depth = Some(n),
                    "--max-internal-steps" => max_internal_steps = Some(n),
                    "--max-findings" => max_findings = n,
                    _ => cap = n,
                }
            }
            "--json" if inline.is_none() => json = true,
            "--json" => {
                return Err(CliErr::msg("argument --json: ignored explicit argument"));
            }
            "--" if inline.is_none() => {
                files.extend(args[i + 1..].iter().map(String::as_str));
                break;
            }
            _ if flag.starts_with('-') => {
                return Err(CliErr::msg(format!("unknown option {flag}")));
            }
            _ => files.push(&args[i]),
        }
        i += 1;
    }

    let [spec_path] = files.as_slice() else {
        return Err(CliErr::msg("ambiguity requires a single SPEC"));
    };
    if cap == 0 {
        return Err(CliErr::msg("--max-states must be positive"));
    }
    if !(1..=64).contains(&max_findings) {
        return Err(CliErr::msg("--max-findings must be in 1..=64"));
    }
    if fixed_inputs.is_some() && depth.is_some() {
        return Err(CliErr::msg(
            "--inputs and --depth are mutually exclusive",
        ));
    }

    if domain.is_some() && frontend_plugin.is_some() {
        return Err(CliErr::msg("--domain and --frontend-plugin cannot be used together"));
    }
    let (model, tier2_domain, tier1_origins) = if let Some(ref mp) = frontend_plugin {
        let manifest = crate::frontend_plugin_stdio::load_manifest(Path::new(mp))
            .map_err(|e| CliErr::msg(e.to_string()))?;
        let text = read_utf8_file(Path::new(spec_path))?;
        match manifest {
            crate::frontend_plugin_stdio::PluginManifest::Tier1 { .. } => {
                let compiled = crate::frontend_plugin_stdio::compile_tier1_manifest(
                    &manifest, &text, spec_path,
                )
                .map_err(|e| CliErr::msg(e.to_string()))?;
                let origin = compiled.result.origin.clone();
                let (m, _, mut origins) = Model::load(
                    &compiled.dsl_path,
                    Some(&compiled.schema_path.to_string_lossy()),
                    &compare_when,
                    registry,
                )?;
                origins.push(origin);
                origins.sort();
                origins.dedup();
                (m, None, origins)
            }
            crate::frontend_plugin_stdio::PluginManifest::Tier2 { .. } => {
                let cfg = check_solver()?;
                let loaded = crate::frontend_plugin_stdio::compile_tier2_manifest(
                    &manifest,
                    &text,
                    spec_path,
                    crate::tv::TvScope::IncludeTransitions,
                    &cfg,
                )
                .map_err(|e| CliErr::msg(e.to_string()))?;
                let dname = loaded.domain_name.clone();
                let spec = loaded.spec;
                let decl = loaded.decl;
                let mut sem = loaded.sem;
                let stutter_names: HashSet<&str> = decl
                    .actions
                    .iter()
                    .filter(|a| a.is_stutter)
                    .map(|a| a.xry_name.as_str())
                    .collect();
                sem.transitions
                    .retain(|t| !stutter_names.contains(t.name.as_str()));
                if spec
                    .decls
                    .iter()
                    .map(|v| &v.name)
                    .ne(sem.vars.iter().map(|v| &v.name))
                {
                    return Err(CliErr::msg("ambiguous state correspondence"));
                }
                check_aliases(
                    "action",
                    sem.transitions
                        .iter()
                        .map(|t| [t.label.clone(), t.name.clone()]),
                )?;
                let eff_decls = decl.effective_decls();
                check_aliases(
                    "variable",
                    eff_decls.iter().map(|v| {
                        [
                            decl_expr::display_name(v),
                            v.domain_name.clone(),
                            v.xry_name.clone(),
                        ]
                    }),
                )?;
                for v in &eff_decls {
                    if let (VarValues::Strings(labels), VarValues::Strings(names)) =
                        (&v.values, &v.xry_values)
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
                let var_names: Vec<String> = eff_decls.iter().map(decl_expr::display_name).collect();
                if !compare_when.is_empty() {
                    return Err(CliErr::msg(
                        "--compare-when is not yet supported with Tier 2 external frontend plugins",
                    ));
                }
                let action_labels: Vec<String> =
                    sem.transitions.iter().map(|t| t.label.clone()).collect();
                let action_xry_names: Vec<String> =
                    sem.transitions.iter().map(|t| t.name.clone()).collect();
                let schema =
                    crate::frontend_plugin_stdio::load_schema_from_toml(&loaded.schema_toml)
                        .map_err(|e| CliErr::msg(e.to_string()))?;
                let m = Model {
                    spec,
                    domain: Some((decl, Some(schema))),
                    sem,
                    var_names,
                    action_labels,
                    action_xry_names,
                    compare_when: None,
                };
                (m, Some(dname), Vec::new())
            }
        }
    } else {
        let (m, t2, mut origins) =
            Model::load(Path::new(spec_path), domain.as_deref(), &compare_when, registry)?;
        origins.sort();
        origins.dedup();
        (m, t2, origins)
    };
    let tier1_origin = (!tier1_origins.is_empty()).then(|| tier1_origins.join(", "));
    let part = build_partition(&model, &input_actions, &env_actions, &internal_actions)?;
    let obs_vars = resolve_observe(&model, &observe)?;

    let fixed_seq = match &fixed_inputs {
        Some(raw) => Some(resolve_fixed_inputs(&model, &part, raw)?),
        None => None,
    };
    let effective_depth = depth.unwrap_or(model.sem.horizon);

    let mode = match &fixed_seq {
        Some(seq) => SearchMode::Fixed(seq.as_slice()),
        None => SearchMode::Depth(effective_depth),
    };

    let outcome = match run_search(&model, &part, &obs_vars, mode, max_internal_steps, cap, max_findings) {
        Ok(r) => r,
        Err(ExploreError::Budget(m)) => {
            SearchOutcome::plain("INCOMPLETE", format!("search budget exhausted: {m}"), false)
        }
        Err(ExploreError::Tool(m)) => return Err(CliErr::msg(m)),
    };

    let compare_desc = match &model.compare_when {
        Some((_, _, desc)) => format!("explicit ({desc})"),
        None => "internal_quiescence".to_owned(),
    };
    let horizon_scope = match &fixed_seq {
        Some(seq) => format!("fixed external input sequence (length {})", seq.len()),
        None => format!("external depth <= {effective_depth}"),
    };
    let scope = format!(
        "finite safety-satisfying executions within {horizon_scope}; comparison point: {compare_desc}; does not establish uniqueness beyond this horizon or over implementations outside the model"
    );
    let tv_prefix = if model.domain.is_some() {
        "1-step DRAT translation validation; "
    } else {
        ""
    };
    let evidence = match outcome.status {
        "DIVERGENT" => format!(
            "{tv_prefix}explicit powerset search with Path A safety and transition replay on both witnesses (no uniqueness certificate)"
        ),
        "NO_DIVERGENCE" => format!(
            "{tv_prefix}complete explicit powerset search within horizon (no uniqueness certificate)"
        ),
        "UNEXECUTABLE" => format!(
            "{tv_prefix}complete explicit powerset search within horizon found no executable comparison-reaching run (no uniqueness certificate)"
        ),
        _ => format!(
            "{tv_prefix}incomplete explicit powerset search stopped at budget/cutoff (no verdict)"
        ),
    };

    let evidence = if tier2_domain.is_none() {
        if let Some(ref origin) = tier1_origin {
            format!(
                "{evidence}; trusted boundary: {}",
                crate::frontend_plugin_stdio::tier1_assurance_line(origin)
            )
        } else {
            evidence
        }
    } else {
        evidence
    };

    if json {
        let horizon_obj = match &fixed_seq {
            Some(seq) => Json::Object(vec![
                ("mode".into(), Json::Str("fixed_inputs".into())),
                ("inputs".into(), inputs_json(&model, &part, seq)),
                (
                    "max_internal_steps".into(),
                    max_internal_steps
                        .map(|n| Json::Int(n as i64))
                        .unwrap_or(Json::Null),
                ),
                ("max_states".into(), Json::Int(cap as i64)),
            ]),
            None => Json::Object(vec![
                ("mode".into(), Json::Str("search".into())),
                ("external_depth".into(), Json::Int(effective_depth as i64)),
                (
                    "beyond_horizon_unchecked".into(),
                    Json::Bool(outcome.beyond_horizon),
                ),
                (
                    "max_internal_steps".into(),
                    max_internal_steps
                        .map(|n| Json::Int(n as i64))
                        .unwrap_or(Json::Null),
                ),
                ("max_states".into(), Json::Int(cap as i64)),
            ]),
        };
        let partition_obj = Json::Object(vec![
            (
                "input".into(),
                Json::Array(
                    part.inputs
                        .iter()
                        .map(|&idx| Json::Str(model.action_labels[idx].clone()))
                        .collect(),
                ),
            ),
            (
                "env".into(),
                Json::Array(
                    part.envs
                        .iter()
                        .map(|&idx| Json::Str(model.action_labels[idx].clone()))
                        .collect(),
                ),
            ),
            (
                "internal".into(),
                Json::Array(
                    part.internals
                        .iter()
                        .map(|&idx| Json::Str(model.action_labels[idx].clone()))
                        .collect(),
                ),
            ),
        ]);
        let obs_arr = Json::Array(
            obs_vars
                .iter()
                .map(|&vi| Json::Str(model.var_names[vi].clone()))
                .collect(),
        );
        let (advisory, init_j, inputs_j, obs_a_j, obs_b_j, tr_a_j, tr_b_j) = match &outcome.witness
        {
            Some(w) => (
                Json::Str(ADVISORY_NOTE.into()),
                model.state_json(&w.initial_state),
                inputs_json(&model, &part, &w.common_inputs),
                model.obs_json(&w.path_a.last().unwrap().state, &obs_vars),
                model.obs_json(&w.path_b.last().unwrap().state, &obs_vars),
                trace_json(&model, &part, &w.path_a),
                trace_json(&model, &part, &w.path_b),
            ),
            None => (
                Json::Null,
                Json::Null,
                Json::Null,
                Json::Null,
                Json::Null,
                Json::Null,
                Json::Null,
            ),
        };
        let mut top = vec![
            ("schema".into(), Json::Str("xiryu-ambiguity/v1".into())),
            ("status".into(), Json::Str(outcome.status.into())),
            ("detail".into(), Json::Str(outcome.detail)),
            ("advisory".into(), advisory),
            ("scope".into(), Json::Str(scope)),
            ("evidence".into(), Json::Str(evidence)),
            ("action_partition".into(), partition_obj),
            ("observed".into(), obs_arr),
            ("comparison_point".into(), Json::Str(compare_desc)),
            ("horizon".into(), horizon_obj),
            ("initial_state".into(), init_j),
            ("common_inputs".into(), inputs_j),
            ("observation_a".into(), obs_a_j),
            ("observation_b".into(), obs_b_j),
            ("trace_a".into(), tr_a_j),
            ("trace_b".into(), tr_b_j),
        ];
        if tier2_domain.is_none() && !tier1_origins.is_empty() {
            let joined = tier1_origins.join(", ");
            top.push((
                "frontend_origins".into(),
                Json::Array(tier1_origins.iter().cloned().map(Json::Str).collect()),
            ));
            top.push((
                "unmodeled".into(),
                Json::Str(crate::frontend_plugin_stdio::tier1_unmodeled_line(
                    "behaviors outside the ambiguity horizon or unmodeled domain semantics",
                    &joined,
                )),
            ));
        }
        if max_findings > 1 {
            let obs_names: Vec<String> = obs_vars.iter().map(|&vi| model.var_names[vi].clone()).collect();
            let findings_json = Json::Array(
                outcome
                    .findings
                    .iter()
                    .enumerate()
                    .map(|(idx, w)| {
                        let init_obj = model.state_json(&w.initial_state);
                        let inputs_arr = inputs_json(&model, &part, &w.common_inputs);
                        let oa_obj = model.obs_json(&w.path_a.last().unwrap().state, &obs_vars);
                        let ob_obj = model.obs_json(&w.path_b.last().unwrap().state, &obs_vars);
                        let inp_labels: Vec<String> = w
                            .common_inputs
                            .iter()
                            .map(|&a| format!("{}:{}", part.kinds[a].as_str(), model.action_labels[a]))
                            .collect();
                        let q = format!(
                            "After [{}] from {}, should observed {} be {} or {}?",
                            inp_labels.join(", "),
                            init_obj.to_json_string(),
                            obs_names.join(","),
                            oa_obj.to_json_string(),
                            ob_obj.to_json_string()
                        );
                        Json::Object(vec![
                            ("index".into(), Json::Int((idx + 1) as i64)),
                            ("initial_state".into(), init_obj),
                            ("common_inputs".into(), inputs_arr),
                            ("observation_a".into(), oa_obj),
                            ("observation_b".into(), ob_obj),
                            ("trace_a".into(), trace_json(&model, &part, &w.path_a)),
                            ("trace_b".into(), trace_json(&model, &part, &w.path_b)),
                            ("question".into(), Json::Str(q)),
                        ])
                    })
                    .collect(),
            );
            top.push(("finding_count".into(), Json::Int(outcome.findings.len() as i64)));
            top.push(("findings_capped".into(), Json::Bool(outcome.findings_capped)));
            top.push(("findings".into(), findings_json));
        }
        println!("{}", Json::Object(top).to_json_string());
    } else {
        println!("[xiryu] Result: {}", outcome.status);
        println!("[xiryu] Detail: {}", outcome.detail);
        if outcome.status == "DIVERGENT" {
            println!("[xiryu] Advisory: {ADVISORY_NOTE}");
        }
        println!("[xiryu] Scope: {scope}");
        println!("[xiryu] Evidence: {evidence}");
        if max_findings > 1 && !outcome.findings.is_empty() {
            let cap_note = if outcome.findings_capped {
                format!(" (capped at {max_findings})")
            } else {
                String::new()
            };
            println!("[xiryu] Findings: {}{cap_note}", outcome.findings.len());
            for (idx, w) in outcome.findings.iter().enumerate() {
                let inputs_str: Vec<String> = w
                    .common_inputs
                    .iter()
                    .map(|&a| format!("{}:{}", part.kinds[a].as_str(), model.action_labels[a]))
                    .collect();
                println!(
                    "[xiryu] Finding {}/{}: Initial state: {}, Common external inputs: [{}]",
                    idx + 1,
                    outcome.findings.len(),
                    model.state_json(&w.initial_state).to_json_string(),
                    inputs_str.join(", ")
                );
                println!(
                    "  Option A: {}",
                    model.obs_json(&w.path_a.last().unwrap().state, &obs_vars).to_json_string()
                );
                println!(
                    "  Option B: {}",
                    model.obs_json(&w.path_b.last().unwrap().state, &obs_vars).to_json_string()
                );
            }
        } else if let Some(w) = &outcome.witness {
            println!(
                "[xiryu] Initial state: {}",
                model.state_json(&w.initial_state).to_json_string()
            );
            let inputs_str: Vec<String> = w
                .common_inputs
                .iter()
                .map(|&a| format!("{}:{}", part.kinds[a].as_str(), model.action_labels[a]))
                .collect();
            println!("[xiryu] Common external inputs: [{}]", inputs_str.join(", "));
            println!(
                "[xiryu] Observation A: {}",
                model
                    .obs_json(&w.path_a.last().unwrap().state, &obs_vars)
                    .to_json_string()
            );
            println!(
                "[xiryu] Observation B: {}",
                model
                    .obs_json(&w.path_b.last().unwrap().state, &obs_vars)
                    .to_json_string()
            );
            for (label, path) in [("execution A", &w.path_a), ("execution B", &w.path_b)] {
                if let Json::Array(steps) = trace_json(&model, &part, path) {
                    for (idx, s) in steps.iter().enumerate() {
                        println!("{label} step {idx}: {}", s.to_json_string());
                    }
                }
            }
        }
        if let Some(ref dname) = tier2_domain {
            println!(
                "[xiryu] Assurance: {}",
                crate::verified_domain_registry::tier2_assurance_line(
                    dname,
                    crate::verified_domain_spec::Tier2Assurance::NativeDomainTv
                )
            );
            println!(
                "[xiryu] Scope: {scope}; unmodeled: {}",
                crate::verified_domain_registry::tier2_unmodeled_line("", dname)
            );
        } else if let Some(ref origin) = tier1_origin {
            println!(
                "[xiryu] Assurance: {}",
                crate::frontend_plugin_stdio::tier1_assurance_line(origin)
            );
            println!(
                "[xiryu] Scope: {scope}; unmodeled: {}",
                crate::frontend_plugin_stdio::tier1_unmodeled_line("", origin)
            );
        }
    }

    Ok(match outcome.status {
        "NO_DIVERGENCE" => 0,
        "DIVERGENT" => 1,
        "UNEXECUTABLE" | "INCOMPLETE" => 3,
        _ => 2,
    })
}

pub(super) fn cmd_ambiguity_with_registry(
    args: &[String],
    registry: &crate::verified_domain_impl::DefaultVerifiedDomainRegistry,
) -> ExitCode {
    if let Some(code) = help_scan::gate(args, &help_scan::AMBIGUITY) {
        return code;
    }
    match run(args, registry) {
        Ok(code) => ExitCode::from(code),
        Err(e) => e.print_and_exit(),
    }
}

/// Result returned to `xiryu check --audit` when reusing an already-validated model.
pub(super) struct AuditAmbiguityOutput {
    pub(super) exit_code: u8,
    pub(super) status: String,
    pub(super) assurance: Option<String>,
    pub(super) scope: String,
    pub(super) unmodeled: String,
    pub(super) detail: String,
    pub(super) report: Json,
}

/// Run observational divergence search against an already-parsed, lowered, and 1-step-TV-validated
/// model (zero re-parsing, zero re-TV).
#[allow(clippy::too_many_arguments)]
pub(super) fn run_for_audit(
    spec: Spec,
    domain: Option<(DeclarativeSpec, Option<DeclarativeSchema>)>,
    mut sem: BSemantics,
    observe: &[String],
    input_actions: &[String],
    tier2_domain: Option<&str>,
    tier1_origins: &[String],
) -> Result<AuditAmbiguityOutput, CliErr> {
    if !matches!(spec.mode, Mode::Bmc | Mode::Induction)
        || !spec.eventuallies.is_empty()
        || !spec.always_eventuallies.is_empty()
        || !spec.justices.is_empty()
        || !spec.compassions.is_empty()
    {
        return Err(CliErr::msg(
            "ambiguity currently supports finite-length safety models (`mode bmc` or `mode induction`) only; liveness and fairness requirements are not supported",
        ));
    }

    let var_names = if let Some((decl, _)) = &domain {
        let stutter_names: HashSet<&str> = decl
            .actions
            .iter()
            .filter(|a| a.is_stutter)
            .map(|a| a.xry_name.as_str())
            .collect();
        sem.transitions
            .retain(|t| !stutter_names.contains(t.name.as_str()));
        if spec
            .decls
            .iter()
            .map(|v| &v.name)
            .ne(sem.vars.iter().map(|v| &v.name))
        {
            return Err(CliErr::msg("ambiguous state correspondence"));
        }
        check_aliases(
            "action",
            sem.transitions
                .iter()
                .map(|t| [t.label.clone(), t.name.clone()]),
        )?;
        let eff_decls = decl.effective_decls();
        check_aliases(
            "variable",
            eff_decls.iter().map(|v| {
                [
                    decl_expr::display_name(v),
                    v.domain_name.clone(),
                    v.xry_name.clone(),
                ]
            }),
        )?;
        for v in &eff_decls {
            if let (VarValues::Strings(labels), VarValues::Strings(names)) =
                (&v.values, &v.xry_values)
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
        eff_decls.iter().map(decl_expr::display_name).collect()
    } else {
        spec.decls
            .iter()
            .map(|d| spec.public_name(&d.name).to_owned())
            .collect()
    };

    if sem.transitions.is_empty() {
        return Err(CliErr::msg("ambiguity requires named actions"));
    }
    sem.horizon = spec.steps;
    let action_labels: Vec<String> = sem.transitions.iter().map(|t| t.label.clone()).collect();
    let action_xry_names: Vec<String> = sem.transitions.iter().map(|t| t.name.clone()).collect();
    let model = Model {
        spec,
        domain,
        sem,
        var_names,
        action_labels,
        action_xry_names,
        compare_when: None,
    };

    if input_actions.is_empty() {
        return Err(CliErr::msg(
            "check --audit --audit-observe requires --audit-input-actions A,...",
        ));
    }
    let resolved_inputs = resolve_action_group(&model, input_actions, "--audit-input-actions")?;
    let input_set: HashSet<usize> = resolved_inputs.iter().copied().collect();
    let mut inputs = Vec::new();
    let mut internals = Vec::new();
    let mut kinds = Vec::with_capacity(model.action_labels.len());
    let mut inferred_internal = Vec::new();
    for idx in 0..model.action_labels.len() {
        if input_set.contains(&idx) {
            inputs.push(idx);
            kinds.push(ActionKind::Input);
        } else {
            internals.push(idx);
            kinds.push(ActionKind::Internal);
            inferred_internal.push(model.action_labels[idx].clone());
        }
    }
    let part = ActionPartition {
        externals: inputs.clone(),
        inputs,
        envs: Vec::new(),
        internals,
        kinds,
    };
    let obs_vars = resolve_observe(&model, observe)?;
    let effective_depth = model.sem.horizon;
    let cap = 50_000usize;
    let outcome = match run_search(
        &model,
        &part,
        &obs_vars,
        SearchMode::Depth(effective_depth),
        None,
        cap,
        1,
    ) {
        Ok(r) => r,
        Err(ExploreError::Budget(m)) => {
            SearchOutcome::plain("INCOMPLETE", format!("search budget exhausted: {m}"), false)
        }
        Err(ExploreError::Tool(m)) => return Err(CliErr::msg(m)),
    };

    let inferred_note = if inferred_internal.is_empty() {
        String::new()
    } else {
        format!(
            "; unspecified actions treated as internal: {}",
            inferred_internal.join(", ")
        )
    };
    let scope = format!(
        "finite safety-satisfying executions within external depth <= {effective_depth}; comparison point: internal_quiescence{inferred_note}; does not establish uniqueness beyond this horizon or over implementations outside the model"
    );
    let tv_prefix = if model.domain.is_some() {
        "1-step DRAT translation validation; "
    } else {
        ""
    };
    let evidence = match outcome.status {
        "DIVERGENT" => format!(
            "{tv_prefix}explicit powerset search with Path A safety and transition replay on both witnesses (no uniqueness certificate)"
        ),
        "NO_DIVERGENCE" => format!(
            "{tv_prefix}complete explicit powerset search within horizon (no uniqueness certificate)"
        ),
        "UNEXECUTABLE" => format!(
            "{tv_prefix}complete explicit powerset search within horizon found no executable comparison-reaching run (no uniqueness certificate)"
        ),
        _ => format!(
            "{tv_prefix}incomplete explicit powerset search stopped at budget/cutoff (no verdict)"
        ),
    };
    let tier1_origin = (!tier1_origins.is_empty()).then(|| tier1_origins.join(", "));
    let unmodeled = if let Some(dname) = tier2_domain {
        crate::verified_domain_registry::tier2_unmodeled_line(
            "executions beyond horizon or implementations outside the model",
            dname,
        )
    } else if let Some(ref origin) = tier1_origin {
        crate::frontend_plugin_stdio::tier1_unmodeled_line(
            "executions beyond horizon or implementations outside the model",
            origin,
        )
    } else {
        "executions beyond horizon, unobserved variables, or implementations outside the model"
            .to_owned()
    };

    let (advisory, init_j, inputs_j, obs_a_j, obs_b_j, tr_a_j, tr_b_j) = match &outcome.witness {
        Some(w) => (
            Json::Str(ADVISORY_NOTE.into()),
            model.state_json(&w.initial_state),
            inputs_json(&model, &part, &w.common_inputs),
            model.obs_json(&w.path_a.last().unwrap().state, &obs_vars),
            model.obs_json(&w.path_b.last().unwrap().state, &obs_vars),
            trace_json(&model, &part, &w.path_a),
            trace_json(&model, &part, &w.path_b),
        ),
        None => (
            Json::Null,
            Json::Null,
            Json::Null,
            Json::Null,
            Json::Null,
            Json::Null,
            Json::Null,
        ),
    };
    let partition_obj = Json::Object(vec![
        (
            "input".into(),
            Json::Array(
                part.inputs
                    .iter()
                    .map(|&idx| Json::Str(model.action_labels[idx].clone()))
                    .collect(),
            ),
        ),
        (
            "env".into(),
            Json::Array(
                part.envs
                    .iter()
                    .map(|&idx| Json::Str(model.action_labels[idx].clone()))
                    .collect(),
            ),
        ),
        (
            "internal".into(),
            Json::Array(
                part.internals
                    .iter()
                    .map(|&idx| Json::Str(model.action_labels[idx].clone()))
                    .collect(),
            ),
        ),
    ]);
    let obs_arr = Json::Array(
        obs_vars
            .iter()
            .map(|&vi| Json::Str(model.var_names[vi].clone()))
            .collect(),
    );
    let horizon_obj = Json::Object(vec![
        ("mode".into(), Json::Str("search".into())),
        ("external_depth".into(), Json::Int(effective_depth as i64)),
        (
            "beyond_horizon_unchecked".into(),
            Json::Bool(outcome.beyond_horizon),
        ),
        ("max_internal_steps".into(), Json::Null),
        ("max_states".into(), Json::Int(cap as i64)),
    ]);
    let report = Json::Object(vec![
        ("schema".into(), Json::Str("xiryu-ambiguity/v1".into())),
        ("status".into(), Json::Str(outcome.status.into())),
        ("detail".into(), Json::Str(outcome.detail.clone())),
        ("advisory".into(), advisory),
        ("scope".into(), Json::Str(scope.clone())),
        ("evidence".into(), Json::Str(evidence.clone())),
        ("action_partition".into(), partition_obj),
        ("observed".into(), obs_arr),
        (
            "comparison_point".into(),
            Json::Str("internal_quiescence".into()),
        ),
        ("horizon".into(), horizon_obj),
        ("initial_state".into(), init_j),
        ("common_inputs".into(), inputs_j),
        ("observation_a".into(), obs_a_j),
        ("observation_b".into(), obs_b_j),
        ("trace_a".into(), tr_a_j),
        ("trace_b".into(), tr_b_j),
    ]);
    let exit_code = match outcome.status {
        "NO_DIVERGENCE" => 0,
        "DIVERGENT" => 1,
        "UNEXECUTABLE" | "INCOMPLETE" => 3,
        _ => 2,
    };
    Ok(AuditAmbiguityOutput {
        exit_code,
        status: outcome.status.to_owned(),
        assurance: Some(evidence),
        scope,
        unmodeled,
        detail: outcome.detail,
        report,
    })
}

#[cfg(test)]
mod tests {
    use super::*;

    fn load_inline_xry(name: &str, text: &str, compare_when: &[&str]) -> Model {
        let dir = std::env::temp_dir().join(format!(
            "xiryu-amb-unit-{}",
            std::process::id()
        ));
        let _ = std::fs::create_dir_all(&dir);
        let p = dir.join(format!("{name}.xry"));
        std::fs::write(&p, text).unwrap();
        let cw: Vec<String> = compare_when.iter().map(|s| (*s).to_owned()).collect();
        let res = Model::load(
            &p,
            None,
            &cw,
            &crate::verified_domain_registry::default_verified_domain_registry(),
        )
        .unwrap()
        .0;
        let _ = std::fs::remove_file(&p);
        res
    }

    #[test]
    fn in_progress_vs_completed_is_not_a_false_positive() {
        let m = load_inline_xry(
            "in_progress",
            "mode bmc\nsteps 3\nenum phase = idle | working | done\nint shipped 0..2\n\
             init phase == idle and shipped == 0\n\
             action pay: phase == idle => next.phase == working\n\
             action finish: phase == working => next.phase == done and next.shipped == 1\n\
             forbid shipped > 2\n",
            &[],
        );
        let part = build_partition(&m, &["pay".into()], &[], &["finish".into()]).unwrap();
        let obs = resolve_observe(&m, &["shipped".into()]).unwrap();
        let out = run_search(&m, &part, &obs, SearchMode::Depth(3), None, 50000, 1).unwrap();
        assert_eq!(out.status, "NO_DIVERGENCE", "{}", out.detail);
    }

    #[test]
    fn duplicate_payment_finds_replayed_divergence() {
        let m = load_inline_xry(
            "dup_pay",
            "mode bmc\nsteps 4\nenum phase = ready | proc\nvar paid\nint payments 0..2\nint shipments 0..2\n\
             init phase == ready and not paid and payments == 0 and shipments == 0\n\
             action recv_pay: phase == ready and payments < 2 => next.phase == proc and next.payments == payments + 1\n\
             action ship: phase == proc and shipments < 2 => next.phase == ready and next.paid and next.shipments == shipments + 1\n\
             action dedup: phase == proc and paid => next.phase == ready\n\
             forbid shipments > payments\n",
            &[],
        );
        let part = build_partition(
            &m,
            &["recv_pay".into()],
            &[],
            &["ship,dedup".into()],
        )
        .unwrap();
        let obs = resolve_observe(&m, &["shipments".into()]).unwrap();
        let out = run_search(&m, &part, &obs, SearchMode::Depth(4), None, 50000, 1).unwrap();
        assert_eq!(out.status, "DIVERGENT", "{}", out.detail);
        let w = out.witness.unwrap();
        assert_eq!(w.common_inputs.len(), 2);
        let obs_a = m.obs_json(&w.path_a.last().unwrap().state, &obs).to_json_string();
        let obs_b = m.obs_json(&w.path_b.last().unwrap().state, &obs).to_json_string();
        assert_ne!(obs_a, obs_b);
        assert!(
            (obs_a == r#"{"shipments":1}"# && obs_b == r#"{"shipments":2}"#)
                || (obs_a == r#"{"shipments":2}"# && obs_b == r#"{"shipments":1}"#),
            "got {obs_a} vs {obs_b}"
        );
    }

    #[test]
    fn unique_temp_path_per_test() {
        // Different internal step counts producing identical observation -> NO_DIVERGENCE.
        let dir = std::env::temp_dir().join(format!(
            "xiryu-amb-steps-{}",
            std::process::id()
        ));
        let _ = std::fs::create_dir_all(&dir);
        let p = dir.join("steps.xry");
        std::fs::write(
            &p,
            "mode bmc\nsteps 3\nenum phase = idle | pend | mid | done\nenum tag = none | fast | slow\nint out 0..1\n\
             init phase == idle and tag == none and out == 0\n\
             action req: phase == idle => next.phase == pend\n\
             action fast_go: phase == pend => next.phase == done and next.tag == fast and next.out == 1\n\
             action slow_1: phase == pend => next.phase == mid and next.tag == slow\n\
             action slow_2: phase == mid => next.phase == done and next.out == 1\n\
             forbid false\n",
        )
        .unwrap();
        let m = Model::load(
            &p,
            None,
            &[],
            &crate::verified_domain_registry::default_verified_domain_registry(),
        )
        .unwrap()
        .0;
        let _ = std::fs::remove_file(&p);
        let part = build_partition(
            &m,
            &["req".into()],
            &[],
            &["fast_go,slow_1,slow_2".into()],
        )
        .unwrap();
        let obs = resolve_observe(&m, &["out".into()]).unwrap();
        let out = run_search(&m, &part, &obs, SearchMode::Depth(2), None, 50000, 1).unwrap();
        assert_eq!(out.status, "NO_DIVERGENCE", "{}", out.detail);
    }
}
