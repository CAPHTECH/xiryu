use super::*;
use crate::{
    cnf::{eval_ast, BoolAst, DeclKind, Mode},
    xry_parser::parse_xry_spec,
};

impl Domain {
    /// Enumerate a small, Boolean action-only .xry component. Nothing is public by default.
    /// State bit i corresponds to declaration i. Use a literal forbid false placeholder.
    pub fn from_xry(name: &str, source: &str) -> Result<Self, String> {
        Self::import(name, source, false)
    }

    // Full observations make the reachable labelled graph sufficient for comparison.
    pub(crate) fn observed(name: &str, source: &str) -> Result<Self, String> {
        Self::import(name, source, true)
    }

    fn import(name: &str, source: &str, expose: bool) -> Result<Self, String> {
        let spec = parse_xry_spec(source).map_err(|e| format!("{name}: {e}"))?;
        // Without actions or trans, BMC leaves the next valuation unconstrained.
        // An empty local edge set would instead make this component inert.
        if spec.actions.is_empty() {
            return Err(format!("{name}: import requires at least one action"));
        }
        let n = spec.decls.len();
        if n > 8
            || spec.num_atoms != n
            || spec.mode != Mode::Bmc
            || spec
                .decls
                .iter()
                .enumerate()
                .any(|(i, d)| d.kind != DeclKind::Bool || d.atom_slots != [i])
            || !spec.maps.is_empty()
            || !spec.public_names.is_empty()
            || !spec.rules.is_empty()
            || !spec.transitions.is_empty()
            || !spec.justices.is_empty()
            || !spec.compassions.is_empty()
            || !spec.eventuallies.is_empty()
            || !spec.always_eventuallies.is_empty()
            || !matches!(spec.forbids.as_slice(), [BoolAst::Const(false)])
        {
            return Err(format!("{name}: expected BMC, at most eight Boolean variables, framed actions and forbid false"));
        }
        let states = 1usize << n;
        let rows: Vec<Vec<bool>> = (0..states)
            .map(|s| (0..n).map(|i| s & (1 << i) != 0).collect())
            .collect();
        let mut domain = Domain {
            name: name.into(),
            states,
            ..Default::default()
        };
        if expose {
            for (i, decl) in spec.decls.iter().enumerate() {
                domain.public.insert(
                    decl.name.clone(),
                    rows.iter().map(|row| Value::Bool(row[i])).collect(),
                );
            }
        }
        'init: for (s, row) in rows.iter().enumerate() {
            for init in &spec.inits {
                if !eval_ast(init, row, None, None)? {
                    continue 'init;
                }
            }
            domain.initial.push(s);
        }
        for action in &spec.actions {
            let mut edges = vec![];
            for (s, row) in rows.iter().enumerate() {
                if !eval_ast(&action.guard, row, None, None)? {
                    continue;
                }
                for (t, next) in rows.iter().enumerate() {
                    if eval_ast(&action.effect, row, Some(next), None)? {
                        edges.push((s, t));
                    }
                }
            }
            domain.actions.push(Action {
                name: action.name.clone(),
                edges,
                ..Default::default()
            });
        }
        Ok(domain)
    }
}
