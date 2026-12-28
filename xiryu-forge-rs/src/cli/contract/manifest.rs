//! Strict parser and validator for `xiryu-contract/v1` manifests (`xiryu-contract.toml`).
use std::collections::{BTreeMap, BTreeSet};
use std::fs;
use std::path::{Path, PathBuf};

use xiryu_decl_ir::toml::{parse_toml, TomlVal as T};

use crate::cli::tools::{is_declarative_domain_arg, printable_str, CliErr};
use crate::contract_grounding_impl::DefaultContractGroundingEngine;
use crate::contract_grounding_spec::{
    ConformanceGateConfig, ConformanceSurface, ContractGroundingEngine, ExtractedSourceConfig,
    ExtractedSourceExtractor, MetaGateConfig, MetaSurface, DEFAULT_CONFORMANCE_TIMEOUT_MS,
};
use crate::frontend_plugin_stdio::{load_manifest as load_plugin_manifest, PluginManifest};
use crate::verified_domain_registry::{default_verified_domain_registry, resolve_verified_domain};
use crate::verified_domain_spec::VerifiedDomainRegistry;

pub const CONTRACT_SCHEMA: &str = "xiryu-contract/v1";
const MAX_MANIFEST_BYTES: u64 = 1 << 20;

#[derive(Debug, Clone)]
pub(super) struct CapabilityCfg {
    pub req: Option<PathBuf>,
    pub capabilities: Vec<String>,
    pub must_enable: Vec<String>,
    pub depth: Option<i64>,
    pub max_states: Option<i64>,
}

#[derive(Debug, Clone)]
pub(super) struct StructureCfg {
    pub checks: Vec<String>,
    pub max_states: Option<i64>,
}

#[derive(Debug, Clone)]
pub(super) struct DiffCfg {
    pub allow: Option<PathBuf>,
    pub depth: Option<i64>,
    pub max_states: Option<i64>,
}

#[derive(Debug, Clone)]
pub(super) struct JudgmentCfg {
    pub store: PathBuf,
    pub allow_judgment_change: bool,
    pub depth: Option<i64>,
    pub max_states: Option<i64>,
}

#[derive(Debug, Clone)]
pub(super) struct TraceCheckCfg {
    pub log: PathBuf,
    pub map: Option<PathBuf>,
    pub jsonl: bool,
    pub require_actions: Vec<String>,
    pub expect_violation: bool,
    pub no_check_init: bool,
}

#[derive(Debug, Clone)]
pub(super) struct ContractEntry {
    pub name: String,
    pub description: Option<String>,
    pub spec: PathBuf,
    /// Raw domain string (`workflow`, `state_machine`, etc., built-in native verified domain like
    /// `sql_migration`, or resolved `.toml` path). Mutually exclusive with `frontend_plugin`.
    pub domain: Option<String>,
    /// Normalized manifest-declared `domain` value (for baseline selection-change detection).
    pub raw_domain: Option<String>,
    /// Resolved path if `domain` refers to a local `.toml` file.
    pub domain_file: Option<PathBuf>,
    /// Resolved path if `frontend_plugin` refers to an external plugin manifest `.toml` file.
    /// Mutually exclusive with `domain`.
    pub frontend_plugin: Option<PathBuf>,
    /// Normalized manifest-declared `frontend_plugin` value (for baseline selection-change detection).
    pub raw_frontend_plugin: Option<String>,
    /// True when `domain` names a built-in native Tier 2 `VerifiedDomain` (explicit or inferred from `.sqlm`).
    #[allow(dead_code)]
    pub is_native_verified_domain: bool,
    /// Effective domain passed to native runners (equals `domain`, or inferred Tier 2 name such as `"sql_migration"` for `.sqlm`).
    pub effective_domain: Option<String>,
    /// Pre-resolved surface for `[contract.meta]` (avoids reloading plugin manifests in Phase C host).
    pub meta_surface: Option<MetaSurface>,
    /// Pre-resolved surface for `[contract.conformance]`.
    pub conformance_surface: ConformanceSurface,
    pub code_refs: Vec<String>,
    pub capability: Option<CapabilityCfg>,
    pub structure: Option<StructureCfg>,
    pub diff: Option<DiffCfg>,
    pub judgment: Option<JudgmentCfg>,
    pub trace_check: Option<TraceCheckCfg>,
    pub meta: Option<MetaGateConfig>,
    pub conformance: Option<ConformanceGateConfig>,
    pub extracted_source: Option<ExtractedSourceConfig>,
}

#[derive(Debug, Clone)]
pub(super) struct ContractManifest {
    pub path: PathBuf,
    pub name: Option<String>,
    pub contracts: Vec<ContractEntry>,
}

impl ContractManifest {
    /// Every input file read by this manifest (for `--*-out` overwrite protection).
    pub(super) fn input_files(&self) -> Vec<PathBuf> {
        let mut out = vec![self.path.clone()];
        for c in &self.contracts {
            out.push(c.spec.clone());
            if let Some(d) = &c.domain_file {
                out.push(d.clone());
            }
            if let Some(fp) = &c.frontend_plugin {
                out.push(fp.clone());
            }
            if let Some(cap) = &c.capability {
                if let Some(r) = &cap.req {
                    out.push(r.clone());
                }
            }
            if let Some(df) = &c.diff {
                if let Some(a) = &df.allow {
                    out.push(a.clone());
                }
            }
            if let Some(j) = &c.judgment {
                out.push(j.store.clone());
            }
            if let Some(tc) = &c.trace_check {
                out.push(tc.log.clone());
                if let Some(m) = &tc.map {
                    out.push(m.clone());
                }
            }
            if let Some(conf) = &c.conformance {
                out.push(conf.obs.clone());
                if let Some(p) = &conf.plan {
                    out.push(p.clone());
                }
            }
            if let Some(ext) = &c.extracted_source {
                for input in &ext.inputs {
                    out.push(input.clone());
                    if input.is_dir() {
                        if let Ok(entries) = fs::read_dir(input) {
                            for entry in entries.flatten() {
                                let p = entry.path();
                                if p.extension()
                                    .and_then(|e| e.to_str())
                                    .is_some_and(|e| e.eq_ignore_ascii_case("sql"))
                                {
                                    out.push(p);
                                }
                            }
                        }
                    }
                }
                if let Some(t) = &ext.target {
                    out.push(t.clone());
                }
                if let Some(r) = &ext.releases {
                    out.push(r.clone());
                }
            }
        }
        out
    }
}

pub(super) fn resolve_manifest_path(raw: Option<&str>) -> Result<PathBuf, CliErr> {
    let target = Path::new(raw.unwrap_or("."));
    if target.is_dir() {
        let candidate = target.join("xiryu-contract.toml");
        if !candidate.is_file() {
            return Err(CliErr::msg(format!(
                "no xiryu-contract.toml found in directory {}",
                target.display()
            )));
        }
        return Ok(candidate);
    }
    if !target.is_file() {
        return Err(CliErr::msg(format!(
            "contract manifest not found or not a regular file: {}",
            target.display()
        )));
    }
    Ok(target.to_path_buf())
}

fn check_printable(at: &str, v: &str, max: usize, allow_empty: bool) -> Result<(), String> {
    if !allow_empty && v.trim().is_empty() {
        return Err(format!("{at}: must not be empty"));
    }
    if v.chars().count() > max {
        return Err(format!("{at}: longer than {max} characters"));
    }
    if printable_str(v) != v {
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
    val.as_str()
        .map(Some)
        .ok_or_else(|| format!("{at}.{key}: expected a string, got {}", val.type_name()))
}

fn read_bool(t: &T, at: &str, key: &str) -> Result<Option<bool>, String> {
    let Some(val) = t.get(key) else {
        return Ok(None);
    };
    val.as_bool()
        .map(Some)
        .ok_or_else(|| format!("{at}.{key}: expected a boolean, got {}", val.type_name()))
}

fn read_int(t: &T, at: &str, key: &str, min: i64) -> Result<Option<i64>, String> {
    let Some(val) = t.get(key) else {
        return Ok(None);
    };
    let n = val
        .as_int()
        .ok_or_else(|| format!("{at}.{key}: expected an integer, got {}", val.type_name()))?;
    if n < min {
        return Err(format!("{at}.{key}: must be >= {min}, got {n}"));
    }
    Ok(Some(n))
}

fn read_str_list(t: &T, at: &str, key: &str) -> Result<Vec<String>, String> {
    let Some(val) = t.get(key) else {
        return Ok(Vec::new());
    };
    let arr = val
        .as_array()
        .ok_or_else(|| format!("{at}.{key}: expected an array of strings, got {}", val.type_name()))?;
    let mut out = Vec::with_capacity(arr.len());
    for (idx, item) in arr.iter().enumerate() {
        let s = item.as_str().ok_or_else(|| {
            format!(
                "{at}.{key}[{idx}]: expected a string, got {}",
                item.type_name()
            )
        })?;
        check_printable(&format!("{at}.{key}[{idx}]"), s, 500, false)?;
        out.push(s.to_owned());
    }
    Ok(out)
}

fn read_int_any(t: &T, at: &str, key: &str) -> Result<Option<i64>, String> {
    let Some(val) = t.get(key) else {
        return Ok(None);
    };
    val.as_int()
        .map(Some)
        .ok_or_else(|| format!("{at}.{key}: expected an integer, got {}", val.type_name()))
}

fn read_raw_str_list(t: &T, at: &str, key: &str) -> Result<Vec<String>, String> {
    let Some(val) = t.get(key) else {
        return Ok(Vec::new());
    };
    let arr = val
        .as_array()
        .ok_or_else(|| format!("{at}.{key}: expected an array of strings, got {}", val.type_name()))?;
    let mut out = Vec::with_capacity(arr.len());
    for (idx, item) in arr.iter().enumerate() {
        let s = item.as_str().ok_or_else(|| {
            format!(
                "{at}.{key}[{idx}]: expected a string, got {}",
                item.type_name()
            )
        })?;
        out.push(s.to_owned());
    }
    Ok(out)
}

fn resolve_rel_path(base_dir: &Path, raw: &str, at: &str) -> Result<PathBuf, String> {
    if raw.is_empty() {
        return Ok(PathBuf::new());
    }
    check_printable(at, raw, 1024, true)?;
    let p = Path::new(raw);
    Ok(if p.is_absolute() {
        p.to_path_buf()
    } else {
        base_dir.join(p)
    })
}

fn resolve_rel(base_dir: &Path, raw: &str, at: &str) -> Result<PathBuf, String> {
    check_printable(at, raw, 1024, false)?;
    let p = Path::new(raw);
    let resolved = if p.is_absolute() {
        p.to_path_buf()
    } else {
        base_dir.join(p)
    };
    if !resolved.is_file() {
        return Err(format!(
            "{at}: file not found or not a regular file: {}",
            resolved.display()
        ));
    }
    Ok(resolved)
}

fn looks_like_domain_path(raw: &str) -> bool {
    raw.ends_with(".toml")
        || raw.contains('/')
        || raw.contains('\\')
        || raw.starts_with('.')
}

pub(super) fn normalize_rel_key(raw: &str) -> String {
    let mut s = raw.replace('\\', "/");
    while let Some(rest) = s.strip_prefix("./") {
        s = rest.to_owned();
    }
    s
}

/// Extract each `[[contract]]`'s normalized `(domain, frontend_plugin)` selection from a
/// baseline manifest TOML string without requiring referenced files to exist on disk.
pub(super) fn parse_baseline_selections(
    raw: &str,
) -> Option<BTreeMap<String, (Option<String>, Option<String>)>> {
    let doc = parse_toml(raw.trim_start_matches('\u{feff}')).ok()?;
    let entries = doc.get("contract").and_then(T::as_array)?;
    let mut out = BTreeMap::new();
    for item in entries {
        let Some(name) = item.get("name").and_then(T::as_str) else {
            continue;
        };
        let dom = item.get("domain").and_then(T::as_str).map(normalize_rel_key);
        let fp = item
            .get("frontend_plugin")
            .and_then(T::as_str)
            .map(normalize_rel_key);
        out.insert(name.to_owned(), (dom, fp));
    }
    Some(out)
}

pub(super) fn load_manifest(path: &Path) -> Result<ContractManifest, CliErr> {
    if !path.is_file() {
        return Err(CliErr::msg(format!(
            "contract manifest not found or not a regular file: {}",
            path.display()
        )));
    }
    if path.metadata().is_ok_and(|m| m.len() > MAX_MANIFEST_BYTES) {
        return Err(CliErr::msg(format!(
            "contract manifest {} is larger than {MAX_MANIFEST_BYTES} bytes",
            path.display()
        )));
    }
    let bytes = fs::read(path).map_err(|e| {
        CliErr::msg(format!(
            "cannot read contract manifest {}: {}",
            path.display(),
            crate::py_text::py_strerror(&e)
        ))
    })?;
    let raw = String::from_utf8(bytes).map_err(|_| {
        CliErr::msg(format!(
            "contract manifest {} is not valid UTF-8",
            path.display()
        ))
    })?;
    let base_dir = path
        .parent()
        .filter(|p| !p.as_os_str().is_empty())
        .unwrap_or_else(|| Path::new("."));
    parse_manifest_str(&raw, path, base_dir).map_err(CliErr::msg)
}

pub(super) fn parse_manifest_str(
    raw: &str,
    path: &Path,
    base_dir: &Path,
) -> Result<ContractManifest, String> {
    let label = path.display().to_string();
    let doc = parse_toml(raw.trim_start_matches('\u{feff}'))
        .map_err(|e| format!("contract manifest {label} is not valid TOML: {e}"))?;
    check_keys(&doc, &label, &["schema", "name", "contract"], &["schema", "contract"])?;
    let schema = read_str(&doc, &label, "schema")?.unwrap();
    if schema != CONTRACT_SCHEMA {
        return Err(format!(
            "{label}.schema: expected {CONTRACT_SCHEMA:?}, got {schema:?}"
        ));
    }
    let suite_name = match read_str(&doc, &label, "name")? {
        Some(n) => {
            check_printable(&format!("{label}.name"), n, 200, false)?;
            Some(n.to_owned())
        }
        None => None,
    };
    let entries = doc
        .get("contract")
        .and_then(T::as_array)
        .ok_or_else(|| format!("{label}.contract: expected an array of [[contract]] tables"))?;
    if entries.is_empty() {
        return Err(format!(
            "{label}.contract: must declare at least one [[contract]] entry"
        ));
    }

    let mut seen_names = BTreeSet::new();
    let mut contracts = Vec::with_capacity(entries.len());
    for (idx, item) in entries.iter().enumerate() {
        let at = format!("{label}.contract[{idx}]");
        check_keys(
            item,
            &at,
            &[
                "name",
                "description",
                "spec",
                "domain",
                "frontend_plugin",
                "code_refs",
                "capability",
                "structure",
                "diff",
                "judgment",
                "trace_check",
                "meta",
                "conformance",
                "extracted_source",
            ],
            &["name", "spec"],
        )?;
        let name = read_str(item, &at, "name")?.unwrap();
        check_printable(&format!("{at}.name"), name, 128, false)?;
        if !seen_names.insert(name.to_owned()) {
            return Err(format!("{at}.name: duplicate contract name {name:?}"));
        }
        let description = match read_str(item, &at, "description")? {
            Some(d) => {
                check_printable(&format!("{at}.description"), d, 500, true)?;
                Some(d.to_owned())
            }
            None => None,
        };
        let spec_raw = read_str(item, &at, "spec")?.unwrap();
        let spec = resolve_rel(base_dir, spec_raw, &format!("{at}.spec"))?;

        let (frontend_plugin, raw_frontend_plugin) = match read_str(item, &at, "frontend_plugin")? {
            Some(fp_raw) => {
                check_printable(&format!("{at}.frontend_plugin"), fp_raw, 1024, false)?;
                let resolved = resolve_rel(base_dir, fp_raw, &format!("{at}.frontend_plugin"))?;
                (Some(resolved), Some(normalize_rel_key(fp_raw)))
            }
            None => (None, None),
        };

        let (domain, raw_domain, domain_file, is_native_verified_domain) =
            match read_str(item, &at, "domain")? {
                Some(d_raw) => {
                    check_printable(&format!("{at}.domain"), d_raw, 1024, false)?;
                    let norm = normalize_rel_key(d_raw);
                    if looks_like_domain_path(d_raw) {
                        let resolved = resolve_rel(base_dir, d_raw, &format!("{at}.domain"))?;
                        (
                            Some(resolved.to_string_lossy().into_owned()),
                            Some(norm),
                            Some(resolved),
                            false,
                        )
                    } else if is_declarative_domain_arg(d_raw) {
                        (Some(d_raw.to_owned()), Some(norm), None, false)
                    } else if crate::verified_domain_registry::default_verified_domain_registry()
                        .lookup_by_name(d_raw)
                        .is_some()
                    {
                        (Some(d_raw.to_owned()), Some(norm), None, true)
                    } else {
                        return Err(format!(
                            "{at}.domain: {d_raw:?} is not a declarative DSFL template, domains/{d_raw}/domain.toml, or built-in native verified domain (e.g. sql_migration); Python DSFLs are not supported in `xiryu contract check` (run `xiryu guard` or `xiryu check --domain {d_raw}`)"
                        ));
                    }
                }
                None => (None, None, None, false),
            };

        if domain.is_some() && frontend_plugin.is_some() {
            return Err(format!(
                "{at}: 'domain' and 'frontend_plugin' are mutually exclusive on contract {name:?}"
            ));
        }

        // Reuse the same native VerifiedDomain resolver as `xiryu check`/`meta`/`conformance`
        // BEFORE surface-dependent validation (trace_check, judgment, meta, conformance)
        // so omitted `domain` on `.sqlm` matches explicit `domain = "sql_migration"` (Codex H3).
        let inferred_native_name = if domain.is_none() && frontend_plugin.is_none() {
            resolve_verified_domain(&default_verified_domain_registry(), None, Some(&spec))
                .map(|d| d.name().to_owned())
        } else {
            None
        };
        let is_native_verified_domain =
            is_native_verified_domain || inferred_native_name.is_some();
        let effective_domain = domain.clone().or(inferred_native_name);

        let mut code_refs = read_str_list(item, &at, "code_refs")?;
        code_refs.sort();
        code_refs.dedup();

        let capability = match item.get("capability") {
            None => None,
            Some(tbl) => {
                let cat = format!("{at}.capability");
                check_keys(
                    tbl,
                    &cat,
                    &["req", "capabilities", "must_enable", "depth", "max_states"],
                    &[],
                )?;
                let req = read_str(tbl, &cat, "req")?
                    .map(|r| resolve_rel(base_dir, r, &format!("{cat}.req")))
                    .transpose()?;
                let capabilities = read_str_list(tbl, &cat, "capabilities")?;
                let must_enable = read_str_list(tbl, &cat, "must_enable")?;
                if req.is_none() && capabilities.is_empty() && must_enable.is_empty() {
                    return Err(format!(
                        "{cat}: must specify at least one of 'req', 'capabilities', or 'must_enable'"
                    ));
                }
                if effective_domain.is_none() && frontend_plugin.is_none() {
                    return Err(format!(
                        "{cat}: capability checks require 'domain' or 'frontend_plugin' on contract {name:?}"
                    ));
                }
                let depth = read_int(tbl, &cat, "depth", 0)?;
                let max_states = read_int(tbl, &cat, "max_states", 1)?;
                Some(CapabilityCfg {
                    req,
                    capabilities,
                    must_enable,
                    depth,
                    max_states,
                })
            }
        };

        let structure = match item.get("structure") {
            None => None,
            Some(tbl) => {
                let sat = format!("{at}.structure");
                check_keys(tbl, &sat, &["checks", "max_states"], &[])?;
                let checks = read_str_list(tbl, &sat, "checks")?;
                let max_states = read_int(tbl, &sat, "max_states", 1)?;
                Some(StructureCfg { checks, max_states })
            }
        };

        let diff = match item.get("diff") {
            None => None,
            Some(tbl) => {
                let dat = format!("{at}.diff");
                check_keys(tbl, &dat, &["allow", "depth", "max_states"], &[])?;
                let allow = read_str(tbl, &dat, "allow")?
                    .map(|a| resolve_rel(base_dir, a, &format!("{dat}.allow")))
                    .transpose()?;
                let depth = read_int(tbl, &dat, "depth", 0)?;
                let max_states = read_int(tbl, &dat, "max_states", 1)?;
                Some(DiffCfg {
                    allow,
                    depth,
                    max_states,
                })
            }
        };

        let judgment = match item.get("judgment") {
            None => None,
            Some(tbl) => {
                let jat = format!("{at}.judgment");
                check_keys(
                    tbl,
                    &jat,
                    &["store", "allow_judgment_change", "depth", "max_states"],
                    &["store"],
                )?;
                let store_raw = read_str(tbl, &jat, "store")?.unwrap();
                let store = resolve_rel(base_dir, store_raw, &format!("{jat}.store"))?;
                let allow_judgment_change =
                    read_bool(tbl, &jat, "allow_judgment_change")?.unwrap_or(false);
                let depth = read_int(tbl, &jat, "depth", 0)?;
                let max_states = read_int(tbl, &jat, "max_states", 1)?;
                if domain.is_none() || is_native_verified_domain || frontend_plugin.is_some() {
                    return Err(format!(
                        "{jat}: judgment checks require a declarative 'domain' on contract {name:?} (not supported on core .xry, native Tier 2 verified domains, or 'frontend_plugin')"
                    ));
                }
                Some(JudgmentCfg {
                    store,
                    allow_judgment_change,
                    depth,
                    max_states,
                })
            }
        };

        let trace_check = match item.get("trace_check") {
            None => None,
            Some(tbl) => {
                let tat = format!("{at}.trace_check");
                check_keys(
                    tbl,
                    &tat,
                    &[
                        "log",
                        "map",
                        "jsonl",
                        "require_actions",
                        "expect_violation",
                        "no_check_init",
                    ],
                    &["log"],
                )?;
                if is_native_verified_domain || frontend_plugin.is_some() {
                    return Err(format!(
                        "{tat}: trace_check is supported on core .xry and declarative domains only (not supported on native Tier 2 verified domains or 'frontend_plugin' on contract {name:?})"
                    ));
                }
                let log_raw = read_str(tbl, &tat, "log")?.unwrap();
                let log = resolve_rel(base_dir, log_raw, &format!("{tat}.log"))?;
                let map = read_str(tbl, &tat, "map")?
                    .map(|m| resolve_rel(base_dir, m, &format!("{tat}.map")))
                    .transpose()?;
                let default_jsonl = log
                    .extension()
                    .and_then(|e| e.to_str())
                    .is_some_and(|e| e.eq_ignore_ascii_case("jsonl"));
                let jsonl = read_bool(tbl, &tat, "jsonl")?.unwrap_or(default_jsonl);
                let require_actions = read_str_list(tbl, &tat, "require_actions")?;
                if !require_actions.is_empty() && map.is_none() {
                    return Err(format!(
                        "{tat}.require_actions: requires 'map' (xiryu-trace-map/v1) to be set"
                    ));
                }
                let expect_violation = read_bool(tbl, &tat, "expect_violation")?.unwrap_or(false);
                let no_check_init = read_bool(tbl, &tat, "no_check_init")?.unwrap_or(false);
                Some(TraceCheckCfg {
                    log,
                    map,
                    jsonl,
                    require_actions,
                    expect_violation,
                    no_check_init,
                })
            }
        };

        let engine = DefaultContractGroundingEngine;

        let meta_surface = if item.get("meta").is_some() {
            Some(if let Some(fp) = &frontend_plugin {
                let pm = load_plugin_manifest(fp)
                    .map_err(|e| format!("{at}.frontend_plugin: invalid plugin manifest {}: {e}", fp.display()))?;
                match pm {
                    PluginManifest::Tier1 { .. } => MetaSurface::Tier1FrontendPlugin,
                    PluginManifest::Tier2 { .. } => MetaSurface::Tier2FrontendPlugin,
                }
            } else if is_native_verified_domain {
                MetaSurface::Tier2NativeDomain
            } else if domain.is_some() {
                MetaSurface::Declarative
            } else {
                MetaSurface::CoreXry
            })
        } else {
            None
        };

        let meta = match item.get("meta") {
            None => None,
            Some(tbl) => {
                let mat = format!("{at}.meta");
                check_keys(
                    tbl,
                    &mat,
                    &["strict", "include_synthetic", "allow_survived", "depth"],
                    &[],
                )?;
                let strict = read_bool(tbl, &mat, "strict")?.unwrap_or(false);
                let include_synthetic = read_bool(tbl, &mat, "include_synthetic")?.unwrap_or(false);
                let allow_survived = read_raw_str_list(tbl, &mat, "allow_survived")?;
                let depth = read_int_any(tbl, &mat, "depth")?;
                let cfg = MetaGateConfig {
                    strict,
                    include_synthetic,
                    allow_survived,
                    depth,
                };
                engine
                    .validate_meta_config(&cfg, meta_surface.unwrap())
                    .map_err(|e| e.to_string())?;
                Some(cfg)
            }
        };

        let conformance_surface = if frontend_plugin.is_some() {
            ConformanceSurface::FrontendPlugin
        } else if is_native_verified_domain {
            ConformanceSurface::Tier2NativeDomain
        } else if domain.is_some() {
            ConformanceSurface::Declarative
        } else {
            ConformanceSurface::CoreXry
        };

        let conformance = match item.get("conformance") {
            None => None,
            Some(tbl) => {
                let cat = format!("{at}.conformance");
                check_keys(
                    tbl,
                    &cat,
                    &["cmd", "obs", "plan", "require_action_coverage", "timeout_ms"],
                    &["cmd", "obs"],
                )?;
                let cmd = read_raw_str_list(tbl, &cat, "cmd")?;
                let obs_raw = read_str(tbl, &cat, "obs")?.unwrap();
                let obs = resolve_rel(base_dir, obs_raw, &format!("{cat}.obs"))?;
                let plan = read_str(tbl, &cat, "plan")?
                    .map(|p| resolve_rel(base_dir, p, &format!("{cat}.plan")))
                    .transpose()?;
                let require_action_coverage =
                    read_bool(tbl, &cat, "require_action_coverage")?.unwrap_or(false);
                let timeout_ms = match read_int_any(tbl, &cat, "timeout_ms")? {
                    Some(n) if n >= 0 => n as u64,
                    Some(n) => {
                        return Err(format!("{cat}.timeout_ms: must be positive, got {n}"));
                    }
                    None => DEFAULT_CONFORMANCE_TIMEOUT_MS,
                };
                let cfg = ConformanceGateConfig {
                    cmd,
                    obs,
                    plan,
                    require_action_coverage,
                    timeout_ms,
                };
                engine
                    .validate_conformance_config(&cfg, conformance_surface)
                    .map_err(|e| e.to_string())?;
                if frontend_plugin.is_some() {
                    return Err(format!(
                        "{cat}: conformance is not supported with 'frontend_plugin' on contract {name:?}"
                    ));
                }
                Some(cfg)
            }
        };

        let extracted_source = match item.get("extracted_source") {
            None => None,
            Some(tbl) => {
                let eat = format!("{at}.extracted_source");
                check_keys(
                    tbl,
                    &eat,
                    &[
                        "extractor",
                        "inputs",
                        "target",
                        "releases",
                        "horizon",
                        "allow_rollback",
                        "max_replicas",
                        "emit_pools",
                        "ignore_kind",
                    ],
                    &["extractor", "inputs"],
                )?;
                let extractor_raw = read_str(tbl, &eat, "extractor")?.unwrap();
                let extractor = ExtractedSourceExtractor::parse(extractor_raw)
                    .map_err(|e| e.to_string())?;
                let raw_inputs = read_raw_str_list(tbl, &eat, "inputs")?;
                let mut inputs = Vec::with_capacity(raw_inputs.len());
                for (i_idx, raw_p) in raw_inputs.iter().enumerate() {
                    inputs.push(resolve_rel_path(
                        base_dir,
                        raw_p,
                        &format!("{eat}.inputs[{i_idx}]"),
                    )?);
                }
                let target = read_str(tbl, &eat, "target")?
                    .map(|t| resolve_rel_path(base_dir, t, &format!("{eat}.target")))
                    .transpose()?;
                let releases = read_str(tbl, &eat, "releases")?
                    .map(|r| resolve_rel_path(base_dir, r, &format!("{eat}.releases")))
                    .transpose()?;
                let horizon = read_int_any(tbl, &eat, "horizon")?;
                let allow_rollback = read_bool(tbl, &eat, "allow_rollback")?;
                let max_replicas = read_int_any(tbl, &eat, "max_replicas")?;
                let emit_pools = read_bool(tbl, &eat, "emit_pools")?;
                let ignore_kind = match tbl.get("ignore_kind") {
                    None => None,
                    Some(_) => Some(read_raw_str_list(tbl, &eat, "ignore_kind")?),
                };
                let cfg = ExtractedSourceConfig {
                    extractor,
                    inputs,
                    target,
                    releases,
                    horizon,
                    allow_rollback,
                    max_replicas,
                    emit_pools,
                    ignore_kind,
                };
                engine
                    .validate_extracted_source_config(&cfg)
                    .map_err(|e| e.to_string())?;
                Some(cfg)
            }
        };

        contracts.push(ContractEntry {
            name: name.to_owned(),
            description,
            spec,
            domain,
            raw_domain,
            domain_file,
            frontend_plugin,
            raw_frontend_plugin,
            is_native_verified_domain,
            effective_domain,
            meta_surface,
            conformance_surface,
            code_refs,
            capability,
            structure,
            diff,
            judgment,
            trace_check,
            meta,
            conformance,
            extracted_source,
        });
    }

    Ok(ContractManifest {
        path: path.to_path_buf(),
        name: suite_name,
        contracts,
    })
}
