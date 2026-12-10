//! Releases & baseline-schema manifest parser (TOML / JSON).

use std::collections::{BTreeSet, HashSet};
use std::path::Path;

use xiryu_decl_ir::toml::{parse_toml, TomlVal};

use crate::json::{parse_json, Json};

use super::{
    normalize_checks, normalize_on_delete, py_repr, validate_sqlm_ident, ColDef,
    ConstraintInfo, DeployAfterRule, ManifestData, ReleaseDef, SqlExtractError, TableState,
    MAX_HORIZON, SUPPORTED_DIALECTS,
};

#[derive(Debug, Clone)]
enum ManifestVal {
    Table(Vec<(String, ManifestVal)>),
    Array(Vec<ManifestVal>),
    Str(String),
    Int(i64),
    Bool(bool),
    Repr(String),
}

impl ManifestVal {
    fn from_toml(v: TomlVal) -> Self {
        match v {
            TomlVal::Table(entries) => ManifestVal::Table(
                entries
                    .into_iter()
                    .map(|(k, val)| (k, Self::from_toml(val)))
                    .collect(),
            ),
            TomlVal::Array(items) => {
                ManifestVal::Array(items.into_iter().map(Self::from_toml).collect())
            }
            TomlVal::Str(s) => ManifestVal::Str(s),
            TomlVal::Int(n) => ManifestVal::Int(n),
            TomlVal::Bool(b) => ManifestVal::Bool(b),
            TomlVal::BigInt(s) | TomlVal::Datetime(s) => ManifestVal::Repr(s),
            TomlVal::Float(f) => ManifestVal::Repr(f.to_string()),
        }
    }

    fn from_json_checked(v: Json, fname: &str) -> Result<Self, SqlExtractError> {
        match v {
            Json::Object(entries) => {
                let mut seen = HashSet::with_capacity(entries.len());
                let mut out = Vec::with_capacity(entries.len());
                for (k, val) in entries {
                    if !seen.insert(k.clone()) {
                        return Err(SqlExtractError::new(format!(
                            "{fname}: duplicate JSON key {}",
                            py_repr(&k)
                        )));
                    }
                    out.push((k, Self::from_json_checked(val, fname)?));
                }
                Ok(ManifestVal::Table(out))
            }
            Json::Array(items) => {
                let mut out = Vec::with_capacity(items.len());
                for item in items {
                    out.push(Self::from_json_checked(item, fname)?);
                }
                Ok(ManifestVal::Array(out))
            }
            Json::Str(s) => Ok(ManifestVal::Str(s)),
            Json::Int(n) => Ok(ManifestVal::Int(n)),
            Json::Bool(b) => Ok(ManifestVal::Bool(b)),
            Json::Null => Ok(ManifestVal::Repr("None".to_string())),
            Json::Float(f) => Ok(ManifestVal::Repr(f.to_string())),
        }
    }

    fn as_table(&self) -> Option<&[(String, ManifestVal)]> {
        match self {
            ManifestVal::Table(entries) => Some(entries),
            _ => None,
        }
    }

    fn get(&self, key: &str) -> Option<&ManifestVal> {
        self.as_table()
            .and_then(|entries| entries.iter().find(|(k, _)| k == key).map(|(_, v)| v))
    }

    fn as_array(&self) -> Option<&[ManifestVal]> {
        match self {
            ManifestVal::Array(items) => Some(items),
            _ => None,
        }
    }

    fn as_str(&self) -> Option<&str> {
        match self {
            ManifestVal::Str(s) => Some(s.as_str()),
            _ => None,
        }
    }

    fn as_int(&self) -> Option<i64> {
        match self {
            ManifestVal::Int(n) => Some(*n),
            _ => None,
        }
    }

    fn as_bool(&self) -> Option<bool> {
        match self {
            ManifestVal::Bool(b) => Some(*b),
            _ => None,
        }
    }

    fn repr(&self) -> String {
        match self {
            ManifestVal::Str(s) => py_repr(s),
            ManifestVal::Int(n) => n.to_string(),
            ManifestVal::Bool(true) => "True".to_string(),
            ManifestVal::Bool(false) => "False".to_string(),
            ManifestVal::Repr(s) => s.clone(),
            ManifestVal::Array(items) => {
                let parts: Vec<String> = items.iter().map(ManifestVal::repr).collect();
                format!("[{}]", parts.join(", "))
            }
            ManifestVal::Table(entries) => {
                let parts: Vec<String> = entries
                    .iter()
                    .map(|(k, v)| format!("{}: {}", py_repr(k), v.repr()))
                    .collect();
                format!("{{{}}}", parts.join(", "))
            }
        }
    }
}

fn unknown_keys<'a>(entries: &'a [(String, ManifestVal)], allowed: &[&str]) -> Vec<&'a str> {
    let mut unk = BTreeSet::new();
    for (k, _) in entries {
        if !allowed.contains(&k.as_str()) {
            unk.insert(k.as_str());
        }
    }
    unk.into_iter().collect()
}

pub fn parse_manifest(releases_path: &Path) -> Result<ManifestData, SqlExtractError> {
    let fname = releases_path
        .file_name()
        .and_then(|s| s.to_str())
        .map(String::from)
        .unwrap_or_else(|| releases_path.to_string_lossy().into_owned());

    let raw_bytes = std::fs::read(releases_path).map_err(|e| {
        SqlExtractError::new(format!(
            "cannot read releases manifest {}: {e}",
            releases_path.display()
        ))
    })?;
    let raw_text_owned = String::from_utf8(raw_bytes).map_err(|e| {
        SqlExtractError::new(format!(
            "cannot read releases manifest {}: invalid UTF-8 ({e})",
            releases_path.display()
        ))
    })?;
    let raw_text = raw_text_owned.replace("\r\n", "\n");

    let suffix = releases_path
        .extension()
        .and_then(|s| s.to_str())
        .map(|s| format!(".{}", s.to_ascii_lowercase()))
        .unwrap_or_default();

    let doc = match suffix.as_str() {
        ".json" => {
            let j = parse_json(&raw_text)
                .map_err(|e| SqlExtractError::new(format!("invalid releases manifest {fname}: {e}")))?;
            ManifestVal::from_json_checked(j, &fname)?
        }
        ".toml" => parse_toml(&raw_text)
            .map(ManifestVal::from_toml)
            .map_err(|e| SqlExtractError::new(format!("invalid releases manifest {fname}: {e}")))?,
        _ => {
            if raw_text.trim_start().starts_with('{') {
                let j = parse_json(&raw_text).map_err(|e| {
                    SqlExtractError::new(format!("invalid releases manifest {fname}: {e}"))
                })?;
                ManifestVal::from_json_checked(j, &fname)?
            } else {
                parse_toml(&raw_text)
                    .map(ManifestVal::from_toml)
                    .map_err(|e| {
                        SqlExtractError::new(format!("invalid releases manifest {fname}: {e}"))
                    })?
            }
        }
    };

    let Some(top_entries) = doc.as_table() else {
        return Err(SqlExtractError::new(format!(
            "{fname}: top-level manifest must be a table/object"
        )));
    };

    let allowed_top = [
        "dialect",
        "horizon",
        "allow_rollback",
        "initial_release",
        "checks",
        "tables",
        "releases",
        "deploy_after",
    ];
    let unk_top = unknown_keys(top_entries, &allowed_top);
    if !unk_top.is_empty() {
        return Err(SqlExtractError::new(format!(
            "{fname}: unknown top-level manifest key(s): {}",
            unk_top.join(", ")
        )));
    }

    let mut manifest = ManifestData::new(fname.clone());

    if let Some(d_val) = doc.get("dialect") {
        let Some(d) = d_val.as_str() else {
            return Err(SqlExtractError::new(format!(
                "{fname}: invalid dialect {}; expected one of {}",
                d_val.repr(),
                SUPPORTED_DIALECTS.join(", ")
            )));
        };
        let dl = d.to_ascii_lowercase();
        if !SUPPORTED_DIALECTS.contains(&dl.as_str()) {
            return Err(SqlExtractError::new(format!(
                "{fname}: invalid dialect {}; expected one of {}",
                py_repr(d),
                SUPPORTED_DIALECTS.join(", ")
            )));
        }
        manifest.dialect = Some(dl);
    }

    if let Some(h_val) = doc.get("horizon") {
        let Some(h) = h_val.as_int() else {
            return Err(SqlExtractError::new(format!(
                "{fname}: horizon must be an integer in 0..{MAX_HORIZON}, got {}",
                h_val.repr()
            )));
        };
        if !(0..=MAX_HORIZON).contains(&h) {
            return Err(SqlExtractError::new(format!(
                "{fname}: horizon must be an integer in 0..{MAX_HORIZON}, got {h}"
            )));
        }
        manifest.horizon = Some(h);
    }

    if let Some(ar_val) = doc.get("allow_rollback") {
        let Some(ar) = ar_val.as_bool() else {
            return Err(SqlExtractError::new(format!(
                "{fname}: allow_rollback must be a boolean, got {}",
                ar_val.repr()
            )));
        };
        manifest.allow_rollback = Some(ar);
    }

    if let Some(ir_val) = doc.get("initial_release") {
        let Some(ir) = ir_val.as_str() else {
            return Err(SqlExtractError::new(format!(
                "{fname}: initial_release must be a string, got {}",
                ir_val.repr()
            )));
        };
        manifest.initial_release = Some(validate_sqlm_ident(ir, "release", &fname, None, None)?);
    }

    if let Some(chk_val) = doc.get("checks") {
        let Some(raw_checks) = chk_val.as_array() else {
            return Err(SqlExtractError::new(format!(
                "{fname}: checks must be a non-empty list of policy names"
            )));
        };
        if raw_checks.is_empty() {
            return Err(SqlExtractError::new(format!(
                "{fname}: checks must be a non-empty list of policy names"
            )));
        }
        let mut items = Vec::with_capacity(raw_checks.len());
        for entry in raw_checks {
            let Some(s) = entry.as_str() else {
                return Err(SqlExtractError::new(format!(
                    "{fname}: check policy name must be a string, got {}",
                    entry.repr()
                )));
            };
            items.push(s.to_string());
        }
        manifest.checks = Some(normalize_checks(&items, &fname)?);
    }

    if let Some(tables_val) = doc.get("tables") {
        let Some(raw_tables) = tables_val.as_array() else {
            return Err(SqlExtractError::new(format!(
                "{fname}: tables must be a list of table objects"
            )));
        };
        for (idx, tbl_val) in raw_tables.iter().enumerate() {
            let Some(tbl_entries) = tbl_val.as_table() else {
                return Err(SqlExtractError::new(format!(
                    "{fname}: tables[{idx}] must be a table/object"
                )));
            };
            let allowed_tbl = ["name", "columns", "fks", "constraints"];
            let unk_tbl = unknown_keys(tbl_entries, &allowed_tbl);
            if !unk_tbl.is_empty() {
                return Err(SqlExtractError::new(format!(
                    "{fname}: unknown key(s) in tables[{idx}]: {}",
                    unk_tbl.join(", ")
                )));
            }
            let Some(tname_raw) = tbl_val.get("name").and_then(ManifestVal::as_str) else {
                return Err(SqlExtractError::new(format!(
                    "{fname}: tables[{idx}].name must be a string"
                )));
            };
            let tname = validate_sqlm_ident(tname_raw, "table", &fname, None, None)?;

            let Some(raw_cols) = tbl_val.get("columns").and_then(ManifestVal::as_array) else {
                return Err(SqlExtractError::new(format!(
                    "{fname}: table {} must define a non-empty columns list",
                    py_repr(&tname)
                )));
            };
            if raw_cols.is_empty() {
                return Err(SqlExtractError::new(format!(
                    "{fname}: table {} must define a non-empty columns list",
                    py_repr(&tname)
                )));
            }

            let mut tstate = TableState::new(tname.clone());
            let mut has_pk = false;
            let mut has_soft_del = false;

            for (c_idx, col_val) in raw_cols.iter().enumerate() {
                let Some(col_entries) = col_val.as_table() else {
                    return Err(SqlExtractError::new(format!(
                        "{fname}: table {} columns[{c_idx}] must be an object",
                        py_repr(&tname)
                    )));
                };
                let allowed_col = [
                    "name",
                    "pk",
                    "not_null",
                    "nullable",
                    "default",
                    "unique",
                    "soft_delete",
                    "type",
                ];
                let unk_col = unknown_keys(col_entries, &allowed_col);
                if !unk_col.is_empty() {
                    return Err(SqlExtractError::new(format!(
                        "{fname}: unknown key(s) in table {} columns[{c_idx}]: {}",
                        py_repr(&tname),
                        unk_col.join(", ")
                    )));
                }
                let Some(cname_raw) = col_val.get("name").and_then(ManifestVal::as_str) else {
                    return Err(SqlExtractError::new(format!(
                        "{fname}: table {} columns[{c_idx}].name must be a string",
                        py_repr(&tname)
                    )));
                };
                let cname = validate_sqlm_ident(cname_raw, "column", &fname, None, None)?;
                let ckey = cname.to_ascii_lowercase();
                if tstate.live_cols.contains_key(&ckey) {
                    return Err(SqlExtractError::new(format!(
                        "{fname}: duplicate column {} in table {}",
                        py_repr(&cname),
                        py_repr(&tname)
                    )));
                }

                let bool_opt = |key: &str| -> Result<Option<bool>, SqlExtractError> {
                    let Some(v) = col_val.get(key) else {
                        return Ok(None);
                    };
                    v.as_bool().map(Some).ok_or_else(|| {
                        SqlExtractError::new(format!(
                            "{fname}: table {} column {}.{key} must be a boolean",
                            py_repr(&tname),
                            py_repr(&cname)
                        ))
                    })
                };

                let pk = bool_opt("pk")?.unwrap_or(false);
                let nn_opt = bool_opt("not_null")?;
                let null_opt = bool_opt("nullable")?;
                let def_opt = bool_opt("default")?.unwrap_or(false);
                let uq_opt = bool_opt("unique")?.unwrap_or(false);
                let sd_opt = bool_opt("soft_delete")?;

                let raw_type_opt = if let Some(tv) = col_val.get("type") {
                    let Some(s) = tv.as_str() else {
                        return Err(SqlExtractError::new(format!(
                            "{fname}: table {} column {}.type must be a non-empty string",
                            py_repr(&tname),
                            py_repr(&cname)
                        )));
                    };
                    let trimmed = s.trim();
                    if trimmed.is_empty() {
                        return Err(SqlExtractError::new(format!(
                            "{fname}: table {} column {}.type must be a non-empty string",
                            py_repr(&tname),
                            py_repr(&cname)
                        )));
                    }
                    Some(trimmed.to_string())
                } else {
                    None
                };

                if nn_opt == Some(true) && null_opt == Some(true) {
                    return Err(SqlExtractError::new(format!(
                        "{fname}: table {} column {} cannot be both not_null and nullable",
                        py_repr(&tname),
                        py_repr(&cname)
                    )));
                }
                if pk && (nn_opt == Some(false) || null_opt == Some(true)) {
                    return Err(SqlExtractError::new(format!(
                        "{fname}: primary key column {tname}.{cname} cannot be nullable"
                    )));
                }
                if pk && has_pk {
                    return Err(SqlExtractError::new(format!(
                        "{fname}: composite/multiple primary keys in table {} are not supported",
                        py_repr(&tname)
                    )));
                }
                if pk {
                    has_pk = true;
                }

                let not_null = pk || nn_opt == Some(true) || null_opt == Some(false);
                let unique = pk || uq_opt;
                let soft_delete = match sd_opt {
                    None => ckey == "deleted_at",
                    Some(b) => b,
                };
                if soft_delete {
                    if has_soft_del {
                        return Err(SqlExtractError::new(format!(
                            "{fname}: table {} cannot have multiple soft_delete columns",
                            py_repr(&tname)
                        )));
                    }
                    has_soft_del = true;
                }

                let cdef = ColDef {
                    name: cname.clone(),
                    pk,
                    not_null,
                    has_default: def_opt,
                    unique,
                    soft_delete,
                    sql_type: raw_type_opt,
                };
                tstate.baseline_cols.push(cdef.clone());
                tstate.known_col_names.insert(ckey.clone(), cname);
                tstate.live_cols.insert(ckey, cdef);
            }

            let mut pending_fks = Vec::new();
            if let Some(fks_val) = tbl_val.get("fks") {
                let Some(raw_fks) = fks_val.as_array() else {
                    return Err(SqlExtractError::new(format!(
                        "{fname}: table {}.fks must be a list",
                        py_repr(&tname)
                    )));
                };
                for (f_idx, fk_val) in raw_fks.iter().enumerate() {
                    let Some(fk_entries) = fk_val.as_table() else {
                        return Err(SqlExtractError::new(format!(
                            "{fname}: table {} fks[{f_idx}] must be an object",
                            py_repr(&tname)
                        )));
                    };
                    let allowed_fk = ["col", "ref", "on_delete", "name"];
                    let unk_fk = unknown_keys(fk_entries, &allowed_fk);
                    if !unk_fk.is_empty() {
                        return Err(SqlExtractError::new(format!(
                            "{fname}: unknown key(s) in table {} fks[{f_idx}]: {}",
                            py_repr(&tname),
                            unk_fk.join(", ")
                        )));
                    }
                    let (Some(fk_col_raw), Some(fk_ref_raw)) = (
                        fk_val.get("col").and_then(ManifestVal::as_str),
                        fk_val.get("ref").and_then(ManifestVal::as_str),
                    ) else {
                        return Err(SqlExtractError::new(format!(
                            "{fname}: table {} fks[{f_idx}] requires string 'col' and 'ref'",
                            py_repr(&tname)
                        )));
                    };
                    let on_del = if let Some(od_val) = fk_val.get("on_delete") {
                        let Some(od_raw) = od_val.as_str() else {
                            return Err(SqlExtractError::new(format!(
                                "{fname}: table {} fks[{f_idx}].on_delete must be a string",
                                py_repr(&tname)
                            )));
                        };
                        Some(normalize_on_delete(od_raw, &fname, None, None)?)
                    } else {
                        None
                    };
                    let cname_fk = if let Some(cn_val) = fk_val.get("name") {
                        let Some(cn_raw) = cn_val.as_str() else {
                            return Err(SqlExtractError::new(format!(
                                "{fname}: table {} fks[{f_idx}].name must be a string",
                                py_repr(&tname)
                            )));
                        };
                        Some(cn_raw.to_string())
                    } else {
                        None
                    };
                    pending_fks.push((
                        fk_col_raw.to_string(),
                        fk_ref_raw.to_string(),
                        on_del,
                        cname_fk,
                    ));
                }
            }

            if let Some(cons_val) = tbl_val.get("constraints") {
                let Some(raw_cons) = cons_val.as_array() else {
                    return Err(SqlExtractError::new(format!(
                        "{fname}: table {}.constraints must be a list",
                        py_repr(&tname)
                    )));
                };
                for (k_idx, c_val) in raw_cons.iter().enumerate() {
                    let Some(c_entries) = c_val.as_table() else {
                        return Err(SqlExtractError::new(format!(
                            "{fname}: table {} constraints[{k_idx}] must be an object",
                            py_repr(&tname)
                        )));
                    };
                    let allowed_con = ["name", "kind", "col", "not_valid"];
                    let unk_con = unknown_keys(c_entries, &allowed_con);
                    if !unk_con.is_empty() {
                        return Err(SqlExtractError::new(format!(
                            "{fname}: unknown key(s) in table {} constraints[{k_idx}]: {}",
                            py_repr(&tname),
                            unk_con.join(", ")
                        )));
                    }
                    let not_val = match c_val.get("not_valid") {
                        None => Some(false),
                        Some(v) => v.as_bool(),
                    };
                    let (Some(con_name), Some(con_kind), Some(con_col), Some(not_val)) = (
                        c_val.get("name").and_then(ManifestVal::as_str),
                        c_val.get("kind").and_then(ManifestVal::as_str),
                        c_val.get("col").and_then(ManifestVal::as_str),
                        not_val,
                    ) else {
                        return Err(SqlExtractError::new(format!(
                            "{fname}: invalid constraint entry constraints[{k_idx}] on table {}",
                            py_repr(&tname)
                        )));
                    };
                    if !matches!(con_kind, "check_nn" | "fk" | "unique") {
                        return Err(SqlExtractError::new(format!(
                            "{fname}: unsupported constraint kind {} on table {}",
                            py_repr(con_kind),
                            py_repr(&tname)
                        )));
                    }
                    let Some(live_c) = tstate.live_cols.get(&con_col.to_ascii_lowercase()) else {
                        return Err(SqlExtractError::new(format!(
                            "{fname}: constraint {} references unknown column {tname}.{con_col}",
                            py_repr(con_name)
                        )));
                    };
                    let con_key = con_name.to_ascii_lowercase();
                    if tstate.live_constraints.contains_key(&con_key) {
                        return Err(SqlExtractError::new(format!(
                            "{fname}: duplicate constraint {} on table {}",
                            py_repr(con_name),
                            py_repr(&tname)
                        )));
                    }
                    let col_canon = live_c.name.clone();
                    tstate.live_constraints.insert(
                        con_key,
                        ConstraintInfo {
                            name: con_name.to_string(),
                            kind: con_kind.to_string(),
                            col: col_canon,
                            valid: !not_val,
                        },
                    );
                }
            }

            manifest.tables.push((tstate, pending_fks));
        }
    }

    if let Some(rels_val) = doc.get("releases") {
        let Some(raw_rels) = rels_val.as_array() else {
            return Err(SqlExtractError::new(format!(
                "{fname}: releases must be a list of release objects"
            )));
        };
        let mut seen_rels = HashSet::new();
        for (r_idx, rel_val) in raw_rels.iter().enumerate() {
            let Some(rel_entries) = rel_val.as_table() else {
                return Err(SqlExtractError::new(format!(
                    "{fname}: releases[{r_idx}] must be an object"
                )));
            };
            let allowed_rel = ["name", "reads", "writes", "soft_deletes", "hard_deletes"];
            let unk_rel = unknown_keys(rel_entries, &allowed_rel);
            if !unk_rel.is_empty() {
                return Err(SqlExtractError::new(format!(
                    "{fname}: unknown key(s) in releases[{r_idx}]: {}",
                    unk_rel.join(", ")
                )));
            }
            let Some(rname_raw) = rel_val.get("name").and_then(ManifestVal::as_str) else {
                return Err(SqlExtractError::new(format!(
                    "{fname}: releases[{r_idx}].name must be a string"
                )));
            };
            let rname = validate_sqlm_ident(rname_raw, "release", &fname, None, None)?;
            let rkey = rname.to_ascii_lowercase();
            if !seen_rels.insert(rkey) {
                return Err(SqlExtractError::new(format!(
                    "{fname}: duplicate release name {}",
                    py_repr(&rname)
                )));
            }

            let parse_tc_list = |field_name: &str| -> Result<Vec<(String, String)>, SqlExtractError> {
                let Some(lv) = rel_val.get(field_name) else {
                    return Ok(Vec::new());
                };
                let Some(raw_list) = lv.as_array() else {
                    return Err(SqlExtractError::new(format!(
                        "{fname}: release {}.{field_name} must be a list",
                        py_repr(&rname)
                    )));
                };
                let mut out = Vec::with_capacity(raw_list.len());
                for item in raw_list {
                    let Some(s) = item.as_str() else {
                        return Err(SqlExtractError::new(format!(
                            "{fname}: release {}.{field_name} item {} must be '<table_name>.<col_name>'",
                            py_repr(&rname),
                            item.repr()
                        )));
                    };
                    if !s.contains('.') {
                        return Err(SqlExtractError::new(format!(
                            "{fname}: release {}.{field_name} item {} must be '<table_name>.<col_name>'",
                            py_repr(&rname),
                            py_repr(s)
                        )));
                    }
                    let parts: Vec<&str> = s.split('.').collect();
                    if parts.len() != 2 {
                        return Err(SqlExtractError::new(format!(
                            "{fname}: release {}.{field_name} item {} must have form '<table>.<col>'",
                            py_repr(&rname),
                            py_repr(s)
                        )));
                    }
                    let t_part =
                        validate_sqlm_ident(parts[0].trim(), "table", &fname, None, None)?;
                    let c_part =
                        validate_sqlm_ident(parts[1].trim(), "column", &fname, None, None)?;
                    out.push((t_part, c_part));
                }
                Ok(out)
            };

            let parse_t_list = |field_name: &str| -> Result<Vec<String>, SqlExtractError> {
                let Some(lv) = rel_val.get(field_name) else {
                    return Ok(Vec::new());
                };
                let Some(raw_list) = lv.as_array() else {
                    return Err(SqlExtractError::new(format!(
                        "{fname}: release {}.{field_name} must be a list",
                        py_repr(&rname)
                    )));
                };
                let mut out = Vec::with_capacity(raw_list.len());
                for item in raw_list {
                    let Some(s) = item.as_str() else {
                        return Err(SqlExtractError::new(format!(
                            "{fname}: release {}.{field_name} item {} must be a table name string",
                            py_repr(&rname),
                            item.repr()
                        )));
                    };
                    out.push(validate_sqlm_ident(
                        s.trim(),
                        "table",
                        &fname,
                        None,
                        None,
                    )?);
                }
                Ok(out)
            };

            manifest.releases.push(ReleaseDef {
                name: rname.clone(),
                reads: parse_tc_list("reads")?,
                writes: parse_tc_list("writes")?,
                soft_deletes: parse_t_list("soft_deletes")?,
                hard_deletes: parse_t_list("hard_deletes")?,
            });
        }
    }

    if let Some(deps_val) = doc.get("deploy_after") {
        let Some(raw_deps) = deps_val.as_array() else {
            return Err(SqlExtractError::new(format!(
                "{fname}: deploy_after must be a list of objects"
            )));
        };
        for (d_idx, dep_val) in raw_deps.iter().enumerate() {
            let Some(dep_entries) = dep_val.as_table() else {
                return Err(SqlExtractError::new(format!(
                    "{fname}: deploy_after[{d_idx}] must be an object"
                )));
            };
            let allowed_dep = [
                "after_file",
                "after_step",
                "from",
                "to",
                "kind",
                "pods",
                "min_ready",
            ];
            let unk_dep = unknown_keys(dep_entries, &allowed_dep);
            if !unk_dep.is_empty() {
                return Err(SqlExtractError::new(format!(
                    "{fname}: unknown key(s) in deploy_after[{d_idx}]: {}",
                    unk_dep.join(", ")
                )));
            }
            let af_opt = dep_val.get("after_file");
            let as_opt = dep_val.get("after_step");
            if af_opt.is_some() == as_opt.is_some() {
                return Err(SqlExtractError::new(format!(
                    "{fname}: deploy_after[{d_idx}] must specify exactly one of 'after_file' or 'after_step'"
                )));
            }
            let mut af: Option<String> = None;
            let mut astep: Option<usize> = None;
            if let Some(af_raw) = af_opt {
                let Some(s) = af_raw.as_str() else {
                    return Err(SqlExtractError::new(format!(
                        "{fname}: deploy_after[{d_idx}].after_file must be a non-empty string"
                    )));
                };
                let tr = s.trim();
                if tr.is_empty() {
                    return Err(SqlExtractError::new(format!(
                        "{fname}: deploy_after[{d_idx}].after_file must be a non-empty string"
                    )));
                }
                af = Some(tr.to_string());
            }
            if let Some(as_raw) = as_opt {
                let Some(n) = as_raw.as_int() else {
                    return Err(SqlExtractError::new(format!(
                        "{fname}: deploy_after[{d_idx}].after_step must be a non-negative integer, got {}",
                        as_raw.repr()
                    )));
                };
                if n < 0 {
                    return Err(SqlExtractError::new(format!(
                        "{fname}: deploy_after[{d_idx}].after_step must be a non-negative integer, got {n}"
                    )));
                }
                astep = Some(n as usize);
            }

            let (Some(frm), Some(to)) = (
                dep_val.get("from").and_then(ManifestVal::as_str),
                dep_val.get("to").and_then(ManifestVal::as_str),
            ) else {
                return Err(SqlExtractError::new(format!(
                    "{fname}: deploy_after[{d_idx}] requires string 'from' and 'to' release names"
                )));
            };
            let frm_id = validate_sqlm_ident(frm, "release", &fname, None, None)?;
            let to_id = validate_sqlm_ident(to, "release", &fname, None, None)?;
            if frm_id.eq_ignore_ascii_case(&to_id) {
                return Err(SqlExtractError::new(format!(
                    "{fname}: deploy_after[{d_idx}] 'from' and 'to' releases must be distinct ({})",
                    py_repr(&frm_id)
                )));
            }

            let dep_kind = match dep_val.get("kind") {
                None => "rolling_deploy".to_string(),
                Some(k_val) => match k_val.as_str() {
                    Some(k @ ("rolling_deploy" | "start_deploy" | "complete_deploy")) => {
                        k.to_string()
                    }
                    _ => {
                        return Err(SqlExtractError::new(format!(
                            "{fname}: deploy_after[{d_idx}].kind must be rolling_deploy, start_deploy, or complete_deploy"
                        )))
                    }
                },
            };

            let mut pods_opt: Option<i64> = None;
            let mut min_ready_opt: Option<i64> = None;
            if let Some(p_raw) = dep_val.get("pods") {
                if dep_kind != "rolling_deploy" {
                    return Err(SqlExtractError::new(format!(
                        "{fname}: deploy_after[{d_idx}].pods is only valid for kind='rolling_deploy'"
                    )));
                }
                let Some(p) = p_raw.as_int() else {
                    return Err(SqlExtractError::new(format!(
                        "{fname}: deploy_after[{d_idx}].pods must be an integer >= 1, got {}",
                        p_raw.repr()
                    )));
                };
                if p < 1 {
                    return Err(SqlExtractError::new(format!(
                        "{fname}: deploy_after[{d_idx}].pods must be an integer >= 1, got {p}"
                    )));
                }
                pods_opt = Some(p);
            }
            if let Some(m_raw) = dep_val.get("min_ready") {
                if dep_kind != "rolling_deploy" {
                    return Err(SqlExtractError::new(format!(
                        "{fname}: deploy_after[{d_idx}].min_ready is only valid for kind='rolling_deploy'"
                    )));
                }
                let Some(m) = m_raw.as_int() else {
                    return Err(SqlExtractError::new(format!(
                        "{fname}: deploy_after[{d_idx}].min_ready must be a non-negative integer, got {}",
                        m_raw.repr()
                    )));
                };
                if m < 0 {
                    return Err(SqlExtractError::new(format!(
                        "{fname}: deploy_after[{d_idx}].min_ready must be a non-negative integer, got {m}"
                    )));
                }
                min_ready_opt = Some(m);
            }
            if let (Some(pods), Some(min_ready)) = (pods_opt, min_ready_opt) {
                if min_ready > pods {
                    return Err(SqlExtractError::new(format!(
                        "{fname}: deploy_after[{d_idx}].min_ready ({min_ready}) cannot exceed pods ({pods})"
                    )));
                }
            }

            manifest.deploy_after.push(DeployAfterRule {
                after_file: af,
                after_step: astep,
                from_rel: frm_id,
                to_rel: to_id,
                kind: dep_kind,
                pods: pods_opt,
                min_ready: min_ready_opt,
            });
        }
    }

    Ok(manifest)
}
