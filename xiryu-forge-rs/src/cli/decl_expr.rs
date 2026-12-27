//! Parse CLI state expressions with the same domain, container and macro bindings as the input file.
use std::collections::HashMap;
use xiryu_decl_ir::expr::{parse_expr, parse_state_integer, ParseExprEnv};
use xiryu_decl_ir::{BoolExpr, DeclarativeSchema, DeclarativeSpec, VarDecl};
use xiryu_decl_xry::{expr_to_xry, int_to_xry};

pub(crate) fn display_name(v: &VarDecl) -> String {
    if let Some(ref dn) = v.display_name {
        return dn.clone();
    }
    if v.is_internal {
        // Length prefix disambiguates underscores inside container names.
        if let Some((kind, len, rest)) = v
            .xry_name
            .split_once('_')
            .and_then(|(k, s)| s.split_once('_').map(|(n, r)| (k, n, r)))
        {
            if let Some((name, tail)) = len
                .parse::<usize>()
                .ok()
                .and_then(|n| rest.split_at_checked(n))
            {
                if let Some(tail) = tail.strip_prefix("__") {
                    match (kind, tail) {
                        ("pl", _) => {
                            if let Some((i, field)) = tail.split_once("__") {
                                return format!("{name}[{i}].{field}");
                            }
                        }
                        ("q" | "b", "len") => return format!("{name}.len"),
                        ("q", _) => {
                            if let Some(i) = tail.strip_prefix("slot_") {
                                return format!("{name}[{i}]");
                            }
                        }
                        ("b", _) => {
                            if let Some(item) = tail.strip_prefix("cnt_") {
                                return format!("{name}.count({item})");
                            }
                        }
                        _ => {}
                    }
                }
            }
        }
    }
    v.domain_name.clone()
}

fn unchanged(e: &BoolExpr) -> bool {
    match e {
        BoolExpr::Unchanged(_) => true,
        BoolExpr::Not(x) => unchanged(x),
        BoolExpr::And(xs) | BoolExpr::Or(xs) => xs.iter().any(unchanged),
        BoolExpr::Imp(x, y) | BoolExpr::Iff(x, y) => unchanged(x) || unchanged(y),
        _ => false,
    }
}

pub(super) fn parse_state_bool_expr_opt(
    decl: &DeclarativeSpec,
    schema: Option<&DeclarativeSchema>,
    raw: &str,
) -> Result<BoolExpr, String> {
    let empty_macros = HashMap::new();
    let env = ParseExprEnv {
        decls: &decl.decls,
        decl_idx_by_domain: &decl.decl_idx_by_domain,
        states: &decl.states.iter().cloned().collect(),
        roles: &decl.roles.iter().cloned().collect(),
        users: &decl.users.iter().map(|(name, _)| name.clone()).collect(),
        records: &decl.records.iter().cloned().collect(),
        pools: &decl.pools,
        queues: &decl.queues,
        bags: &decl.bags,
        maps: &decl.maps,
        structs: &decl.structs,
        expr_macros: schema.map_or(&empty_macros, |s| &s.expr_macros),
        pools_enabled: schema.map_or(!decl.pools.is_empty(), |s| s.features.pools),
        queues_enabled: schema.map_or(!decl.queues.is_empty(), |s| s.features.queues),
        bags_enabled: schema.map_or(!decl.bags.is_empty(), |s| s.features.bags),
        maps_enabled: schema.map_or(!decl.maps.is_empty(), |s| s.features.maps),
        sequences: &decl.sequences,
        expr_macro_overrides: &HashMap::new(),
    };
    let syms = decl
        .decl_idx_by_domain
        .keys()
        .chain(decl.pools.keys())
        .chain(decl.queues.keys())
        .chain(decl.bags.keys())
        .chain(decl.maps.keys())
        .chain(decl.structs.keys())
        .chain(decl.sequences.iter().map(|s| &s.name))
        .cloned()
        .collect();
    let expr = parse_expr(
        raw,
        None,
        None,
        "state expression",
        &env,
        false,
        false,
        &HashMap::new(),
        &mut 0,
        &syms,
    )
    .map_err(|e| e.decl.message)?
    .expr;
    if unchanged(&expr) {
        return Err("unchanged(...) is not allowed in state expressions".into());
    }
    Ok(expr)
}

pub(super) fn parse_state_bool_expr(
    decl: &DeclarativeSpec,
    schema: &DeclarativeSchema,
    raw: &str,
) -> Result<BoolExpr, String> {
    parse_state_bool_expr_opt(decl, Some(schema), raw)
}

pub(super) fn with_sequence_pc_decls(decl: &DeclarativeSpec) -> std::borrow::Cow<'_, DeclarativeSpec> {
    if decl.sequences.is_empty() {
        return std::borrow::Cow::Borrowed(decl);
    }
    let mut extended = decl.clone();
    for seq in &decl.sequences {
        let pc_decl = seq.pc_var_decl();
        if !extended.decl_idx_by_domain.contains_key(&pc_decl.domain_name) {
            let idx = extended.decls.len();
            extended
                .decl_idx_by_domain
                .insert(pc_decl.domain_name.clone(), idx);
            extended.decls.push(pc_decl);
        }
    }
    std::borrow::Cow::Owned(extended)
}

pub(super) fn to_xry_expr_opt(
    decl: &DeclarativeSpec,
    schema: Option<&DeclarativeSchema>,
    raw: &str,
    integer: bool,
) -> Result<String, String> {
    if !integer {
        let expr = parse_state_bool_expr_opt(decl, schema, raw)?;
        let lowered_decl = with_sequence_pc_decls(decl);
        return Ok(expr_to_xry(&expr, &lowered_decl));
    }
    let empty_macros = HashMap::new();
    let env = ParseExprEnv {
        decls: &decl.decls,
        decl_idx_by_domain: &decl.decl_idx_by_domain,
        states: &decl.states.iter().cloned().collect(),
        roles: &decl.roles.iter().cloned().collect(),
        users: &decl.users.iter().map(|(name, _)| name.clone()).collect(),
        records: &decl.records.iter().cloned().collect(),
        pools: &decl.pools,
        queues: &decl.queues,
        bags: &decl.bags,
        maps: &decl.maps,
        structs: &decl.structs,
        expr_macros: schema.map_or(&empty_macros, |s| &s.expr_macros),
        pools_enabled: schema.map_or(!decl.pools.is_empty(), |s| s.features.pools),
        queues_enabled: schema.map_or(!decl.queues.is_empty(), |s| s.features.queues),
        bags_enabled: schema.map_or(!decl.bags.is_empty(), |s| s.features.bags),
        maps_enabled: schema.map_or(!decl.maps.is_empty(), |s| s.features.maps),
        sequences: &decl.sequences,
        expr_macro_overrides: &HashMap::new(),
    };
    let value = parse_state_integer(raw, &env).map_err(|e| e.decl.message)?;
    let lowered_decl = with_sequence_pc_decls(decl);
    Ok(int_to_xry(&value, &lowered_decl))
}

pub(super) fn to_xry_expr(
    decl: &DeclarativeSpec,
    schema: &DeclarativeSchema,
    raw: &str,
    integer: bool,
) -> Result<String, String> {
    to_xry_expr_opt(decl, Some(schema), raw, integer)
}
