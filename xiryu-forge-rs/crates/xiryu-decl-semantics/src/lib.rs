//! Path B independent `BSemantics` builder for declarative DSFL specs.
//! Physically isolated from Path A (`xiryu-decl-xry`): depends ONLY on `xiryu-decl-ir`.

pub mod sequence_impl;
pub mod sequence_spec;
pub mod sym_write_impl;
pub mod sym_write_spec;

use std::collections::{HashMap, HashSet};
use std::fmt::Write as _;

use crate::sequence_impl::DefaultPathBSequenceLowerer;
use crate::sequence_spec::PathBSequenceLowerer;
use crate::sym_write_impl::DefaultPathBSymWriteLowerer;
use crate::sym_write_spec::PathBSymWriteLowerer;

use xiryu_decl_ir::expr::cmp_int_domain;
use xiryu_decl_ir::schema::MAX_INT_CMP_PRODUCT;
use xiryu_decl_ir::{
    BoolExpr, DeclError, DeclarativeSpec, EnumOperand, FairImpItem, FairItem, IntExpr,
    SymIndexAxis, SymIndexVal, SymLookup, VarDecl, VarKind, VarValues, MAX_SYM_INDEX_PRODUCT,
};

#[derive(Debug, Clone, PartialEq, Eq)]
pub enum SemVal {
    Bool(bool),
    Str(String),
    Int(i64),
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct SemVar {
    pub name: String,
    pub kind: String,
    pub values: Vec<SemVal>,
    pub label: String,
    pub value_labels: Vec<String>,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub enum SemExpr {
    Const(bool),
    Cur(String, SemVal),
    Next(String, SemVal),
    Action(String),
    Not(Box<SemExpr>),
    And(Vec<SemExpr>),
    Or(Vec<SemExpr>),
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct SemTransition {
    pub name: String,
    pub label: String,
    pub rel: SemExpr,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct SemObject {
    pub mode: String,
    pub horizon: usize,
    pub vars: Vec<SemVar>,
    pub init: SemExpr,
    pub assume: SemExpr,
    pub transitions: Vec<SemTransition>,
    pub bad: SemExpr,
    pub eventuallies: Vec<SemExpr>,
    pub always_eventuallies: Vec<(SemExpr, SemExpr)>,
    pub justices: Vec<SemExpr>,
    pub compassions: Vec<(SemExpr, SemExpr)>,
}

pub fn sem_not(e: SemExpr) -> SemExpr {
    match e {
        SemExpr::Const(b) => SemExpr::Const(!b),
        other => SemExpr::Not(Box::new(other)),
    }
}

pub fn sem_and(items: Vec<SemExpr>) -> SemExpr {
    let mut flat: Vec<SemExpr> = Vec::new();
    for x in items {
        match x {
            SemExpr::Const(false) => return SemExpr::Const(false),
            SemExpr::Const(true) => {}
            SemExpr::And(inner) => flat.extend(inner),
            other => flat.push(other),
        }
    }
    if flat.is_empty() {
        SemExpr::Const(true)
    } else if flat.len() == 1 {
        flat.into_iter().next().unwrap()
    } else {
        SemExpr::And(flat)
    }
}

pub fn sem_or(items: Vec<SemExpr>) -> SemExpr {
    let mut flat: Vec<SemExpr> = Vec::new();
    for x in items {
        match x {
            SemExpr::Const(true) => return SemExpr::Const(true),
            SemExpr::Const(false) => {}
            SemExpr::Or(inner) => flat.extend(inner),
            other => flat.push(other),
        }
    }
    if flat.is_empty() {
        SemExpr::Const(false)
    } else if flat.len() == 1 {
        flat.into_iter().next().unwrap()
    } else {
        SemExpr::Or(flat)
    }
}

fn collect_int_vars_domain(e: &IntExpr, out: &mut Vec<(bool, String)>) {
    match e {
        IntExpr::Const(_) => {}
        IntExpr::Var { name, is_next } => {
            let key = (*is_next, name.clone());
            if !out.contains(&key) {
                out.push(key);
            }
        }
        IntExpr::SymLookup(_) => {
            unreachable!("IntExpr::SymLookup must be lowered before collect_int_vars_domain")
        }
        IntExpr::Neg(sub) => collect_int_vars_domain(sub, out),
        IntExpr::Bin { lhs, rhs, .. } => {
            collect_int_vars_domain(lhs, out);
            collect_int_vars_domain(rhs, out);
        }
    }
}

fn eval_int_domain(e: &IntExpr, env: &HashMap<(bool, String), i64>) -> Result<i128, DeclError> {
    match e {
        IntExpr::Const(v) => Ok(i128::from(*v)),
        IntExpr::Var { name, is_next } => Ok(i128::from(env[&(*is_next, name.clone())])),
        IntExpr::SymLookup(_) => {
            unreachable!("IntExpr::SymLookup must be lowered before eval_int_domain")
        }
        IntExpr::Neg(sub) => eval_int_domain(sub, env)?
            .checked_neg()
            .ok_or_else(|| DeclError::spec("integer arithmetic overflow")),
        IntExpr::Bin { op, lhs, rhs } => {
            let lv = eval_int_domain(lhs, env)?;
            let rv = eval_int_domain(rhs, env)?;
            let res = match *op {
                '+' => lv.checked_add(rv),
                '-' => lv.checked_sub(rv),
                '*' => lv.checked_mul(rv),
                _ => unreachable!("unexpected IntExpr op {op}"),
            };
            res.ok_or_else(|| DeclError::spec("integer arithmetic overflow"))
        }
    }
}

fn collect_int_sym_axes_b<'a>(e: &'a IntExpr, out: &mut Vec<&'a SymIndexAxis>) {
    match e {
        IntExpr::Const(_) | IntExpr::Var { .. } => {}
        IntExpr::SymLookup(lk) => {
            for ax in &lk.axes {
                if !out.iter().any(|existing| existing.var == ax.var) {
                    out.push(ax);
                }
            }
        }
        IntExpr::Neg(sub) => collect_int_sym_axes_b(sub, out),
        IntExpr::Bin { lhs, rhs, .. } => {
            collect_int_sym_axes_b(lhs, out);
            collect_int_sym_axes_b(rhs, out);
        }
    }
}

fn lookup_cell_b<'a>(
    lk: &'a SymLookup,
    all_axes: &[&SymIndexAxis],
    tuple_idx: &[usize],
) -> &'a str {
    let mut flat = 0usize;
    for ax in &lk.axes {
        let pos = all_axes
            .iter()
            .position(|a| a.var == ax.var)
            .expect("lookup axis must appear in combined axes");
        flat = flat * ax.values.len() + tuple_idx[pos];
    }
    &lk.cells[flat]
}

fn subst_int_sym_b(
    e: &IntExpr,
    all_axes: &[&SymIndexAxis],
    tuple_idx: &[usize],
) -> IntExpr {
    match e {
        IntExpr::Const(v) => IntExpr::Const(*v),
        IntExpr::Var { name, is_next } => IntExpr::Var {
            name: name.clone(),
            is_next: *is_next,
        },
        IntExpr::SymLookup(lk) => IntExpr::Var {
            name: lookup_cell_b(lk, all_axes, tuple_idx).to_string(),
            is_next: lk.is_next,
        },
        IntExpr::Neg(sub) => IntExpr::Neg(Box::new(subst_int_sym_b(sub, all_axes, tuple_idx))),
        IntExpr::Bin { op, lhs, rhs } => IntExpr::Bin {
            op: *op,
            lhs: Box::new(subst_int_sym_b(lhs, all_axes, tuple_idx)),
            rhs: Box::new(subst_int_sym_b(rhs, all_axes, tuple_idx)),
        },
    }
}

/// Path B independent conjunctive implication case-split over `axes`:
/// `⋀_k ((⋀_i idx_i == val_{k,i}) -> body_k) ≡ ⋀_k (⋁_i ¬(idx_i == val_{k,i}) ∨ body_k)`.
fn lower_sym_implications_b(
    axes: &[&SymIndexAxis],
    spec: &DeclarativeSpec,
    mut body_fn: impl FnMut(&[usize]) -> Result<SemExpr, DeclError>,
) -> Result<SemExpr, DeclError> {
    let mut total: usize = 1;
    for ax in axes {
        match total.checked_mul(ax.values.len()) {
            Some(n) if n <= MAX_SYM_INDEX_PRODUCT => total = n,
            _ => {
                return Err(DeclError::limit(format!(
                    "symbolic index Cartesian product exceeds limit ({MAX_SYM_INDEX_PRODUCT})"
                )));
            }
        }
    }
    let mut conjuncts = Vec::with_capacity(total);
    let mut tuple_idx = vec![0usize; axes.len()];
    for _ in 0..total {
        let mut disj = Vec::with_capacity(axes.len() + 1);
        for (ax, &vi) in axes.iter().zip(tuple_idx.iter()) {
            let xname = spec.decl(&ax.var).xry_name.clone();
            let val = match &ax.values[vi] {
                SymIndexVal::Enum(ev) => SemVal::Str(format!("ev_{ev}")),
                SymIndexVal::Int(iv) => SemVal::Int(*iv),
            };
            disj.push(sem_not(SemExpr::Cur(xname, val)));
        }
        disj.push(body_fn(&tuple_idx)?);
        conjuncts.push(sem_or(disj));
        for p in (0..axes.len()).rev() {
            tuple_idx[p] += 1;
            if tuple_idx[p] < axes[p].values.len() {
                break;
            }
            tuple_idx[p] = 0;
        }
    }
    Ok(sem_and(conjuncts))
}

fn lower_enum_eq_enum_b(
    var1: &str,
    is_next1: bool,
    var2: &str,
    is_next2: bool,
    positive: bool,
    spec: &DeclarativeSpec,
) -> SemExpr {
    let d1 = spec.decl(var1);
    let d2 = spec.decl(var2);
    let VarValues::Strings(ref xvals) = d1.xry_values else {
        unreachable!()
    };
    let disj = sem_or(
        xvals
            .iter()
            .map(|xv| {
                let a1 = if is_next1 {
                    SemExpr::Next(d1.xry_name.clone(), SemVal::Str(xv.clone()))
                } else {
                    SemExpr::Cur(d1.xry_name.clone(), SemVal::Str(xv.clone()))
                };
                let a2 = if is_next2 {
                    SemExpr::Next(d2.xry_name.clone(), SemVal::Str(xv.clone()))
                } else {
                    SemExpr::Cur(d2.xry_name.clone(), SemVal::Str(xv.clone()))
                };
                sem_and(vec![a1, a2])
            })
            .collect(),
    );
    if positive { disj } else { sem_not(disj) }
}

fn lower_int_cmp_to_b(
    op: &str,
    lhs: &IntExpr,
    rhs: &IntExpr,
    spec: &DeclarativeSpec,
) -> Result<SemExpr, DeclError> {
    let mut vars_used: Vec<(bool, String)> = Vec::new();
    collect_int_vars_domain(lhs, &mut vars_used);
    collect_int_vars_domain(rhs, &mut vars_used);
    if vars_used.is_empty() {
        let empty = HashMap::new();
        return Ok(SemExpr::Const(cmp_int_domain(
            op,
            eval_int_domain(lhs, &empty)?,
            eval_int_domain(rhs, &empty)?,
        )));
    }

    let mut product: usize = 1;
    let mut ranges: Vec<&[i64]> = Vec::with_capacity(vars_used.len());
    for (_, vname) in &vars_used {
        let VarValues::Ints(ref vals) = spec.decl(vname).values else {
            unreachable!("IntCmp var without Ints values")
        };
        ranges.push(vals.as_slice());
        product = product.saturating_mul(vals.len());
        if product > MAX_INT_CMP_PRODUCT {
            return Err(DeclError::limit(format!(
                "integer comparison covers {product} combinations (> MAX_INT_CMP_PRODUCT={MAX_INT_CMP_PRODUCT})"
            )));
        }
    }

    let mut sat_conj: Vec<SemExpr> = Vec::new();
    let mut env: HashMap<(bool, String), i64> = HashMap::new();
    let mut atoms: Vec<SemExpr> = Vec::new();

    #[allow(clippy::too_many_arguments)]
    fn enum_combos(
        idx: usize,
        vars_used: &[(bool, String)],
        ranges: &[&[i64]],
        op: &str,
        lhs: &IntExpr,
        rhs: &IntExpr,
        spec: &DeclarativeSpec,
        env: &mut HashMap<(bool, String), i64>,
        atoms: &mut Vec<SemExpr>,
        sat_conj: &mut Vec<SemExpr>,
    ) -> Result<(), DeclError> {
        if idx == vars_used.len() {
            if cmp_int_domain(op, eval_int_domain(lhs, env)?, eval_int_domain(rhs, env)?) {
                sat_conj.push(sem_and(atoms.clone()));
            }
            return Ok(());
        }
        let (is_nxt, ref vname) = vars_used[idx];
        let xname = spec.decl(vname).xry_name.clone();
        for &val in ranges[idx] {
            env.insert((is_nxt, vname.clone()), val);
            let node = if is_nxt {
                SemExpr::Next(xname.clone(), SemVal::Int(val))
            } else {
                SemExpr::Cur(xname.clone(), SemVal::Int(val))
            };
            atoms.push(node);
            enum_combos(
                idx + 1,
                vars_used,
                ranges,
                op,
                lhs,
                rhs,
                spec,
                env,
                atoms,
                sat_conj,
            )?;
            atoms.pop();
            env.remove(&(is_nxt, vname.clone()));
        }
        Ok(())
    }

    enum_combos(
        0,
        &vars_used,
        &ranges,
        op,
        lhs,
        rhs,
        spec,
        &mut env,
        &mut atoms,
        &mut sat_conj,
    )?;
    Ok(sem_or(sat_conj))
}

fn unchanged_var_b(d: &VarDecl) -> SemExpr {
    match d.kind {
        VarKind::Flag | VarKind::Var => sem_or(vec![
            sem_and(vec![
                SemExpr::Cur(d.xry_name.clone(), SemVal::Bool(true)),
                SemExpr::Next(d.xry_name.clone(), SemVal::Bool(true)),
            ]),
            sem_and(vec![
                SemExpr::Cur(d.xry_name.clone(), SemVal::Bool(false)),
                SemExpr::Next(d.xry_name.clone(), SemVal::Bool(false)),
            ]),
        ]),
        VarKind::Counter | VarKind::Int => {
            unreachable!("unchanged_var_b uses xry_values for enums or ints; handle ints cleanly")
        }
        VarKind::State | VarKind::Enum | VarKind::Record => {
            let VarValues::Strings(ref xvals) = d.xry_values else {
                unreachable!()
            };
            let pairs = xvals
                .iter()
                .map(|xv| {
                    sem_and(vec![
                        SemExpr::Cur(d.xry_name.clone(), SemVal::Str(xv.clone())),
                        SemExpr::Next(d.xry_name.clone(), SemVal::Str(xv.clone())),
                    ])
                })
                .collect();
            sem_or(pairs)
        }
    }
}

fn unchanged_decl_b(d: &VarDecl) -> SemExpr {
    match d.kind {
        VarKind::Counter | VarKind::Int => {
            let VarValues::Ints(ref ivals) = d.values else {
                unreachable!()
            };
            let pairs = ivals
                .iter()
                .map(|&iv| {
                    sem_and(vec![
                        SemExpr::Cur(d.xry_name.clone(), SemVal::Int(iv)),
                        SemExpr::Next(d.xry_name.clone(), SemVal::Int(iv)),
                    ])
                })
                .collect();
            sem_or(pairs)
        }
        _ => unchanged_var_b(d),
    }
}

pub fn expr_to_b(e: &BoolExpr, spec: &DeclarativeSpec) -> Result<SemExpr, DeclError> {
    Ok(match e {
        BoolExpr::Const(v) => SemExpr::Const(*v),
        BoolExpr::StateEq {
            state,
            positive,
            is_next,
        } => {
            let xname = spec.decl("state").xry_name.clone();
            let val = SemVal::Str(format!("st_{state}"));
            let atom = if *is_next {
                SemExpr::Next(xname, val)
            } else {
                SemExpr::Cur(xname, val)
            };
            if *positive { atom } else { sem_not(atom) }
        }
        BoolExpr::BoolRef {
            name,
            positive,
            is_next,
        } => {
            let xname = spec.decl(name).xry_name.clone();
            let val = SemVal::Bool(*positive);
            if *is_next {
                SemExpr::Next(xname, val)
            } else {
                SemExpr::Cur(xname, val)
            }
        }
        BoolExpr::SymBoolRef { lookup } => {
            let axes: Vec<&SymIndexAxis> = lookup.axes.iter().collect();
            lower_sym_implications_b(&axes, spec, |tidx| {
                let dn = lookup_cell_b(lookup, &axes, tidx);
                let xname = spec.decl(dn).xry_name.clone();
                Ok(if lookup.is_next {
                    SemExpr::Next(xname, SemVal::Bool(true))
                } else {
                    SemExpr::Cur(xname, SemVal::Bool(true))
                })
            })?
        }
        BoolExpr::EnumEq {
            var,
            value,
            positive,
            is_next,
        } => {
            let xname = spec.decl(var).xry_name.clone();
            let val = SemVal::Str(format!("ev_{value}"));
            let atom = if *is_next {
                SemExpr::Next(xname, val)
            } else {
                SemExpr::Cur(xname, val)
            };
            if *positive { atom } else { sem_not(atom) }
        }
        BoolExpr::SymEnumEq {
            lookup,
            value,
            positive,
        } => {
            let axes: Vec<&SymIndexAxis> = lookup.axes.iter().collect();
            let target = SemVal::Str(format!("ev_{value}"));
            lower_sym_implications_b(&axes, spec, |tidx| {
                let dn = lookup_cell_b(lookup, &axes, tidx);
                let xname = spec.decl(dn).xry_name.clone();
                let atom = if lookup.is_next {
                    SemExpr::Next(xname, target.clone())
                } else {
                    SemExpr::Cur(xname, target.clone())
                };
                Ok(if *positive { atom } else { sem_not(atom) })
            })?
        }
        BoolExpr::EnumEqEnum {
            var1,
            var2,
            positive,
            is_next1,
            is_next2,
        } => lower_enum_eq_enum_b(var1, *is_next1, var2, *is_next2, *positive, spec),
        BoolExpr::SymEnumEqOp { lhs, rhs, positive } => {
            let mut axes: Vec<&SymIndexAxis> = Vec::new();
            for op in [lhs, rhs] {
                if let EnumOperand::Sym(lk) = op {
                    for ax in &lk.axes {
                        if !axes.iter().any(|existing| existing.var == ax.var) {
                            axes.push(ax);
                        }
                    }
                }
            }
            lower_sym_implications_b(&axes, spec, |tidx| {
                let (v1, n1) = match lhs {
                    EnumOperand::Var { name, is_next } => (name.as_str(), *is_next),
                    EnumOperand::Sym(lk) => (lookup_cell_b(lk, &axes, tidx), lk.is_next),
                };
                let (v2, n2) = match rhs {
                    EnumOperand::Var { name, is_next } => (name.as_str(), *is_next),
                    EnumOperand::Sym(lk) => (lookup_cell_b(lk, &axes, tidx), lk.is_next),
                };
                Ok(lower_enum_eq_enum_b(v1, n1, v2, n2, *positive, spec))
            })?
        }
        BoolExpr::RecEqUser {
            slot,
            user,
            positive,
            is_next,
        } => {
            let xname = spec.decl(slot).xry_name.clone();
            let val = SemVal::Str(format!("u_{user}"));
            let atom = if *is_next {
                SemExpr::Next(xname, val)
            } else {
                SemExpr::Cur(xname, val)
            };
            if *positive { atom } else { sem_not(atom) }
        }
        BoolExpr::RecEqRec {
            slot1,
            slot2,
            positive,
            is_next1,
            is_next2,
        } => {
            let d1 = spec.decl(slot1);
            let d2 = spec.decl(slot2);
            let VarValues::Strings(ref xvals) = d1.xry_values else {
                unreachable!()
            };
            let disj = sem_or(
                xvals
                    .iter()
                    .map(|xv| {
                        let a1 = if *is_next1 {
                            SemExpr::Next(d1.xry_name.clone(), SemVal::Str(xv.clone()))
                        } else {
                            SemExpr::Cur(d1.xry_name.clone(), SemVal::Str(xv.clone()))
                        };
                        let a2 = if *is_next2 {
                            SemExpr::Next(d2.xry_name.clone(), SemVal::Str(xv.clone()))
                        } else {
                            SemExpr::Cur(d2.xry_name.clone(), SemVal::Str(xv.clone()))
                        };
                        sem_and(vec![a1, a2])
                    })
                    .collect(),
            );
            if *positive { disj } else { sem_not(disj) }
        }
        BoolExpr::RecHasRole {
            slot,
            role,
            positive,
            is_next,
        } => {
            let xname = spec.decl(slot).xry_name.clone();
            let holders: Vec<SemExpr> = spec
                .users
                .iter()
                .filter(|(_, rlist)| rlist.iter().any(|r| r == role))
                .map(|(u, _)| {
                    let val = SemVal::Str(format!("u_{u}"));
                    if *is_next {
                        SemExpr::Next(xname.clone(), val)
                    } else {
                        SemExpr::Cur(xname.clone(), val)
                    }
                })
                .collect();
            let disj = sem_or(holders);
            if *positive { disj } else { sem_not(disj) }
        }
        BoolExpr::ActorEqSlot { .. } => {
            unreachable!("ActorEqSlot must be substituted before build_semantics")
        }
        BoolExpr::IntCmp { op, lhs, rhs } => {
            let mut axes: Vec<&SymIndexAxis> = Vec::new();
            collect_int_sym_axes_b(lhs, &mut axes);
            collect_int_sym_axes_b(rhs, &mut axes);
            if axes.is_empty() {
                lower_int_cmp_to_b(op, lhs, rhs, spec)?
            } else {
                lower_sym_implications_b(&axes, spec, |tidx| {
                    let l_sub = subst_int_sym_b(lhs, &axes, tidx);
                    let r_sub = subst_int_sym_b(rhs, &axes, tidx);
                    lower_int_cmp_to_b(op, &l_sub, &r_sub, spec)
                })?
            }
        }
        BoolExpr::Unchanged(names) => {
            let parts = names
                .iter()
                .map(|n| unchanged_decl_b(spec.decl(n)))
                .collect();
            sem_and(parts)
        }
        BoolExpr::Not(sub) => sem_not(expr_to_b(sub, spec)?),
        BoolExpr::And(items) => {
            let mut out = Vec::with_capacity(items.len());
            for it in items {
                out.push(expr_to_b(it, spec)?);
            }
            sem_and(out)
        }
        BoolExpr::Or(items) => {
            let mut out = Vec::with_capacity(items.len());
            for it in items {
                out.push(expr_to_b(it, spec)?);
            }
            sem_or(out)
        }
        BoolExpr::Imp(lhs, rhs) => sem_or(vec![
            sem_not(expr_to_b(lhs, spec)?),
            expr_to_b(rhs, spec)?,
        ]),
        BoolExpr::Iff(lhs, rhs) => {
            let lb = expr_to_b(lhs, spec)?;
            let rb = expr_to_b(rhs, spec)?;
            sem_or(vec![
                sem_and(vec![lb.clone(), rb.clone()]),
                sem_and(vec![sem_not(lb), sem_not(rb)]),
            ])
        }
    })
}

/// Independently lower a `DeclarativeSpec` into Path B `SemObject`.
pub fn build_semantics(spec: &DeclarativeSpec) -> Result<SemObject, DeclError> {
    if !spec.sequences.is_empty() {
        return DefaultPathBSequenceLowerer.build_semantics_with_sequences(spec, &spec.sequences);
    }
    let mut vars: Vec<SemVar> = Vec::with_capacity(spec.decls.len());
    for d in &spec.decls {
        match d.kind {
            VarKind::Flag | VarKind::Var => vars.push(SemVar {
                name: d.xry_name.clone(),
                kind: "bool".to_string(),
                values: Vec::new(),
                label: d.display_name.clone().unwrap_or_else(|| d.domain_name.clone()),
                value_labels: Vec::new(),
            }),
            VarKind::Counter | VarKind::Int => {
                let VarValues::Ints(ref ivals) = d.values else {
                    unreachable!()
                };
                vars.push(SemVar {
                    name: d.xry_name.clone(),
                    kind: "int".to_string(),
                    values: ivals.iter().map(|&n| SemVal::Int(n)).collect(),
                    label: d.display_name.clone().unwrap_or_else(|| d.domain_name.clone()),
                    value_labels: Vec::new(),
                });
            }
            VarKind::State | VarKind::Enum | VarKind::Record => {
                let VarValues::Strings(ref xvals) = d.xry_values else {
                    unreachable!()
                };
                let VarValues::Strings(ref labels) = d.values else {
                    unreachable!()
                };
                vars.push(SemVar {
                    name: d.xry_name.clone(),
                    kind: "enum".to_string(),
                    values: xvals.iter().cloned().map(SemVal::Str).collect(),
                    label: d.display_name.clone().unwrap_or_else(|| d.domain_name.clone()),
                    value_labels: labels.clone(),
                });
            }
        }
    }

    let mut init_items = Vec::with_capacity(spec.inits.len());
    for e in &spec.inits {
        init_items.push(expr_to_b(e, spec)?);
    }
    let init = sem_and(init_items);

    let mut assume_items = Vec::with_capacity(spec.assumes.len());
    for e in &spec.assumes {
        assume_items.push(expr_to_b(e, spec)?);
    }
    let assume = sem_and(assume_items);

    let mut trans_items = Vec::with_capacity(spec.raw_trans.len());
    for e in &spec.raw_trans {
        trans_items.push(expr_to_b(e, spec)?);
    }
    let trans_b = sem_and(trans_items);

    let mut transitions: Vec<SemTransition> = Vec::with_capacity(spec.actions.len());
    for act in &spec.actions {
        let mod_set: HashSet<&str> = act.modified.iter().map(String::as_str).collect();
        let mut rel_parts: Vec<SemExpr> = Vec::with_capacity(3 + spec.decls.len() + act.sym_writes.len());
        rel_parts.push(trans_b.clone());
        rel_parts.push(expr_to_b(&act.guard, spec)?);
        rel_parts.push(expr_to_b(&act.effect, spec)?);
        if !act.sym_writes.is_empty() {
            let lowerer = DefaultPathBSymWriteLowerer;
            rel_parts.extend(lowerer.lower_action_sym_frames(spec, &act.sym_writes)?);
        }
        for d in &spec.decls {
            if !mod_set.contains(d.xry_name.as_str()) {
                rel_parts.push(unchanged_decl_b(d));
            }
        }
        transitions.push(SemTransition {
            name: act.xry_name.clone(),
            label: act.label.clone(),
            rel: sem_and(rel_parts),
        });
    }

    if spec.mode == "bmc" || spec.mode == "induction" {
        let mut forbid_items = Vec::with_capacity(spec.forbids.len());
        for e in &spec.forbids {
            forbid_items.push(expr_to_b(e, spec)?);
        }
        let bad = sem_or(forbid_items);
        Ok(SemObject {
            mode: spec.mode.clone(),
            horizon: spec.steps,
            vars,
            init,
            assume,
            transitions,
            bad,
            eventuallies: Vec::new(),
            always_eventuallies: Vec::new(),
            justices: Vec::new(),
            compassions: Vec::new(),
        })
    } else {
        let act_map: HashMap<&str, _> = spec
            .actions
            .iter()
            .map(|a| (a.xry_name.as_str(), a))
            .collect();
        let mut justices: Vec<SemExpr> = Vec::new();
        for f in &spec.fairs {
            match f {
                FairItem::Action(name) => justices.push(SemExpr::Action(name.clone())),
                FairItem::Expr(e) => justices.push(expr_to_b(e, spec)?),
            }
        }
        for wf in &spec.weak_fairs {
            match wf {
                FairImpItem::Action(name) => {
                    let guard_b = expr_to_b(&act_map[name.as_str()].guard, spec)?;
                    justices.push(sem_or(vec![sem_not(guard_b), SemExpr::Action(name.clone())]));
                }
                FairImpItem::Imp(en, tk) => {
                    justices.push(sem_or(vec![
                        sem_not(expr_to_b(en, spec)?),
                        expr_to_b(tk, spec)?,
                    ]));
                }
            }
        }
        let mut compassions: Vec<(SemExpr, SemExpr)> = Vec::new();
        for sf in &spec.strong_fairs {
            match sf {
                FairImpItem::Action(name) => {
                    let guard_b = expr_to_b(&act_map[name.as_str()].guard, spec)?;
                    compassions.push((guard_b, SemExpr::Action(name.clone())));
                }
                FairImpItem::Imp(en, tk) => {
                    compassions.push((expr_to_b(en, spec)?, expr_to_b(tk, spec)?));
                }
            }
        }
        let mut eventuallies = Vec::with_capacity(spec.eventuallies.len());
        for e in &spec.eventuallies {
            eventuallies.push(expr_to_b(e, spec)?);
        }
        let mut always_eventuallies = Vec::with_capacity(spec.always_eventuallies.len());
        for (tr, gl) in &spec.always_eventuallies {
            always_eventuallies.push((expr_to_b(tr, spec)?, expr_to_b(gl, spec)?));
        }
        Ok(SemObject {
            mode: spec.mode.clone(),
            horizon: spec.steps,
            vars,
            init,
            assume,
            transitions,
            bad: SemExpr::Const(false),
            eventuallies,
            always_eventuallies,
            justices,
            compassions,
        })
    }
}

fn push_json_str(s: &str, out: &mut String) {
    out.push('"');
    for ch in s.chars() {
        match ch {
            '"' => out.push_str("\\\""),
            '\\' => out.push_str("\\\\"),
            '\n' => out.push_str("\\n"),
            '\r' => out.push_str("\\r"),
            '\t' => out.push_str("\\t"),
            c if (c as u32) < 0x20 => {
                let _ = write!(out, "\\u{:04x}", c as u32);
            }
            c => out.push(c),
        }
    }
    out.push('"');
}

fn write_val_json(v: &SemVal, out: &mut String) {
    match v {
        SemVal::Bool(b) => out.push_str(if *b { "true" } else { "false" }),
        SemVal::Str(s) => push_json_str(s, out),
        SemVal::Int(n) => {
            let _ = write!(out, "{n}");
        }
    }
}

fn write_expr_json(e: &SemExpr, tv_mode: bool, out: &mut String) {
    match e {
        SemExpr::Const(b) => {
            if tv_mode {
                out.push_str(if *b { "[\"const\",true]" } else { "[\"const\",false]" });
            } else {
                out.push_str(if *b { "true" } else { "false" });
            }
        }
        SemExpr::Cur(v, val) => {
            out.push_str("[\"cur\",");
            push_json_str(v, out);
            out.push(',');
            write_val_json(val, out);
            out.push(']');
        }
        SemExpr::Next(v, val) => {
            out.push_str("[\"next\",");
            push_json_str(v, out);
            out.push(',');
            write_val_json(val, out);
            out.push(']');
        }
        SemExpr::Action(a) => {
            out.push_str("[\"action\",");
            push_json_str(a, out);
            out.push(']');
        }
        SemExpr::Not(sub) => {
            out.push_str("[\"not\",");
            write_expr_json(sub, tv_mode, out);
            out.push(']');
        }
        SemExpr::And(items) | SemExpr::Or(items) => {
            let tag = if matches!(e, SemExpr::And(_)) { "and" } else { "or" };
            out.push('[');
            push_json_str(tag, out);
            out.push(',');
            if tv_mode {
                out.push('[');
            }
            for (i, it) in items.iter().enumerate() {
                if i > 0 {
                    out.push(',');
                }
                write_expr_json(it, tv_mode, out);
            }
            if tv_mode {
                out.push(']');
            }
            out.push(']');
        }
    }
}

impl SemObject {
    /// Serialize into exact Python `domain_tv.parse_semantics` JSON format.
    pub fn to_python_json(&self) -> String {
        self.serialize_json(false)
    }

    /// Serialize into exact Rust `tv::BSemantics::from_json` JSON format.
    pub fn to_tv_json(&self) -> String {
        self.serialize_json(true)
    }

    fn serialize_json(&self, tv_mode: bool) -> String {
        let mut out = String::from("{");
        out.push_str("\"mode\":");
        push_json_str(&self.mode, &mut out);
        let _ = write!(out, ",\"horizon\":{}", self.horizon);

        out.push_str(",\"vars\":[");
        for (i, v) in self.vars.iter().enumerate() {
            if i > 0 {
                out.push(',');
            }
            out.push_str("{\"name\":");
            push_json_str(&v.name, &mut out);
            out.push_str(",\"kind\":");
            push_json_str(&v.kind, &mut out);
            if v.kind != "bool" {
                out.push_str(",\"values\":[");
                for (j, val) in v.values.iter().enumerate() {
                    if j > 0 {
                        out.push(',');
                    }
                    write_val_json(val, &mut out);
                }
                out.push(']');
            }
            out.push_str(",\"label\":");
            push_json_str(&v.label, &mut out);
            if v.kind == "enum" {
                out.push_str(",\"value_labels\":[");
                for (j, lbl) in v.value_labels.iter().enumerate() {
                    if j > 0 {
                        out.push(',');
                    }
                    push_json_str(lbl, &mut out);
                }
                out.push(']');
            }
            out.push('}');
        }
        out.push(']');

        out.push_str(",\"init\":");
        write_expr_json(&self.init, tv_mode, &mut out);
        out.push_str(",\"assume\":");
        write_expr_json(&self.assume, tv_mode, &mut out);

        out.push_str(",\"transitions\":[");
        for (i, tr) in self.transitions.iter().enumerate() {
            if i > 0 {
                out.push(',');
            }
            out.push_str("{\"name\":");
            push_json_str(&tr.name, &mut out);
            out.push_str(",\"label\":");
            push_json_str(&tr.label, &mut out);
            out.push_str(",\"rel\":");
            write_expr_json(&tr.rel, tv_mode, &mut out);
            out.push('}');
        }
        out.push(']');

        out.push_str(",\"bad\":");
        write_expr_json(&self.bad, tv_mode, &mut out);

        if tv_mode || (self.mode != "bmc" && self.mode != "induction") {
            out.push_str(",\"eventuallies\":[");
            for (i, e) in self.eventuallies.iter().enumerate() {
                if i > 0 {
                    out.push(',');
                }
                write_expr_json(e, tv_mode, &mut out);
            }
            out.push_str("],\"always_eventuallies\":[");
            for (i, (tr, gl)) in self.always_eventuallies.iter().enumerate() {
                if i > 0 {
                    out.push(',');
                }
                out.push('[');
                write_expr_json(tr, tv_mode, &mut out);
                out.push(',');
                write_expr_json(gl, tv_mode, &mut out);
                out.push(']');
            }
            out.push_str("],\"justices\":[");
            for (i, e) in self.justices.iter().enumerate() {
                if i > 0 {
                    out.push(',');
                }
                write_expr_json(e, tv_mode, &mut out);
            }
            out.push_str("],\"compassions\":[");
            for (i, (en, tk)) in self.compassions.iter().enumerate() {
                if i > 0 {
                    out.push(',');
                }
                out.push('[');
                write_expr_json(en, tv_mode, &mut out);
                out.push(',');
                write_expr_json(tk, tv_mode, &mut out);
                out.push(']');
            }
            out.push(']');
        }

        out.push('}');
        out
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::path::Path;
    use xiryu_decl_ir::parser::{parse_declarative_spec, ParseOptions};
    use xiryu_decl_ir::schema::load_declarative_schema_from_source;
    use xiryu_decl_ir::templates::BUILTIN_TEMPLATES;

    #[test]
    fn builds_semantics_for_every_non_error_builtin_example() {
        let repo_root = Path::new(env!("CARGO_MANIFEST_DIR")).join("../../..");
        let tdir = repo_root.join("xiryu-forge/declarative_templates");
        for (name, _) in BUILTIN_TEMPLATES {
            let schema = load_declarative_schema_from_source(name, None, Some(&tdir)).unwrap();
            for ex in &schema.examples {
                if ex.expect == "SPEC ERROR" {
                    continue;
                }
                let sname = format!("{name}#example:{}", ex.name);
                let opts = ParseOptions {
                    source_name: Some(&sname),
                    ..Default::default()
                };
                let decl_spec = parse_declarative_spec(&schema, &ex.spec, &opts).unwrap();
                let sem = build_semantics(&decl_spec).unwrap();
                assert_eq!(sem.mode, decl_spec.mode);
                let py_json = sem.to_python_json();
                let tv_json = sem.to_tv_json();
                assert!(py_json.starts_with('{') && tv_json.starts_with('{'));
            }
        }
    }

    #[test]
    fn symbolic_read_lowers_independently_as_implication_conjunction() {
        let schema_toml = r#"
[domain]
name = "phase3_sem_test"
extends = "cluster"
default_mode = "induction"
allowed_modes = ["bmc", "induction"]
default_steps = 1

[features]
maps = true
pools = true
"#;
        let tmp_path = std::env::temp_dir().join(format!("xiryu-phase3-sem-{}.toml", std::process::id()));
        std::fs::write(&tmp_path, schema_toml).unwrap();
        let schema = load_declarative_schema_from_source(tmp_path.to_str().unwrap(), None, None).unwrap();
        let _ = std::fs::remove_file(&tmp_path);

        let text = r#"
mode induction
steps 1
enum x = alice | bob
set members of (alice, bob) = {alice}
forbid members.has(x)
"#;
        let decl_spec = parse_declarative_spec(&schema, text, &ParseOptions::default()).unwrap();
        let sem = build_semantics(&decl_spec).unwrap();
        // Path B builds `And([Or([Not(Cur(enm_x, ev_alice)), Cur(mp_0_k0, true)]), Or([Not(Cur(enm_x, ev_bob)), Cur(mp_0_k1, true)])])`
        match &sem.bad {
            SemExpr::And(branches) => {
                assert_eq!(branches.len(), 2);
                assert!(matches!(
                    &branches[0],
                    SemExpr::Or(items) if matches!(&items[0], SemExpr::Not(inner) if matches!(**inner, SemExpr::Cur(ref v, SemVal::Str(ref s)) if v == "enm_x" && s == "ev_alice"))
                ));
                assert!(matches!(
                    &branches[1],
                    SemExpr::Or(items) if matches!(&items[0], SemExpr::Not(inner) if matches!(**inner, SemExpr::Cur(ref v, SemVal::Str(ref s)) if v == "enm_x" && s == "ev_bob"))
                ));
            }
            other => panic!("expected Path B conjunctive implications, got {other:?}"),
        }
    }
}
