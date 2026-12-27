//! Path A `.xry` IR code generator for declarative DSFL specs.
//! Physically isolated from Path B (`xiryu-decl-semantics`): depends ONLY on `xiryu-decl-ir`.

pub mod sequence_impl;
pub mod sequence_spec;
pub mod sym_write_impl;
pub mod sym_write_spec;

use std::collections::HashSet;

use crate::sequence_impl::DefaultPathASequenceLowerer;
use crate::sequence_spec::PathASequenceLowerer;
use crate::sym_write_impl::DefaultPathASymWriteLowerer;
use crate::sym_write_spec::PathASymWriteLowerer;

use xiryu_decl_ir::{
    BoolExpr, DeclError, DeclarativeSpec, EnumOperand, FairImpItem, FairItem, IntExpr,
    SymIndexAxis, SymIndexVal, SymLookup, VarDecl, VarKind, VarValues,
};

fn is_ident_byte(b: u8) -> bool {
    b.is_ascii_alphanumeric() || b == b'_'
}

fn contains_next_var_ref(haystack: &str, xry_name: &str) -> bool {
    let needle = format!("next.{xry_name}");
    let bytes = haystack.as_bytes();
    let nlen = needle.len();
    let mut start = 0usize;
    while let Some(pos) = haystack[start..].find(&needle) {
        let abs = start + pos;
        let before_ok = abs == 0 || !is_ident_byte(bytes[abs - 1]);
        let after = abs + nlen;
        let after_ok = after == bytes.len() || !is_ident_byte(bytes[after]);
        if before_ok && after_ok {
            return true;
        }
        start = abs + 1;
    }
    false
}

fn contains_unchanged_var_ref(haystack: &str, xry_name: &str) -> bool {
    let bytes = haystack.as_bytes();
    let prefix = "unchanged(";
    let mut start = 0usize;
    while let Some(pos) = haystack[start..].find(prefix) {
        let abs = start + pos;
        let before_ok = abs == 0 || !is_ident_byte(bytes[abs - 1]);
        if before_ok {
            let arg_start = abs + prefix.len();
            if let Some(rel_close) = haystack[arg_start..].find(')') {
                let inside = &haystack[arg_start..arg_start + rel_close];
                for tok in inside.split(',') {
                    if tok.trim() == xry_name {
                        return true;
                    }
                }
            }
        }
        start = abs + 1;
    }
    false
}

pub fn int_to_xry(e: &IntExpr, spec: &DeclarativeSpec) -> String {
    match e {
        IntExpr::Const(v) => v.to_string(),
        IntExpr::Var { name, is_next } => {
            let d = spec.decl(name);
            if *is_next {
                format!("next.{}", d.xry_name)
            } else {
                d.xry_name.clone()
            }
        }
        IntExpr::SymLookup(_) => {
            unreachable!("IntExpr::SymLookup must be lowered inside IntCmp before int_to_xry")
        }
        // Signs and a `+` / `-` chain under them need no group of their own (`_int_to_xry`).
        IntExpr::Neg(sub) if matches!(**sub, IntExpr::Neg(_)) => format!("-{}", int_to_xry(sub, spec)),
        IntExpr::Neg(sub) => format!("-({})", int_chain(sub, spec)),
        IntExpr::Bin { .. } => format!("({})", int_chain(e, spec)),
    }
}

fn collect_int_sym_axes_xry<'a>(e: &'a IntExpr, out: &mut Vec<&'a SymIndexAxis>) {
    match e {
        IntExpr::Const(_) | IntExpr::Var { .. } => {}
        IntExpr::SymLookup(lk) => {
            for ax in &lk.axes {
                if !out.iter().any(|existing| existing.var == ax.var) {
                    out.push(ax);
                }
            }
        }
        IntExpr::Neg(sub) => collect_int_sym_axes_xry(sub, out),
        IntExpr::Bin { lhs, rhs, .. } => {
            collect_int_sym_axes_xry(lhs, out);
            collect_int_sym_axes_xry(rhs, out);
        }
    }
}

fn resolve_sym_lookup_cell_xry<'a>(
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

fn subst_int_sym_xry(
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
            name: resolve_sym_lookup_cell_xry(lk, all_axes, tuple_idx).to_string(),
            is_next: lk.is_next,
        },
        IntExpr::Neg(sub) => IntExpr::Neg(Box::new(subst_int_sym_xry(sub, all_axes, tuple_idx))),
        IntExpr::Bin { op, lhs, rhs } => IntExpr::Bin {
            op: *op,
            lhs: Box::new(subst_int_sym_xry(lhs, all_axes, tuple_idx)),
            rhs: Box::new(subst_int_sym_xry(rhs, all_axes, tuple_idx)),
        },
    }
}

/// Path A disjunctive case-split over `axes`: `((g_0 and body_0) or (g_1 and body_1) or ...)`.
fn lower_sym_disjunction_xry(
    axes: &[&SymIndexAxis],
    spec: &DeclarativeSpec,
    mut body_fn: impl FnMut(&[usize]) -> String,
) -> String {
    let total: usize = axes.iter().map(|a| a.values.len()).product();
    let mut branches = Vec::with_capacity(total);
    let mut tuple_idx = vec![0usize; axes.len()];
    for _ in 0..total {
        let mut guards = Vec::with_capacity(axes.len());
        for (ax, &vi) in axes.iter().zip(tuple_idx.iter()) {
            let xname = &spec.decl(&ax.var).xry_name;
            match &ax.values[vi] {
                SymIndexVal::Enum(ev) => guards.push(format!("{xname}==ev_{ev}")),
                SymIndexVal::Int(iv) => guards.push(format!("{xname} == {iv}")),
            }
        }
        let body = body_fn(&tuple_idx);
        branches.push(format!("({} and {body})", guards.join(" and ")));
        for p in (0..axes.len()).rev() {
            tuple_idx[p] += 1;
            if tuple_idx[p] < axes[p].values.len() {
                break;
            }
            tuple_idx[p] = 0;
        }
    }
    if branches.len() == 1 {
        branches.into_iter().next().unwrap()
    } else {
        format!("({})", branches.join(" or "))
    }
}

fn resolve_enum_xry_value(decl: &VarDecl, value: &str) -> String {
    if let (VarValues::Strings(vals), VarValues::Strings(xvals)) = (&decl.values, &decl.xry_values)
    {
        if let Some(pos) = vals.iter().position(|v| v == value) {
            if let Some(xv) = xvals.get(pos) {
                return xv.clone();
            }
        }
    }
    format!("ev_{value}")
}

fn emit_enum_eq_enum_xry(
    var1: &str,
    is_next1: bool,
    var2: &str,
    is_next2: bool,
    positive: bool,
    spec: &DeclarativeSpec,
) -> String {
    let d1 = spec.decl(var1);
    let d2 = spec.decl(var2);
    let r1 = format!("{}{}", if is_next1 { "next." } else { "" }, d1.xry_name);
    let r2 = format!("{}{}", if is_next2 { "next." } else { "" }, d2.xry_name);
    let VarValues::Strings(ref xvals) = d1.xry_values else {
        unreachable!("EnumEqEnum on non-enum decl")
    };
    let terms: Vec<String> = xvals
        .iter()
        .map(|xv| format!("({r1}=={xv} and {r2}=={xv})"))
        .collect();
    let joined = format!("({})", terms.join(" or "));
    if positive {
        joined
    } else {
        format!("(not {joined})")
    }
}

/// `a + b - c` for a left-deep `+` / `-` chain, without parentheses around its left operands
/// (`_int_chain`; both associate to the left in `.xry`).
fn int_chain(e: &IntExpr, spec: &DeclarativeSpec) -> String {
    match e {
        IntExpr::Bin { op, lhs, rhs } => format!("{} {op} {}", int_chain(lhs, spec), int_to_xry(rhs, spec)),
        _ => int_to_xry(e, spec),
    }
}

/// A `not` / `->` / `<->` chain without parentheses around its nested same-operator parts
/// (`_same_op_chain`): `not not a`, `a -> b -> c`, `a <-> b <-> c`; one group in all.
fn same_op_chain(e: &BoolExpr, spec: &DeclarativeSpec) -> String {
    match e {
        BoolExpr::Not(sub) => match **sub {
            BoolExpr::Not(_) => format!("not {}", same_op_chain(sub, spec)),
            _ => format!("not {}", expr_to_xry(sub, spec)),
        },
        BoolExpr::Imp(lhs, rhs) => {
            let r = match **rhs {
                BoolExpr::Imp(..) => same_op_chain(rhs, spec),
                _ => expr_to_xry(rhs, spec),
            };
            format!("{} -> {r}", expr_to_xry(lhs, spec))
        }
        BoolExpr::Iff(lhs, rhs) => {
            let l = match **lhs {
                BoolExpr::Iff(..) => same_op_chain(lhs, spec),
                _ => expr_to_xry(lhs, spec),
            };
            format!("{l} <-> {}", expr_to_xry(rhs, spec))
        }
        _ => unreachable!("same_op_chain on a non-chain node"),
    }
}

pub fn expr_to_xry(e: &BoolExpr, spec: &DeclarativeSpec) -> String {
    match e {
        BoolExpr::Const(v) => {
            if *v {
                "true".to_string()
            } else {
                "false".to_string()
            }
        }
        BoolExpr::StateEq {
            state,
            positive,
            is_next,
        } => {
            let pfx = if *is_next { "next." } else { "" };
            let xname = &spec.decl("state").xry_name;
            let op = if *positive { "==" } else { "!=" };
            format!("{pfx}{xname}{op}st_{state}")
        }
        BoolExpr::BoolRef {
            name,
            positive,
            is_next,
        } => {
            let pfx = if *is_next { "next." } else { "" };
            let ref_s = format!("{pfx}{}", spec.decl(name).xry_name);
            if *positive {
                ref_s
            } else {
                format!("not {ref_s}")
            }
        }
        BoolExpr::SymBoolRef { lookup } => {
            let axes: Vec<&SymIndexAxis> = lookup.axes.iter().collect();
            let pfx = if lookup.is_next { "next." } else { "" };
            lower_sym_disjunction_xry(&axes, spec, |tidx| {
                let dn = resolve_sym_lookup_cell_xry(lookup, &axes, tidx);
                format!("{pfx}{}", spec.decl(dn).xry_name)
            })
        }
        BoolExpr::EnumEq {
            var,
            value,
            positive,
            is_next,
        } => {
            let pfx = if *is_next { "next." } else { "" };
            let op = if *positive { "==" } else { "!=" };
            let (xname, xval) = if let Some(&idx) = spec.decl_idx_by_domain.get(var) {
                let d = &spec.decls[idx];
                (d.xry_name.clone(), resolve_enum_xry_value(d, value))
            } else if let Some(seq) = spec.sequences.iter().find(|s| s.pc_domain_name() == *var) {
                let d = seq.pc_var_decl();
                (d.xry_name.clone(), resolve_enum_xry_value(&d, value))
            } else {
                let d = spec.decl(var);
                (d.xry_name.clone(), resolve_enum_xry_value(d, value))
            };
            format!("{pfx}{xname}{op}{xval}")
        }
        BoolExpr::SymEnumEq {
            lookup,
            value,
            positive,
        } => {
            let axes: Vec<&SymIndexAxis> = lookup.axes.iter().collect();
            let op = if *positive { "==" } else { "!=" };
            let pfx = if lookup.is_next { "next." } else { "" };
            lower_sym_disjunction_xry(&axes, spec, |tidx| {
                let dn = resolve_sym_lookup_cell_xry(lookup, &axes, tidx);
                format!("{pfx}{}{op}ev_{value}", spec.decl(dn).xry_name)
            })
        }
        BoolExpr::EnumEqEnum {
            var1,
            var2,
            positive,
            is_next1,
            is_next2,
        } => emit_enum_eq_enum_xry(var1, *is_next1, var2, *is_next2, *positive, spec),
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
            lower_sym_disjunction_xry(&axes, spec, |tidx| {
                let (v1, n1) = match lhs {
                    EnumOperand::Var { name, is_next } => (name.as_str(), *is_next),
                    EnumOperand::Sym(lk) => (resolve_sym_lookup_cell_xry(lk, &axes, tidx), lk.is_next),
                };
                let (v2, n2) = match rhs {
                    EnumOperand::Var { name, is_next } => (name.as_str(), *is_next),
                    EnumOperand::Sym(lk) => (resolve_sym_lookup_cell_xry(lk, &axes, tidx), lk.is_next),
                };
                emit_enum_eq_enum_xry(v1, n1, v2, n2, *positive, spec)
            })
        }
        BoolExpr::RecEqUser {
            slot,
            user,
            positive,
            is_next,
        } => {
            let pfx = if *is_next { "next." } else { "" };
            let op = if *positive { "==" } else { "!=" };
            format!("{pfx}{}{op}u_{user}", spec.decl(slot).xry_name)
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
            let r1 = format!("{}{}", if *is_next1 { "next." } else { "" }, d1.xry_name);
            let r2 = format!("{}{}", if *is_next2 { "next." } else { "" }, d2.xry_name);
            let VarValues::Strings(ref xvals) = d1.xry_values else {
                unreachable!("RecEqRec on non-record decl")
            };
            let terms: Vec<String> = xvals
                .iter()
                .map(|xv| format!("({r1}=={xv} and {r2}=={xv})"))
                .collect();
            let joined = format!("({})", terms.join(" or "));
            if *positive {
                joined
            } else {
                format!("(not {joined})")
            }
        }
        BoolExpr::RecHasRole {
            slot,
            role,
            positive,
            is_next,
        } => {
            let d = spec.decl(slot);
            let ref_s = format!("{}{}", if *is_next { "next." } else { "" }, d.xry_name);
            let holders: Vec<String> = spec
                .users
                .iter()
                .filter(|(_, rlist)| rlist.iter().any(|r| r == role))
                .map(|(u, _)| format!("{ref_s}==u_{u}"))
                .collect();
            if holders.is_empty() {
                return if *positive {
                    "false".to_string()
                } else {
                    "true".to_string()
                };
            }
            let joined = format!("({})", holders.join(" or "));
            if *positive {
                joined
            } else {
                format!("(not {joined})")
            }
        }
        BoolExpr::ActorEqSlot { .. } => {
            unreachable!("ActorEqSlot must be substituted before emit_xry")
        }
        BoolExpr::IntCmp { op, lhs, rhs } => {
            let mut axes: Vec<&SymIndexAxis> = Vec::new();
            collect_int_sym_axes_xry(lhs, &mut axes);
            collect_int_sym_axes_xry(rhs, &mut axes);
            if axes.is_empty() {
                // A comparison is an atom in `.xry`: no group of its own.
                format!("{} {op} {}", int_chain(lhs, spec), int_chain(rhs, spec))
            } else {
                lower_sym_disjunction_xry(&axes, spec, |tidx| {
                    let l_sub = subst_int_sym_xry(lhs, &axes, tidx);
                    let r_sub = subst_int_sym_xry(rhs, &axes, tidx);
                    format!("{} {op} {}", int_chain(&l_sub, spec), int_chain(&r_sub, spec))
                })
            }
        }
        BoolExpr::Unchanged(names) => {
            let xnames: Vec<&str> = names
                .iter()
                .map(|n| spec.decl(n).xry_name.as_str())
                .collect();
            format!("unchanged({})", xnames.join(", "))
        }
        BoolExpr::Not(_) | BoolExpr::Imp(..) | BoolExpr::Iff(..) => format!("({})", same_op_chain(e, spec)),
        BoolExpr::And(items) => {
            if items.is_empty() {
                "true".to_string()
            } else {
                let parts: Vec<String> = items.iter().map(|x| expr_to_xry(x, spec)).collect();
                format!("({})", parts.join(" and "))
            }
        }
        BoolExpr::Or(items) => {
            if items.is_empty() {
                "false".to_string()
            } else {
                let parts: Vec<String> = items.iter().map(|x| expr_to_xry(x, spec)).collect();
                format!("({})", parts.join(" or "))
            }
        }
    }
}

fn decl_xry_line(d: &VarDecl) -> String {
    match d.kind {
        VarKind::Flag | VarKind::Var => format!("var {}", d.xry_name),
        VarKind::Counter | VarKind::Int => {
            let VarValues::Ints(ref vals) = d.values else {
                unreachable!("counter/int without Ints values")
            };
            format!(
                "int {} {}..{}",
                d.xry_name,
                vals.first().unwrap(),
                vals.last().unwrap()
            )
        }
        VarKind::State | VarKind::Enum | VarKind::Record => {
            let VarValues::Strings(ref xvals) = d.xry_values else {
                unreachable!("enum-like decl without Strings xry_values")
            };
            format!("enum {} = {}", d.xry_name, xvals.join(" | "))
        }
    }
}

/// Lower a `DeclarativeSpec` independently to `.xry` IR (Path A), returning any
/// fail-closed sequence lowering error.
pub fn emit_xry_checked(spec: &DeclarativeSpec) -> Result<String, DeclError> {
    if !spec.sequences.is_empty() {
        return DefaultPathASequenceLowerer.emit_xry_with_sequences(spec, &spec.sequences);
    }
    Ok(emit_xry_base(spec))
}

/// Lower a `DeclarativeSpec` independently to `.xry` IR (Path A).
pub fn emit_xry(spec: &DeclarativeSpec) -> String {
    if !spec.sequences.is_empty() {
        return DefaultPathASequenceLowerer
            .emit_xry_with_sequences(spec, &spec.sequences)
            .expect("validated DeclarativeSpec sequence lowering failed");
    }
    emit_xry_base(spec)
}

fn emit_xry_base(spec: &DeclarativeSpec) -> String {
    let mut lines: Vec<String> = vec![
        format!("mode {}", spec.mode),
        format!("steps {}", spec.steps),
    ];
    for d in &spec.decls {
        lines.push(decl_xry_line(d));
    }

    for e in &spec.inits {
        lines.push(format!("init {}", expr_to_xry(e, spec)));
    }
    for e in &spec.assumes {
        lines.push(format!("rule {}", expr_to_xry(e, spec)));
    }
    for e in &spec.raw_trans {
        lines.push(format!("trans {}", expr_to_xry(e, spec)));
    }

    if !spec.actions.is_empty() {
        for act in &spec.actions {
            let g = expr_to_xry(&act.guard, spec);
            let mut ef = expr_to_xry(&act.effect, spec);
            if !act.sym_writes.is_empty() {
                let lowerer = DefaultPathASymWriteLowerer;
                for frame in lowerer.lower_action_sym_frames(spec, &act.sym_writes) {
                    ef = if ef == "true" {
                        frame
                    } else {
                        format!("({ef} and {frame})")
                    };
                }
            }
            let mod_set: HashSet<&str> = act.modified.iter().map(String::as_str).collect();
            let unframed_container: Vec<&str> = spec
                .decls
                .iter()
                .filter(|d| {
                    d.is_container_internal
                        && !mod_set.contains(d.xry_name.as_str())
                        && contains_next_var_ref(&ef, &d.xry_name)
                })
                .map(|d| d.xry_name.as_str())
                .collect();
            if !unframed_container.is_empty() {
                ef = format!("({ef} and unchanged({}))", unframed_container.join(", "));
            }
            let mut havoc_tauts: Vec<String> = Vec::new();
            for d in &spec.decls {
                if d.is_container_internal || !mod_set.contains(d.xry_name.as_str()) {
                    continue;
                }
                if contains_next_var_ref(&ef, &d.xry_name) {
                    continue;
                }
                if contains_unchanged_var_ref(&ef, &d.xry_name) {
                    continue;
                }
                match d.kind {
                    VarKind::Flag | VarKind::Var => {
                        havoc_tauts.push(format!("(next.{} or not next.{})", d.xry_name, d.xry_name));
                    }
                    VarKind::Counter | VarKind::Int => {
                        let VarValues::Ints(ref vals) = d.values else {
                            unreachable!()
                        };
                        let lo = vals[0];
                        havoc_tauts.push(format!("(next.{} == {lo} or next.{} != {lo})", d.xry_name, d.xry_name));
                    }
                    VarKind::State | VarKind::Enum | VarKind::Record => {
                        let VarValues::Strings(ref xvals) = d.xry_values else {
                            unreachable!()
                        };
                        let xv0 = &xvals[0];
                        havoc_tauts.push(format!("(next.{}=={xv0} or next.{}!={xv0})", d.xry_name, d.xry_name));
                    }
                }
            }
            if !havoc_tauts.is_empty() {
                let taut_str = havoc_tauts.join(" and ");
                ef = if ef == "true" {
                    taut_str
                } else {
                    format!("({ef} and {taut_str})")
                };
            }
            lines.push(format!("action {}: {g} => {ef}", act.xry_name));
        }
    } else if spec.raw_trans.is_empty() {
        lines.push("trans false".to_string());
    }

    for e in &spec.forbids {
        lines.push(format!("forbid {}", expr_to_xry(e, spec)));
    }
    for e in &spec.eventuallies {
        lines.push(format!("eventually {}", expr_to_xry(e, spec)));
    }
    for (tr, gl) in &spec.always_eventuallies {
        lines.push(format!(
            "always_eventually {} -> {}",
            expr_to_xry(tr, spec),
            expr_to_xry(gl, spec)
        ));
    }
    for f in &spec.fairs {
        match f {
            FairItem::Action(name) => lines.push(format!("fair {name}")),
            FairItem::Expr(e) => lines.push(format!("fair {}", expr_to_xry(e, spec))),
        }
    }
    for wf in &spec.weak_fairs {
        match wf {
            FairImpItem::Action(name) => lines.push(format!("weak_fair {name}")),
            FairImpItem::Imp(en, tk) => lines.push(format!(
                "weak_fair {} -> {}",
                expr_to_xry(en, spec),
                expr_to_xry(tk, spec)
            )),
        }
    }
    for sf in &spec.strong_fairs {
        match sf {
            FairImpItem::Action(name) => lines.push(format!("strong_fair {name}")),
            FairImpItem::Imp(en, tk) => lines.push(format!(
                "strong_fair {} -> {}",
                expr_to_xry(en, spec),
                expr_to_xry(tk, spec)
            )),
        }
    }

    let mut out = lines.join("\n");
    out.push('\n');
    out
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::path::Path;
    use xiryu_decl_ir::parser::{parse_declarative_spec, ParseOptions};
    use xiryu_decl_ir::schema::load_declarative_schema_from_source;
    use xiryu_decl_ir::templates::BUILTIN_TEMPLATES;

    #[test]
    fn emits_xry_for_every_non_error_builtin_example() {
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
                let xry = emit_xry(&decl_spec);
                assert!(xry.contains(&format!("mode {}", decl_spec.mode)), "{sname}: missing mode");
                assert!(xry.ends_with('\n'), "{sname}: missing trailing newline");
            }
        }
    }

    fn builtin(name: &str) -> xiryu_decl_ir::ast::DeclarativeSchema {
        let tdir = Path::new(env!("CARGO_MANIFEST_DIR")).join("../../../xiryu-forge/declarative_templates");
        load_declarative_schema_from_source(name, None, Some(&tdir)).unwrap()
    }

    fn parse_err(schema: &xiryu_decl_ir::ast::DeclarativeSchema, text: &str, source: &str) -> String {
        let opts = ParseOptions { source_name: Some(source), ..Default::default() };
        match parse_declarative_spec(schema, text, &opts) {
            Ok(_) => panic!("{source}: expected an error"),
            Err(e) => {
                assert!(matches!(e.kind, xiryu_decl_ir::ast::DeclErrorKind::Spec), "{source}: {e}");
                e.message
            }
        }
    }

    fn emit(schema: &xiryu_decl_ir::ast::DeclarativeSchema, text: &str) -> String {
        emit_xry(&parse_declarative_spec(schema, text, &ParseOptions::default()).unwrap())
    }

    /// `dsfl_sum` / `dsfl_macro` of tests/test_expr_depth.py.
    fn dsfl_sum(k: usize) -> String {
        format!("mode bmc\nsteps 0\nint n 0..4\nassume n{} == 1\nno_single_point_of_failure n\n", " + 0".repeat(k))
    }

    fn dsfl_macro(k: usize) -> String {
        format!(
            "mode bmc\nsteps 1\npool pods 1 {{\n  healthy: bool = true\n  mode: enum(v1_legacy, v1_dual, v2_new) = v1_legacy\n}}\n\
             var x\ninit not x\nforbid {}has_legacy_writer(pods) and x\n",
            "not ".repeat(k)
        )
    }

    /// Issue #126 (Codex review of 9abbc71): the DSFL entry check, before any recursion
    /// (`DsflDepthTest.test_entry_limit` / `test_macro_body_adds_the_callers_depth`).
    #[test]
    fn dsfl_nesting_limit_at_the_entry_and_through_macros() {
        use xiryu_decl_ir::depth::{nesting_message, EXPR_NESTING_LIMIT as L};
        let cp = builtin("config_policy");
        for (k, depth) in [(60_000, 60_001), (L, L + 1)] {
            assert_eq!(parse_err(&cp, &dsfl_sum(k), "s.dsl"), format!("s.dsl:4: {}", nesting_message(depth)));
        }
        let xry = emit(&cp, &dsfl_sum(L - 1));
        assert!(xry.contains(&format!("\nrule int_n{} == 1\n", " + 0".repeat(L - 1))), "{xry}");
        let db = builtin("db_migration");
        emit(&db, &dsfl_macro(L - 4));
        for (k, depth) in [(L - 3, L + 1), (5000, 5002)] {
            assert_eq!(parse_err(&db, &dsfl_macro(k), "m.dsl"), format!("m.dsl:9: {}", nesting_message(depth)));
        }
    }

    /// `DSFL_EMIT` in tests/test_expr_depth.py: same-operator chains are lowered without inner
    /// parentheses, so the `.xry` depth follows the source.
    const DSFL_EMIT: &[(&str, &str)] = &[
        ("n + 1 - 2 + n == 1", "rule int_n + 1 - 2 + int_n == 1"),
        ("n - (1 + 1) == -1", "rule int_n - (1 + 1) == -1"),
        ("- - n == 0", "rule --(int_n) == 0"),
        ("-(n + 1) < 0", "rule -(int_n + 1) < 0"),
        ("not not a", "rule (not not var_a)"),
        ("! !a", "rule (not not var_a)"),
        ("not (a -> b)", "rule (not (var_a -> var_b))"),
        ("a -> b -> c", "rule (var_a -> var_b -> var_c)"),
        ("(a -> b) -> c", "rule ((var_a -> var_b) -> var_c)"),
        ("a <-> b <-> c", "rule (var_a <-> var_b <-> var_c)"),
        ("a <-> (b <-> c)", "rule (var_a <-> (var_b <-> var_c))"),
        ("not (a and b) or c", "rule ((not (var_a and var_b)) or var_c)"),
        ("n + 1 > 2 -> a", "rule (int_n + 1 > 2 -> var_a)"),
    ];

    #[test]
    fn lowering_keeps_same_operator_chains_flat() {
        let cp = builtin("config_policy");
        for (expr, want) in DSFL_EMIT {
            let text = format!("mode bmc\nsteps 0\nint n 0..4\nvar a\nvar b\nvar c\nassume {expr}\nno_single_point_of_failure n\n");
            let xry = emit(&cp, &text);
            let rules: Vec<&str> = xry.lines().filter(|l| l.starts_with("rule ")).collect();
            assert_eq!(rules, vec![*want], "{expr}");
        }
    }

    #[test]
    fn enum_eq_honors_custom_xry_values_and_falls_back_to_ev_prefix() {
        use std::collections::HashMap;
        use xiryu_decl_ir::DeclarativeSpec;

        let mut decl_idx_by_domain = HashMap::new();
        decl_idx_by_domain.insert("prev_rel".to_string(), 0usize);
        decl_idx_by_domain.insert("fallback_enm".to_string(), 1usize);
        let spec = DeclarativeSpec {
            schema_name: "sql_migration".to_string(),
            mode: "bmc".to_string(),
            steps: 1,
            decls: vec![
                VarDecl {
                    domain_name: "prev_rel".to_string(),
                    xry_name: "prev_rel".to_string(),
                    kind: VarKind::Enum,
                    values: VarValues::Strings(vec![
                        "rel_none".to_string(),
                        "rel_v1".to_string(),
                    ]),
                    xry_values: VarValues::Strings(vec![
                        "rel_none".to_string(),
                        "rel_v1".to_string(),
                    ]),
                    is_internal: false,
                    is_container_internal: false,
                    display_name: Some("migration.prev_release".to_string()),
                },
                VarDecl {
                    domain_name: "fallback_enm".to_string(),
                    xry_name: "enm_fb".to_string(),
                    kind: VarKind::Enum,
                    values: VarValues::Empty,
                    xry_values: VarValues::Strings(vec!["ev_a".to_string(), "ev_b".to_string()]),
                    is_internal: false,
                    is_container_internal: false,
                    display_name: None,
                },
            ],
            decl_idx_by_domain,
            pools: HashMap::new(),
            queues: HashMap::new(),
            bags: HashMap::new(),
            maps: HashMap::new(),
            structs: HashMap::new(),
            states: Vec::new(),
            initial_state: None,
            roles: Vec::new(),
            users: Vec::new(),
            records: Vec::new(),
            inits: vec![BoolExpr::EnumEq {
                var: "prev_rel".to_string(),
                value: "rel_none".to_string(),
                positive: true,
                is_next: false,
            }],
            assumes: vec![
                BoolExpr::EnumEq {
                    var: "prev_rel".to_string(),
                    value: "rel_v1".to_string(),
                    positive: false,
                    is_next: true,
                },
                BoolExpr::EnumEq {
                    var: "fallback_enm".to_string(),
                    value: "a".to_string(),
                    positive: true,
                    is_next: false,
                },
            ],
            raw_trans: Vec::new(),
            actions: Vec::new(),
            sequences: Vec::new(),
            forbids: Vec::new(),
            eventuallies: Vec::new(),
            always_eventuallies: Vec::new(),
            fairs: Vec::new(),
            weak_fairs: Vec::new(),
            strong_fairs: Vec::new(),
            used_macros: Vec::new(),
            used_expr_macros: Vec::new(),
            used_effect_macros: Vec::new(),
            used_step_macros: Vec::new(),
        };

        let xry = emit_xry(&spec);
        assert!(xry.contains("enum prev_rel = rel_none | rel_v1\n"), "{xry}");
        assert!(xry.contains("init prev_rel==rel_none\n"), "{xry}");
        assert!(xry.contains("rule next.prev_rel!=rel_v1\n"), "{xry}");
        assert!(xry.contains("rule enm_fb==ev_a\n"), "{xry}");
    }

    #[test]
    fn symbolic_read_lowers_as_disjunctive_xry_cases() {
        let schema_toml = r#"
[domain]
name = "phase3_xry_test"
extends = "cluster"
default_mode = "induction"
allowed_modes = ["bmc", "induction"]
default_steps = 1

[features]
maps = true
pools = true
"#;
        let tmp_path = std::env::temp_dir().join(format!("xiryu-phase3-xry-{}.toml", std::process::id()));
        std::fs::write(&tmp_path, schema_toml).unwrap();
        let schema = load_declarative_schema_from_source(tmp_path.to_str().unwrap(), None, None).unwrap();
        let _ = std::fs::remove_file(&tmp_path);

        let text = r#"
mode induction
steps 1
enum x = alice | bob
map m : alice | bob -> int 0..3 = 0
int out 0..3
action cp: true => next.out == m[x]
forbid m[x] > 0
"#;
        let xry = emit(&schema, text);
        assert!(
            xry.contains("((enm_x==ev_alice and next.int_out == mp_0_k0) or (enm_x==ev_bob and next.int_out == mp_0_k1))"),
            "unexpected action xry:\n{xry}"
        );
        assert!(
            xry.contains("forbid ((enm_x==ev_alice and mp_0_k0 > 0) or (enm_x==ev_bob and mp_0_k1 > 0))"),
            "unexpected forbid xry:\n{xry}"
        );
    }
}
