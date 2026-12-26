//! Volatile BoDD Phase B implementation for [`PathBSymWriteLowerer`].

use xiryu_decl_ir::{
    DeclError, DeclarativeSpec, SymIndexVal, SymWriteTarget, VarDecl, VarKind, VarValues,
    MAX_SYM_WRITE_FRAME_TERMS,
};

use crate::sym_write_spec::PathBSymWriteLowerer;
use crate::{sem_and, sem_or, SemExpr, SemVal};

pub struct DefaultPathBSymWriteLowerer;

fn lookup_decl<'a>(spec: &'a DeclarativeSpec, domain_name: &str) -> Result<&'a VarDecl, DeclError> {
    spec.decl_idx_by_domain
        .get(domain_name)
        .and_then(|&idx| spec.decls.get(idx))
        .ok_or_else(|| DeclError::spec(format!("unknown declaration `{domain_name}` in symbolic frame")))
}

fn unchanged_decl_safe(d: &VarDecl) -> Result<SemExpr, DeclError> {
    match d.kind {
        VarKind::Flag | VarKind::Var => Ok(sem_or(vec![
            sem_and(vec![
                SemExpr::Cur(d.xry_name.clone(), SemVal::Bool(true)),
                SemExpr::Next(d.xry_name.clone(), SemVal::Bool(true)),
            ]),
            sem_and(vec![
                SemExpr::Cur(d.xry_name.clone(), SemVal::Bool(false)),
                SemExpr::Next(d.xry_name.clone(), SemVal::Bool(false)),
            ]),
        ])),
        VarKind::Counter | VarKind::Int => {
            let VarValues::Ints(ref ivals) = d.values else {
                return Err(DeclError::spec(format!(
                    "missing integer domain for `{}`",
                    d.domain_name
                )));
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
            Ok(sem_or(pairs))
        }
        VarKind::State | VarKind::Enum | VarKind::Record => {
            let VarValues::Strings(ref xvals) = d.xry_values else {
                return Err(DeclError::spec(format!(
                    "missing enum domain for `{}`",
                    d.domain_name
                )));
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
            Ok(sem_or(pairs))
        }
    }
}

impl PathBSymWriteLowerer for DefaultPathBSymWriteLowerer {
    fn lower_action_sym_frames(
        &self,
        spec: &DeclarativeSpec,
        targets: &[SymWriteTarget],
    ) -> Result<Vec<SemExpr>, DeclError> {
        let mut total_terms: usize = 0;
        for target in targets {
            let u = target.unique_cells().len();
            let t = target
                .cells
                .len()
                .checked_mul(u.saturating_sub(1))
                .ok_or_else(|| {
                    DeclError::limit(format!(
                        "symbolic write frame expansion overflows limit ({MAX_SYM_WRITE_FRAME_TERMS})"
                    ))
                })?;
            total_terms = total_terms.checked_add(t).ok_or_else(|| {
                DeclError::limit(format!(
                    "symbolic write frame expansion overflows limit ({MAX_SYM_WRITE_FRAME_TERMS})"
                ))
            })?;
            if total_terms > MAX_SYM_WRITE_FRAME_TERMS {
                return Err(DeclError::limit(format!(
                    "symbolic write frame expansion ({total_terms} terms) exceeds limit ({MAX_SYM_WRITE_FRAME_TERMS})"
                )));
            }
        }

        let mut frames = Vec::new();
        for target in targets {
            let unique_cells = target.unique_cells();
            if unique_cells.len() <= 1 || target.cells.is_empty() {
                continue;
            }

            let mut axis_xry: Vec<String> = Vec::with_capacity(target.axes.len());
            for ax in &target.axes {
                axis_xry.push(lookup_decl(spec, &ax.var)?.xry_name.clone());
            }

            let mut tuple_conds: Vec<(&str, SemExpr)> = Vec::with_capacity(target.cells.len());
            let mut tuple_idx = vec![0usize; target.axes.len()];
            for cell_k in &target.cells {
                let mut atoms = Vec::with_capacity(target.axes.len());
                for (ai, ax) in target.axes.iter().enumerate() {
                    let Some(val) = ax.values.get(tuple_idx[ai]) else {
                        return Err(DeclError::spec(format!(
                            "axis index out of bounds in symbolic frame `{}`",
                            target.display
                        )));
                    };
                    let sv = match val {
                        SymIndexVal::Enum(ev) => SemVal::Str(format!("ev_{ev}")),
                        SymIndexVal::Int(iv) => SemVal::Int(*iv),
                    };
                    atoms.push(SemExpr::Cur(axis_xry[ai].clone(), sv));
                }
                tuple_conds.push((cell_k.as_str(), sem_and(atoms)));

                for p in (0..target.axes.len()).rev() {
                    tuple_idx[p] += 1;
                    if tuple_idx[p] < target.axes[p].values.len() {
                        break;
                    }
                    tuple_idx[p] = 0;
                }
            }

            let mut cell_conjuncts = Vec::with_capacity(unique_cells.len());
            for c in unique_cells {
                let decl = lookup_decl(spec, c)?;
                let mut disj = Vec::new();
                for (cell_k, cond) in &tuple_conds {
                    if *cell_k == c {
                        disj.push(cond.clone());
                    }
                }
                disj.push(unchanged_decl_safe(decl)?);
                cell_conjuncts.push(sem_or(disj));
            }
            frames.push(sem_and(cell_conjuncts));
        }

        Ok(frames)
    }
}
