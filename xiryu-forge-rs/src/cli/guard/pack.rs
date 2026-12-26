use super::*;
use crate::config_extract::compose_k8s::K8S_SAFE_IGNORABLE_KIND_API_GROUPS;
use xiryu_decl_ir::toml::{parse_toml, TomlVal as T};

pub(super) struct Pack {
    pub name: String,
    pub source: String,
    pub extractor: String,
    pub fmt: String,
    pub dir: bool,
    pub ignore: Vec<String>,
    pub replicas: i64,
    pub skip_unmodeled: bool,
    pub dialect: String,
    pub releases: String,
    pub allow_rollback: bool,
    pub horizon: Option<i64>,
    pub include: Vec<String>,
    pub exclude: Vec<String>,
    pub checks: Vec<Check>,
}
pub(super) struct Check {
    pub id: String,
    pub prop: String,
    pub expr: String,
    pub each: String,
    pub requires: String,
    pub msg: String,
    pub hint: String,
    pub locate: String,
}

#[derive(Default)]
pub(super) struct Waiver {
    pub target: String,
    pub check: String,
    pub reason: String,
    pub expires: String,
    pub pack: String,
    pub expired: bool,
    pub used: usize,
}

fn document(file: &str, kind: &str, limit: u64) -> Result<T, String> {
    let p = Path::new(file);
    if !p.is_file() {
        return Err(format!("{kind} not found or not a regular file: {file}"));
    }
    let large = || format!("{kind} {file} is larger than {limit} bytes");
    if p.metadata().is_ok_and(|m| m.len() > limit) {
        return Err(large());
    }
    let raw = fs::read_to_string(p)
        .map_err(|e| format!("cannot read {kind} {file}: {}", py_strerror(&e)))?;
    if raw.len() as u64 > limit {
        return Err(large());
    }
    parse_toml(raw.trim_start_matches('\u{feff}'))
        .map_err(|e| format!("{kind} {file} is not valid TOML: {e}"))
}

fn keys(t: &T, at: &str, allowed: &str, required: &str) -> Result<(), String> {
    let fields = t
        .as_table()
        .ok_or_else(|| format!("{at}: expected a table, got {}", t.type_name()))?;
    let allowed: BTreeSet<_> = allowed.split_whitespace().collect();
    let mut unknown: Vec<_> = fields
        .iter()
        .filter(|(k, _)| !allowed.contains(k.as_str()))
        .map(|(k, _)| py_repr(k))
        .collect();
    unknown.sort();
    if !unknown.is_empty() {
        return Err(format!(
            "{at}: unknown key(s) {} (allowed: {})",
            unknown.join(", "),
            allowed.into_iter().collect::<Vec<_>>().join(", ")
        ));
    }
    for k in required.split_whitespace() {
        if t.get(k).is_none() {
            return Err(format!("{at}: missing required key '{k}'"));
        }
    }
    Ok(())
}

pub(super) fn validate(at: &str, v: &str, max: usize) -> Result<(), String> {
    if v.trim().is_empty() {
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

fn text(t: &T, at: &str, k: &str, default: &str) -> Result<String, String> {
    let Some(val) = t.get(k) else {
        return Ok(default.into());
    };
    let at = format!("{at}.{k}");
    let v = val
        .as_str()
        .ok_or_else(|| format!("{at}: expected a string, got {}", val.type_name()))?;
    let max = match k {
        "each" | "requires_any" | "check" => 64,
        "expr" => 400,
        "locate" => 120,
        _ => 300,
    };
    if k != "description" || !v.trim().is_empty() {
        validate(&at, v, max)?
    } else if v.chars().count() > max || tools::printable_str(v) != v {
        return Err(format!("{at}: invalid description"));
    }
    let valid = match k {
        "name" | "pack" => identifier(v, true),
        "id" => identifier(v, false),
        "each" | "requires_any" => v
            .chars()
            .all(|c| c.is_ascii_alphanumeric() || "_*?".contains(c)),
        "expr" => v
            .chars()
            .all(|c| c.is_ascii_alphanumeric() || "_ ()<>=!+-*,.:{}".contains(c)),
        _ => true,
    };
    if !valid {
        return Err(format!("{at}: invalid value {}", py_repr(v)));
    }
    Ok(v.into())
}

fn identifier(v: &str, pack: bool) -> bool {
    v.len() <= 64
        && v.bytes().next().is_some_and(|b| b.is_ascii_alphanumeric())
        && v.chars().all(|c| {
            c.is_ascii_lowercase()
                || c.is_ascii_digit()
                || "_-".contains(c)
                || (!pack && (c.is_ascii_uppercase() || c == '.'))
        })
}

fn choice(t: &T, at: &str, k: &str, default: &str, choices: &str) -> Result<String, String> {
    let v = text(t, at, k, default)?;
    if !choices.split(", ").any(|c| c == v) {
        return Err(format!(
            "{at}.{k}: must be one of {choices}, got {}",
            py_repr(&v)
        ));
    }
    Ok(v)
}

fn list(t: &T, at: &str, k: &str) -> Result<Vec<String>, String> {
    let Some(v) = t.get(k) else { return Ok(vec![]) };
    let items = v.as_array().ok_or_else(|| {
        format!(
            "{at}.{k}: expected an array of strings, got {}",
            v.type_name()
        )
    })?;
    if items.len() > 64 {
        return Err(format!("{at}.{k}: more than 64 entries"));
    }
    items
        .iter()
        .enumerate()
        .map(|(i, v)| {
            let pos = format!("{at}.{k}[{i}]");
            let s = v
                .as_str()
                .ok_or_else(|| format!("{pos}: expected a string, got {}", v.type_name()))?;
            validate(&pos, s, 300)?;
            if k != "ignore_kinds" {
                select::valid_glob(s)?
            }
            Ok(s.to_string())
        })
        .collect()
}

fn schema(t: &T, at: &str, expected: &str) -> Result<(), String> {
    let v = t.get("schema").and_then(T::as_str);
    if v != Some(expected) {
        return Err(format!(
            "{at}: schema must be '{expected}', got {}",
            v.map(py_repr).unwrap_or("None".into())
        ));
    }
    Ok(())
}

fn valid_releases_name(v: &str) -> bool {
    let stem = if let Some(s) = v.strip_suffix(".toml") {
        s
    } else if let Some(s) = v.strip_suffix(".json") {
        s
    } else {
        return false;
    };
    !stem.is_empty()
        && stem.len() <= 100
        && stem.bytes().next().is_some_and(|b| b.is_ascii_alphanumeric())
        && stem
            .bytes()
            .all(|b| b.is_ascii_alphanumeric() || b"_.-".contains(&b))
}

fn builtin(name: &str) -> Option<&'static str> {
    macro_rules! file {
        ($name:literal) => {
            include_str!(concat!(
                "../../../../xiryu-forge/guard_packs/",
                $name,
                ".toml"
            ))
        };
    }
    Some(match name {
        "aws_iam" => file!("aws_iam"),
        "compose" => file!("compose"),
        "terraform" => file!("terraform"),
        "k8s" => file!("k8s"),
        "k8s_rbac" => file!("k8s_rbac"),
        "openapi" => file!("openapi"),
        "postgres" => file!("postgres"),
        "mysql" => file!("mysql"),
        _ => return None,
    })
}

/// What a pack selects, for any extractor: include and exclude globs, the format, and a file read next to the others.
/// A pack that does not load selects nothing; `load` reports why.
pub(super) fn selects(arg: &str) -> Option<(Vec<String>, Vec<String>, String, String)> {
    let doc = if tools::looks_like_schema_path(arg) {
        document(arg, "pack file", 262144).ok()?
    } else {
        parse_toml(builtin(arg)?).ok()?
    };
    let (p, t) = (doc.get("pack")?, doc.get("target")?);
    let word = |k| p.get(k).and_then(T::as_str).unwrap_or("").to_owned();
    let sql = word("extractor") == "sql_migration";
    let format = if sql { "sql".into() } else { Some(word("format")).filter(|f| !f.is_empty()).unwrap_or("auto".into()) };
    Some((list(t, "", "include").ok()?, list(t, "", "exclude").ok()?, format, word("releases")))
}

pub(super) fn load(arg: &str) -> Result<Pack, String> {
    let (doc, source) = if tools::looks_like_schema_path(arg) {
        (document(arg, "pack file", 262144)?, arg.to_owned())
    } else {
        let raw = match builtin(arg) {
            Some(raw) => raw,
            None => return Err(format!(
                "unknown pack {}: use a built-in pack (aws_iam, compose, k8s, k8s_rbac, mysql, openapi, postgres, terraform) or a path to a .toml pack file",
                py_repr(arg)
            )),
        };
        (
            parse_toml(raw).map_err(|e| e.to_string())?,
            format!("builtin:{arg}"),
        )
    };
    let at = format!("pack {source}");
    keys(&doc, &at, "schema pack target check", "")?;
    schema(&doc, &at, "xiryu-guard-pack/v1")?;
    let p = doc
        .get("pack")
        .ok_or_else(|| format!("{at}: missing [pack] table"))?;
    let pa = format!("{at} [pack]");
    keys(
        p, &pa,
        "name description extractor format unit ignore_kinds max_replicas skip_unmodeled_kinds dialect releases allow_rollback horizon",
        "name extractor",
    )?;
    let extractor = choice(p, &pa, "extractor", "", "config_policy, sql_migration")?;
    let is_sql = extractor == "sql_migration";
    if is_sql {
        let mut wrong: Vec<_> = ["format", "ignore_kinds", "max_replicas", "skip_unmodeled_kinds"]
            .into_iter()
            .filter(|k| p.get(k).is_some())
            .map(py_repr)
            .collect();
        wrong.sort();
        if !wrong.is_empty() {
            return Err(format!(
                "{pa}: key(s) {} do not apply to extractor 'sql_migration'",
                wrong.join(", ")
            ));
        }
    } else {
        let mut wrong: Vec<_> = ["dialect", "releases", "allow_rollback", "horizon"]
            .into_iter()
            .filter(|k| p.get(k).is_some())
            .map(py_repr)
            .collect();
        wrong.sort();
        if !wrong.is_empty() {
            return Err(format!(
                "{pa}: key(s) {} do not apply to extractor 'config_policy'",
                wrong.join(", ")
            ));
        }
    }
    let name = text(p, &pa, "name", "")?;
    text(p, &pa, "description", "")?;
    let default_unit = if is_sql { "directory" } else { "file" };
    let dir = choice(p, &pa, "unit", default_unit, "file, directory")? == "directory";
    let (fmt, ignore, replicas, skip_unmodeled, dialect, releases, allow_rollback, horizon) =
        if is_sql {
            let dialect = if p.get("dialect").is_some() {
                choice(p, &pa, "dialect", "", "postgres, mysql")?
            } else {
                String::new()
            };
            let releases = if p.get("releases").is_some() {
                let r = text(p, &pa, "releases", "")?;
                if !valid_releases_name(&r) {
                    return Err(format!("{pa}.releases: invalid value {}", py_repr(&r)));
                }
                r
            } else {
                String::new()
            };
            let allow_rollback = match p.get("allow_rollback") {
                None => false,
                Some(v) => v.as_bool().ok_or_else(|| {
                    format!("{pa}.allow_rollback: expected true or false, got {v:?}")
                })?,
            };
            let horizon = match p.get("horizon") {
                None => None,
                Some(v) => Some(
                    v.as_int()
                        .filter(|i| (0..=32).contains(i))
                        .ok_or_else(|| {
                            format!("{pa}.horizon: expected an integer in 0..32, got {v:?}")
                        })?,
                ),
            };
            (
                String::new(),
                Vec::new(),
                4,
                false,
                dialect,
                releases,
                allow_rollback,
                horizon,
            )
        } else {
            let fmt = choice(
                p,
                &pa,
                "format",
                "auto",
                "auto, aws_iam, compose, k8s, k8s_rbac, openapi, terraform",
            )?;
            let ignore = list(p, &pa, "ignore_kinds")?;
            for k in &ignore {
                if !K8S_SAFE_IGNORABLE_KIND_API_GROUPS
                    .iter()
                    .any(|(name, _)| name == k)
                {
                    return Err(format!(
                        "{pa}.ignore_kinds: {} cannot be ignored (only the passive kinds {})",
                        py_repr(k),
                        K8S_SAFE_IGNORABLE_KIND_API_GROUPS
                            .iter()
                            .map(|p| p.0)
                            .collect::<Vec<_>>()
                            .join(", ")
                    ));
                }
            }
            if p.get("ignore_kinds").is_some() && !matches!(fmt.as_str(), "auto" | "k8s") {
                return Err(format!(
                    "{pa}.ignore_kinds: only applies to format 'k8s' or 'auto'"
                ));
            }
            let replicas = match p.get("max_replicas") {
                None => 4,
                Some(v) => v
                    .as_int()
                    .filter(|i| (1..=64).contains(i))
                    .ok_or_else(|| {
                        format!("{pa}.max_replicas: expected an integer in 1..64, got {v:?}")
                    })?,
            };
            let skip_unmodeled = match p.get("skip_unmodeled_kinds") {
                None => false,
                Some(v) => v.as_bool().ok_or_else(|| {
                    format!("{pa}.skip_unmodeled_kinds: expected true or false, got {v:?}")
                })?,
            };
            if p.get("skip_unmodeled_kinds").is_some()
                && !matches!(fmt.as_str(), "auto" | "k8s" | "k8s_rbac")
            {
                return Err(format!(
                    "{pa}.skip_unmodeled_kinds: only applies to format 'k8s', 'k8s_rbac' or 'auto'"
                ));
            }
            (
                fmt,
                ignore,
                replicas,
                skip_unmodeled,
                String::new(),
                String::new(),
                false,
                None,
            )
        };
    let t = doc
        .get("target")
        .ok_or_else(|| format!("{at}: missing [target] table"))?;
    let ta = format!("{at} [target]");
    keys(t, &ta, "include exclude", "include")?;
    let include = list(t, &ta, "include")?;
    if include.is_empty() {
        return Err(format!("{ta}.include: must not be empty"));
    }
    let exclude = list(t, &ta, "exclude")?;
    let raw = doc
        .get("check")
        .and_then(T::as_array)
        .filter(|a| !a.is_empty())
        .ok_or_else(|| format!("{at}: needs at least one [[check]]"))?;
    if raw.len() > 64 {
        return Err(format!("{at}: more than 64 checks"));
    }
    let mut checks = Vec::new();
    let mut seen = BTreeSet::new();
    for (i, c) in raw.iter().enumerate() {
        let a = format!("{at} [[check]] #{}", i + 1);
        let req = if is_sql {
            "id property message hint"
        } else {
            "id property message hint expr"
        };
        keys(
            c,
            &a,
            "id property expr each requires_any message hint locate",
            req,
        )?;
        let get = |k| text(c, &a, k, "");
        let id = get("id")?;
        if !seen.insert(id.clone()) {
            return Err(format!("{a}: duplicate check id '{id}'"));
        }
        let (prop, expr, each, requires) = if is_sql {
            let prop = choice(
                c,
                &a,
                "property",
                "",
                "read_write_safety, backfill_safety, zero_downtime_lock, fk_integrity, soft_delete_integrity",
            )?;
            let mut extra: Vec<_> = ["expr", "each", "requires_any"]
                .into_iter()
                .filter(|k| c.get(k).is_some())
                .map(py_repr)
                .collect();
            extra.sort();
            if !extra.is_empty() {
                return Err(format!(
                    "{a}: key(s) {} do not apply to extractor 'sql_migration'",
                    extra.join(", ")
                ));
            }
            (prop, String::new(), String::new(), String::new())
        } else {
            let prop = choice(
                c,
                &a,
                "property",
                "",
                concat!(
                    "forbid_flag, forbid_public_db, forbid_broad_public_db, forbid_external_db, ",
                    "require_auth, require_encryption, require_healthy, no_single_point_of_failure"
                ),
            )?;
            let expr = get("expr")?;
            if expr.replace("{var}", "").contains(['{', '}']) {
                return Err(format!(
                    "{a}.expr: braces are only allowed as the `{{var}}` placeholder"
                ));
            }
            if expr
                .split(|c: char| !c.is_ascii_alphanumeric() && c != '_')
                .any(|s| s == "when")
            {
                return Err(format!(
                    "{a}.expr: a `when` clause is not allowed: a guard check must hold unconditionally"
                ));
            }
            let each = get("each")?;
            if !each.is_empty() {
                if !each.contains(['*', '?']) {
                    return Err(format!("{a}.each: must contain a `*` or `?` wildcard"));
                }
                if !expr.contains("{var}") {
                    return Err(format!(
                        "{a}.expr: an `each` check must use the `{{var}}` placeholder"
                    ));
                }
            } else if expr.contains("{var}") {
                return Err(format!("{a}.expr: `{{var}}` needs `each`"));
            }
            (prop, expr, each, get("requires_any")?)
        };
        checks.push(Check {
            id,
            prop,
            expr,
            each,
            requires,
            msg: get("message")?,
            hint: get("hint")?,
            locate: get("locate")?,
        });
    }
    Ok(Pack {
        name,
        source,
        extractor,
        fmt,
        dir,
        ignore,
        replicas,
        skip_unmodeled,
        dialect,
        releases,
        allow_rollback,
        horizon,
        include,
        exclude,
        checks,
    })
}

fn days(year: u64, month: u64) -> u64 {
    match month {
        2 if year % 4 == 0 && (year % 100 != 0 || year % 400 == 0) => 29,
        2 => 28,
        4 | 6 | 9 | 11 => 30,
        _ => 31,
    }
}

pub(super) fn now() -> String {
    let secs = std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)
        .unwrap_or_default()
        .as_secs();
    let (mut y, mut m, mut d) = (1970, 1, secs / 86400);
    while d >= days(y, m) {
        d -= days(y, m);
        m += 1;
        if m == 13 {
            m = 1;
            y += 1
        }
    }
    format!(
        "{y:04}-{m:02}-{:02}T{:02}:{:02}:{:02}Z",
        d + 1,
        secs / 3600 % 24,
        secs / 60 % 60,
        secs % 60
    )
}

fn date(s: &str) -> bool {
    if !s.is_ascii()
        || s.len() != 10
        || !s.bytes().enumerate().all(|(i, b)| {
            if i == 4 || i == 7 {
                b == b'-'
            } else {
                b.is_ascii_digit()
            }
        })
    {
        return false;
    }
    let y = s[..4].parse().unwrap_or(0);
    let m = s[5..7].parse().unwrap_or(0);
    y > 0 && (1..=12).contains(&m) && (1..=days(y, m)).contains(&s[8..].parse().unwrap_or(0))
}

pub(super) fn waivers(file: &str) -> Result<Vec<Waiver>, String> {
    if file.is_empty() {
        return Ok(vec![]);
    }
    let doc = document(file, "waivers file", 1048576)?;
    let at = format!("waivers {file}");
    keys(&doc, &at, "schema waiver", "")?;
    schema(&doc, &at, "xiryu-guard-waivers/v1")?;
    let Some(raw) = doc.get("waiver") else {
        return Ok(vec![]);
    };
    let entries = raw
        .as_array()
        .ok_or_else(|| format!("{at}: `waiver` must be an array of tables ([[waiver]])"))?;
    let today = now();
    let mut result = vec![];
    for (i, w) in entries.iter().enumerate() {
        let a = format!("{at} [[waiver]] #{}", i + 1);
        keys(
            w,
            &a,
            "target check reason expires pack",
            "target check reason",
        )
        .map_err(|e| {
            if e.contains("missing required key") {
                format!("{e} (a waiver needs a target, a check and a reason)")
            } else {
                e
            }
        })?;
        let get = |k| text(w, &a, k, "");
        let target = get("target")?;
        select::valid_glob(&target)?;
        let check = get("check")?;
        if check != "*" && !identifier(&check, false) {
            return Err(format!(
                "{a}.check: must be a check id or '*', got {}",
                py_repr(&check)
            ));
        }
        let reason = get("reason")?;
        if reason.trim().chars().count() < 3 {
            return Err(format!(
                "{a}.reason: must explain why the finding is accepted"
            ));
        }
        let expires = match w.get("expires") {
            None => String::new(),
            Some(T::Datetime(s) | T::Str(s)) if date(s) => s.clone(),
            Some(v) => {
                return Err(format!(
                    "{a}.expires: expected a date (YYYY-MM-DD), got {v:?}"
                ))
            }
        };
        result.push(Waiver {
            target,
            check,
            reason,
            expired: !expires.is_empty() && expires.as_str() < &today[..10],
            expires,
            pack: get("pack")?,
            used: 0,
        });
    }
    Ok(result)
}

#[test]
fn waiver_expiration_requires_a_calendar_date() {
    assert!(date("2000-02-29"));
    assert!(!date("2100-02-29"));
    assert!(!date("2026-04-31"));
    assert!(!date("0000-01-01"));
    assert!(!date("2026-1-01"));
}
