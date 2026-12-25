//! Runtime trace conformance checker for `.xry` specs (`xiryu trace check`): a port of
//! `xiryu-forge/trace_check.py` (Issue #137 P4b). The report, its key order, every message and the
//! order in which problems are found are the Python checker's.
//!
//! A trace is a JSON / JSON-lines document or the counterexample text `xiryu check` prints. Each
//! step is checked in order (`assume`, `init`, the action's guard and effect or the `trans`
//! relation); a lasso (`loop_start`) must close and admit a fair choice of actions; then the
//! properties are judged on the trace. Exit codes: 0 CONFORMS, 1 PROPERTY_VIOLATED (both flipped by
//! `--expect-violation`), 5 INVALID_TRACE; an error is exit 2 with no report.

use std::collections::{BTreeSet, HashMap, HashSet};
use std::path::Path;

use xiryu_decl_ir::expr::{resolve_includes_bounded, INCLUDE_DEPTH_EXCEEDED};
use xiryu_decl_ir::DeclErrorKind;
use xiryu_decl_ir::SourceLine;

use crate::annotations::{read_xry_annotations, AnnotationError, SpecAnnotations};
use crate::cnf::{eval_ast, find_internal_name, publicize_text, BoolAst, DeclKind, Spec};
use crate::meta_common::printable;
use crate::py_text::py_strip;
use crate::trace_input::{
    is_ltl, msg, parse_cex_trace, parse_json_trace, parse_jsonl_trace, to_internal, validate_states_and_actions,
    ParsedTrace, State, TraceFault as E, ViewDecl, R,
};
use crate::trace_json::{encode_text, jrepr, Out};
use crate::xry_parser::{parse_xry_resolved, XryLine};

pub const SCHEMA_VERSION: &str = "xiryu-trace-check/v1";

/// Python's `RecursionError` in `trace check`, which `run_fail_closed` reports as a resource limit.
const RECURSION_LIMIT: &str = "trace check: resource limit (RecursionError); no verdict";

/// How deep the spec's `include`s may nest for `trace check`: xiryu-forge/delegate.py (9a4743a) resolved a file 983 levels
/// deep but raised `RecursionError` when that file included any file not yet included (measured; its
/// default recursion limit is 1000). The annotation reader stops earlier, at 980 (`MAX_INCLUDE_DEPTH`).
const MAX_SPEC_INCLUDE_DEPTH: usize = 983;
pub const FIREABLE_MAX_TICKS: i64 = 50_000;
pub const FAIRNESS_MAX_NODES: usize = 50_000;

const REASON_ASSUME_VIOLATED: &str = "ASSUME_VIOLATED";
const REASON_INIT_VIOLATED: &str = "INIT_VIOLATED";
const REASON_GUARD_FALSE: &str = "GUARD_FALSE";
const REASON_DEADLOCKED_ACTION: &str = "DEADLOCKED_ACTION";
const REASON_EFFECT_MISMATCH: &str = "EFFECT_MISMATCH";
const REASON_NO_ENABLED_ACTION: &str = "NO_ENABLED_ACTION";
const REASON_DEADLOCKED_STATE: &str = "DEADLOCKED_STATE";
const REASON_NO_MATCHING_TRANSITION: &str = "NO_MATCHING_TRANSITION";
const REASON_LASSO_NOT_CLOSED: &str = "LASSO_NOT_CLOSED";
const REASON_UNFAIR_LASSO: &str = "UNFAIR_LASSO";

/// How TRACE is written.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Fmt {
    Json,
    Jsonl,
    Cex,
}

/// Why no report was made: the CLI line it becomes (exit 2).
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum TraceError {
    /// `[xiryu] SPEC ERROR: ...`
    Spec(String),
    /// `[xiryu] ANNOTATION ERROR: ...`
    Annotation(AnnotationError),
    /// `[xiryu] ERROR: ...`
    Error(String),
}

/// An error in names that users know.
impl From<E> for TraceError {
    fn from(e: E) -> Self {
        match e {
            // Python's reader recursed once per `include` level and failed with `RecursionError` past the
            // limit, which `run_fail_closed` reports as a resource limit (exit 2, no verdict).
            E::Annotation(a) if a.recursion_limit => TraceError::Error(RECURSION_LIMIT.into()),
            E::Annotation(a) => TraceError::Annotation(a),
            E::InternalName(m) | E::Fail(m) | E::Msg(m) => TraceError::Error(m),
        }
    }
}


fn index_error() -> E {
    E::Fail("trace check: internal error (IndexError): list index out of range; no verdict".to_owned())
}

// ------------------------------------------------------------------ properties

/// One `forbid` / `invariant` / `eventually` / `always_eventually` line of the resolved spec, in
/// `Spec` order (`_extract_xry_properties`).
pub(crate) struct PropMeta {
    pub file: Option<String>,
    /// `None` for a property that the spec does not write (a default of its domain).
    pub line: Option<usize>,
    pub positional_id: String,
    pub kind: &'static str,
    pub index: usize,
    pub body: String,
    pub is_inv: bool,
}

fn extract_xry_properties(lines: &[SourceLine]) -> Vec<PropMeta> {
    let mut forbids = Vec::new();
    let mut evs = Vec::new();
    let mut aes = Vec::new();
    for (idx, sl) in lines.iter().enumerate() {
        let raw = sl.text.as_str();
        let code = raw.find('#').map_or(raw, |h| &raw[..h]);
        let stripped = py_strip(code);
        let take = |kw: &str| stripped.strip_prefix(kw).map(|b| py_strip(b).to_owned());
        if let Some(b) = take("forbid ") {
            forbids.push((idx, b, false));
        } else if let Some(b) = take("invariant ") {
            forbids.push((idx, b, true));
        } else if let Some(b) = take("eventually ") {
            evs.push((idx, b));
        } else if let Some(b) = take("always_eventually ") {
            aes.push((idx, b));
        }
    }
    let mut out = Vec::new();
    let at = |idx: usize| (lines[idx].file.clone(), Some(lines[idx].line_no));
    for (i, (idx, body, is_inv)) in forbids.into_iter().enumerate() {
        let (file, line) = at(idx);
        out.push(PropMeta { file, line, positional_id: format!("F{}", i + 1), kind: "forbid", index: i, body, is_inv });
    }
    for (i, (idx, body)) in evs.into_iter().enumerate() {
        let (file, line) = at(idx);
        out.push(PropMeta {
            file,
            line,
            positional_id: format!("E{}", i + 1),
            kind: "eventually",
            index: i,
            body,
            is_inv: false,
        });
    }
    for (i, (idx, body)) in aes.into_iter().enumerate() {
        let (file, line) = at(idx);
        out.push(PropMeta {
            file,
            line,
            positional_id: format!("AE{}", i + 1),
            kind: "always_eventually",
            index: i,
            body,
            is_inv: false,
        });
    }
    out
}

fn prop_json_item(
    p: &PropMeta,
    witness_trigger_step: Option<usize>,
    ann: &SpecAnnotations,
) -> Out {
    let a = ann.by_property.get(&(p.kind.to_owned(), p.index));
    let list = |v: Option<&Vec<String>>| Out::List(v.map_or_else(Vec::new, |x| x.iter().map(|s| Out::Str(s.clone())).collect()));
    Out::Obj(vec![
        ("positional_id", Out::Str(p.positional_id.clone())),
        ("id", Out::opt_str(a.and_then(|a| a.id.as_deref()))),
        ("kind", Out::Str(if p.is_inv { "invariant" } else { p.kind }.to_owned())),
        ("index", Out::Int(p.index as i64)),
        ("expr", Out::Str(p.body.clone())),
        ("doc_label", Out::opt_str(a.and_then(|a| a.doc_label.as_deref()))),
        ("ref", list(a.map(|a| &a.refs))),
        ("src", list(a.map(|a| &a.src))),
        ("file", Out::opt_str(p.file.as_deref())),
        ("line", Out::opt_int(p.line)),
        ("witness_trigger_step", Out::opt_int(witness_trigger_step)),
    ])
}

/// Evaluation of spec formulas on concrete states (`domain_tv._eval_a`).
struct Evaluator {
    /// Per atom: (declaration, value index; None for a bool).
    atom_owner: Vec<(usize, Option<u32>)>,
}

impl Evaluator {
    fn new(spec: &Spec) -> Self {
        let mut atom_owner = vec![(0usize, None); spec.num_atoms];
        for (di, d) in spec.decls.iter().enumerate() {
            match d.kind {
                DeclKind::Bool => {
                    if let Some(&slot) = d.atom_slots.first() {
                        atom_owner[slot] = (di, None);
                    }
                }
                _ => {
                    for (vi, &slot) in d.atom_slots.iter().enumerate() {
                        atom_owner[slot] = (di, Some(vi as u32));
                    }
                }
            }
        }
        Self { atom_owner }
    }

    fn atoms(&self, s: &State) -> Vec<bool> {
        self.atom_owner
            .iter()
            .map(|&(di, tv)| match tv {
                None => s[di] == 1,
                Some(v) => s[di] == v,
            })
            .collect()
    }

    fn eval(&self, node: &BoolAst, s: &State, s2: Option<&State>, action: Option<&str>) -> R<bool> {
        let a = self.atoms(s);
        let a2 = s2.map(|x| self.atoms(x));
        eval_ast(node, &a, a2.as_deref(), action)
            .map_err(|e| E::Fail(format!("trace check: internal error (ValueError): {e}; no verdict")))
    }
}

// ------------------------------------------------------------------ direct fireable check

/// A formula with the current state substituted (`_fold_ast_list`).
#[derive(Debug, Clone)]
enum F {
    Const(bool),
    /// (positive, declaration, value index; None for a bool).
    Lit(bool, usize, Option<u32>),
    Not(Box<F>),
    And(Vec<F>),
    Or(Vec<F>),
    Imp(Box<F>, Box<F>),
    Iff(Box<F>, Box<F>, bool),
}

fn negate(f: F) -> F {
    match f {
        F::Lit(p, v, t) => F::Lit(!p, v, t),
        other => F::Not(Box::new(other)),
    }
}

fn fold(node: &BoolAst, ev: &Evaluator, s: &State, cur_is_next: bool) -> R<F> {
    Ok(match node {
        BoolAst::Const(b) => F::Const(*b),
        BoolAst::Lit { positive, is_next, atom_idx } => {
            let (di, tv) = ev.atom_owner[*atom_idx];
            if *is_next || cur_is_next {
                F::Lit(*positive, di, tv)
            } else {
                let val = match tv {
                    None => s[di] == 1,
                    Some(v) => s[di] == v,
                };
                F::Const(val == *positive)
            }
        }
        BoolAst::ActionTaken { .. } => {
            return Err(E::Fail(
                "trace check: internal error (ValueError): unexpected AST node ActionTaken in fireable check; no verdict"
                    .to_owned(),
            ))
        }
        BoolAst::Not(sub) => match fold(sub, ev, s, cur_is_next)? {
            F::Const(b) => F::Const(!b),
            F::Not(inner) => *inner,
            F::Lit(p, v, t) => F::Lit(!p, v, t),
            other => F::Not(Box::new(other)),
        },
        BoolAst::And(items) => {
            let mut kept = Vec::new();
            for ch in items {
                match fold(ch, ev, s, cur_is_next)? {
                    F::Const(false) => return Ok(F::Const(false)),
                    F::Const(true) => {}
                    F::And(inner) => kept.extend(inner),
                    other => kept.push(other),
                }
            }
            match kept.len() {
                0 => F::Const(true),
                1 => kept.pop().unwrap_or(F::Const(true)),
                _ => F::And(kept),
            }
        }
        BoolAst::Or(items) => {
            let mut kept = Vec::new();
            for ch in items {
                match fold(ch, ev, s, cur_is_next)? {
                    F::Const(true) => return Ok(F::Const(true)),
                    F::Const(false) => {}
                    F::Or(inner) => kept.extend(inner),
                    other => kept.push(other),
                }
            }
            match kept.len() {
                0 => F::Const(false),
                1 => kept.pop().unwrap_or(F::Const(false)),
                _ => F::Or(kept),
            }
        }
        BoolAst::Imp(l, r) => {
            let lh = fold(l, ev, s, cur_is_next)?;
            let rh = fold(r, ev, s, cur_is_next)?;
            match (lh, rh) {
                (F::Const(false), _) => F::Const(true),
                (F::Const(true), rh) => rh,
                (_, F::Const(true)) => F::Const(true),
                (lh, F::Const(false)) => negate(lh),
                (lh, rh) => F::Imp(Box::new(lh), Box::new(rh)),
            }
        }
        BoolAst::Iff { lhs, rhs, negated } => {
            let lh = fold(lhs, ev, s, cur_is_next)?;
            let rh = fold(rhs, ev, s, cur_is_next)?;
            match (lh, rh) {
                (F::Const(a), F::Const(b)) => F::Const((a == b) != *negated),
                (F::Const(a), rh) => {
                    if a != *negated {
                        rh
                    } else {
                        negate(rh)
                    }
                }
                (lh, F::Const(b)) => {
                    if b != *negated {
                        lh
                    } else {
                        negate(lh)
                    }
                }
                (lh, rh) => F::Iff(Box::new(lh), Box::new(rh), *negated),
            }
        }
    })
}

fn fold_roots(roots: &[(&BoolAst, bool)], ev: &Evaluator, s: &State) -> R<Vec<F>> {
    let mut conj = Vec::new();
    for (root, cin) in roots {
        match fold(root, ev, s, *cin)? {
            F::Const(false) => return Ok(vec![F::Const(false)]),
            F::Const(true) => {}
            F::And(items) => conj.extend(items),
            other => conj.push(other),
        }
    }
    Ok(conj)
}

fn collect_vars(f: &F, out: &mut BTreeSet<usize>) {
    match f {
        F::Const(_) => {}
        F::Lit(_, v, _) => {
            out.insert(*v);
        }
        F::Not(x) => collect_vars(x, out),
        F::And(xs) | F::Or(xs) => xs.iter().for_each(|x| collect_vars(x, out)),
        F::Imp(a, b) | F::Iff(a, b, _) => {
            collect_vars(a, out);
            collect_vars(b, out);
        }
    }
}

/// 3-valued evaluation (`_eval3_folded`): None when a variable it needs is unassigned.
fn eval3(f: &F, env: &[Option<u32>]) -> Option<bool> {
    match f {
        F::Const(b) => Some(*b),
        F::Lit(pos, v, tv) => env[*v].map(|x| {
            let val = match tv {
                None => x == 1,
                Some(t) => x == *t,
            };
            val == *pos
        }),
        F::Not(x) => eval3(x, env).map(|b| !b),
        F::And(xs) => {
            let mut has_none = false;
            for x in xs {
                match eval3(x, env) {
                    Some(false) => return Some(false),
                    None => has_none = true,
                    Some(true) => {}
                }
            }
            if has_none {
                None
            } else {
                Some(true)
            }
        }
        F::Or(xs) => {
            let mut has_none = false;
            for x in xs {
                match eval3(x, env) {
                    Some(true) => return Some(true),
                    None => has_none = true,
                    Some(false) => {}
                }
            }
            if has_none {
                None
            } else {
                Some(false)
            }
        }
        F::Imp(a, b) => match eval3(a, env) {
            Some(false) => Some(true),
            lh => match eval3(b, env) {
                Some(true) => Some(true),
                Some(false) if lh == Some(true) => Some(false),
                _ => None,
            },
        },
        F::Iff(a, b, neg) => {
            let lh = eval3(a, env)?;
            let rh = eval3(b, env)?;
            Some((lh == rh) != *neg)
        }
    }
}

struct Fireable<'a> {
    spec: &'a Spec,
    ev: &'a Evaluator,
    user_rules: &'a [BoolAst],
    /// Declaration indices sorted by name (Python sorts variable names).
    name_rank: Vec<usize>,
}

impl Fireable<'_> {
    /// `_order_component_vars`: BFS from the smallest conjuncts so constraints tighten at once.
    fn order_vars(&self, comp_vars: &[usize], var_sets: &[BTreeSet<usize>]) -> Vec<usize> {
        let by_name = |a: &usize, b: &usize| self.name_rank[*a].cmp(&self.name_rank[*b]);
        let in_comp: HashSet<usize> = comp_vars.iter().copied().collect();
        let mut adj: HashMap<usize, BTreeSet<usize>> = comp_vars.iter().map(|&v| (v, BTreeSet::new())).collect();
        for vs in var_sets {
            for &v in vs.iter().filter(|v| in_comp.contains(v)) {
                for &u in vs.iter().filter(|u| in_comp.contains(u) && **u != v) {
                    adj.get_mut(&v).map(|s| s.insert(u));
                }
            }
        }
        let mut by_size: Vec<&BTreeSet<usize>> = var_sets.iter().collect();
        by_size.sort_by_key(|vs| vs.len());
        let mut seeds: Vec<usize> = Vec::new();
        for vs in by_size {
            let mut vv: Vec<usize> = vs.iter().copied().filter(|v| in_comp.contains(v)).collect();
            vv.sort_by(by_name);
            seeds.extend(vv);
        }
        let mut all: Vec<usize> = comp_vars.to_vec();
        all.sort_by(by_name);
        seeds.extend(all);
        let mut ordered = Vec::new();
        let mut visited: HashSet<usize> = HashSet::new();
        for seed in seeds {
            if !visited.insert(seed) {
                continue;
            }
            let mut queue = std::collections::VecDeque::from([seed]);
            while let Some(cur) = queue.pop_front() {
                ordered.push(cur);
                let mut nbs: Vec<usize> = adj[&cur].iter().copied().collect();
                nbs.sort_by(by_name);
                for nb in nbs {
                    if visited.insert(nb) {
                        queue.push_back(nb);
                    }
                }
            }
        }
        ordered
    }

    /// `_solve_component`: iterative 3-valued backtracking.
    fn solve(&self, conjs: &[&F], order: &[usize], domains: &[Vec<u32>], ticks: &mut i64) -> R<bool> {
        let n = order.len();
        let mut env: Vec<Option<u32>> = vec![None; self.spec.decls.len()];
        if n == 0 {
            return Ok(conjs.iter().all(|c| eval3(c, &env) == Some(true)));
        }
        let mut choice = vec![0usize; n];
        let mut depth: isize = 0;
        while depth >= 0 {
            let d = depth as usize;
            if d == n {
                return Ok(true);
            }
            let vals = &domains[order[d]];
            let ci = choice[d];
            if ci >= vals.len() {
                env[order[d]] = None;
                choice[d] = 0;
                depth -= 1;
                continue;
            }
            choice[d] = ci + 1;
            env[order[d]] = Some(vals[ci]);
            *ticks -= 1;
            if *ticks < 0 {
                return msg(format!("fireable satisfiability check exceeded {FIREABLE_MAX_TICKS} ticks"));
            }
            if conjs.iter().all(|c| eval3(c, &env) != Some(false)) {
                depth += 1;
            }
        }
        Ok(false)
    }

    /// `_is_fireable`: whether `s` has a successor (under `act`, if any) that satisfies `assume`.
    fn is_fireable(&self, s: &State, act: Option<&crate::cnf::ActionSpec>) -> R<bool> {
        if let Some(a) = act {
            if !self.ev.eval(&a.guard, s, None, None)? {
                return Ok(false);
            }
        }
        let mut roots: Vec<(&BoolAst, bool)> = Vec::new();
        if let Some(a) = act {
            roots.push((&a.effect, false));
        }
        roots.extend(self.spec.transitions.iter().map(|t| (t, false)));
        roots.extend(self.user_rules.iter().map(|r| (r, true)));
        let conjuncts = fold_roots(&roots, self.ev, s)?;
        if conjuncts.is_empty() {
            return Ok(true);
        }
        if conjuncts.iter().any(|c| matches!(c, F::Const(false))) {
            return Ok(false);
        }
        let mut domains: Vec<Vec<u32>> = self
            .spec
            .decls
            .iter()
            .map(|d| match d.kind {
                DeclKind::Bool => vec![1, 0],
                _ => (0..d.values.len() as u32).collect(),
            })
            .collect();
        let mut remaining: Vec<F> = Vec::new();
        for c in conjuncts {
            if let F::Lit(pos, v, tv) = c {
                domains[v].retain(|&x| {
                    let eq = match tv {
                        None => x == 1,
                        Some(t) => x == t,
                    };
                    eq == pos
                });
                if domains[v].is_empty() {
                    return Ok(false);
                }
            } else {
                remaining.push(c);
            }
        }
        if remaining.is_empty() {
            return Ok(true);
        }
        let rem_vars: Vec<BTreeSet<usize>> = remaining
            .iter()
            .map(|c| {
                let mut s = BTreeSet::new();
                collect_vars(c, &mut s);
                s
            })
            .collect();
        // Union-find over variable names, as `_is_fireable` does it (the roots decide component order).
        let mut parent: HashMap<usize, usize> = HashMap::new();
        fn find(parent: &mut HashMap<usize, usize>, mut x: usize) -> usize {
            while parent.get(&x).copied().unwrap_or(x) != x {
                let px = parent[&x];
                let gp = parent.get(&px).copied().unwrap_or(px);
                parent.insert(x, gp);
                x = gp;
            }
            x
        }
        let mut const_conjs: Vec<&F> = Vec::new();
        for (c, vs) in remaining.iter().zip(&rem_vars) {
            if vs.is_empty() {
                const_conjs.push(c);
                continue;
            }
            let mut names: Vec<usize> = vs.iter().copied().collect();
            names.sort_by_key(|v| self.name_rank[*v]);
            let first = names[0];
            parent.entry(first).or_insert(first);
            for &nxt in &names[1..] {
                parent.entry(nxt).or_insert(nxt);
                let ra = find(&mut parent, first);
                let rb = find(&mut parent, nxt);
                if ra != rb {
                    parent.insert(rb, ra);
                }
            }
        }
        if !const_conjs.is_empty() {
            let env = vec![None; self.spec.decls.len()];
            if const_conjs.iter().any(|c| eval3(c, &env) != Some(true)) {
                return Ok(false);
            }
        }
        let mut comps: HashMap<usize, Vec<usize>> = HashMap::new();
        for (ci, vs) in rem_vars.iter().enumerate() {
            if let Some(&v) = vs.iter().next() {
                let root = find(&mut parent, v);
                comps.entry(root).or_default().push(ci);
            }
        }
        let mut roots_sorted: Vec<usize> = comps.keys().copied().collect();
        roots_sorted.sort_by_key(|v| self.name_rank[*v]);
        let mut ticks = FIREABLE_MAX_TICKS;
        for root in roots_sorted {
            let idxs = &comps[&root];
            let conjs: Vec<&F> = idxs.iter().map(|&i| &remaining[i]).collect();
            let vsets: Vec<BTreeSet<usize>> = idxs.iter().map(|&i| rem_vars[i].clone()).collect();
            let comp_vars: Vec<usize> = vsets.iter().flatten().copied().collect::<BTreeSet<_>>().into_iter().collect();
            let order = self.order_vars(&comp_vars, &vsets);
            if !self.solve(&conjs, &order, &domains, &mut ticks)? {
                return Ok(false);
            }
        }
        Ok(true)
    }
}

// ------------------------------------------------------------------ fairness

/// A bit set over justice / compassion indices (Python ints of any width).
#[derive(Clone, PartialEq, Eq, Hash)]
struct Bits(Vec<u64>);

impl Bits {
    fn zero(n: usize) -> Self {
        Bits(vec![0; n.div_ceil(64).max(1)])
    }
    fn full(n: usize) -> Self {
        let mut b = Self::zero(n);
        for i in 0..n {
            b.set(i);
        }
        b
    }
    fn set(&mut self, i: usize) {
        self.0[i / 64] |= 1 << (i % 64);
    }
    fn or(&self, o: &Bits) -> Bits {
        Bits(self.0.iter().zip(&o.0).map(|(a, b)| a | b).collect())
    }
    /// `self & ~other != 0`.
    fn and_not_any(&self, o: &Bits) -> bool {
        self.0.iter().zip(&o.0).any(|(a, b)| a & !b != 0)
    }
}

enum FairOutcome {
    Fair(Vec<(usize, String)>),
    NoAssignment,
    BudgetExhausted,
}

/// `_assign_fair_actions`: an action per lasso step such that every justice holds somewhere on
/// the loop and every compassion enabled on it is also taken on it.
fn assign_fair_actions(
    spec: &Spec,
    ev: &Evaluator,
    states: &[State],
    loop_start: usize,
    explicit: &[Option<String>],
    edge_candidates: &HashMap<usize, Vec<String>>,
) -> R<FairOutcome> {
    let n_steps = states.len() - 1;
    if spec.justices.is_empty() && spec.compassions.is_empty() {
        let assigned = (loop_start + 1..=n_steps)
            .filter_map(|t| edge_candidates.get(&t).map(|c| (t, c[0].clone())))
            .collect();
        return Ok(FairOutcome::Fair(assigned));
    }
    let (n_j, n_c) = (spec.justices.len(), spec.compassions.len());
    let full_j = Bits::full(n_j);
    let zero_j = Bits::zero(n_j);
    let zero_c = Bits::zero(n_c);
    // (action, justice mask, enabled mask, taken mask).
    type FairOpt = (Option<String>, Bits, Bits, Bits);
    let mut step_cands: Vec<(usize, Vec<FairOpt>)> = Vec::new();
    for k in loop_start..n_steps {
        let t = k + 1;
        let (s0, s1) = (&states[k], &states[t]);
        let cands: Vec<Option<String>> = if spec.actions.is_empty() {
            vec![None]
        } else if let Some(a) = &explicit[t] {
            vec![Some(a.clone())]
        } else {
            edge_candidates.get(&t).map_or_else(Vec::new, |c| c.iter().cloned().map(Some).collect())
        };
        let mut opts = Vec::new();
        let mut seen: HashSet<(Bits, Bits, Bits)> = HashSet::new();
        for act in cands {
            let mut jm = zero_j.clone();
            for (ji, j) in spec.justices.iter().enumerate() {
                if ev.eval(j, s0, Some(s1), act.as_deref())? {
                    jm.set(ji);
                }
            }
            let mut em = zero_c.clone();
            let mut tm = zero_c.clone();
            for (ci, (en, tk)) in spec.compassions.iter().enumerate() {
                if ev.eval(en, s0, Some(s1), act.as_deref())? {
                    em.set(ci);
                }
                if ev.eval(tk, s0, Some(s1), act.as_deref())? {
                    tm.set(ci);
                }
            }
            if seen.insert((jm.clone(), em.clone(), tm.clone())) {
                opts.push((act, jm, em, tm));
            }
        }
        step_cands.push((t, opts));
    }
    let m = step_cands.len();
    let mut suffix_j = vec![zero_j.clone(); m + 1];
    let mut suffix_t = vec![zero_c.clone(); m + 1];
    for pos in (0..m).rev() {
        let mut oj = zero_j.clone();
        let mut ot = zero_c.clone();
        for (_, jm, _, tm) in &step_cands[pos].1 {
            oj = oj.or(jm);
            ot = ot.or(tm);
        }
        suffix_j[pos] = suffix_j[pos + 1].or(&oj);
        suffix_t[pos] = suffix_t[pos + 1].or(&ot);
    }
    if suffix_j[0] != full_j {
        return Ok(FairOutcome::NoAssignment);
    }
    let mut nodes = 0usize;
    let mut picked: Vec<Option<String>> = vec![None; m];
    let mut dead: HashSet<(usize, Bits, Bits, Bits)> = HashSet::new();
    struct Frame {
        pos: usize,
        j: Bits,
        e: Bits,
        t: Bits,
        oi: usize,
    }
    let mut stack = vec![Frame { pos: 0, j: zero_j.clone(), e: zero_c.clone(), t: zero_c.clone(), oi: 0 }];
    while let Some(fr) = stack.last_mut() {
        let pos = fr.pos;
        if fr.oi == 0 {
            nodes += 1;
            if nodes > FAIRNESS_MAX_NODES {
                return Ok(FairOutcome::BudgetExhausted);
            }
            if pos == m {
                if fr.j == full_j && !fr.e.and_not_any(&fr.t) {
                    let mut out = Vec::new();
                    for (i, (st_idx, _)) in step_cands.iter().enumerate() {
                        if let Some(ch) = &picked[i] {
                            if explicit[*st_idx].is_none() {
                                out.push((*st_idx, ch.clone()));
                            }
                        }
                    }
                    return Ok(FairOutcome::Fair(out));
                }
                stack.pop();
                continue;
            }
            if fr.j.or(&suffix_j[pos]) != full_j || fr.e.and_not_any(&fr.t.or(&suffix_t[pos])) {
                stack.pop();
                continue;
            }
            if dead.contains(&(pos, fr.j.clone(), fr.e.clone(), fr.t.clone())) {
                stack.pop();
                continue;
            }
        }
        let opts = &step_cands[pos].1;
        if fr.oi >= opts.len() {
            dead.insert((pos, fr.j.clone(), fr.e.clone(), fr.t.clone()));
            stack.pop();
            continue;
        }
        let (act, jm, em, tm) = &opts[fr.oi];
        fr.oi += 1;
        picked[pos] = act.clone();
        let next = Frame { pos: pos + 1, j: fr.j.or(jm), e: fr.e.or(em), t: fr.t.or(tm), oi: 0 };
        stack.push(next);
    }
    Ok(FairOutcome::NoAssignment)
}

// ------------------------------------------------------------------ the check

/// The options of one check.
#[derive(Debug, Clone, Copy)]
pub struct CheckOptions {
    pub fmt: Fmt,
    pub expect_violation: bool,
    pub check_init: bool,
}

/// `check_trace`: the report (without `scope` / `unmodeled`) for `trace_text` against the `.xry`
/// spec `spec_text`.
pub fn check_trace(
    spec_text: &str,
    trace_text: &str,
    base_dir: Option<&Path>,
    source_name: Option<&str>,
    opts: CheckOptions,
) -> Result<Out, TraceError> {
    // Bounded where Python's recursive resolver ran out of stack (`RecursionError`, a resource limit), so a
    // deep `include` chain ends in that error instead of overflowing the native stack (Codex review of #148).
    let lines = resolve_includes_bounded(spec_text, "include", true, base_dir, source_name, Some(MAX_SPEC_INCLUDE_DEPTH))
        .map_err(|e| match e.kind {
            DeclErrorKind::Limit if e.message == INCLUDE_DEPTH_EXCEEDED => TraceError::Error(RECURSION_LIMIT.into()),
            _ => TraceError::Spec(e.message),
        })?;
    let xl: Vec<XryLine<'_>> = lines
        .iter()
        .map(|l| XryLine { text: &l.text, file: l.file.as_deref(), line_no: l.line_no })
        .collect();
    let spec = parse_xry_resolved(&xl).map_err(TraceError::Spec)?;
    let publicize = !spec.public_names.is_empty();
    match check_parsed(spec_text, trace_text, &lines, &spec, base_dir, source_name, opts) {
        Ok(mut report) => {
            if publicize {
                to_public(&mut report, &spec);
            }
            Ok(report)
        }
        Err(E::Msg(m)) if publicize => Err(TraceError::Error(publicize_text(&m, &spec.public_names))),
        Err(e) => Err(e.into()),
    }
}

/// `_to_public`: action names and the diagnostic in public names.
fn to_public(report: &mut Out, spec: &Spec) {
    let Out::Obj(items) = report else { return };
    for (k, v) in items.iter_mut() {
        match (*k, v) {
            ("steps", Out::List(steps)) => {
                for st in steps {
                    if let Out::Obj(fields) = st {
                        for (fk, fv) in fields.iter_mut() {
                            if let ("action", Out::Str(a)) = (*fk, &mut *fv) {
                                *a = spec.public_name(a).to_owned();
                            }
                        }
                    }
                }
            }
            ("diagnostic", Out::Obj(fields)) => {
                for (fk, fv) in fields.iter_mut() {
                    if let ("detail", Out::Str(d)) = (*fk, &mut *fv) {
                        *d = publicize_text(d, &spec.public_names);
                    }
                }
            }
            _ => {}
        }
    }
}

struct ReportCtx {
    check_init: bool,
    action_inference_used: bool,
    default_liveness: &'static str,
}

#[allow(clippy::too_many_arguments)]
fn report(
    c: &ReportCtx,
    status: &str,
    exit_code: i64,
    reason_code: Option<&str>,
    invalid_step: Option<usize>,
    first_bad_step: Option<usize>,
    lasso: Option<(usize, usize)>,
    liveness: &str,
    fairness_outcome: Option<&str>,
    diagnostic: Out,
    steps: Out,
    violated: Vec<Out>,
    earlier: Out,
) -> Out {
    Out::Obj(vec![
        ("schema", Out::Str(SCHEMA_VERSION.to_owned())),
        ("status", Out::Str(status.to_owned())),
        ("exit_code", Out::Int(exit_code)),
        ("reason_code", Out::opt_str(reason_code)),
        ("invalid_step", Out::opt_int(invalid_step)),
        ("first_bad_step", Out::opt_int(first_bad_step)),
        ("lasso_loop_start", Out::opt_int(lasso.map(|l| l.0))),
        ("lasso_closure_step", Out::opt_int(lasso.map(|l| l.1))),
        ("liveness", Out::Str(liveness.to_owned())),
        ("check_init", Out::Bool(c.check_init)),
        ("action_inference_used", Out::Bool(c.action_inference_used)),
        ("fairness_outcome", Out::opt_str(fairness_outcome)),
        ("diagnostic", diagnostic),
        ("steps", steps),
        ("violated_properties", Out::List(violated)),
        ("earlier_violation", earlier),
    ])
}

fn steps_report(
    n_states: usize,
    input: &[Option<String>],
    chosen: &[Option<String>],
    inferred: &[bool],
    invalid_step: Option<usize>,
) -> Out {
    let step = |i: usize, a: Option<&str>, inf: bool| {
        Out::Obj(vec![("index", Out::Int(i as i64)), ("action", Out::opt_str(a)), ("inferred", Out::Bool(inf))])
    };
    Out::List(
        (0..n_states)
            .map(|i| {
                if i == 0 {
                    step(0, None, false)
                } else if invalid_step.is_some_and(|s| i >= s) {
                    step(i, input[i].as_deref(), false)
                } else {
                    step(i, chosen[i].as_deref(), inferred[i])
                }
            })
            .collect(),
    )
}

#[allow(clippy::too_many_arguments)]
fn check_parsed(
    spec_text: &str,
    trace_text: &str,
    lines: &[SourceLine],
    spec: &Spec,
    base_dir: Option<&Path>,
    source_name: Option<&str>,
    opts: CheckOptions,
) -> R<Out> {
    let prop_meta = extract_xry_properties(lines);
    let annotations = read_xry_annotations(spec_text, base_dir, source_name, spec).map_err(E::Annotation)?;
    let parsed = match opts.fmt {
        Fmt::Json => parse_json_trace(trace_text)?,
        Fmt::Jsonl => parse_jsonl_trace(trace_text)?,
        Fmt::Cex => {
            // The counterexample text as J-text, like every string read from the trace (trace_json).
            let trace_text = &encode_text(trace_text);
            if !spec.public_names.is_empty() {
                if let Some(internal) = find_internal_name(trace_text) {
                    return Err(E::InternalName(format!(
                        "{} is an internal name; a trace names map cells `m[key]` and indexed actions `a(key)`",
                        jrepr(internal)
                    )));
                }
            }
            let view: Vec<ViewDecl<'_>> = spec
                .decls
                .iter()
                .map(|d| ViewDecl { name: spec.public_name(&d.name).to_owned(), kind: d.kind, values: &d.values })
                .collect();
            parse_cex_trace(trace_text, &view)?
        }
    };
    let parsed = if spec.public_names.is_empty() { parsed } else { to_internal(parsed, spec)? };
    check_states(spec, &prop_meta, &annotations, &parsed, opts.fmt == Fmt::Cex, opts)
}

pub(crate) fn projection_invalid_report(
    reason_code: &'static str,
    step: usize,
    detail: String,
    check_init: bool,
    ltl: bool,
) -> Out {
    let ctx = ReportCtx {
        check_init,
        action_inference_used: false,
        default_liveness: if ltl { "not_checked" } else { "not_applicable" },
    };
    let diagnostic = Out::Obj(vec![
        ("detail", Out::Str(detail)),
        ("guard_holds", Out::Null),
        ("fireable", Out::Null),
    ]);
    report(
        &ctx,
        "INVALID_TRACE",
        5,
        Some(reason_code),
        Some(step),
        None,
        None,
        ctx.default_liveness,
        None,
        diagnostic,
        Out::List(Vec::new()),
        Vec::new(),
        Out::Null,
    )
}

pub fn check_trace_mapped(
    spec_text: &str,
    trace_text: &str,
    map_text: &str,
    map_source: &str,
    cli_require_actions: &[String],
    base_dir: Option<&Path>,
    source_name: Option<&str>,
    opts: CheckOptions,
) -> Result<Out, TraceError> {
    let lines = resolve_includes_bounded(spec_text, "include", true, base_dir, source_name, Some(MAX_SPEC_INCLUDE_DEPTH))
        .map_err(|e| match e.kind {
            DeclErrorKind::Limit if e.message == INCLUDE_DEPTH_EXCEEDED => TraceError::Error(RECURSION_LIMIT.into()),
            _ => TraceError::Spec(e.message),
        })?;
    let xl: Vec<XryLine<'_>> = lines
        .iter()
        .map(|l| XryLine { text: &l.text, file: l.file.as_deref(), line_no: l.line_no })
        .collect();
    let spec = parse_xry_resolved(&xl).map_err(TraceError::Spec)?;
    let prop_meta = extract_xry_properties(&lines);
    let annotations = read_xry_annotations(spec_text, base_dir, source_name, &spec)
        .map_err(|a| if a.recursion_limit { TraceError::Error(RECURSION_LIMIT.into()) } else { TraceError::Annotation(a) })?;
    let names = crate::conformance::Names::xry(&spec);
    let map = crate::trace_map::TraceMap::load(map_text, map_source, &names, cli_require_actions)?;
    let ltl = is_ltl(spec.mode);
    map.check_with(trace_text, &names, ltl, opts, |parsed, run_opts| {
        let parsed_internal = if spec.public_names.is_empty() {
            ParsedTrace {
                steps: parsed.steps.iter().map(|s| crate::trace_input::RawStep { state: s.state.clone(), action: s.action.clone() }).collect(),
                loop_start: parsed.loop_start.clone(),
            }
        } else {
            to_internal(
                ParsedTrace {
                    steps: parsed.steps.iter().map(|s| crate::trace_input::RawStep { state: s.state.clone(), action: s.action.clone() }).collect(),
                    loop_start: parsed.loop_start.clone(),
                },
                &spec,
            )?
        };
        check_states(&spec, &prop_meta, &annotations, &parsed_internal, false, run_opts)
    })
}

/// Check the parsed steps. `inferred_actions`: the form of the trace names no actions.
pub(crate) fn check_states(
    spec: &Spec,
    prop_meta: &[PropMeta],
    annotations: &SpecAnnotations,
    parsed: &ParsedTrace,
    inferred_actions: bool,
    opts: CheckOptions,
) -> R<Out> {
    let v = validate_states_and_actions(parsed, spec, opts.expect_violation)?;
    let (states, input_actions, loop_start) = (v.states, v.actions, v.loop_start);
    let n_states = states.len();
    let n_steps = n_states - 1;
    let ltl = is_ltl(spec.mode);
    let ctx = ReportCtx {
        check_init: opts.check_init,
        action_inference_used: !spec.actions.is_empty()
            && (inferred_actions || input_actions[1..].iter().any(Option::is_none)),
        default_liveness: if ltl { "not_checked" } else { "not_applicable" },
    };
    let domain_count: usize = spec
        .decls
        .iter()
        .filter(|d| d.kind != DeclKind::Bool)
        .map(|d| {
            let n = d.values.len();
            1 + n * n.saturating_sub(1) / 2
        })
        .sum();
    let user_rules = spec.rules.get(domain_count..).unwrap_or(&[]);
    let ev = Evaluator::new(spec);
    let mut name_rank_order: Vec<usize> = (0..spec.decls.len()).collect();
    name_rank_order.sort_by(|a, b| spec.decls[*a].name.cmp(&spec.decls[*b].name));
    let mut name_rank = vec![0; spec.decls.len()];
    for (r, &d) in name_rank_order.iter().enumerate() {
        name_rank[d] = r;
    }
    let fire = Fireable { spec, ev: &ev, user_rules, name_rank };

    let mut chosen: Vec<Option<String>> = vec![None; n_states];
    let mut inferred = vec![false; n_states];
    let mut edge_candidates: HashMap<usize, Vec<String>> = HashMap::new();

    let forbid_meta: Vec<&PropMeta> = prop_meta.iter().filter(|p| p.kind == "forbid").collect();
    // The first of the steps before `end` that reaches a forbidden state, with the properties it violates.
    let first_violation = |end: usize| -> R<Option<(usize, Vec<Out>)>> {
        for (t, st) in states[..end].iter().enumerate() {
            let mut violated = Vec::new();
            for (idx, f) in spec.forbids.iter().enumerate() {
                if ev.eval(f, st, None, None)? {
                    let p = forbid_meta.get(idx).ok_or_else(index_error)?;
                    violated.push(prop_json_item(p, None, annotations));
                }
            }
            if !violated.is_empty() {
                return Ok(Some((t, violated)));
            }
        }
        Ok(None)
    };

    let invalid = |chosen: &[Option<String>],
                   inferred: &[bool],
                   reason: &str,
                   step: usize,
                   detail: String,
                   guard_holds: Option<bool>,
                   fireable: Option<bool>,
                   fairness: Option<&str>|
     -> R<Out> {
        // A lasso has no forbidden states. Else the steps before this one are a run of the spec.
        let earlier = if ltl { None } else { first_violation(step)? };
        let earlier = earlier.map_or(Out::Null, |(t, violated)| {
            Out::Obj(vec![("first_bad_step", Out::Int(t as i64)), ("violated_properties", Out::List(violated))])
        });
        let diag = Out::Obj(vec![
            ("guard_holds", Out::opt_bool(guard_holds)),
            ("fireable", Out::opt_bool(fireable)),
            ("detail", Out::Str(detail)),
        ]);
        Ok(report(
            &ctx,
            "INVALID_TRACE",
            5,
            Some(reason),
            Some(step),
            None,
            None,
            ctx.default_liveness,
            fairness,
            diag,
            steps_report(n_states, &input_actions, chosen, inferred, Some(step)),
            Vec::new(),
            earlier,
        ))
    };
    let check_assume = |s: &State| -> R<bool> {
        for r in user_rules {
            if !ev.eval(r, s, None, None)? {
                return Ok(false);
            }
        }
        Ok(true)
    };
    let trans_ok = |a: &State, b: &State| -> R<bool> {
        for tr in &spec.transitions {
            if !ev.eval(tr, a, Some(b), None)? {
                return Ok(false);
            }
        }
        Ok(true)
    };

    if !check_assume(&states[0])? {
        return invalid(&chosen, &inferred, REASON_ASSUME_VIOLATED, 0, "step 0 violates `assume`/`rule` constraints".into(), None, None, None);
    }
    if opts.check_init {
        for e in &spec.inits {
            if !ev.eval(e, &states[0], None, None)? {
                return invalid(&chosen, &inferred, REASON_INIT_VIOLATED, 0, "step 0 does not satisfy `init`".into(), None, None, None);
            }
        }
    }
    for t in 1..n_states {
        if !check_assume(&states[t])? {
            return invalid(
                &chosen,
                &inferred,
                REASON_ASSUME_VIOLATED,
                t,
                format!("step {t} violates `assume`/`rule` constraints"),
                None,
                None,
                None,
            );
        }
        let (prev, cur) = (&states[t - 1], &states[t]);
        if spec.actions.is_empty() {
            if !trans_ok(prev, cur)? {
                if !fire.is_fireable(prev, None)? {
                    return invalid(
                        &chosen,
                        &inferred,
                        REASON_DEADLOCKED_STATE,
                        t,
                        format!("step {} has no valid `trans` successor state", t - 1),
                        Some(true),
                        Some(false),
                        None,
                    );
                }
                return invalid(
                    &chosen,
                    &inferred,
                    REASON_NO_MATCHING_TRANSITION,
                    t,
                    format!("transition {} -> {t} violates `trans`", t - 1),
                    Some(true),
                    Some(true),
                    None,
                );
            }
        } else if let Some(name) = &input_actions[t] {
            let act = spec.actions.iter().find(|a| &a.name == name).ok_or_else(index_error)?;
            if !ev.eval(&act.guard, prev, None, None)? {
                return invalid(
                    &chosen,
                    &inferred,
                    REASON_GUARD_FALSE,
                    t,
                    format!("action `{name}` guard is false at step {}", t - 1),
                    Some(false),
                    Some(false),
                    None,
                );
            }
            let eff_ok = ev.eval(&act.effect, prev, Some(cur), None)?;
            let tr_ok = trans_ok(prev, cur)?;
            if eff_ok && tr_ok {
                chosen[t] = Some(name.clone());
                inferred[t] = false;
            } else {
                if !fire.is_fireable(prev, Some(act))? {
                    return invalid(
                        &chosen,
                        &inferred,
                        REASON_DEADLOCKED_ACTION,
                        t,
                        format!("action `{name}` guard holds at step {} but has no valid successor", t - 1),
                        Some(true),
                        Some(false),
                        None,
                    );
                }
                return invalid(
                    &chosen,
                    &inferred,
                    REASON_EFFECT_MISMATCH,
                    t,
                    format!("step {} -> {t} does not match `{name}` effect, auto-frame, or `trans`", t - 1),
                    Some(true),
                    Some(true),
                    None,
                );
            }
        } else {
            let mut enabled = Vec::new();
            for a in &spec.actions {
                if ev.eval(&a.guard, prev, None, None)? {
                    enabled.push(a);
                }
            }
            if enabled.is_empty() {
                return invalid(
                    &chosen,
                    &inferred,
                    REASON_NO_ENABLED_ACTION,
                    t,
                    format!("no action guard holds at step {}", t - 1),
                    Some(false),
                    Some(false),
                    None,
                );
            }
            let mut matching = Vec::new();
            for a in &enabled {
                if ev.eval(&a.effect, prev, Some(cur), None)? && trans_ok(prev, cur)? {
                    matching.push(a.name.clone());
                }
            }
            if !matching.is_empty() {
                chosen[t] = Some(matching[0].clone());
                inferred[t] = true;
                edge_candidates.insert(t, matching);
            } else {
                let mut any = false;
                for a in &enabled {
                    if fire.is_fireable(prev, Some(a))? {
                        any = true;
                        break;
                    }
                }
                if !any {
                    return invalid(
                        &chosen,
                        &inferred,
                        REASON_DEADLOCKED_STATE,
                        t,
                        format!("enabled actions at step {} all deadlock", t - 1),
                        Some(true),
                        Some(false),
                        None,
                    );
                }
                return invalid(
                    &chosen,
                    &inferred,
                    REASON_NO_MATCHING_TRANSITION,
                    t,
                    format!("step {} -> {t} matches no fireable action", t - 1),
                    Some(true),
                    Some(true),
                    None,
                );
            }
        }
    }

    let mut fairness_outcome: Option<&str> = None;
    if let Some(ls) = loop_start {
        if states[n_steps] != states[ls] {
            return invalid(
                &chosen,
                &inferred,
                REASON_LASSO_NOT_CLOSED,
                n_steps,
                format!("step {n_steps} state does not equal loop_start step {ls}"),
                None,
                None,
                None,
            );
        }
        match assign_fair_actions(spec, &ev, &states, ls, &input_actions, &edge_candidates)? {
            FairOutcome::BudgetExhausted => {
                return msg(format!("fairness assignment exceeded {FAIRNESS_MAX_NODES} search nodes"))
            }
            FairOutcome::NoAssignment => {
                return invalid(
                    &chosen,
                    &inferred,
                    REASON_UNFAIR_LASSO,
                    ls,
                    format!("lasso steps {ls}..{} cannot satisfy fairness constraints", n_steps - 1),
                    None,
                    None,
                    Some("no_assignment"),
                );
            }
            FairOutcome::Fair(assigned) => {
                fairness_outcome = Some("fair");
                for (st_idx, act) in assigned {
                    chosen[st_idx] = Some(act);
                    inferred[st_idx] = true;
                }
            }
        }
    }

    let steps = || steps_report(n_states, &input_actions, &chosen, &inferred, None);
    let (violated_code, conforms_code) = if opts.expect_violation { (0, 1) } else { (1, 0) };

    if !ltl {
        if let Some((t, violated)) = first_violation(n_states)? {
            return Ok(report(
                &ctx,
                "PROPERTY_VIOLATED",
                violated_code,
                None,
                None,
                Some(t),
                None,
                "not_applicable",
                None,
                Out::Null,
                steps(),
                violated,
                Out::Null,
            ));
        }
        return Ok(report(
            &ctx,
            "CONFORMS",
            conforms_code,
            None,
            None,
            None,
            None,
            "not_applicable",
            None,
            Out::Null,
            steps(),
            Vec::new(),
            Out::Null,
        ));
    }

    let Some(ls) = loop_start else {
        return Ok(report(&ctx, "CONFORMS", 0, None, None, None, None, "not_checked", None, Out::Null, steps(), Vec::new(), Out::Null));
    };
    let ev_meta: Vec<&PropMeta> = prop_meta.iter().filter(|p| p.kind == "eventually").collect();
    let ae_meta: Vec<&PropMeta> = prop_meta.iter().filter(|p| p.kind == "always_eventually").collect();
    let mut violated = Vec::new();
    for (idx, e) in spec.eventuallies.iter().enumerate() {
        let mut ever = false;
        for st in &states {
            if ev.eval(e, st, None, None)? {
                ever = true;
                break;
            }
        }
        if !ever {
            let p = ev_meta.get(idx).ok_or_else(index_error)?;
            violated.push(prop_json_item(p, None, annotations));
        }
    }
    for (idx, (trig, goal)) in spec.always_eventuallies.iter().enumerate() {
        let mut witness: Option<usize> = None;
        'trig: for t0 in 0..n_steps {
            if ev.eval(trig, &states[t0], None, None)? {
                let tail = if t0 < ls { t0 } else { ls };
                for st in &states[tail..=n_steps] {
                    if ev.eval(goal, st, None, None)? {
                        continue 'trig;
                    }
                }
                witness = Some(t0);
                break;
            }
        }
        if let Some(w) = witness {
            let p = ae_meta.get(idx).ok_or_else(index_error)?;
            violated.push(prop_json_item(p, Some(w), annotations));
        }
    }
    if !violated.is_empty() {
        return Ok(report(
            &ctx,
            "PROPERTY_VIOLATED",
            violated_code,
            None,
            None,
            None,
            Some((ls, n_steps)),
            "violated",
            fairness_outcome,
            Out::Null,
            steps(),
            violated,
            Out::Null,
        ));
    }
    Ok(report(
        &ctx,
        "CONFORMS",
        conforms_code,
        None,
        None,
        None,
        Some((ls, n_steps)),
        "satisfied",
        fairness_outcome,
        Out::Null,
        steps(),
        Vec::new(),
        Out::Null,
    ))
}

// ------------------------------------------------------------------ output

/// `agent_output.trace_scope_contract`.
fn trace_scope_contract(report: &Out) -> (String, String) {
    let n = match report.get("steps") {
        Some(Out::List(s)) => s.len(),
        _ => 0,
    };
    let status = report.get("status").and_then(Out::as_str);
    let check_init = !matches!(report.get("check_init"), Some(Out::Bool(false)));
    let mut unmodeled = "runs other than this trace, anything not declared in the spec".to_owned();
    if report.get("spec_domain").is_some() {
        unmodeled += " or not modeled by the DSFL";
    }
    let part_prefix = match report.get("partition_count") {
        Some(Out::Int(total)) => format!("{total} partition(s), "),
        _ => String::new(),
    };
    let cov_suffix = match report.get("coverage") {
        Some(cov @ Out::Obj(_)) => {
            let total = match cov.get("declared_actions") {
                Some(Out::List(xs)) => xs.len(),
                _ => 0,
            };
            let unobs = match cov.get("unobserved_actions") {
                Some(Out::List(xs)) => xs.iter().filter_map(Out::as_str).collect::<Vec<_>>(),
                _ => Vec::new(),
            };
            let missing_req = match cov.get("missing_required_actions") {
                Some(Out::List(xs)) => xs.iter().filter_map(Out::as_str).collect::<Vec<_>>(),
                _ => Vec::new(),
            };
            let inferred = match cov.get("inferred_action_steps") {
                Some(Out::Int(i)) if *i > 0 => *i,
                _ => 0,
            };
            let unmatched = match report.get("projection") {
                Some(p @ Out::Obj(_))
                    if matches!(p.get("action_mapped"), Some(Out::Bool(true))) =>
                {
                    match p.get("unmatched_action_records") {
                        Some(Out::Int(i)) if *i > 0 => *i,
                        _ => 0,
                    }
                }
                _ => 0,
            };
            let mut scope_bits = Vec::new();
            if !unobs.is_empty() {
                scope_bits.push(format!("unobserved actions: {}/{total} (unverified)", unobs.len()));
                unmodeled.push_str(&format!("; unobserved action(s): {}", unobs.join(", ")));
            }
            if !missing_req.is_empty() {
                scope_bits.push(format!("missing required action(s): {}", missing_req.join(", ")));
            }
            if unmatched > 0 {
                scope_bits.push(format!("unmatched action record(s): {unmatched}"));
                unmodeled.push_str(&format!("; {unmatched} transition record(s) without mapped action"));
            } else if inferred > 0 && !matches!(report.get("projection").and_then(|p| p.get("action_mapped")), Some(Out::Bool(true))) {
                unmodeled.push_str(&format!("; {inferred} action step(s) inferred from state deltas"));
            }
            if let Some(Out::List(unobs_st)) = cov.get("unobserved_states") {
                let st_names: Vec<&str> = unobs_st.iter().filter_map(Out::as_str).collect();
                if !st_names.is_empty() {
                    unmodeled.push_str(&format!("; unobserved state(s): {}", st_names.join(", ")));
                }
            }
            if scope_bits.is_empty() {
                String::new()
            } else {
                format!("; {}", scope_bits.join(", "))
            }
        }
        _ => String::new(),
    };
    if !check_init && matches!(status, Some("CONFORMS" | "PROPERTY_VIOLATED")) {
        unmodeled = format!("whether the first state satisfies init or is reachable, {unmodeled}");
        let head = format!(
            "{part_prefix}this one trace ({n} states) follows the spec's transitions from an unchecked first state \
             (--no-check-init: init and reachability not established)"
        );
        return if status == Some("CONFORMS") {
            (format!("{head}, not a proof about other runs{cov_suffix}"), unmodeled)
        } else {
            (format!("{head} and violates a property, not a proof about other runs{cov_suffix}"), unmodeled)
        };
    }
    match status {
        Some("CONFORMS") => (
            format!("{part_prefix}this one trace ({n} states) conforms to the spec, not a proof about other runs{cov_suffix}"),
            unmodeled,
        ),
        Some("PROPERTY_VIOLATED") => (
            format!("{part_prefix}this one trace ({n} states) is a run of the spec that violates a property, not a proof about other runs{cov_suffix}"),
            unmodeled,
        ),
        Some("INVALID_TRACE") => {
            let reason = report.get("reason_code").and_then(Out::as_str);
            if reason == Some("MISSING_REQUIRED_ACTION") {
                return (
                    format!("not a proof: {part_prefix}this trace conforms to transitions checked but is missing required action(s){cov_suffix}"),
                    unmodeled,
                );
            }
            if reason == Some("NO_MATCHED_EVENTS") {
                return (
                    format!("not a proof: {part_prefix}0 transition records matched a declared action (possible log schema drift){cov_suffix}"),
                    unmodeled,
                );
            }
            let step = match report.get("invalid_step") {
                Some(Out::Int(i)) => i.to_string(),
                _ => "None".to_owned(),
            };
            // The steps before the invalid one were judged, except for liveness.
            let judged = match report.get("invalid_step") {
                Some(Out::Int(1..)) if report.get("liveness").and_then(Out::as_str) == Some("not_applicable") => {
                    "judged only on the steps before it"
                }
                _ => "not judged",
            };
            (
                format!("not a proof: {part_prefix}this trace is not a run of the spec (invalid at step {step}), properties {judged}{cov_suffix}"),
                unmodeled,
            )
        }
        _ => ("not a proof (no verdict)".to_owned(), "everything".to_owned()),
    }
}

/// `agent_output.with_trace_scope`: the report with `scope` and `unmodeled` appended.
pub fn with_trace_scope(mut report: Out) -> Out {
    let (scope, unmodeled) = trace_scope_contract(&report);
    if let Out::Obj(items) = &mut report {
        items.push(("scope", Out::Str(scope)));
        items.push(("unmodeled", Out::Str(unmodeled)));
    }
    report
}

/// One line per property of `violated_properties`.
fn property_lines(of: &Out) -> Vec<String> {
    let mut lines = Vec::new();
    if let Some(Out::List(props)) = of.get("violated_properties") {
        for p in props {
            let ps = |k: &str| p.get(k).and_then(Out::as_str).filter(|x| !x.is_empty());
            let list = |k: &str| match p.get(k) {
                Some(Out::List(xs)) => xs.iter().filter_map(Out::as_str).map(printable).collect::<Vec<_>>(),
                _ => Vec::new(),
            };
            let mut parts = vec![ps("positional_id").unwrap_or("").to_owned()];
            if let Some(id) = ps("id") {
                parts.push(format!("[{}]", printable(id)));
            }
            if let Some(l) = ps("doc_label") {
                parts.push(printable(l));
            }
            let mut meta = Vec::new();
            let refs = list("ref");
            if !refs.is_empty() {
                meta.push(format!("ref: {}", refs.join(", ")));
            }
            let srcs = list("src");
            if !srcs.is_empty() {
                meta.push(format!("src: {}", srcs.join(", ")));
            }
            if !meta.is_empty() {
                parts.push(format!("({})", meta.join("; ")));
            }
            lines.push(format!(
                "  {} -- {} {}",
                parts.join(" "),
                p.get("kind").and_then(Out::as_str).unwrap_or(""),
                printable(p.get("expr").and_then(Out::as_str).unwrap_or(""))
            ));
        }
    }
    lines
}

/// `format_text_report`.
pub fn format_text_report(report: &Out) -> String {
    let s = |k: &str| report.get(k).and_then(Out::as_str).unwrap_or("");
    let int = |k: &str| match report.get(k) {
        Some(Out::Int(i)) => i.to_string(),
        _ => "None".to_owned(),
    };
    let flag = |k: &str| if matches!(report.get(k), Some(Out::Bool(true))) { "true" } else { "false" };
    let status = s("status");
    let reason = report.get("reason_code").and_then(Out::as_str);
    let mut lines = vec![match reason {
        Some(r) if !r.is_empty() => format!("[trace] Result: {status} ({r})"),
        _ => format!("[trace] Result: {status}"),
    }];
    let n_states = match report.get("steps") {
        Some(Out::List(st)) => st.len(),
        _ => 0,
    };
    let n_trans = n_states.saturating_sub(1);
    lines.push(format!(
        "[trace] Detail: trace conformance ({n_states} {}, {n_trans} {}; not a proof), check_init={}, \
         action_inference_used={}, liveness={}",
        if n_states == 1 { "state" } else { "states" },
        if n_trans == 1 { "transition" } else { "transitions" },
        flag("check_init"),
        flag("action_inference_used"),
        s("liveness"),
    ));
    if let Some(Out::Int(total)) = report.get("partition_count") {
        let conformed = match report.get("partitions") {
            Some(Out::List(xs)) => xs
                .iter()
                .filter(|p| p.get("status").and_then(Out::as_str) == Some("CONFORMS"))
                .count(),
            _ => 0,
        };
        let suffix = match report.get("failed_partition").and_then(Out::as_str) {
            Some(pid) => format!(", first failure: {}", printable(pid)),
            None => String::new(),
        };
        lines.push(format!("[trace] Partitions: {conformed}/{total} conformed{suffix}"));
    }
    if let Some(proj @ Out::Obj(_)) = report.get("projection") {
        let pi = |k: &str| match proj.get(k) {
            Some(Out::Int(i)) => *i,
            _ => 0,
        };
        let action_mapped = matches!(proj.get("action_mapped"), Some(Out::Bool(true)));
        let action_part = if action_mapped {
            let matched = pi("matched_action_records");
            let total_tr = pi("transition_records");
            let unmatched = pi("unmatched_action_records");
            if unmatched > 0 {
                format!("{matched}/{total_tr} transition action(s) matched ({unmatched} unmatched)")
            } else {
                format!("{matched}/{total_tr} transition action(s) matched")
            }
        } else {
            format!("action not mapped ({} inferred transition(s))", pi("transition_records"))
        };
        let part_part = match proj.get("partition_count") {
            Some(Out::Int(n)) => format!(", {n} partition(s)"),
            _ => String::new(),
        };
        lines.push(format!(
            "[trace] Projection: {} input record(s), {} projected, {} skipped, {action_part}{part_part}",
            pi("input_records"),
            pi("projected_records"),
            pi("skipped_records"),
        ));
    }
    if let Some(cov @ Out::Obj(_)) = report.get("coverage") {
        let str_vec = |k: &str| match cov.get(k) {
            Some(Out::List(xs)) => xs.iter().filter_map(Out::as_str).map(printable).collect::<Vec<_>>(),
            _ => Vec::new(),
        };
        let declared = str_vec("declared_actions");
        let observed = str_vec("observed_actions");
        let unobserved = str_vec("unobserved_actions");
        let missing_req = str_vec("missing_required_actions");
        let inferred = match cov.get("inferred_action_steps") {
            Some(Out::Int(i)) => *i,
            _ => 0,
        };
        let action_mapped = matches!(
            report.get("projection").and_then(|p| p.get("action_mapped")),
            Some(Out::Bool(true))
        );
        let mut details = Vec::new();
        if !unobserved.is_empty() {
            details.push(format!("unobserved: {}", unobserved.join(", ")));
        }
        if !missing_req.is_empty() {
            details.push(format!("missing required: {}", missing_req.join(", ")));
        }
        if action_mapped && inferred > 0 {
            details.push(format!("{inferred} inferred"));
        }
        let action_str = if details.is_empty() {
            format!("actions {}/{} observed", observed.len(), declared.len())
        } else {
            format!("actions {}/{} observed ({})", observed.len(), declared.len(), details.join("; "))
        };
        let state_str = match (cov.get("observed_states"), cov.get("unobserved_states")) {
            (Some(Out::List(obs)), Some(Out::List(unobs))) => {
                let total = obs.len() + unobs.len();
                let unobs_names: Vec<String> = unobs.iter().filter_map(Out::as_str).map(printable).collect();
                if unobs_names.is_empty() {
                    format!(", states {}/{} observed", obs.len(), total)
                } else {
                    format!(", states {}/{} observed (unobserved: {})", obs.len(), total, unobs_names.join(", "))
                }
            }
            _ => String::new(),
        };
        lines.push(format!("[trace] Coverage: {action_str}{state_str}"));
    }
    if let Some(domain) = report.get("spec_domain").and_then(Out::as_str) {
        lines.push(format!(
            "[trace] Domain: {} (1-step translation validation passed, {} obligations kernel-checked)",
            printable(domain),
            int("tv_obligations_checked")
        ));
    }
    let opt_bool = |v: Option<&Out>| match v {
        Some(Out::Bool(true)) => "true",
        Some(Out::Bool(false)) => "false",
        _ => "null",
    };
    if status == "INVALID_TRACE" {
        let diag = report.get("diagnostic");
        let detail = diag.and_then(|d| d.get("detail")).and_then(Out::as_str).unwrap_or("");
        lines.push(format!(
            "[trace] Invalid at step {} ({}, guard_holds={}, fireable={}): {}",
            int("invalid_step"),
            reason.unwrap_or("None"),
            opt_bool(diag.and_then(|d| d.get("guard_holds"))),
            opt_bool(diag.and_then(|d| d.get("fireable"))),
            printable(detail)
        ));
        if let Some(earlier @ Out::Obj(_)) = report.get("earlier_violation") {
            if let Some(Out::Int(t)) = earlier.get("first_bad_step") {
                lines.push(format!("[trace] Before that, violated at step {t}:"));
            }
            lines.extend(property_lines(earlier));
        }
    } else if status == "PROPERTY_VIOLATED" {
        if matches!(report.get("first_bad_step"), Some(Out::Int(_))) {
            lines.push(format!("[trace] Violated at step {}:", int("first_bad_step")));
        } else {
            lines.push(format!(
                "[trace] Violated on fair lasso (loop_start={}, closure_step={}):",
                int("lasso_loop_start"),
                int("lasso_closure_step")
            ));
        }
        lines.extend(property_lines(report));
    }
    lines.join("\n") + "\n"
}

#[cfg(test)]
mod tests {
    use super::*;

    fn run(spec: &str, trace: &str, fmt: Fmt) -> Result<Out, TraceError> {
        check_trace(spec, trace, None, None, CheckOptions { fmt, expect_violation: false, check_init: true })
    }

    const SPEC: &str = "mode bmc\nsteps 2\nenum st = a | b | c\nvar x\ninit st == a and not x\n\
                        action go: st == a => next.st == b and next.x == x\n\
                        action fin: st == b => next.st == c and next.x\nforbid st == c and x\n";

    fn status(r: &Out) -> (String, Option<i64>) {
        let st = r.get("status").and_then(Out::as_str).unwrap_or("").to_owned();
        let inv = match r.get("invalid_step") {
            Some(Out::Int(i)) => Some(*i),
            _ => None,
        };
        (st, inv)
    }

    #[test]
    fn verdicts_and_step_indices() {
        let ok = r#"{"steps":[{"state":{"st":"a","x":false}},{"state":{"st":"b","x":false}}]}"#;
        let r = run(SPEC, ok, Fmt::Json).unwrap();
        assert_eq!(status(&r), ("CONFORMS".into(), None));
        let bad = r#"{"steps":[{"state":{"st":"a","x":false}},{"state":{"st":"b","x":false}},{"state":{"st":"c","x":true}}]}"#;
        let r = run(SPEC, bad, Fmt::Json).unwrap();
        assert_eq!(status(&r), ("PROPERTY_VIOLATED".into(), None));
        assert!(matches!(r.get("first_bad_step"), Some(Out::Int(2))));
        let inv = r#"{"steps":[{"state":{"st":"a","x":false}},{"state":{"st":"b","x":false}},{"action":"go","state":{"st":"b","x":false}}]}"#;
        let r = run(SPEC, inv, Fmt::Json).unwrap();
        assert_eq!(status(&r), ("INVALID_TRACE".into(), Some(2)));
        assert_eq!(r.get("reason_code").and_then(Out::as_str), Some(REASON_GUARD_FALSE));
        assert!(matches!(r.get("exit_code"), Some(Out::Int(5))));
        let text = format_text_report(&r);
        assert!(text.contains("[trace] Invalid at step 2 (GUARD_FALSE, guard_holds=false, fireable=false): action `go` guard is false at step 1"), "{text}");
    }

    #[test]
    fn json_errors_carry_the_trace_context() {
        assert_eq!(
            run(SPEC, "{\"steps\": []}", Fmt::Json),
            Err(TraceError::Error("trace JSON: trace must contain at least 1 step".into()))
        );
        assert_eq!(
            run(SPEC, "{\"meta\":{}}\n", Fmt::Jsonl),
            Err(TraceError::Error("trace JSONL: trace must contain at least 1 step".into()))
        );
        assert_eq!(
            run(SPEC, "[", Fmt::Json),
            Err(TraceError::Error("trace JSON: invalid JSON (Expecting value: line 1 column 2 (char 1))".into()))
        );
    }

}
