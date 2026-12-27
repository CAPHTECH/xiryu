//! Native refinement command. The solver certifies UNSAT. Replay SAT from concrete
//! states and the original mapping recipes before printing a counterexample.
use super::*;
use crate::cnf::{eval_ast, find_internal_name, make_or, publicize_text, BoolAst, DeclKind, Val};
use crate::refine::{run_refine, RefineRequest};
use crate::xry_parser::{IntAst, StateExpr};
use std::collections::BTreeMap;

enum Recipe {
    Bool(BoolAst),
    Int(IntAst),
    Cases(Vec<(BoolAst, String)>),
}
struct Mapping {
    recipes: Vec<Recipe>,
    rank: Option<IntAst>,
    dd: Option<Domain>,
    rd: Option<Domain>,
}
fn mapping(
    design: &Spec,
    req: &Spec,
    file: &str,
    text: &str,
    dd: Option<Domain>,
    rd: Option<Domain>,
) -> Result<(Mapping, Vec<BoolAst>), String> {
    let parser = StateExpr::mapping_rhs(design, file);
    let req_parser = StateExpr::new(req, "mapping", Some(file));
    // Right sides are design expressions: their messages show the design's map cells by public
    // names. (An internal name written in the mapping is rejected first and shown as written.)
    let public = |e: String| publicize_text(&e, &design.public_names);
    let mut recipes: BTreeMap<&str, Recipe> = BTreeMap::new();
    let mut predicates = vec![BoolAst::Const(false); req.num_atoms];
    let mut rank = None;
    for (i, raw) in text.trim_start_matches('\u{feff}').lines().enumerate() {
        let n = i + 1;
        let raw = crate::py_text::py_strip(raw.split('#').next().unwrap());
        if raw.is_empty() {
            continue;
        }
        let err = |msg: &str| format!("{file}:{n}: {msg}");
        reject_internal_names(raw, "a mapping", &err)?;
        let (name, rhs) = raw
            .split_once(":=")
            .filter(|(_, r)| !crate::py_text::py_strip(r).is_empty())
            .ok_or_else(|| err("Expected `<requirement variable> := <expression>`"))?;
        let (name, rhs) = (crate::py_text::py_strip(name), crate::py_text::py_strip(rhs));
        let mapped_name = rd
            .as_ref()
            .and_then(|dom| {
                dom.decl
                    .effective_decls()
                    .into_iter()
                    .find(|v| display_name(v) == name || v.domain_name == name)
            })
            .map(|v| v.xry_name);
        let name = mapped_name.as_deref().unwrap_or(name);
        let decl = req.decls.iter().find(|d| d.name == name);
        // `rank` is the ranking function unless the requirement declares something named `rank`:
        // a variable (mapped as usual) or a map / set (a bare map name, a spec error below).
        // `@rank` is always the ranking function.
        if name == "@rank"
            || (name == "rank" && decl.is_none() && !req.maps.iter().any(|m| m.name == "rank"))
        {
            if rank.is_some() {
                return Err(err("Duplicate ranking function `rank`"));
            }
            if rhs.split_whitespace().next() == Some("case") {
                return Err(err("case is only allowed for enum mappings; expected an integer expression for `rank`"));
            }
            rank = Some(
                parser
                    .integer(&expr(dd.as_ref(), rhs, true).map_err(|e| err(&e))?, n)
                    .map_err(public)?,
            );
            continue;
        }
        // A map cell `m[k]` of a plain `.xry` requirement: its internal name, resolved once here;
        // messages below show the resolved public name (`m[7]` for `m[007]`).
        let mut decl = decl;
        let mut shown = name.to_string();
        if rd.is_none() && !req.maps.is_empty() {
            if req.maps.iter().any(|m| m.name == name) {
                return Err(err(&format!(
                    "'{name}' is a map; map each of its cells `{name}[key]` separately"
                )));
            }
            if let Some(cell) = req_parser.map_cell(name, n)? {
                shown = req.public_name(&cell).to_string();
                decl = req.decls.iter().find(|d| d.name == cell);
            }
        }
        let d = decl.ok_or_else(|| err(&format!("Unknown requirement variable '{shown}'")))?;
        if recipes.contains_key(d.name.as_str()) {
            return Err(err(&format!("Duplicate mapping for '{shown}'")));
        }
        let recipe = match d.kind {
            DeclKind::Bool => {
                if rhs
                    .strip_prefix("case")
                    .is_some_and(|x| x.trim_start().starts_with('('))
                {
                    return Err(err(
                        "case is only allowed for enum mappings; expected a boolean expression",
                    ));
                }
                let expr = parser
                    .boolean(&expr(dd.as_ref(), rhs, false).map_err(|e| err(&e))?, n)
                    .map_err(public)?;
                predicates[d.atom_slots[0]] = expr.clone();
                Recipe::Bool(expr)
            }
            DeclKind::Int => {
                let expr = parser
                    .integer(&expr(dd.as_ref(), rhs, true).map_err(|e| err(&e))?, n)
                    .map_err(public)?;
                for (v, &idx) in d.values.iter().zip(&d.atom_slots) {
                    let Val::Int(k) = v else {
                        return Err(err("Expected integer domain"));
                    };
                    predicates[idx] = parser
                        .compare("==", &expr, &IntAst::Const(i128::from(*k)), n)
                        .map_err(public)?;
                }
                Recipe::Int(expr)
            }
            DeclKind::Enum => {
                let source = rhs
                    .strip_prefix("case")
                    .filter(|x| x.starts_with(char::is_whitespace))
                    .ok_or_else(|| err("Expected `case (<condition>) -> <value> | ...`"))?;
                let mut branches = vec![];
                for branch in source.split('|') {
                    let (cond, val) = branch
                        .rsplit_once("->")
                        .map(|(c, v)| (crate::py_text::py_strip(c), crate::py_text::py_strip(v)))
                        .filter(|(c, _)| c.starts_with('(') && c.ends_with(')'))
                        .ok_or_else(|| err("Expected `(<condition>) -> <value>`"))?;
                    let val = enum_name(rd.as_ref(), &d.name, val, true);
                    if !d.values.contains(&Val::Enum(val.clone())) {
                        return Err(err(&format!("Unknown enum value '{val}' for '{shown}'")));
                    }
                    branches.push((
                        parser
                            .boolean(&expr(dd.as_ref(), cond, false).map_err(|e| err(&e))?, n)
                            .map_err(public)?,
                        val.to_owned(),
                    ));
                }
                for (v, &idx) in d.values.iter().zip(&d.atom_slots) {
                    predicates[idx] = make_or(
                        branches
                            .iter()
                            .filter(|(_, s)| v == &Val::Enum(s.clone()))
                            .map(|(c, _)| c.clone())
                            .collect(),
                    );
                }
                Recipe::Cases(branches)
            }
        };
        recipes.insert(d.name.as_str(), recipe);
    }
    let mut missing: Vec<_> = req
        .decls
        .iter()
        .filter(|d| !recipes.contains_key(d.name.as_str()))
        .map(|d| label(req, rd.as_ref(), &d.name))
        .collect();
    if !missing.is_empty() {
        missing.sort();
        // No file name, as `refine.parse_mapping` (it has no line number to report).
        return Err(format!("Missing mapping for: {}", missing.join(", ")));
    }
    Ok((
        Mapping {
            recipes: req
                .decls
                .iter()
                .map(|d| recipes.remove(d.name.as_str()).unwrap())
                .collect(),
            rank,
            dd,
            rd,
        },
        predicates,
    ))
}

pub(super) fn atoms(spec: &Spec, state: &[Val]) -> Result<Vec<bool>, String> {
    if state.len() != spec.decls.len() {
        return Err("refine: incomplete state".into());
    }
    let mut bits = vec![false; spec.num_atoms];
    for (d, v) in spec.decls.iter().zip(state) {
        if let Val::Bool(b) = v {
            bits[d.atom_slots[0]] = *b
        } else {
            let vi = d
                .values
                .iter()
                .position(|x| x == v)
                .ok_or("refine: invalid value")?;
            bits[d.atom_slots[vi]] = true;
        }
    }
    Ok(bits)
}
fn display(spec: &Spec, values: Vec<String>, dom: Option<&Domain>) -> String {
    let fields: BTreeMap<_, _> = spec
        .decls
        .iter()
        .map(|d| label(spec, dom, &d.name))
        .zip(values)
        .collect();
    format!(
        "{{{}}}",
        fields
            .into_iter()
            .map(|(k, v)| format!("{k:?}: {v}"))
            .collect::<Vec<_>>()
            .join(", ")
    )
}
fn show(spec: &Spec, state: &[Val], dom: Option<&Domain>) -> String {
    display(
        spec,
        spec.decls
            .iter()
            .zip(state)
            .map(|(d, v)| {
                if let Val::Enum(x) = v {
                    format!("{:?}", enum_name(dom, &d.name, x, false))
                } else {
                    v.to_json().to_json_string()
                }
            })
            .collect(),
        dom,
    )
}
struct Image {
    bits: Vec<bool>,
    valid: bool,
    text: String,
}
impl Mapping {
    fn evaluate(&self, r: &RefineRequest, state: &[Val], cur: &[bool]) -> Result<Image, String> {
        let mut bits = vec![false; r.req.num_atoms];
        let mut valid = true;
        let mut values = vec![];
        for (d, recipe) in r.req.decls.iter().zip(&self.recipes) {
            values.push(match recipe {
                Recipe::Bool(expr) => {
                    let b = eval_ast(expr, cur, None, None)?;
                    bits[d.atom_slots[0]] = b;
                    b.to_string()
                }
                Recipe::Int(expr) => {
                    let k = expr.evaluate(&r.design, state)?;
                    if let Some(i) = d
                        .values
                        .iter()
                        .position(|v| matches!(v,Val::Int(j) if i128::from(*j)==k))
                    {
                        bits[d.atom_slots[i]] = true;
                    } else {
                        valid = false;
                    }
                    k.to_string()
                }
                Recipe::Cases(branches) => {
                    let mut hits = vec![];
                    for (v, &idx) in d.values.iter().zip(&d.atom_slots) {
                        for (c, label) in branches {
                            if matches!(v,Val::Enum(s) if s==label) && eval_ast(c, cur, None, None)?
                            {
                                bits[idx] = true;
                                hits.push(format!(
                                    "{:?}",
                                    enum_name(self.rd.as_ref(), &d.name, label, false)
                                ));
                                break;
                            }
                        }
                    }
                    if hits.len() == 1 {
                        hits.remove(0)
                    } else {
                        valid = false;
                        format!("{{\"matches\": [{}]}}", hits.join(", "))
                    }
                }
            });
        }
        Ok(Image {
            bits,
            valid,
            text: display(&r.req, values, self.rd.as_ref()),
        })
    }
}
pub(super) fn holds(exprs: &[BoolAst], s: &[bool], next: Option<&[bool]>) -> Result<bool, String> {
    for e in exprs {
        if !eval_ast(e, s, next, None)? {
            return Ok(false);
        }
    }
    Ok(true)
}
pub(super) fn step(spec: &Spec, s: &[bool], next: &[bool], name: Option<&str>) -> Result<bool, String> {
    if !holds(&spec.transitions, s, Some(next))? {
        return Ok(false);
    }
    if spec.actions.is_empty() {
        return Ok(name.is_none() || name == Some("trans"));
    }
    for a in &spec.actions {
        if name.is_some_and(|n| a.name != n) {
            continue;
        }
        if eval_ast(&a.guard, s, Some(next), None)? && eval_ast(&a.effect, s, Some(next), None)? {
            return Ok(true);
        }
    }
    Ok(false)
}
fn replay(
    r: &RefineRequest,
    m: &Mapping,
    name: &str,
    trace: &[Vec<Val>],
) -> Result<String, String> {
    let (kind, act) = match name.split_once('(') {
        Some((k, a)) => (k, a.strip_suffix(')')),
        None => (name, None),
    };
    let d = &r.design;
    let q = &r.req;
    let fail =
        || format!("refine: internal error: SAT model did not replay as a violation of {name}");
    if trace.len() != if act.is_some() { 2 } else { 1 } {
        return Err(fail());
    }
    let states: Vec<_> = trace
        .iter()
        .map(|st| atoms(d, st))
        .collect::<Result<_, _>>()?;
    let cur = &states[0];
    if act.is_some() && !step(d, cur, &states[1], act)? {
        return Err(fail());
    }
    let mut images = vec![];
    let mut ranks = vec![];
    let violated = match kind {
        "DRuleInit" => holds(&d.inits, cur, None)? && !holds(&d.rules, cur, None)?,
        "DRuleStep" => holds(&d.rules, cur, None)? && !holds(&d.rules, &states[1], None)?,
        _ => {
            for (s, bits) in trace.iter().zip(&states) {
                if !holds(&d.rules, bits, None)? {
                    return Err(fail());
                }
                let img = m.evaluate(r, s, bits)?;
                if !img.valid && kind != "MapTotal" {
                    return Err(fail());
                }
                images.push(img);
                if matches!(kind, "RankNonNeg" | "StutterDecreases") {
                    ranks.push(m.rank.as_ref().ok_or_else(fail)?.evaluate(d, s)?)
                }
            }
            let abstract_cur = &images[0].bits;
            match kind {
                "MapTotal" => !images[0].valid,
                "Init" => holds(&d.inits, cur, None)? && !holds(&q.inits, abstract_cur, None)?,
                "Rule" => !holds(&q.rules, abstract_cur, None)?,
                "Step" => {
                    *abstract_cur != images[1].bits
                        && !step(q, abstract_cur, &images[1].bits, None)?
                }
                "RankNonNeg" => ranks[0] < 0,
                "StutterDecreases" => *abstract_cur == images[1].bits && ranks[1] >= ranks[0],
                _ => return Err(fail()),
            }
        }
    };
    if !violated {
        return Err(fail());
    }
    let shown = match (act, m.dd.as_ref()) {
        (Some(n), Some(dom)) => dom
            .decl
            .effective_action_entries()
            .into_iter()
            .find(|(xry, _, _)| xry == n)
            .map_or_else(|| name.to_string(), |(_, label, _)| format!("{kind}({label})")),
        (Some(n), None) => format!("{kind}({})", d.public_name(n)),
        (None, _) => name.to_string(),
    };
    let mut lines = vec![format!("REFINEMENT VIOLATION: {shown}")];
    for (i, (state, label)) in trace.iter().zip(["s", "s'"]).enumerate() {
        lines.push(format!("  {label} = {}", show(d, state, m.dd.as_ref())));
        if let Some(img) = images.get(i) {
            lines.push(format!("  map({label}) = {}", img.text))
        }
        if let Some(rank) = ranks.get(i) {
            lines.push(format!("  rank({label}) = {rank}"))
        }
    }
    if kind == "DRuleInit" {
        lines.push("  This initial state does not satisfy the design rules.".into())
    }
    if kind == "DRuleStep" {
        lines.push("  Design rules are not inductive; strengthen them with an inductive invariant, or revise the initial states or transitions.".into())
    }
    Ok(lines.join("\n"))
}

// A guard gap proves a deadlock directly. Otherwise enumerate candidate pre-states,
// using a second certified query to find a post-state or prove its absence.
fn deadlock(
    cfg: &SolverConfig,
    r: &RefineRequest,
    m: &Mapping,
    terminal: &BoolAst,
    limit: usize,
) -> Result<Option<String>, String> {
    use crate::solver::{solve_and_certify, SolveOutcome};
    let d = &r.design;
    let query = |exprs: &[BoolAst], fixed: Option<&[bool]>| -> Result<Option<Vec<Val>>, String> {
        let cnf = crate::refine::deadlock_cnf(d, exprs, fixed)?;
        match solve_and_certify(cfg, &cnf).map_err(|e| e.message().to_string())? {
            SolveOutcome::Unsat(_) => Ok(None),
            SolveOutcome::Rejected(detail) => Err(format!(
                "refine: DeadlockFree: no certified verdict (REJECTED): {detail}"
            )),
            SolveOutcome::Sat(model) => Ok(Some(cnf.decode_state(&d.decls, &model, cnf.steps)?)),
        }
    };
    let report = |s: &[Val], bits: &[bool]| -> Result<Option<String>, String> {
        let image = m.evaluate(r, s, bits)?;
        if !image.valid {
            return Err("refine: non-total map after proving MapTotal".into());
        }
        Ok(Some(format!("REFINEMENT VIOLATION: DeadlockFree\n  s = {}\n  map(s) = {}\n  This legal non-terminal design state has no valid post-state.",show(d,s,m.dd.as_ref()),image.text)))
    };
    let mut outer = vec![BoolAst::Not(Box::new(terminal.clone()))];
    if !d.actions.is_empty() {
        let mut miss = outer.clone();
        miss.extend(
            d.actions
                .iter()
                .map(|a| BoolAst::Not(Box::new(a.guard.clone()))),
        );
        if let Some(s) = query(&miss, None)? {
            let cur = atoms(d, &s)?;
            if !holds(&d.rules, &cur, None)? || !holds(&miss, &cur, None)? {
                return Err("refine: guard witness did not replay".into());
            }
            return report(&s, &cur);
        }
    }
    for _ in 0..limit {
        let Some(s) = query(&outer, None)? else {
            return Ok(None);
        };
        let cur = atoms(d, &s)?;
        if !holds(&d.rules, &cur, None)? || !holds(&outer, &cur, None)? {
            return Err("refine: deadlock outer witness did not replay".into());
        }
        let Some(t) = query(&[], Some(&cur))? else {
            return report(&s, &cur);
        };
        let next = atoms(d, &t)?;
        if !holds(&d.rules, &next, None)? || !step(d, &cur, &next, None)? {
            return Err("refine: deadlock inner witness did not replay".into());
        }
        let mut active = vec![false; d.num_atoms];
        for e in &d.transitions {
            mark_atoms(e, &mut active)
        }
        for a in &d.actions {
            if eval_ast(&a.guard, &cur, Some(&next), None)?
                && eval_ast(&a.effect, &cur, Some(&next), None)?
            {
                mark_atoms(&a.guard, &mut active);
                mark_effect(d, &a.effect, &mut active)?;
                break;
            }
        }
        let mut vars: Vec<_> = d
            .decls
            .iter()
            .filter(|v| v.atom_slots.iter().any(|&i| active[i]))
            .collect();
        vars.sort_by_key(|v| &v.name);
        outer.push(make_or(
            vars.into_iter()
                .map(|v| {
                    let i = v
                        .atom_slots
                        .iter()
                        .copied()
                        .find(|&i| cur[i])
                        .unwrap_or(v.atom_slots[0]);
                    BoolAst::Lit {
                        positive: !cur[i],
                        is_next: false,
                        atom_idx: i,
                    }
                })
                .collect(),
        ));
    }
    Err(format!(
        "refine: DeadlockFree CEGAR exceeded --max-states={limit}; no verdict"
    ))
}

fn mark_atoms(expr: &BoolAst, active: &mut [bool]) {
    match expr {
        BoolAst::Lit { atom_idx, .. } => active[*atom_idx] = true,
        BoolAst::Not(e) => mark_atoms(e, active),
        BoolAst::Imp(a, b) | BoolAst::Iff { lhs: a, rhs: b, .. } => {
            mark_atoms(a, active);
            mark_atoms(b, active)
        }
        BoolAst::And(es) | BoolAst::Or(es) => {
            for e in es {
                mark_atoms(e, active)
            }
        }
        _ => {}
    }
}
// Only a single-variable conjunct that permits every unchanged value can
// be dropped. DRuleStep has already established preservation of all rules.
fn mark_effect(d: &Spec, e: &BoolAst, active: &mut [bool]) -> Result<(), String> {
    if let BoolAst::And(items) = e {
        for a in items {
            mark_effect(d, a, active)?
        }
        return Ok(());
    }
    let mut used = vec![false; d.num_atoms];
    mark_atoms(e, &mut used);
    let mut vars = d
        .decls
        .iter()
        .filter(|v| v.atom_slots.iter().any(|&i| used[i]));
    if let (Some(v), None) = (vars.next(), vars.next()) {
        let mut bits = vec![false; d.num_atoms];
        let mut frame = true;
        for k in 0..v.values.len().max(2) {
            for (j, &idx) in v.atom_slots.iter().enumerate() {
                bits[idx] = j == k
            }
            frame &= eval_ast(e, &bits, Some(&bits), None)?;
        }
        if frame {
            return Ok(());
        }
    }
    for (x, b) in active.iter_mut().zip(used) {
        *x |= b
    }
    Ok(())
}

fn pullback(e: &BoolAst, preds: &[BoolAst]) -> Result<BoolAst, String> {
    use BoolAst::*;
    let rec = |x: &BoolAst| pullback(x, preds);
    Ok(match e {
        Const(_) => e.clone(),
        Lit {
            atom_idx,
            positive,
            is_next: false,
        } => {
            let base = preds[*atom_idx].clone();
            if *positive {
                base
            } else {
                Not(Box::new(base))
            }
        }
        Lit { .. } | ActionTaken { .. } => {
            return Err("refine --check-liveness: expected a state predicate".into())
        }
        Not(a) => Not(Box::new(rec(a)?)),
        And(es) => And(es.iter().map(rec).collect::<Result<_, _>>()?),
        Or(es) => Or(es.iter().map(rec).collect::<Result<_, _>>()?),
        Imp(a, b) => Imp(Box::new(rec(a)?), Box::new(rec(b)?)),
        Iff { lhs, rhs, negated } => Iff {
            lhs: Box::new(rec(lhs)?),
            rhs: Box::new(rec(rhs)?),
            negated: *negated,
        },
    })
}

fn lasso(
    r: &RefineRequest,
    m: &Mapping,
    trace: &[Vec<Val>],
    back: usize,
) -> Result<String, String> {
    let d = &r.design;
    let fail = "refine: internal error: Liveness lasso did not replay";
    if trace.len() < 2 || back >= trace.len() - 1 || trace.last() != trace.get(back) {
        return Err(fail.into());
    }
    let mut states = vec![];
    let mut images = vec![];
    let mut lines = vec![
        "REFINEMENT VIOLATION: Liveness".into(),
        format!("  Lasso trace (loop back to step {back}):"),
    ];
    for (i, s) in trace.iter().enumerate() {
        let cur = atoms(d, s)?;
        if !holds(&d.rules, &cur, None)? || (i == 0 && !holds(&d.inits, &cur, None)?) {
            return Err(fail.into());
        }
        let img = m.evaluate(r, s, &cur)?;
        if !img.valid {
            return Err(fail.into());
        }
        lines.push(format!(
            "  step {i}: s = {} | map(s) = {}",
            show(d, s, m.dd.as_ref()),
            img.text
        ));
        states.push(cur);
        images.push(img.bits);
    }
    for edge in states.windows(2) {
        if !step(d, &edge[0], &edge[1], None)? {
            return Err(fail.into());
        }
    }
    let occurs = |e: &BoolAst| -> Result<bool, String> {
        for edge in states[back..].windows(2) {
            let (a, b) = (&edge[0], &edge[1]);
            if d.actions.is_empty() && eval_ast(e, a, Some(b), None)? {
                return Ok(true);
            }
            for act in &d.actions {
                if step(d, a, b, Some(&act.name))? && eval_ast(e, a, Some(b), Some(&act.name))? {
                    return Ok(true);
                }
            }
        }
        Ok(false)
    };
    for j in &d.justices {
        if !occurs(j)? {
            return Err(fail.into());
        }
    }
    for (en, tk) in &d.compassions {
        if occurs(en)? && !occurs(tk)? {
            return Err(fail.into());
        }
    }
    let absent = |goal: &BoolAst, from: usize| -> Result<bool, String> {
        for img in &images[from..] {
            if eval_ast(goal, img, None, None)? {
                return Ok(false);
            }
        }
        Ok(true)
    };
    for goal in &r.req.eventuallies {
        if absent(goal, 0)? {
            return Ok(lines.join("\n"));
        }
    }
    for (trig, goal) in &r.req.always_eventuallies {
        for i in 0..images.len() - 1 {
            if eval_ast(trig, &images[i], None, None)? && absent(goal, i.min(back))? {
                return Ok(lines.join("\n"));
            }
        }
    }
    Err(fail.into())
}

fn liveness(
    cfg: &SolverConfig,
    r: &RefineRequest,
    m: &Mapping,
    max: Option<usize>,
) -> Result<Option<String>, String> {
    let mut spec = r.design.clone();
    spec.mode = Mode::LtlComplete;
    spec.forbids.clear();
    let pull = |e: &BoolAst| pullback(e, &r.mapping_predicates);
    spec.eventuallies = r
        .req
        .eventuallies
        .iter()
        .map(pull)
        .collect::<Result<_, _>>()?;
    spec.always_eventuallies = r
        .req
        .always_eventuallies
        .iter()
        .map(|(a, b)| Ok((pull(a)?, pull(b)?)))
        .collect::<Result<_, String>>()?;
    let start = spec.steps.max(1).max(r.req.steps);
    let end = max.unwrap_or(start.max(16));
    for k in start.min(end)..=end {
        spec.steps = k;
        let res = verify_spec(cfg, &spec).map_err(|e| e.message().to_string())?;
        match res.status {
            "VERIFIED" => return Ok(None),
            "VIOLATION" => {
                return lasso(
                    r,
                    m,
                    res.trace.as_deref().ok_or("missing trace")?,
                    res.loop_start.ok_or("missing loop start")?,
                )
                .map(Some)
            }
            "REJECTED" => {
                return Err(format!(
                    "refine: Liveness: no certified verdict (REJECTED): {}",
                    res.detail
                ))
            }
            "INCONCLUSIVE" if k < end => continue,
            "VACUOUS" if res.phase == "fair_run" && k < end => continue,
            _ => {
                return Err(format!(
                    "refine: Liveness: {} at steps={k} ({}): {}",
                    res.status, res.phase, res.detail
                ))
            }
        }
    }
    Err("refine: liveness budget exhausted".into())
}

use super::decl_expr::{display_name, to_xry_expr_opt};
use xiryu_decl_ir::{DeclarativeSchema, DeclarativeSpec, VarValues};

struct Domain {
    schema: Option<DeclarativeSchema>,
    decl: DeclarativeSpec,
    verified_domain: Option<String>,
    tier1_origins: Vec<String>,
}
fn schema(name: &str) -> Result<DeclarativeSchema, CliErr> {
    xiryu_decl_ir::schema::load_declarative_schema_from_source(
        &resolve_schema_source_arg(name),
        domains_dir_if_present().as_deref(),
        templates_dir_if_present().as_deref(),
    )
    .map_err(|e| {
        CliErr::msg(format!(
            "refine supports declarative .toml DSFLs: {}",
            e.message
        ))
    })
}
#[derive(Debug)]
enum RefineErr {
    Cli(CliErr),
    Rejected(String),
}

impl From<CliErr> for RefineErr {
    fn from(e: CliErr) -> Self {
        Self::Cli(e)
    }
}

const TIER1_REFINE_TV_SCOPE: crate::tv::TvScope = crate::tv::TvScope::IncludeTransitions;

fn map_plugin_refine_err(err: crate::frontend_plugin_spec::FrontendPluginError) -> RefineErr {
    match err {
        crate::frontend_plugin_spec::FrontendPluginError::KernelRejected {
            domain,
            source_name,
            detail,
        } => RefineErr::Rejected(format!(
            "xiryu-kernel rejected 1-step translation validation proof on {} (plugin domain '{domain}'): {}",
            tools::printable_str(&source_name),
            tools::one_line(&detail)
        )),
        other => RefineErr::Cli(CliErr::msg(other.to_string())),
    }
}

fn map_verified_domain_refine_err(
    err: crate::verified_domain_spec::VerifiedDomainError,
) -> RefineErr {
    match err {
        crate::verified_domain_spec::VerifiedDomainError::KernelRejected {
            domain,
            source_name,
            detail,
        } => RefineErr::Rejected(format!(
            "xiryu-kernel rejected 1-step translation validation proof on {} (native domain '{domain}'): {}",
            tools::printable_str(&source_name),
            tools::one_line(&detail)
        )),
        other => RefineErr::Cli(CliErr::msg(other.to_string())),
    }
}

fn map_tv_refine_err(tv: &crate::tv::TvOutput, source: &str, domain: &str) -> Option<RefineErr> {
    let why = tv.failure(source, domain)?;
    if tv.has_rejected() {
        let safe_path = tools::printable_str(source);
        let safe_reason = tools::one_line(&tv.reason);
        Some(RefineErr::Rejected(format!(
            "xiryu-kernel rejected 1-step translation validation proof on {safe_path} (declarative domain '{domain}'): {safe_reason}"
        )))
    } else {
        Some(RefineErr::Cli(CliErr::msg(why)))
    }
}

fn input(
    cfg: &SolverConfig,
    path: &Path,
    name: Option<&str>,
    registry: &crate::verified_domain_impl::DefaultVerifiedDomainRegistry,
) -> Result<(Spec, Option<Domain>), RefineErr> {
    if let Some(dom) = crate::verified_domain_registry::resolve_verified_domain(
        registry,
        name,
        Some(path),
    ) {
        let text = read_utf8_file(path)?;
        let (_, src) = refine_source(path);
        let src_name = src.unwrap_or_else(|| path.display().to_string());
        let model = crate::verified_domain_registry::load_verified_domain_model(
            registry,
            crate::verified_domain_spec::VerifiedDomainCommand::Refine,
            dom.name(),
            &text,
            &src_name,
            cfg,
        )
        .map_err(map_verified_domain_refine_err)?;
        return Ok((
            model.spec,
            Some(Domain {
                schema: None,
                decl: model.bundle.decl,
                verified_domain: Some(model.domain_name),
                tier1_origins: Vec::new(),
            }),
        ));
    }
    let Some(name) = name else {
        return Ok((parse_xry_file_as(path, refine_source(path))?, None));
    };
    let schema = schema(name)?;
    let text = read_utf8_file(path)?;
    let (spec, decl, _, tv) =
        parse_and_validate_tv_text(cfg, path, &text, &schema, crate::tv::TvScope::DeclaredHorizon)?;
    if let Some(why) = tv.failure(&path.display().to_string(), &schema.name) {
        return Err(CliErr::msg(why).into());
    }
    let (base, _) = include_base_for_path(path);
    let (_, source) = refine_source(path);
    let tier1_origins = tools::extract_dsl_frontend_origins(
        &text,
        &schema,
        base.as_deref(),
        source.as_deref(),
    )?;
    Ok((
        spec,
        Some(Domain {
            schema: Some(schema),
            decl,
            verified_domain: None,
            tier1_origins,
        }),
    ))
}

fn parse_and_validate_tv_text(
    cfg: &SolverConfig,
    path: &Path,
    text: &str,
    schema: &DeclarativeSchema,
    scope: crate::tv::TvScope,
) -> Result<(Spec, DeclarativeSpec, crate::tv::BSemantics, crate::tv::TvOutput), CliErr> {
    use xiryu_decl_ir::parser::{parse_declarative_spec, ParseOptions};
    let (base, _) = include_base_for_path(path);
    let (_, source) = refine_source(path);
    let opts = ParseOptions {
        base_dir: base.as_deref(),
        source_name: source.as_deref(),
        needs_steps: scope == crate::tv::TvScope::IncludeTransitions,
        ..Default::default()
    };
    let decl = parse_declarative_spec(schema, text, &opts)
        .map_err(|e| CliErr::spec(e.message))?;
    let xry = xiryu_decl_xry::emit_xry_checked(&decl).map_err(|e| CliErr::spec(e.message))?;
    let spec = crate::xry_parser::parse_xry_spec(&xry).map_err(CliErr::spec)?;
    let sem = xiryu_decl_semantics::build_semantics(&decl).map_err(|e| CliErr::spec(e.message))?;
    let (sem, _) = crate::decl::sem_object_to_tv(&sem).map_err(CliErr::msg)?;
    let tv = crate::tv::validate_translation_for(cfg, &sem, &spec, scope)
        .map_err(|e| CliErr::msg(e.message()))?;
    Ok((spec, decl, sem, tv))
}

fn parse_and_validate_tv(
    cfg: &SolverConfig,
    path: &Path,
    schema: &DeclarativeSchema,
    scope: crate::tv::TvScope,
) -> Result<(Spec, DeclarativeSpec, crate::tv::BSemantics, crate::tv::TvOutput), CliErr> {
    let text = read_utf8_file(path)?;
    parse_and_validate_tv_text(cfg, path, &text, schema, scope)
}

pub(super) fn validated(
    cfg: &SolverConfig,
    path: &Path,
    schema: &DeclarativeSchema,
    scope: crate::tv::TvScope,
) -> Result<(Spec, DeclarativeSpec, crate::tv::BSemantics), CliErr> {
    let (spec, decl, sem, tv) = parse_and_validate_tv(cfg, path, schema, scope)?;
    if let Some(why) = tv.failure(&path.display().to_string(), &schema.name) {
        return Err(CliErr::msg(why));
    }
    Ok((spec, decl, sem))
}

fn validated_for_refine(
    cfg: &SolverConfig,
    path: &Path,
    schema: &DeclarativeSchema,
    scope: crate::tv::TvScope,
) -> Result<(Spec, DeclarativeSpec, crate::tv::BSemantics), RefineErr> {
    let (spec, decl, sem, tv) = parse_and_validate_tv(cfg, path, schema, scope)?;
    if let Some(err) = map_tv_refine_err(&tv, &path.display().to_string(), &schema.name) {
        return Err(err);
    }
    Ok((spec, decl, sem))
}
fn expr(dom: Option<&Domain>, raw: &str, int: bool) -> Result<String, String> {
    match dom {
        Some(d) => {
            if d.verified_domain.is_some() {
                let trimmed = crate::py_text::py_strip(raw);
                if let Some(v) = d
                    .decl
                    .effective_decls()
                    .into_iter()
                    .find(|v| display_name(v) == trimmed || v.xry_name == trimmed)
                {
                    return Ok(v.xry_name);
                }
            }
            to_xry_expr_opt(&d.decl, d.schema.as_ref(), raw, int)
        }
        None => Ok(raw.to_owned()),
    }
}
/// The name of a variable of `spec` as shown: its display name in a declarative spec, else its
/// public name (`m[key]` for a map cell).
fn label(spec: &Spec, dom: Option<&Domain>, name: &str) -> String {
    dom.and_then(|d| d.decl.find_decl_by_xry_name(name))
        .map(|v| display_name(&v))
        .unwrap_or_else(|| spec.public_name(name).into())
}
/// An internal map-cell / action-instance name (`@0.1`) written in a refine input is a spec error
/// (`refine._reject_internal_names`); inputs name map cells `m[key]`.
fn reject_internal_names(
    text: &str,
    place: &str,
    err: &dyn Fn(&str) -> String,
) -> Result<(), String> {
    match find_internal_name(text) {
        Some(m) => Err(err(&format!(
            "'{m}' is an internal name and cannot be written in {place}; write a map cell as `m[key]`"
        ))),
        None => Ok(()),
    }
}
fn enum_name(dom: Option<&Domain>, name: &str, value: &str, to_xry: bool) -> String {
    if let Some(v) = dom.and_then(|d| d.decl.find_decl_by_xry_name(name)) {
        if let (VarValues::Strings(d), VarValues::Strings(x)) = (&v.values, &v.xry_values) {
            let (src, dst) = if to_xry { (d, x) } else { (x, d) };
            if let Some(i) = src.iter().position(|s| s == value) {
                return dst[i].clone();
            }
        }
    }
    value.to_owned()
}
fn render_rejected(detail: &str) -> (ExitCode, String) {
    let text = format!(
        "[xiryu] Result: REJECTED\n[xiryu] Detail: {}\n",
        tools::one_line(detail)
    );
    (ExitCode::from(4), text)
}

pub(super) fn cmd_refine_with_registry(
    args: &[String],
    registry: &crate::verified_domain_impl::DefaultVerifiedDomainRegistry,
) -> ExitCode {
    if let Some(code) = super::help_scan::gate(args, &super::help_scan::REFINE) {
        return code;
    }
    match run(args, registry) {
        Ok(Some(msg)) => {
            println!("{msg}");
            ExitCode::from(1)
        }
        Ok(None) => ExitCode::SUCCESS,
        Err(RefineErr::Rejected(detail)) => {
            let (code, text) = render_rejected(&detail);
            print!("{text}");
            code
        }
        Err(RefineErr::Cli(e)) => e.print_and_exit(),
    }
}
fn input_with_plugin(
    cfg: &SolverConfig,
    path: &Path,
    manifest: &crate::frontend_plugin_stdio::PluginManifest,
) -> Result<(Spec, Option<Domain>), RefineErr> {
    let text = read_utf8_file(path)?;
    let (_, src) = refine_source(path);
    let src_name = src.unwrap_or_else(|| path.display().to_string());
    match manifest {
        crate::frontend_plugin_stdio::PluginManifest::Tier1 { .. } => {
            let compiled = crate::frontend_plugin_stdio::compile_tier1_manifest(
                manifest, &text, &src_name,
            )
            .map_err(map_plugin_refine_err)?;
            let schema = xiryu_decl_ir::schema::load_declarative_schema_from_source(
                &compiled.schema_path.to_string_lossy(),
                None,
                None,
            )
            .map_err(|e| CliErr::msg(e.message))?;
            let (spec, decl, _) =
                validated_for_refine(cfg, &compiled.dsl_path, &schema, TIER1_REFINE_TV_SCOPE)?;
            let mut tier1_origins = vec![compiled.result.origin];
            tier1_origins.extend(tools::extract_dsl_frontend_origins(
                &compiled.result.dsl_text,
                &schema,
                None,
                Some(&compiled.dsl_path.display().to_string()),
            )?);
            tier1_origins.sort();
            tier1_origins.dedup();
            Ok((
                spec,
                Some(Domain {
                    schema: Some(schema),
                    decl,
                    verified_domain: None,
                    tier1_origins,
                }),
            ))
        }
        crate::frontend_plugin_stdio::PluginManifest::Tier2 { .. } => {
            let loaded = crate::frontend_plugin_stdio::compile_tier2_manifest(
                manifest,
                &text,
                &src_name,
                crate::tv::TvScope::IncludeTransitions,
                cfg,
            )
            .map_err(map_plugin_refine_err)?;
            let schema = crate::frontend_plugin_stdio::load_schema_from_toml(&loaded.schema_toml)
                .map_err(map_plugin_refine_err)?;
            Ok((
                loaded.spec,
                Some(Domain {
                    schema: Some(schema),
                    decl: loaded.decl,
                    verified_domain: Some(loaded.domain_name),
                    tier1_origins: Vec::new(),
                }),
            ))
        }
    }
}

fn run(
    args: &[String],
    registry: &crate::verified_domain_impl::DefaultVerifiedDomainRegistry,
) -> Result<Option<String>, RefineErr> {
    let mut files: Vec<&String> = vec![];
    let (mut domain, mut design_domain, mut req_domain) = (None, None, None);
    let mut frontend_plugin: Option<&str> = None;
    let (mut enabled, mut live) = (false, false);
    let mut terminals = vec![];
    let mut limit = 50000;
    let mut steps = None;
    let mut unknown = None;
    let mut i = 0;
    while i < args.len() {
        let (flag, val) = split_flag(&args[i]);
        match flag {
            "--check-deadlock-free" | "--check-enabledness" | "--check-liveness"
                if val.is_some() =>
            {
                return Err(CliErr::msg(format!(
                    "argument {flag}: ignored explicit argument"
                ))
                .into())
            }
            "--" if val.is_none() => {
                files.extend(&args[i + 1..]);
                break;
            }
            "--domain" | "--frontend-plugin" | "--design-domain" | "--req-domain" | "--terminal" => {
                let value = take_opt_val(args, &mut i, val, flag)?;
                if val.is_none()
                    && value.starts_with('-')
                    && value != "-"
                    && value.parse::<f64>().is_err()
                {
                    return Err(CliErr::msg(format!(
                        "argument {flag}: expected one argument"
                    ))
                    .into());
                }
                match flag {
                    "--domain" => domain = Some(value),
                    "--frontend-plugin" => frontend_plugin = Some(value),
                    "--design-domain" => design_domain = Some(value),
                    "--req-domain" => req_domain = Some(value),
                    _ => terminals.push(value),
                }
            }
            "--max-states" => limit = take_state_i64(args, &mut i, val, flag)?,
            "--liveness-steps" => steps = Some(take_state_i64(args, &mut i, val, flag)?),
            "--check-deadlock-free" | "--check-enabledness" if val.is_none() => enabled = true,
            "--check-liveness" if val.is_none() => live = true,
            _ if flag.starts_with('-') && flag != "-" => {
                unknown = Some(&args[i]);
            }
            _ => files.push(&args[i]),
        }
        i += 1;
    }
    if let Some(flag) = unknown {
        return Err(CliErr::msg(format!("unrecognized arguments: {flag}")).into());
    }
    if files.len() != 3 {
        return Err(CliErr::msg(
            "refine requires design, requirements and mapping",
        )
        .into());
    }
    if !enabled && !terminals.is_empty() {
        return Err(CliErr::msg(
            "--terminal requires --check-deadlock-free / --check-enabledness",
        )
        .into());
    }
    if limit < 1 {
        return Err(CliErr::msg("--max-states must be >= 1").into());
    }
    if steps.is_some() && !live {
        return Err(CliErr::msg("--liveness-steps requires --check-liveness").into());
    }
    if steps.is_some_and(|n| n < 1) {
        return Err(CliErr::msg("--liveness-steps must be >= 1").into());
    }
    if frontend_plugin.is_some()
        && (domain.is_some() || design_domain.is_some() || req_domain.is_some())
    {
        return Err(CliErr::msg(
            "--frontend-plugin cannot be combined with --domain / --design-domain / --req-domain",
        )
        .into());
    }
    if let Some(name) = domain {
        if crate::verified_domain_registry::resolve_verified_domain(registry, Some(name), None)
            .is_none()
        {
            schema(name)?;
        }
    }
    let cfg = SolverConfig {
        cadical: find_cadical()?,
        kernel: find_kernel("XIRYU_KERNEL", "xiryu-kernel")?,
        threads: std::thread::available_parallelism().map_or(1, |v| v.get().min(16)),
        skip_protocol_check: false,
        cancel: None,
        parent_cancel: None,
    };
    let (design, dd, req, rd) = if let Some(mp) = frontend_plugin {
        let manifest = crate::frontend_plugin_stdio::load_manifest(Path::new(mp))
            .map_err(|e| CliErr::msg(e.to_string()))?;
        let (design, dd) = input_with_plugin(&cfg, Path::new(files[0]), &manifest)?;
        let (req, rd) = input_with_plugin(&cfg, Path::new(files[1]), &manifest)?;
        (design, dd, req, rd)
    } else {
        let (design, dd) = input(&cfg, Path::new(files[0]), design_domain.or(domain), registry)?;
        let (req, rd) = input(&cfg, Path::new(files[1]), req_domain.or(domain), registry)?;
        (design, dd, req, rd)
    };
    let tier2_domain = dd
        .as_ref()
        .and_then(|d| d.verified_domain.clone())
        .or_else(|| rd.as_ref().and_then(|d| d.verified_domain.clone()));
    let mut tier1_origins: Vec<String> = Vec::new();
    if let Some(ref d) = dd {
        tier1_origins.extend(d.tier1_origins.iter().cloned());
    }
    if let Some(ref d) = rd {
        tier1_origins.extend(d.tier1_origins.iter().cloned());
    }
    tier1_origins.sort();
    tier1_origins.dedup();
    let tier1_origin = (!tier1_origins.is_empty()).then(|| tier1_origins.join(", "));
    if let (Some(ref dname), Some(ref origin)) = (&tier2_domain, &tier1_origin) {
        return Err(CliErr::msg(format!(
            "TIER CONFLICT: cannot mix native Tier 2 domain {:?} with Tier 1 external frontend origin ({})",
            dname, origin
        ))
        .into());
    }
    let terminal_parser = StateExpr::new(&design, "--terminal", None);
    let terminal = make_or(
        terminals
            .iter()
            .map(|s| {
                if crate::py_text::py_strip(s).is_empty() {
                    return Err("--terminal: empty expression".to_owned());
                }
                reject_internal_names(s, "--terminal", &|msg| format!("line 1: {msg}"))?;
                terminal_parser
                    .boolean(&expr(dd.as_ref(), s, false)?, 1)
                    .map_err(|e| publicize_text(&e, &design.public_names))
            })
            .collect::<Result<_, String>>()
            .map_err(CliErr::spec)?,
    );
    // Messages name the mapping file as Python's `str(Path(...))` does.
    let map_label = py_path_str(Path::new(files[2]));
    let (m, preds) = mapping(
        &design,
        &req,
        &map_label,
        &read_utf8_file(Path::new(files[2]))?,
        dd,
        rd,
    )
    .map_err(CliErr::spec)?;
    if live && !matches!(req.mode, Mode::Ltl | Mode::LtlComplete) {
        return Err(CliErr::spec(format!(
            "refine --check-liveness requires requirements with mode ltl or ltl_complete, not {}",
            req.mode.as_str()
        ))
        .into());
    }
    if !live && !matches!(req.mode, Mode::Bmc | Mode::Induction) {
        return Err(CliErr::spec(format!(
            "requirements must use mode bmc or induction, not {}",
            req.mode.as_str()
        ))
        .into());
    }
    let (rank_non_neg, rank_decreases) = if let Some(x) = &m.rank {
        let (a, b) = StateExpr::new(&design, "mapping", Some(&map_label))
            .rank(x)
            .map_err(CliErr::spec)?;
        (Some(a), Some(b))
    } else {
        (None, None)
    };
    let r = RefineRequest {
        design,
        req,
        mapping_predicates: preds,
        stop_on_first: true,
        allow_ltl_req: live,
        rank_non_neg,
        rank_decreases,
    };
    // Messages name design obligations (`Step(<action>)`): show them by public names.
    let public = |e: String| CliErr::msg(publicize_text(&e, &r.design.public_names));
    let out = run_refine(&cfg, &r).map_err(|e| public(e.message().to_string()))?;
    if out.vacuous {
        return Err(CliErr::msg(
            "refine: vacuous design: no legal initial state (init and rules are inconsistent)",
        )
        .into());
    }
    if let Some(s) = out.init_state {
        let cur = atoms(&r.design, &s).map_err(public)?;
        if !holds(&r.design.rules, &cur, None).map_err(public)?
            || !holds(&r.design.inits, &cur, None).map_err(public)?
        {
            return Err(CliErr::msg(
                "refine: internal error: initial state SAT model did not replay",
            )
            .into());
        }
    }
    for result in out.results {
        if let Some(trace) = result.trace {
            let msg = replay(&r, &m, &result.name, &trace).map_err(public)?;
            if let Some(ref dname) = tier2_domain {
                crate::verified_domain_registry::print_tier2_disclosure(
                    dname,
                    crate::verified_domain_spec::Tier2Assurance::NativeDomainTv,
                    "Tier 2 native domain refinement check (1-step DRAT TV)",
                    "anything not declared in the spec or mapping",
                );
            } else if let Some(ref origin) = tier1_origin {
                crate::frontend_plugin_stdio::print_tier1_disclosure(
                    origin,
                    "Tier 1 external frontend plugin refinement check",
                    "anything not declared in the spec or mapping",
                );
            }
            return Ok(Some(msg));
        }
    }
    if enabled {
        if let Some(msg) = deadlock(&cfg, &r, &m, &terminal, limit as usize).map_err(public)? {
            if let Some(ref dname) = tier2_domain {
                crate::verified_domain_registry::print_tier2_disclosure(
                    dname,
                    crate::verified_domain_spec::Tier2Assurance::NativeDomainTv,
                    "Tier 2 native domain refinement check (1-step DRAT TV)",
                    "anything not declared in the spec or mapping",
                );
            } else if let Some(ref origin) = tier1_origin {
                crate::frontend_plugin_stdio::print_tier1_disclosure(
                    origin,
                    "Tier 1 external frontend plugin refinement check",
                    "anything not declared in the spec or mapping",
                );
            }
            return Ok(Some(msg));
        }
    }
    if live {
        if let Some(msg) = liveness(&cfg, &r, &m, steps.map(|n| n as usize)).map_err(public)? {
            if let Some(ref dname) = tier2_domain {
                crate::verified_domain_registry::print_tier2_disclosure(
                    dname,
                    crate::verified_domain_spec::Tier2Assurance::NativeDomainTv,
                    "Tier 2 native domain refinement check (1-step DRAT TV)",
                    "anything not declared in the spec or mapping",
                );
            } else if let Some(ref origin) = tier1_origin {
                crate::frontend_plugin_stdio::print_tier1_disclosure(
                    origin,
                    "Tier 1 external frontend plugin refinement check",
                    "anything not declared in the spec or mapping",
                );
            }
            return Ok(Some(msg));
        }
    }
    println!("REFINES");
    if let Some(ref dname) = tier2_domain {
        crate::verified_domain_registry::print_tier2_disclosure(
            dname,
            crate::verified_domain_spec::Tier2Assurance::NativeDomainTv,
            "Tier 2 native domain refinement check (1-step DRAT TV)",
            "anything not declared in the spec or mapping",
        );
    } else if let Some(ref origin) = tier1_origin {
        crate::frontend_plugin_stdio::print_tier1_disclosure(
            origin,
            "Tier 1 external frontend plugin refinement check",
            "anything not declared in the spec or mapping",
        );
    }
    Ok(None)
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::xry_parser::parse_xry_spec;

    // `replay` is the guard that turns a SAT model into a printed counterexample only if the concrete states really
    // violate the named obligation (the Python `refine._replay` test was deleted in Issue #137 P2b).
    const DESIGN: &str = "mode bmc\nsteps 1\nvar x\ninit not x\naction go: not x => next.x\nforbid false\n";
    const REQ: &str = "mode bmc\nsteps 1\nvar y\ninit not y\naction up: not y => next.y\nforbid false\n";

    fn request(map: &str) -> (RefineRequest, Mapping) {
        let design = parse_xry_spec(DESIGN).unwrap();
        let req = parse_xry_spec(REQ).unwrap();
        let (m, preds) = mapping(&design, &req, "map.txt", map, None, None).unwrap();
        let r = RefineRequest {
            design,
            req,
            mapping_predicates: preds,
            stop_on_first: true,
            allow_ltl_req: false,
            rank_non_neg: None,
            rank_decreases: None,
        };
        (r, m)
    }

    fn st(x: bool) -> Vec<Val> {
        vec![Val::Bool(x)]
    }

    #[test]
    fn replay_prints_only_a_violation_that_replays() {
        // `y := not x`: the design's initial state (x = false) maps to y = true, which the requirements' init
        // forbids; `go` (false -> true) maps to y: true -> false, which no requirements action allows.
        let (r, m) = request("y := not x\n");
        let init = replay(&r, &m, "Init", &[st(false)]).unwrap();
        assert!(init.starts_with("REFINEMENT VIOLATION: Init\n  s = "), "{init}");
        let step = replay(&r, &m, "Step(go)", &[st(false), st(true)]).unwrap();
        assert!(step.starts_with("REFINEMENT VIOLATION: Step(go)\n"), "{step}");

        let no_replay = |name: &str| format!("refine: internal error: SAT model did not replay as a violation of {name}");
        // Not an initial state of the design.
        assert_eq!(replay(&r, &m, "Init", &[st(true)]), Err(no_replay("Init")));
        // The design cannot take `go` from x = true.
        assert_eq!(replay(&r, &m, "Step(go)", &[st(true), st(false)]), Err(no_replay("Step(go)")));
        // Wrong trace length for the obligation.
        assert_eq!(replay(&r, &m, "Init", &[st(false), st(true)]), Err(no_replay("Init")));
        assert_eq!(replay(&r, &m, "Step(go)", &[st(false)]), Err(no_replay("Step(go)")));
        // An obligation name it does not know.
        assert_eq!(replay(&r, &m, "Bogus", &[st(false)]), Err(no_replay("Bogus")));

        // `y := x` refines: the same models are no violation, so nothing may be printed.
        let (r, m) = request("y := x\n");
        assert_eq!(replay(&r, &m, "Init", &[st(false)]), Err(no_replay("Init")));
        assert_eq!(replay(&r, &m, "Step(go)", &[st(false), st(true)]), Err(no_replay("Step(go)")));
    }

    #[test]
    fn plugin_and_verified_domain_kernel_rejected_map_to_refine_err_rejected() {
        use crate::frontend_plugin_spec::FrontendPluginError;
        use crate::verified_domain_spec::VerifiedDomainError;

        let p_rej = map_plugin_refine_err(FrontendPluginError::KernelRejected {
            domain: "plug_d".into(),
            source_name: "design.dsl".into(),
            detail: "bad proof".into(),
        });
        match p_rej {
            RefineErr::Rejected(detail) => {
                assert!(detail.contains("bad proof"), "{detail}");
                assert!(detail.contains("design.dsl"), "{detail}");
                let (code, text) = render_rejected(&detail);
                assert_eq!(code, ExitCode::from(4));
                assert!(text.contains("[xiryu] Result: REJECTED\n"), "{text}");
                assert!(text.contains(&format!("[xiryu] Detail: {detail}\n")), "{text}");
            }
            RefineErr::Cli(e) => panic!("expected RefineErr::Rejected, got CliErr: {}", e.line()),
        }

        let p_other = map_plugin_refine_err(FrontendPluginError::Solver {
            domain: "plug_d".into(),
            detail: "solver failed".into(),
        });
        assert!(matches!(p_other, RefineErr::Cli(_)));

        let v_rej = map_verified_domain_refine_err(VerifiedDomainError::KernelRejected {
            domain: "nat_d".into(),
            source_name: "req.dsl".into(),
            detail: "kernel rejected drat".into(),
        });
        match v_rej {
            RefineErr::Rejected(detail) => {
                assert!(detail.contains("kernel rejected drat"), "{detail}");
                assert!(detail.contains("req.dsl"), "{detail}");
                let (code, text) = render_rejected(&detail);
                assert_eq!(code, ExitCode::from(4));
                assert!(text.contains("[xiryu] Result: REJECTED\n"), "{text}");
                assert!(text.contains(&format!("[xiryu] Detail: {detail}\n")), "{text}");
            }
            RefineErr::Cli(e) => panic!("expected RefineErr::Rejected, got CliErr: {}", e.line()),
        }

        let v_other = map_verified_domain_refine_err(VerifiedDomainError::DomainMismatch {
            domain: "nat_d".into(),
            source_name: "req.dsl".into(),
            detail: "mismatch".into(),
        });
        assert!(matches!(v_other, RefineErr::Cli(_)));
    }

    #[test]
    fn tier1_refine_uses_include_transitions_tv_scope_for_zero_horizon_bmc() {
        assert!(TIER1_REFINE_TV_SCOPE == crate::tv::TvScope::IncludeTransitions);
        let Ok(cadical) = find_cadical() else {
            eprintln!("requires CaDiCaL");
            return;
        };
        let Ok(kernel) = find_kernel("XIRYU_KERNEL", "xiryu-kernel") else {
            eprintln!("requires xiryu-kernel");
            return;
        };
        let cfg = SolverConfig {
            cadical,
            kernel,
            threads: 1,
            skip_protocol_check: false,
            cancel: None,
            parent_cancel: None,
        };
        let dir = std::env::temp_dir().join(format!(
            "xiryu-r16-refine-t1-scope-{}",
            std::process::id()
        ));
        let _ = std::fs::remove_dir_all(&dir);
        std::fs::create_dir_all(&dir).unwrap();
        let dsl_path = dir.join("spec.dsl");
        let dsl_text = "mode bmc\nsteps 0\nvar x\ninit not x\ntrans next.x\nforbid false\n";
        std::fs::write(&dsl_path, dsl_text).unwrap();
        let schema = xiryu_decl_ir::schema::load_declarative_schema_from_source(
            "protocol",
            domains_dir_if_present().as_deref(),
            templates_dir_if_present().as_deref(),
        )
        .unwrap();

        // With DeclaredHorizon, mode bmc / steps 0 skips transition-dependent parsing.
        let declared =
            validated_for_refine(&cfg, &dsl_path, &schema, crate::tv::TvScope::DeclaredHorizon);
        if let Err(ref e) = declared {
            panic!("expected DeclaredHorizon to accept transition without action at steps 0, got: {e:?}");
        }

        // With TIER1_REFINE_TV_SCOPE (IncludeTransitions), transition-dependent parsing runs and rejects it.
        let tier1 = validated_for_refine(&cfg, &dsl_path, &schema, TIER1_REFINE_TV_SCOPE);
        assert!(
            tier1.is_err(),
            "expected TIER1_REFINE_TV_SCOPE to enforce transition-dependent parsing at steps 0"
        );

        let _ = std::fs::remove_dir_all(&dir);
    }

    #[cfg(unix)]
    #[test]
    fn declarative_validated_preserves_exit_2_while_tier1_preserves_rejected_exit_4() {
        use std::os::unix::fs::PermissionsExt;

        let Ok(cadical) = find_cadical() else {
            eprintln!("requires CaDiCaL");
            return;
        };
        let dir = std::env::temp_dir().join(format!(
            "xiryu-r16-refine-tv-contract-{}",
            std::process::id()
        ));
        let _ = std::fs::remove_dir_all(&dir);
        std::fs::create_dir_all(&dir).unwrap();

        let kernel_path = dir.join("refusing-kernel.sh");
        std::fs::write(&kernel_path, "#!/bin/sh\necho 'bad cert' >&2\nexit 1\n").unwrap();
        let mut perms = std::fs::metadata(&kernel_path).unwrap().permissions();
        perms.set_mode(0o755);
        std::fs::set_permissions(&kernel_path, perms).unwrap();

        let dsl_path = dir.join("spec.dsl");
        std::fs::write(
            &dsl_path,
            "mode bmc\nsteps 1\nvar x\ninit not x\naction go: not x => next.x\nforbid false\n",
        )
        .unwrap();
        let schema = xiryu_decl_ir::schema::load_declarative_schema_from_source(
            "protocol",
            domains_dir_if_present().as_deref(),
            templates_dir_if_present().as_deref(),
        )
        .unwrap();
        let cfg = SolverConfig {
            cadical,
            kernel: kernel_path,
            threads: 1,
            skip_protocol_check: true,
            cancel: None,
            parent_cancel: None,
        };

        // Existing declarative `--domain` path (`ambiguity` and `refine`) must stay exit 2
        // with "translation validation did not complete".
        let decl_err = validated(&cfg, &dsl_path, &schema, crate::tv::TvScope::DeclaredHorizon)
            .expect_err("refusing kernel must fail validated()");
        let line = decl_err.line();
        assert!(
            line.contains("translation validation did not complete"),
            "{line}"
        );
        assert!(!line.contains("MISMATCH"), "{line}");
        assert!(!line.contains("REJECTED"), "{line}");

        // Tier 1 plugin refine path preserves TV rejection as RefineErr::Rejected -> exit 4.
        let t1_err = validated_for_refine(&cfg, &dsl_path, &schema, TIER1_REFINE_TV_SCOPE)
            .expect_err("refusing kernel must fail validated_for_refine()");
        match t1_err {
            RefineErr::Rejected(detail) => {
                let (code, text) = render_rejected(&detail);
                assert_eq!(code, ExitCode::from(4));
                assert!(text.contains("[xiryu] Result: REJECTED\n"), "{text}");
            }
            RefineErr::Cli(e) => {
                panic!("expected RefineErr::Rejected, got CliErr: {}", e.line())
            }
        }

        let _ = std::fs::remove_dir_all(&dir);
    }
}
