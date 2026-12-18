//! DRAT-certified verification that no out-of-scope first divergence exists.
//!
//! Two certification modes:
//! 1. Inductive closure (complete exploration): proves via 4 DRAT obligations that
//!    - `InitDiff`: old and new legal initial state sets are equal;
//!    - `ClosureInit`: every common initial state lies in `S_common`;
//!    - `ClosureStep`: `S_common` is closed under common transitions `T_both`;
//!    - `OutOfScopeDiff`: from every `s in S_common` and every action `a`, there is no
//!      disallowed `REMOVED`, disallowed `ADDED`, or `CHANGED` step.
//! 2. Bounded BMC (`--depth N` cutoff): proves via `N + 1` DRAT obligations that no
//!    disallowed first divergence occurs at any step `k in 0..=N`.
use super::allow::{Allowance, Direction};
use super::Model;
use crate::cnf::{
    checked_vid, make_and, make_or, to_nnf, BoolAst, CnfEmitter, CompiledCnf, DeclKind,
    EmitterEnv, Spec,
};
use crate::solver::{solve_and_certify, SolveOutcome, SolverConfig};

/// Maximum common reachable states encoded into the inductive closure certificate.
pub(super) const MAX_CERT_CLOSURE_STATES: usize = 4096;
/// Maximum `--depth` unrolling encoded into the bounded BMC certificate.
pub(super) const MAX_CERT_BMC_DEPTH: usize = 128;

#[derive(Debug, Clone)]
pub(super) enum CertOutcome {
    Accepted {
        kind: &'static str,
        checked_steps: Option<usize>,
        obligations: usize,
        detail: String,
    },
    Rejected {
        kind: &'static str,
        detail: String,
    },
    NotRun {
        detail: String,
    },
}

struct PairEnv {
    width: usize,
    pairs: Vec<(usize, usize)>,
}

impl EmitterEnv for PairEnv {
    fn lit_id(
        &self,
        t: usize,
        positive: bool,
        is_next: bool,
        atom_idx: usize,
    ) -> Result<i32, String> {
        let &(cur, next) = self
            .pairs
            .get(t)
            .ok_or_else(|| "diff certify: layer pair index out of range".to_string())?;
        let layer = if is_next { next } else { cur };
        let vid = checked_vid(layer * self.width + atom_idx + 1)?;
        Ok(if positive { vid } else { -vid })
    }

    fn act_id(&self, _t: usize, _positive: bool, _act_idx: usize) -> Result<i32, String> {
        Err("diff certify: unexpected action reference in state/transition AST".to_string())
    }
}

fn shift_to_next(ast: &BoolAst) -> Result<BoolAst, String> {
    match ast {
        BoolAst::Const(v) => Ok(BoolAst::Const(*v)),
        BoolAst::Lit {
            positive,
            is_next,
            atom_idx,
        } => {
            if *is_next {
                Err("diff certify: unexpected nested next-state literal".to_string())
            } else {
                Ok(BoolAst::Lit {
                    positive: *positive,
                    is_next: true,
                    atom_idx: *atom_idx,
                })
            }
        }
        BoolAst::ActionTaken { .. } => {
            Err("diff certify: unexpected action literal".to_string())
        }
        BoolAst::Not(sub) => Ok(BoolAst::Not(Box::new(shift_to_next(sub)?))),
        BoolAst::And(xs) => Ok(BoolAst::And(
            xs.iter()
                .map(shift_to_next)
                .collect::<Result<Vec<_>, _>>()?,
        )),
        BoolAst::Or(xs) => Ok(BoolAst::Or(
            xs.iter()
                .map(shift_to_next)
                .collect::<Result<Vec<_>, _>>()?,
        )),
        BoolAst::Imp(a, b) => Ok(BoolAst::Imp(
            Box::new(shift_to_next(a)?),
            Box::new(shift_to_next(b)?),
        )),
        BoolAst::Iff { lhs, rhs, negated } => Ok(BoolAst::Iff {
            lhs: Box::new(shift_to_next(lhs)?),
            rhs: Box::new(shift_to_next(rhs)?),
            negated: *negated,
        }),
    }
}

fn domain_exprs(spec: &Spec) -> Vec<BoolAst> {
    let mut out = Vec::new();
    for d in &spec.decls {
        if d.kind == DeclKind::Bool {
            continue;
        }
        let lits: Vec<BoolAst> = d
            .atom_slots
            .iter()
            .map(|&slot| BoolAst::Lit {
                positive: true,
                is_next: false,
                atom_idx: slot,
            })
            .collect();
        out.push(BoolAst::Or(lits));
        for i in 0..d.atom_slots.len() {
            for j in (i + 1)..d.atom_slots.len() {
                out.push(BoolAst::Or(vec![
                    BoolAst::Lit {
                        positive: false,
                        is_next: false,
                        atom_idx: d.atom_slots[i],
                    },
                    BoolAst::Lit {
                        positive: false,
                        is_next: false,
                        atom_idx: d.atom_slots[j],
                    },
                ]));
            }
        }
    }
    out
}

fn assert_ast<E: EmitterEnv>(
    emitter: &mut CnfEmitter<'_, E>,
    ast: &BoolAst,
    t: usize,
) -> Result<(), String> {
    let nnf = to_nnf(ast, false);
    emitter.emit_implies(&[], &nnf, t)
}

fn assert_list<E: EmitterEnv>(
    emitter: &mut CnfEmitter<'_, E>,
    exprs: &[BoolAst],
    t: usize,
) -> Result<(), String> {
    for e in exprs {
        assert_ast(emitter, e, t)?;
    }
    Ok(())
}

fn emit_and_def<E: EmitterEnv>(emitter: &mut CnfEmitter<'_, E>, lits: &[i32]) -> i32 {
    let z = emitter.fresh();
    if lits.is_empty() {
        emitter.clauses.push(vec![z]);
        return z;
    }
    let mut back = Vec::with_capacity(lits.len() + 1);
    back.push(z);
    for &l in lits {
        emitter.clauses.push(vec![-z, l]);
        back.push(-l);
    }
    emitter.clauses.push(back);
    z
}

fn emit_or_def<E: EmitterEnv>(emitter: &mut CnfEmitter<'_, E>, lits: &[i32]) -> i32 {
    let z = emitter.fresh();
    if lits.is_empty() {
        emitter.clauses.push(vec![-z]);
        return z;
    }
    let mut fwd = Vec::with_capacity(lits.len() + 1);
    fwd.push(-z);
    for &l in lits {
        emitter.clauses.push(vec![z, -l]);
        fwd.push(l);
    }
    emitter.clauses.push(fwd);
    z
}

fn emit_xor_def<E: EmitterEnv>(emitter: &mut CnfEmitter<'_, E>, a: i32, b: i32) -> i32 {
    let z = emitter.fresh();
    emitter.clauses.push(vec![-z, a, b]);
    emitter.clauses.push(vec![-z, -a, -b]);
    emitter.clauses.push(vec![z, a, -b]);
    emitter.clauses.push(vec![z, -a, b]);
    z
}

fn emit_states_differ<E: EmitterEnv>(
    emitter: &mut CnfEmitter<'_, E>,
    width: usize,
    layer_a: usize,
    layer_b: usize,
) -> Result<i32, String> {
    let mut xors = Vec::with_capacity(width);
    for j in 0..width {
        let va = checked_vid(layer_a * width + j + 1)?;
        let vb = checked_vid(layer_b * width + j + 1)?;
        xors.push(emit_xor_def(emitter, va, vb));
    }
    Ok(emit_or_def(emitter, &xors))
}

fn emit_state_set_lit<E: EmitterEnv>(
    emitter: &mut CnfEmitter<'_, E>,
    width: usize,
    states: &[Vec<bool>],
    layer: usize,
) -> Result<i32, String> {
    let mut cubes = Vec::with_capacity(states.len());
    for bits in states {
        let mut lits = Vec::with_capacity(width);
        for (j, &b) in bits.iter().enumerate() {
            let v = checked_vid(layer * width + j + 1)?;
            lits.push(if b { v } else { -v });
        }
        cubes.push(emit_and_def(emitter, &lits));
    }
    Ok(emit_or_def(emitter, &cubes))
}

fn init_ast(spec: &Spec) -> BoolAst {
    make_and(spec.inits.iter().chain(&spec.rules).cloned().collect())
}

fn action_rel_ast(model: &Model, label: &str) -> Result<BoolAst, String> {
    let name = &model.sem.transitions[model.actions[label]].name;
    let act = model
        .spec
        .actions
        .iter()
        .find(|a| &a.name == name)
        .ok_or_else(|| format!("diff certify: missing action {name:?} in spec"))?;
    let mut parts = Vec::with_capacity(model.spec.transitions.len() + model.spec.rules.len() + 2);
    parts.extend(model.spec.transitions.iter().cloned());
    parts.push(act.guard.clone());
    parts.push(act.effect.clone());
    for r in &model.spec.rules {
        parts.push(shift_to_next(r)?);
    }
    Ok(make_and(parts))
}

fn allow_ast_for(rules: &[Allowance], dir: Direction, label: &str) -> Result<BoolAst, String> {
    let mut items = Vec::new();
    for r in rules {
        if r.direction == dir && r.action == label {
            items.push(make_and(vec![r.pre_ast.clone(), shift_to_next(&r.post_ast)?]));
        }
    }
    Ok(make_or(items))
}

struct CompiledActions {
    old_rels: Vec<BoolAst>,
    new_rels: Vec<BoolAst>,
    allow_rem: Vec<BoolAst>,
    allow_add: Vec<BoolAst>,
}

impl CompiledActions {
    fn build(old: &Model, new: &Model, rules: &[Allowance]) -> Result<Self, String> {
        let n = old.actions.len();
        let mut old_rels = Vec::with_capacity(n);
        let mut new_rels = Vec::with_capacity(n);
        let mut allow_rem = Vec::with_capacity(n);
        let mut allow_add = Vec::with_capacity(n);
        for label in old.actions.keys() {
            old_rels.push(action_rel_ast(old, label)?);
            new_rels.push(action_rel_ast(new, label)?);
            allow_rem.push(allow_ast_for(rules, Direction::Removed, label)?);
            allow_add.push(allow_ast_for(rules, Direction::Added, label)?);
        }
        Ok(Self {
            old_rels,
            new_rels,
            allow_rem,
            allow_add,
        })
    }
}

pub(super) fn check_spec_atom_alignment(old: &Spec, new: &Spec) -> Result<(), String> {
    if old.num_atoms != new.num_atoms || old.decls.len() != new.decls.len() {
        return Err("internal state atom layout mismatch between old and new".into());
    }
    for (a, b) in old.decls.iter().zip(&new.decls) {
        if a.name != b.name
            || a.kind != b.kind
            || a.values != b.values
            || a.atom_slots != b.atom_slots
        {
            return Err("internal state atom layout mismatch between old and new".into());
        }
    }
    Ok(())
}

fn build_init_diff_cnf(old: &Model, new: &Model) -> Result<CompiledCnf, String> {
    let width = old.spec.num_atoms;
    let env = PairEnv {
        width,
        pairs: vec![(0, 0)],
    };
    let mut emitter = CnfEmitter::new(checked_vid(width + 1)?, &env);
    assert_list(&mut emitter, &domain_exprs(&old.spec), 0)?;
    let l_old = emitter.tseitin_bool(&init_ast(&old.spec), 0)?;
    let l_new = emitter.tseitin_bool(&init_ast(&new.spec), 0)?;
    let diff = emit_xor_def(&mut emitter, l_old, l_new);
    emitter.clauses.push(vec![diff]);
    Ok(CompiledCnf {
        steps: 0,
        num_atoms: width,
        num_vars: (emitter.next_id - 1) as usize,
        clauses: emitter.clauses,
        loop_vars: vec![],
    })
}

fn build_closure_init_cnf(
    old: &Model,
    new: &Model,
    states: &[Vec<bool>],
) -> Result<CompiledCnf, String> {
    let width = old.spec.num_atoms;
    let env = PairEnv {
        width,
        pairs: vec![(0, 0)],
    };
    let mut emitter = CnfEmitter::new(checked_vid(width + 1)?, &env);
    assert_list(&mut emitter, &domain_exprs(&old.spec), 0)?;
    assert_ast(&mut emitter, &init_ast(&old.spec), 0)?;
    assert_ast(&mut emitter, &init_ast(&new.spec), 0)?;
    let in_r = emit_state_set_lit(&mut emitter, width, states, 0)?;
    emitter.clauses.push(vec![-in_r]);
    Ok(CompiledCnf {
        steps: 0,
        num_atoms: width,
        num_vars: (emitter.next_id - 1) as usize,
        clauses: emitter.clauses,
        loop_vars: vec![],
    })
}

fn build_closure_step_cnf(
    old: &Model,
    acts: &CompiledActions,
    states: &[Vec<bool>],
) -> Result<CompiledCnf, String> {
    let width = old.spec.num_atoms;
    let env = PairEnv {
        width,
        pairs: vec![(0, 0), (1, 1), (0, 1)],
    };
    let mut emitter = CnfEmitter::new(checked_vid(2 * width + 1)?, &env);
    let dom = domain_exprs(&old.spec);
    assert_list(&mut emitter, &dom, 0)?;
    assert_list(&mut emitter, &dom, 1)?;
    let in_r0 = emit_state_set_lit(&mut emitter, width, states, 0)?;
    let in_r1 = emit_state_set_lit(&mut emitter, width, states, 1)?;
    emitter.clauses.push(vec![in_r0]);
    emitter.clauses.push(vec![-in_r1]);
    let mut both_lits = Vec::with_capacity(acts.old_rels.len());
    for i in 0..acts.old_rels.len() {
        let l_old = emitter.tseitin_bool(&acts.old_rels[i], 2)?;
        let l_new = emitter.tseitin_bool(&acts.new_rels[i], 2)?;
        both_lits.push(emit_and_def(&mut emitter, &[l_old, l_new]));
    }
    emitter.clauses.push(both_lits);
    Ok(CompiledCnf {
        steps: 1,
        num_atoms: width,
        num_vars: (emitter.next_id - 1) as usize,
        clauses: emitter.clauses,
        loop_vars: vec![],
    })
}

fn emit_disallowed_step(
    emitter: &mut CnfEmitter<'_, PairEnv>,
    width: usize,
    old_layer: usize,
    new_layer: usize,
    pair_old: usize,
    pair_new: usize,
    acts: &CompiledActions,
) -> Result<(), String> {
    let l_diff = emit_states_differ(emitter, width, old_layer, new_layer)?;
    let mut disallowed = Vec::with_capacity(acts.old_rels.len() * 3);
    for i in 0..acts.old_rels.len() {
        let l_old_on_old = emitter.tseitin_bool(&acts.old_rels[i], pair_old)?;
        let l_new_on_old = emitter.tseitin_bool(&acts.new_rels[i], pair_old)?;
        let l_new_on_new = emitter.tseitin_bool(&acts.new_rels[i], pair_new)?;
        let l_old_on_new = emitter.tseitin_bool(&acts.old_rels[i], pair_new)?;
        let l_allow_rem = emitter.tseitin_bool(&acts.allow_rem[i], pair_old)?;
        let l_allow_add = emitter.tseitin_bool(&acts.allow_add[i], pair_new)?;
        let d1 = emit_and_def(emitter, &[l_old_on_old, -l_new_on_old, -l_allow_rem]);
        let d2 = emit_and_def(emitter, &[l_new_on_new, -l_old_on_new, -l_allow_add]);
        let d3 = emit_and_def(emitter, &[l_old_on_old, l_new_on_new, l_diff]);
        disallowed.push(d1);
        disallowed.push(d2);
        disallowed.push(d3);
    }
    emitter.clauses.push(disallowed);
    Ok(())
}

fn build_closure_out_of_scope_cnf(
    old: &Model,
    new: &Model,
    acts: &CompiledActions,
    states: &[Vec<bool>],
) -> Result<CompiledCnf, String> {
    let width = old.spec.num_atoms;
    // Layers: 0 = common pre-state s, 1 = s_old, 2 = s_new.
    let env = PairEnv {
        width,
        pairs: vec![(0, 0), (1, 1), (2, 2), (0, 1), (0, 2)],
    };
    let mut emitter = CnfEmitter::new(checked_vid(3 * width + 1)?, &env);
    let dom = domain_exprs(&old.spec);
    assert_list(&mut emitter, &dom, 0)?;
    assert_list(&mut emitter, &dom, 1)?;
    assert_list(&mut emitter, &dom, 2)?;
    let in_r0 = emit_state_set_lit(&mut emitter, width, states, 0)?;
    emitter.clauses.push(vec![in_r0]);
    assert_list(&mut emitter, &old.spec.rules, 0)?;
    assert_list(&mut emitter, &new.spec.rules, 0)?;
    emit_disallowed_step(&mut emitter, width, 1, 2, 3, 4, acts)?;
    Ok(CompiledCnf {
        steps: 1,
        num_atoms: width,
        num_vars: (emitter.next_id - 1) as usize,
        clauses: emitter.clauses,
        loop_vars: vec![],
    })
}

fn build_bounded_step_cnf(
    old: &Model,
    new: &Model,
    acts: &CompiledActions,
    k: usize,
) -> Result<CompiledCnf, String> {
    debug_assert!(k >= 1);
    let width = old.spec.num_atoms;
    // Layers: 0..=k-1 common prefix, k = s_old, k+1 = s_new.
    let layers = k + 2;
    let old_layer = k;
    let new_layer = k + 1;
    let mut pairs = Vec::with_capacity(layers + k + 1);
    for l in 0..layers {
        pairs.push((l, l));
    }
    let step_pair_base = pairs.len();
    for t in 0..(k - 1) {
        pairs.push((t, t + 1));
    }
    let pair_old = pairs.len();
    pairs.push((k - 1, old_layer));
    let pair_new = pairs.len();
    pairs.push((k - 1, new_layer));

    let env = PairEnv { width, pairs };
    let mut emitter = CnfEmitter::new(checked_vid(layers * width + 1)?, &env);
    let dom = domain_exprs(&old.spec);
    for l in 0..layers {
        assert_list(&mut emitter, &dom, l)?;
    }
    assert_ast(&mut emitter, &init_ast(&old.spec), 0)?;
    assert_ast(&mut emitter, &init_ast(&new.spec), 0)?;
    for t in 0..(k - 1) {
        let p = step_pair_base + t;
        let mut both_lits = Vec::with_capacity(acts.old_rels.len());
        for i in 0..acts.old_rels.len() {
            let l_old = emitter.tseitin_bool(&acts.old_rels[i], p)?;
            let l_new = emitter.tseitin_bool(&acts.new_rels[i], p)?;
            both_lits.push(emit_and_def(&mut emitter, &[l_old, l_new]));
        }
        emitter.clauses.push(both_lits);
    }
    emit_disallowed_step(
        &mut emitter,
        width,
        old_layer,
        new_layer,
        pair_old,
        pair_new,
        acts,
    )?;
    Ok(CompiledCnf {
        steps: k,
        num_atoms: width,
        num_vars: (emitter.next_id - 1) as usize,
        clauses: emitter.clauses,
        loop_vars: vec![],
    })
}

fn check_obligation(
    cfg: &SolverConfig,
    kind: &'static str,
    name: &str,
    cnf: &CompiledCnf,
) -> Result<Option<CertOutcome>, String> {
    match solve_and_certify(cfg, cnf).map_err(|e| e.message().to_string())? {
        SolveOutcome::Unsat(_) => Ok(None),
        SolveOutcome::Rejected(detail) => Ok(Some(CertOutcome::Rejected {
            kind,
            detail: format!("xiryu-kernel rejected DRAT proof for {name}: {detail}"),
        })),
        SolveOutcome::Sat(_) => Err(format!(
            "DOMAIN MISMATCH: out-of-scope difference obligation {name} was SAT after explicit search found none"
        )),
    }
}

pub(super) fn certify_inductive_closure(
    cfg: &SolverConfig,
    old: &Model,
    new: &Model,
    rules: &[Allowance],
    common_states: &[Vec<bool>],
    max_checked_step: usize,
) -> Result<CertOutcome, String> {
    if common_states.len() > MAX_CERT_CLOSURE_STATES {
        return Ok(CertOutcome::NotRun {
            detail: format!(
                "common state space ({} states) exceeds inductive closure certificate limit ({MAX_CERT_CLOSURE_STATES})",
                common_states.len()
            ),
        });
    }
    let kind = "inductive_closure";
    let acts = CompiledActions::build(old, new, rules)?;
    let obligations = [
        ("InitDiff", build_init_diff_cnf(old, new)?),
        (
            "ClosureInit",
            build_closure_init_cnf(old, new, common_states)?,
        ),
        (
            "ClosureStep",
            build_closure_step_cnf(old, &acts, common_states)?,
        ),
        (
            "OutOfScopeDiff",
            build_closure_out_of_scope_cnf(old, new, &acts, common_states)?,
        ),
    ];
    for (name, cnf) in &obligations {
        if let Some(rej) = check_obligation(cfg, kind, name, cnf)? {
            return Ok(rej);
        }
    }
    Ok(CertOutcome::Accepted {
        kind,
        checked_steps: Some(max_checked_step),
        obligations: obligations.len(),
        detail: format!(
            "xiryu-kernel accepted {} DRAT proofs certifying inductive closure over {} common states and absence of out-of-scope first divergences",
            obligations.len(),
            common_states.len()
        ),
    })
}

pub(super) fn certify_bounded_bmc(
    cfg: &SolverConfig,
    old: &Model,
    new: &Model,
    rules: &[Allowance],
    depth_limit: usize,
) -> Result<CertOutcome, String> {
    if depth_limit > MAX_CERT_BMC_DEPTH {
        return Ok(CertOutcome::NotRun {
            detail: format!(
                "depth limit ({depth_limit}) exceeds bounded DRAT certificate limit ({MAX_CERT_BMC_DEPTH})"
            ),
        });
    }
    let kind = "bounded_bmc";
    let acts = CompiledActions::build(old, new, rules)?;
    let init_cnf = build_init_diff_cnf(old, new)?;
    if let Some(rej) = check_obligation(cfg, kind, "InitDiff", &init_cnf)? {
        return Ok(rej);
    }
    for k in 1..=depth_limit {
        let cnf = build_bounded_step_cnf(old, new, &acts, k)?;
        let name = format!("BoundedOutOfScopeDiff(step={k})");
        if let Some(rej) = check_obligation(cfg, kind, &name, &cnf)? {
            return Ok(rej);
        }
    }
    let obligations = depth_limit + 1;
    Ok(CertOutcome::Accepted {
        kind,
        checked_steps: Some(depth_limit),
        obligations,
        detail: format!(
            "xiryu-kernel accepted {obligations} DRAT proofs certifying no out-of-scope first divergence within steps 0..={depth_limit} (steps > {depth_limit} unchecked)"
        ),
    })
}
