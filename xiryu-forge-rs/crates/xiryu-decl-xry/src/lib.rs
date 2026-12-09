//! Path A `.xry` IR code generator for declarative DSFL specs.
//! Physically isolated from Path B (`xiryu-decl-semantics`): depends ONLY on `xiryu-decl-ir`.

use std::collections::HashSet;

use xiryu_decl_ir::{
    BoolExpr, DeclarativeSpec, FairImpItem, FairItem, IntExpr, VarDecl, VarKind, VarValues,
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
        IntExpr::Neg(sub) => format!("-({})", int_to_xry(sub, spec)),
        IntExpr::Bin { op, lhs, rhs } => {
            format!("({} {op} {})", int_to_xry(lhs, spec), int_to_xry(rhs, spec))
        }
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
        BoolExpr::EnumEq {
            var,
            value,
            positive,
            is_next,
        } => {
            let pfx = if *is_next { "next." } else { "" };
            let op = if *positive { "==" } else { "!=" };
            format!("{pfx}{}{op}ev_{value}", spec.decl(var).xry_name)
        }
        BoolExpr::EnumEqEnum {
            var1,
            var2,
            positive,
            is_next1,
            is_next2,
        } => {
            let d1 = spec.decl(var1);
            let d2 = spec.decl(var2);
            let r1 = format!("{}{}", if *is_next1 { "next." } else { "" }, d1.xry_name);
            let r2 = format!("{}{}", if *is_next2 { "next." } else { "" }, d2.xry_name);
            let VarValues::Strings(ref xvals) = d1.xry_values else {
                unreachable!("EnumEqEnum on non-enum decl")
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
            format!("({} {op} {})", int_to_xry(lhs, spec), int_to_xry(rhs, spec))
        }
        BoolExpr::Unchanged(names) => {
            let xnames: Vec<&str> = names
                .iter()
                .map(|n| spec.decl(n).xry_name.as_str())
                .collect();
            format!("unchanged({})", xnames.join(", "))
        }
        BoolExpr::Not(sub) => format!("(not {})", expr_to_xry(sub, spec)),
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
        BoolExpr::Imp(lhs, rhs) => {
            format!("({} -> {})", expr_to_xry(lhs, spec), expr_to_xry(rhs, spec))
        }
        BoolExpr::Iff(lhs, rhs) => {
            format!("({} <-> {})", expr_to_xry(lhs, spec), expr_to_xry(rhs, spec))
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

/// Lower a `DeclarativeSpec` independently to `.xry` IR (Path A).
pub fn emit_xry(spec: &DeclarativeSpec) -> String {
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
}
