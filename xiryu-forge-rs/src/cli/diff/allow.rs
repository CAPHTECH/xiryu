//! Parse and validate declarative `--allow FILE` specifications (`xiryu-diff-allow/v1`).
use super::*;
use crate::cnf::{eval_ast, find_internal_name, publicize_text, BoolAst};
use crate::xry_parser::StateExpr;
use xiryu_decl_ir::toml::{parse_toml, TomlVal as T};

const MAX_ALLOW_BYTES: u64 = 1 << 20;
const ALLOW_SCHEMA: &str = "xiryu-diff-allow/v1";

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub(super) enum Direction {
    Removed,
    Added,
}

impl Direction {
    pub(super) fn as_str(self) -> &'static str {
        match self {
            Direction::Removed => "removed",
            Direction::Added => "added",
        }
    }

    pub(super) fn post_version(self) -> &'static str {
        match self {
            Direction::Removed => "old",
            Direction::Added => "new",
        }
    }

    fn parse(raw: &str, at: &str) -> Result<Self, String> {
        match raw {
            "removed" | "old-only" => Ok(Direction::Removed),
            "added" | "new-only" => Ok(Direction::Added),
            _ => Err(format!(
                "{at}.direction: must be one of 'removed', 'old-only', 'added', 'new-only', got {:?}",
                raw
            )),
        }
    }
}

#[derive(Debug, Clone)]
pub(super) struct RawAllowance {
    pub file: String,
    pub at: String,
    pub id: String,
    pub direction: Direction,
    pub action: String,
    pub pre_raw: String,
    pub post_raw: String,
    pub reason: String,
}

#[derive(Debug, Clone)]
pub(super) struct Allowance {
    pub id: String,
    pub direction: Direction,
    pub action: String,
    pub pre_raw: String,
    pub post_raw: String,
    pub reason: String,
    pub pre_ast: BoolAst,
    pub post_ast: BoolAst,
}

fn check_printable(at: &str, v: &str, max: usize, allow_empty: bool) -> Result<(), String> {
    if !allow_empty && v.trim().is_empty() {
        return Err(format!("{at}: must not be empty"));
    }
    if v.chars().count() > max {
        return Err(format!("{at}: longer than {max} characters"));
    }
    if tools::printable_str(v) != v {
        return Err(format!(
            "{at}: contains control, newline or other non-printable characters"
        ));
    }
    Ok(())
}

fn check_keys(t: &T, at: &str, allowed: &[&str], required: &[&str]) -> Result<(), String> {
    let entries = t
        .as_table()
        .ok_or_else(|| format!("{at}: expected a table, got {}", t.type_name()))?;
    let mut unknown: Vec<String> = entries
        .iter()
        .filter(|(k, _)| !allowed.contains(&k.as_str()))
        .map(|(k, _)| format!("{k:?}"))
        .collect();
    unknown.sort();
    if !unknown.is_empty() {
        return Err(format!(
            "{at}: unknown key(s) {} (allowed: {})",
            unknown.join(", "),
            allowed.join(", ")
        ));
    }
    for &k in required {
        if t.get(k).is_none() {
            return Err(format!("{at}: missing required key '{k}'"));
        }
    }
    Ok(())
}

fn read_str<'a>(t: &'a T, at: &str, key: &str) -> Result<Option<&'a str>, String> {
    let Some(val) = t.get(key) else {
        return Ok(None);
    };
    let s = val
        .as_str()
        .ok_or_else(|| format!("{at}.{key}: expected a string, got {}", val.type_name()))?;
    Ok(Some(s))
}

fn ensure_pure_state_ast(ast: &BoolAst, at: &str) -> Result<(), String> {
    match ast {
        BoolAst::Const(_) => Ok(()),
        BoolAst::Lit { is_next, .. } => {
            if *is_next {
                Err(format!("{at}: next-state reference is not allowed"))
            } else {
                Ok(())
            }
        }
        BoolAst::ActionTaken { .. } => {
            Err(format!("{at}: action reference is not allowed in state condition"))
        }
        BoolAst::Not(sub) => ensure_pure_state_ast(sub, at),
        BoolAst::And(xs) | BoolAst::Or(xs) => {
            for x in xs {
                ensure_pure_state_ast(x, at)?;
            }
            Ok(())
        }
        BoolAst::Imp(a, b) | BoolAst::Iff { lhs: a, rhs: b, .. } => {
            ensure_pure_state_ast(a, at)?;
            ensure_pure_state_ast(b, at)
        }
    }
}

fn parse_state_condition(
    model: &Model,
    schema: &xiryu_decl_ir::DeclarativeSchema,
    raw: &str,
    at: &str,
    file_label: &str,
) -> Result<(String, BoolAst), String> {
    check_printable(at, raw, 500, false)?;
    if let Some(m) = find_internal_name(raw) {
        return Err(format!(
            "{at}: '{m}' is an internal name and cannot be used in an allowance condition"
        ));
    }
    let xry = decl_expr::to_xry_expr(&model.decl, schema, raw, false)
        .map_err(|e| format!("{at}: {e}"))?;
    let ast = StateExpr::new(&model.spec, at, Some(file_label))
        .boolean(&xry, 1)
        .map_err(|e| format!("{at}: {}", publicize_text(&e, &model.spec.public_names)))?;
    ensure_pure_state_ast(&ast, at)?;
    Ok((xry, ast))
}

pub(super) fn parse_allowance_files(paths: &[&str]) -> Result<Vec<RawAllowance>, CliErr> {
    let mut out = Vec::new();
    let mut seen_ids = BTreeSet::new();
    let mut next_auto = 1usize;

    for &file in paths {
        let p = Path::new(file);
        if !p.is_file() {
            return Err(CliErr::msg(format!(
                "allowance file not found or not a regular file: {file}"
            )));
        }
        if p.metadata().is_ok_and(|m| m.len() > MAX_ALLOW_BYTES) {
            return Err(CliErr::msg(format!(
                "allowance file {file} is larger than {MAX_ALLOW_BYTES} bytes"
            )));
        }
        let raw = read_utf8_file(p)?;
        if raw.len() as u64 > MAX_ALLOW_BYTES {
            return Err(CliErr::msg(format!(
                "allowance file {file} is larger than {MAX_ALLOW_BYTES} bytes"
            )));
        }
        let doc = parse_toml(raw.trim_start_matches('\u{feff}'))
            .map_err(|e| CliErr::msg(format!("allowance file {file} is not valid TOML: {e}")))?;
        check_keys(&doc, file, &["schema", "allow"], &["schema", "allow"])
            .map_err(CliErr::msg)?;
        let doc_schema = read_str(&doc, file, "schema")
            .map_err(CliErr::msg)?
            .unwrap();
        if doc_schema != ALLOW_SCHEMA {
            return Err(CliErr::msg(format!(
                "{file}.schema: expected {ALLOW_SCHEMA:?}, got {doc_schema:?}"
            )));
        }
        let entries = doc
            .get("allow")
            .and_then(T::as_array)
            .ok_or_else(|| CliErr::msg(format!("{file}.allow: expected an array of [[allow]] tables")))?;
        if entries.is_empty() {
            return Err(CliErr::msg(format!(
                "{file}.allow: must declare at least one [[allow]] entry"
            )));
        }
        for (idx, item) in entries.iter().enumerate() {
            let at = format!("{file}.allow[{idx}]");
            check_keys(
                item,
                &at,
                &["id", "direction", "action", "pre", "post", "reason"],
                &["direction", "action", "pre", "post"],
            )
            .map_err(CliErr::msg)?;

            let id = match read_str(item, &at, "id").map_err(CliErr::msg)? {
                Some(explicit) => {
                    check_printable(&format!("{at}.id"), explicit, 128, false)
                        .map_err(CliErr::msg)?;
                    explicit.to_string()
                }
                None => {
                    let generated = format!("allow-{next_auto}");
                    next_auto += 1;
                    generated
                }
            };
            if !seen_ids.insert(id.clone()) {
                return Err(CliErr::msg(format!(
                    "{at}.id: duplicate allowance id {id:?}"
                )));
            }

            let dir_raw = read_str(item, &at, "direction")
                .map_err(CliErr::msg)?
                .unwrap();
            let direction = Direction::parse(dir_raw, &at).map_err(CliErr::msg)?;

            let action = read_str(item, &at, "action")
                .map_err(CliErr::msg)?
                .unwrap();
            check_printable(&format!("{at}.action"), action, 256, false).map_err(CliErr::msg)?;

            let pre_raw = read_str(item, &at, "pre").map_err(CliErr::msg)?.unwrap();
            check_printable(&format!("{at}.pre"), pre_raw, 500, false).map_err(CliErr::msg)?;

            let post_raw = read_str(item, &at, "post").map_err(CliErr::msg)?.unwrap();
            check_printable(&format!("{at}.post"), post_raw, 500, false).map_err(CliErr::msg)?;

            let reason = match read_str(item, &at, "reason").map_err(CliErr::msg)? {
                Some(r) => {
                    check_printable(&format!("{at}.reason"), r, 500, true).map_err(CliErr::msg)?;
                    r.to_string()
                }
                None => String::new(),
            };

            out.push(RawAllowance {
                file: file.to_string(),
                at,
                id,
                direction,
                action: action.to_string(),
                pre_raw: pre_raw.to_string(),
                post_raw: post_raw.to_string(),
                reason,
            });
        }
    }
    Ok(out)
}

pub(super) fn bind_allowances(
    raw: Vec<RawAllowance>,
    old_schema: &xiryu_decl_ir::DeclarativeSchema,
    new_schema: &xiryu_decl_ir::DeclarativeSchema,
    old: &Model,
    new: &Model,
) -> Result<Vec<Allowance>, CliErr> {
    let mut out = Vec::with_capacity(raw.len());
    for entry in raw {
        let RawAllowance {
            file,
            at,
            id,
            direction,
            action,
            pre_raw,
            post_raw,
            reason,
        } = entry;

        if !old.actions.contains_key(&action) {
            let mut known: Vec<&str> = old.actions.keys().map(String::as_str).collect();
            known.sort();
            return Err(CliErr::msg(format!(
                "{at}.action: unknown action {action:?} (available: {})",
                known.join(", ")
            )));
        }

        let (pre_xry_old, pre_ast) =
            parse_state_condition(old, old_schema, &pre_raw, &format!("{at}.pre"), &file)
                .map_err(CliErr::msg)?;
        let (pre_xry_new, _) =
            parse_state_condition(new, new_schema, &pre_raw, &format!("{at}.pre"), &file)
                .map_err(CliErr::msg)?;
        if pre_xry_old != pre_xry_new {
            return Err(CliErr::msg(format!(
                "{at}.pre: condition evaluates differently on old vs new schema context"
            )));
        }

        let (post_model, post_schema) = match direction {
            Direction::Removed => (old, old_schema),
            Direction::Added => (new, new_schema),
        };
        let (_, post_ast) = parse_state_condition(
            post_model,
            post_schema,
            &post_raw,
            &format!("{at}.post (evaluated on {})", direction.post_version()),
            &file,
        )
        .map_err(CliErr::msg)?;

        out.push(Allowance {
            id,
            direction,
            action,
            pre_raw,
            post_raw,
            reason,
            pre_ast,
            post_ast,
        });
    }
    Ok(out)
}

#[cfg(test)]
pub(super) fn load_allowances(
    paths: &[&str],
    old_schema: &xiryu_decl_ir::DeclarativeSchema,
    new_schema: &xiryu_decl_ir::DeclarativeSchema,
    old: &Model,
    new: &Model,
) -> Result<Vec<Allowance>, CliErr> {
    let raw = parse_allowance_files(paths)?;
    bind_allowances(raw, old_schema, new_schema, old, new)
}

pub(super) fn matches_rule(
    rule: &Allowance,
    dir: Direction,
    action: &str,
    pre_bits: &[bool],
    post_bits: &[bool],
) -> Result<bool, String> {
    if rule.direction != dir || rule.action != action {
        return Ok(false);
    }
    let pre_ok = eval_ast(&rule.pre_ast, pre_bits, None, None)?;
    if !pre_ok {
        return Ok(false);
    }
    eval_ast(&rule.post_ast, post_bits, None, None)
}
