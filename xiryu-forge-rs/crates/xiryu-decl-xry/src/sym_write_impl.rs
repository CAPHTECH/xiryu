//! Volatile BoDD Phase B implementation for [`PathASymWriteLowerer`].

use xiryu_decl_ir::{DeclarativeSpec, SymIndexVal, SymWriteTarget};

use crate::sym_write_spec::PathASymWriteLowerer;

pub struct DefaultPathASymWriteLowerer;

fn lookup_xry_name<'a>(spec: &'a DeclarativeSpec, domain_name: &str) -> Option<&'a str> {
    spec.decl_idx_by_domain
        .get(domain_name)
        .and_then(|&idx| spec.decls.get(idx))
        .map(|d| d.xry_name.as_str())
}

impl PathASymWriteLowerer for DefaultPathASymWriteLowerer {
    fn lower_action_sym_frames(
        &self,
        spec: &DeclarativeSpec,
        targets: &[SymWriteTarget],
    ) -> Vec<String> {
        let mut frames = Vec::new();
        for target in targets {
            let unique_cells = target.unique_cells();
            if unique_cells.len() <= 1 || target.cells.is_empty() {
                continue;
            }
            let unique_xry: Vec<(&str, &str)> = unique_cells
                .iter()
                .filter_map(|&dn| lookup_xry_name(spec, dn).map(|xn| (dn, xn)))
                .collect();
            if unique_xry.len() != unique_cells.len() {
                continue;
            }

            let mut tuple_idx = vec![0usize; target.axes.len()];
            let mut branches = Vec::with_capacity(target.cells.len());
            for cell_k in &target.cells {
                let mut guards = Vec::with_capacity(target.axes.len());
                let mut all_ok = true;
                for (ax, &vi) in target.axes.iter().zip(tuple_idx.iter()) {
                    let Some(xname) = lookup_xry_name(spec, &ax.var) else {
                        all_ok = false;
                        break;
                    };
                    let Some(val) = ax.values.get(vi) else {
                        all_ok = false;
                        break;
                    };
                    match val {
                        SymIndexVal::Enum(ev) => guards.push(format!("{xname}==ev_{ev}")),
                        SymIndexVal::Int(iv) => guards.push(format!("{xname} == {iv}")),
                    }
                }
                if all_ok {
                    let others: Vec<&str> = unique_xry
                        .iter()
                        .filter(|(dn, _)| *dn != cell_k.as_str())
                        .map(|(_, xn)| *xn)
                        .collect();
                    branches.push(format!(
                        "({} and unchanged({}))",
                        guards.join(" and "),
                        others.join(", ")
                    ));
                }

                for p in (0..target.axes.len()).rev() {
                    tuple_idx[p] += 1;
                    if tuple_idx[p] < target.axes[p].values.len() {
                        break;
                    }
                    tuple_idx[p] = 0;
                }
            }

            if !branches.is_empty() {
                frames.push(format!("({})", branches.join(" or ")));
            }
        }
        frames
    }
}
