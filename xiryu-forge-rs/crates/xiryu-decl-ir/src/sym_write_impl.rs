//! Volatile BoDD Phase B implementation for [`SymWritePlanner`].

use std::collections::{HashMap, HashSet};

use crate::ast::{
    BoolExpr, DeclError, IntExpr, SymLookup, SymWriteTarget, MAX_SYM_WRITE_FRAME_TERMS,
};
use crate::sym_write_spec::{
    CompiledSymClause, SymWriteClauseKind, SymWriteOrigin, SymWritePlan, SymWritePlanner,
    SymWriteValidationInput,
};

pub struct DefaultSymWritePlanner;

struct AcceptedWrite<'a> {
    target: &'a SymWriteTarget,
    origin: SymWriteOrigin,
}

fn targets_match(a: &SymWriteTarget, b: &SymWriteTarget) -> bool {
    a.axes == b.axes && a.cells == b.cells
}

impl SymWritePlanner for DefaultSymWritePlanner {
    fn validate_and_plan(&self, input: &SymWriteValidationInput) -> Result<SymWritePlan, DeclError> {
        let concrete_set: HashSet<&str> = input
            .concrete_modified_cells
            .iter()
            .map(String::as_str)
            .collect();

        let mut accepted: Vec<AcceptedWrite<'_>> = Vec::new();
        let mut cell_owner: HashMap<&str, usize> = HashMap::new();

        for rec in &input.writes {
            let unique_cells = rec.target.unique_cells();

            // [Q3](a): reject concrete + symbolic overlap.
            for &cell in &unique_cells {
                if concrete_set.contains(cell) {
                    return Err(DeclError::spec(format!(
                        "{}: symbolic write `{}` overlaps concretely modified cell `{cell}`",
                        input.action_label, rec.target.display
                    )));
                }
            }

            // Check overlap against previously accepted symbolic writes.
            let mut dedup_matched = false;
            let mut conflicting_idx: Option<usize> = None;
            for &cell in &unique_cells {
                if let Some(&owner_idx) = cell_owner.get(cell) {
                    let prev = &accepted[owner_idx];
                    if rec.origin == SymWriteOrigin::DoOrArrowExpr
                        && prev.origin == SymWriteOrigin::DoOrArrowExpr
                        && targets_match(&rec.target, prev.target)
                    {
                        dedup_matched = true;
                    } else {
                        conflicting_idx = Some(owner_idx);
                        break;
                    }
                }
            }

            if let Some(owner_idx) = conflicting_idx {
                let prev = &accepted[owner_idx];
                return Err(DeclError::spec(format!(
                    "{}: symbolic write `{}` conflicts with overlapping symbolic write `{}`",
                    input.action_label, rec.target.display, prev.target.display
                )));
            }

            if dedup_matched {
                continue;
            }

            let new_idx = accepted.len();
            accepted.push(AcceptedWrite {
                target: &rec.target,
                origin: rec.origin,
            });
            for cell in unique_cells {
                cell_owner.insert(cell, new_idx);
            }
        }

        // [Q5]: enforce action-level frame expansion budget using checked arithmetic.
        let mut total_terms: usize = 0;
        for item in &accepted {
            let u = item.target.unique_cells().len();
            let t = item
                .target
                .cells
                .len()
                .checked_mul(u.saturating_sub(1))
                .ok_or_else(|| {
                    DeclError::limit(format!(
                        "{}: symbolic write frame expansion overflows limit ({MAX_SYM_WRITE_FRAME_TERMS})",
                        input.action_label
                    ))
                })?;
            total_terms = total_terms.checked_add(t).ok_or_else(|| {
                DeclError::limit(format!(
                    "{}: symbolic write frame expansion overflows limit ({MAX_SYM_WRITE_FRAME_TERMS})",
                    input.action_label
                ))
            })?;
            if total_terms > MAX_SYM_WRITE_FRAME_TERMS {
                return Err(DeclError::limit(format!(
                    "{}: symbolic write frame expansion ({total_terms} terms) exceeds limit ({MAX_SYM_WRITE_FRAME_TERMS})",
                    input.action_label
                )));
            }
        }

        let mut sym_writes: Vec<SymWriteTarget> = Vec::with_capacity(accepted.len());
        let mut extra_xry_set: HashSet<String> = HashSet::new();
        for item in accepted {
            for cell in item.target.unique_cells() {
                let Some(xname) = input.domain_to_xry.get(cell) else {
                    return Err(DeclError::spec(format!(
                        "{}: symbolic write `{}` references unknown cell `{cell}`",
                        input.action_label, item.target.display
                    )));
                };
                extra_xry_set.insert(xname.clone());
            }
            sym_writes.push(item.target.clone());
        }

        let mut extra_modified_xry: Vec<String> = extra_xry_set.into_iter().collect();
        extra_modified_xry.sort();

        Ok(SymWritePlan {
            sym_writes,
            extra_modified_xry,
        })
    }

    fn compile_structured_clause(
        &self,
        kind: SymWriteClauseKind,
        lookup: SymLookup,
        bounds: Option<(i64, i64)>,
    ) -> Result<CompiledSymClause, DeclError> {
        let target = SymWriteTarget {
            display: lookup.display.clone(),
            axes: lookup.axes.clone(),
            cells: lookup.cells.clone(),
        };
        let mut pre_lookup = lookup.clone();
        pre_lookup.is_next = false;
        let mut next_lookup = lookup;
        next_lookup.is_next = true;

        let (guard_parts, eff_parts) = match kind {
            SymWriteClauseKind::Set | SymWriteClauseKind::Insert => (
                Vec::new(),
                vec![BoolExpr::SymBoolRef {
                    lookup: next_lookup,
                }],
            ),
            SymWriteClauseKind::Clear | SymWriteClauseKind::Remove => (
                Vec::new(),
                vec![BoolExpr::Not(Box::new(BoolExpr::SymBoolRef {
                    lookup: next_lookup,
                }))],
            ),
            SymWriteClauseKind::Inc => {
                let Some((_lo, hi)) = bounds else {
                    return Err(DeclError::spec(format!(
                        "`inc` on `{}` requires integer bounds",
                        target.display
                    )));
                };
                (
                    vec![BoolExpr::IntCmp {
                        op: "<".to_string(),
                        lhs: IntExpr::SymLookup(pre_lookup.clone()),
                        rhs: IntExpr::Const(hi),
                    }],
                    vec![BoolExpr::IntCmp {
                        op: "==".to_string(),
                        lhs: IntExpr::SymLookup(next_lookup),
                        rhs: IntExpr::Bin {
                            op: '+',
                            lhs: Box::new(IntExpr::SymLookup(pre_lookup)),
                            rhs: Box::new(IntExpr::Const(1)),
                        },
                    }],
                )
            }
            SymWriteClauseKind::Dec => {
                let Some((lo, _hi)) = bounds else {
                    return Err(DeclError::spec(format!(
                        "`dec` on `{}` requires integer bounds",
                        target.display
                    )));
                };
                (
                    vec![BoolExpr::IntCmp {
                        op: ">".to_string(),
                        lhs: IntExpr::SymLookup(pre_lookup.clone()),
                        rhs: IntExpr::Const(lo),
                    }],
                    vec![BoolExpr::IntCmp {
                        op: "==".to_string(),
                        lhs: IntExpr::SymLookup(next_lookup),
                        rhs: IntExpr::Bin {
                            op: '-',
                            lhs: Box::new(IntExpr::SymLookup(pre_lookup)),
                            rhs: Box::new(IntExpr::Const(1)),
                        },
                    }],
                )
            }
            SymWriteClauseKind::Reset => {
                let Some((lo, hi)) = bounds else {
                    return Err(DeclError::spec(format!(
                        "`reset` on `{}` requires integer bounds",
                        target.display
                    )));
                };
                let rval = if lo <= 0 && 0 <= hi { 0 } else { lo };
                (
                    Vec::new(),
                    vec![BoolExpr::IntCmp {
                        op: "==".to_string(),
                        lhs: IntExpr::SymLookup(next_lookup),
                        rhs: IntExpr::Const(rval),
                    }],
                )
            }
            SymWriteClauseKind::Havoc => (Vec::new(), Vec::new()),
        };

        Ok(CompiledSymClause {
            guard_parts,
            eff_parts,
            target,
        })
    }
}
