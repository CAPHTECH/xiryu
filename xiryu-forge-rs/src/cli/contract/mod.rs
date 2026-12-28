//! PR contract gate (`xiryu contract check`): aggregates spec health (`check` + optional
//! `capability` / `structure`), change drift (`diff` + `judgment --baseline` when `--base-ref`
//! is given), and runtime log verification (`trace check --map`) from `xiryu-contract.toml`
//! (`xiryu-contract/v1`), preserving every check's `Assurance`, `Scope`, and `unmodeled`.

use std::collections::{BTreeMap, BTreeSet};
use std::env;
use std::fs;
use std::path::{Path, PathBuf};
use std::process::{Command, ExitCode};

use crate::cli::options;
use crate::cli::tools::{one_line, CliErr};
use crate::json::{parse_json, Json};
use crate::solver::probe_output;

mod manifest;
mod sarif;

use manifest::{load_manifest, resolve_manifest_path, ContractEntry, ContractManifest};

pub const REPORT_SCHEMA: &str = "xiryu-contract-report/v1";
pub const EVIDENCE_ENVELOPE_SCHEMA: &str = "xiryu-contract-evidence/v1";
const HELP: &str = include_str!("help.txt");

#[derive(Default)]
struct CheckArgs {
    path: Option<String>,
    base_ref: Option<String>,
    json: bool,
    json_out: Option<String>,
    evidence_out: Option<String>,
    sarif_out: Option<String>,
    markdown_out: Option<String>,
}

#[derive(Debug, Clone)]
pub(super) struct CheckResult {
    pub kind: String,
    pub status: String,
    pub exit_code: u8,
    pub assurance: Option<String>,
    pub scope: String,
    pub unmodeled: String,
    pub detail: String,
    pub code_refs: Vec<String>,
    pub report: Option<Json>,
}

#[derive(Debug, Clone)]
pub(super) struct ContractRun {
    pub name: String,
    pub description: Option<String>,
    pub spec: String,
    pub domain: Option<String>,
    pub frontend_plugin: Option<String>,
    pub code_refs: Vec<String>,
    pub status: String,
    pub exit_code: u8,
    pub checks: Vec<CheckResult>,
    pub evidence: Option<Json>,
}

struct TempDirGuard(PathBuf);

impl TempDirGuard {
    fn new(prefix: &str) -> Result<Self, CliErr> {
        let mut dir = env::temp_dir();
        let pid = std::process::id();
        let stamp = std::time::SystemTime::now()
            .duration_since(std::time::UNIX_EPOCH)
            .map(|d| d.as_nanos())
            .unwrap_or(0);
        dir.push(format!("{prefix}-{pid}-{stamp}"));
        fs::create_dir_all(&dir)
            .map_err(|e| CliErr::msg(format!("cannot create temp dir {}: {e}", dir.display())))?;
        Ok(Self(dir))
    }

    fn path(&self) -> &Path {
        &self.0
    }
}

impl Drop for TempDirGuard {
    fn drop(&mut self) {
        let _ = fs::remove_dir_all(&self.0);
    }
}

fn result_label(code: u8) -> &'static str {
    match code {
        0 => "PASS",
        1 => "FAIL",
        3 => "INCONCLUSIVE",
        4 => "REJECTED",
        5 => "INVALID_TRACE",
        _ => "ERROR",
    }
}

fn s(v: impl AsRef<str>) -> Json {
    Json::Str(v.as_ref().to_owned())
}

fn opt_s(v: &Option<String>) -> Json {
    v.as_deref().map_or(Json::Null, s)
}

fn str_list(items: &[String]) -> Json {
    Json::Array(items.iter().map(s).collect())
}

fn parse_check_args(args: &[String]) -> Result<Option<CheckArgs>, CliErr> {
    let mut out = CheckArgs::default();
    let mut i = 0usize;
    while i < args.len() {
        let tok = &args[i];
        if tok == "--" {
            for rest in &args[i + 1..] {
                if out.path.is_none() {
                    out.path = Some(rest.clone());
                } else {
                    return Err(CliErr::msg(format!("unrecognized arguments: {rest}")));
                }
            }
            break;
        }
        let (flag, inline) = super::split_flag(tok);
        let mut val = |name: &str| -> Result<String, CliErr> {
            if let Some(v) = inline {
                return Ok(v.to_owned());
            }
            i += 1;
            args.get(i)
                .cloned()
                .ok_or_else(|| CliErr::msg(format!("argument {name}: expected one argument")))
        };
        match flag {
            "-h" | "--help" => {
                if inline.is_some() {
                    return Err(CliErr::msg(format!("argument {flag}: ignored explicit argument")));
                }
                return Ok(None);
            }
            "--base-ref" => {
                let v = val("--base-ref")?;
                if v.trim().is_empty() {
                    return Err(CliErr::msg("--base-ref: must not be empty"));
                }
                if v.starts_with('-') {
                    return Err(CliErr::msg(format!(
                        "--base-ref: must not start with '-' (got {v:?})"
                    )));
                }
                out.base_ref = Some(v);
            }
            "--json" => {
                if inline.is_some() {
                    return Err(CliErr::msg("argument --json: ignored explicit argument"));
                }
                out.json = true;
            }
            "--json-out" => out.json_out = Some(val("--json-out")?),
            "--evidence-out" => out.evidence_out = Some(val("--evidence-out")?),
            "--sarif-out" => out.sarif_out = Some(val("--sarif-out")?),
            "--markdown-out" => out.markdown_out = Some(val("--markdown-out")?),
            other if other.starts_with('-') && other != "-" => {
                return Err(CliErr::msg(format!("unrecognized arguments: {other}")));
            }
            other => {
                if out.path.is_none() {
                    out.path = Some(other.to_owned());
                } else {
                    return Err(CliErr::msg(format!("unrecognized arguments: {other}")));
                }
            }
        }
        i += 1;
    }
    Ok(Some(out))
}

fn run_subcommand(exe: &Path, args: &[String]) -> Result<(u8, String, String), CliErr> {
    let mut cmd = Command::new(exe);
    cmd.args(args);
    let out = probe_output(&exe.display().to_string(), &mut cmd)
        .map_err(|e| CliErr::msg(format!("failed to invoke {}: {e}", exe.display())))?;
    let code = out.status.code().unwrap_or(2).clamp(0, 255) as u8;
    let stdout = String::from_utf8_lossy(&out.stdout).into_owned();
    let stderr = String::from_utf8_lossy(&out.stderr).into_owned();
    for line in stderr.lines() {
        if line.trim_start().starts_with("[xiryu] WARNING:") {
            eprintln!("{}", one_line(line));
        }
    }
    Ok((code, stdout, stderr))
}

fn first_nonempty_line(s: &str) -> Option<String> {
    s.lines().map(str::trim).find(|l| !l.is_empty()).map(one_line)
}

fn first_error_line(s: &str) -> Option<String> {
    s.lines()
        .map(str::trim)
        .find(|l| !l.is_empty() && !l.starts_with("[xiryu] WARNING:"))
        .map(one_line)
        .or_else(|| first_nonempty_line(s))
}

fn extract_scope_line(text: &str) -> Option<(String, String)> {
    for line in text.lines().rev() {
        if let Some(rest) = line.trim().strip_prefix("[xiryu] Scope:") {
            let body = rest.trim();
            if let Some((sc, unm)) = body.split_once("; unmodeled:") {
                return Some((sc.trim().to_owned(), unm.trim().to_owned()));
            }
            return Some((body.to_owned(), String::new()));
        }
    }
    None
}

fn extract_structure_status(text: &str) -> Option<String> {
    for line in text.lines().rev() {
        if let Some(rest) = line.trim().strip_prefix("[structure] Result:") {
            return Some(rest.trim().to_owned());
        }
    }
    None
}

fn json_str(obj: &Json, key: &str) -> Option<String> {
    obj.get(key).and_then(Json::as_str).map(ToOwned::to_owned)
}

fn merge_code_refs(base: &[String], doc: Option<&Json>) -> Vec<String> {
    let mut set: BTreeSet<String> = base.iter().cloned().collect();
    if let Some(arr) = doc.and_then(|d| d.get("code_refs")).and_then(Json::as_array) {
        for item in arr {
            if let Some(p) = item.get("path").and_then(Json::as_str) {
                let mut r = p.to_owned();
                if let Some(sym) = item.get("symbol").and_then(Json::as_str) {
                    r.push('#');
                    r.push_str(sym);
                } else if let Some(ln) = item.get("line").and_then(Json::as_i64) {
                    r.push(':');
                    r.push_str(&ln.to_string());
                }
                set.insert(r);
            } else if let Some(s) = item.as_str() {
                set.insert(s.to_owned());
            }
        }
    }
    set.into_iter().collect()
}

fn git_repo_toplevel(near: &Path) -> Option<PathBuf> {
    let dir = if near.is_dir() {
        near
    } else {
        near.parent()
            .filter(|p| !p.as_os_str().is_empty())
            .unwrap_or_else(|| Path::new("."))
    };
    let out = probe_output(
        "git",
        Command::new("git")
            .arg("-C")
            .arg(dir)
            .args(["rev-parse", "--show-toplevel"]),
    )
    .ok()?;
    if !out.status.success() {
        return None;
    }
    Some(PathBuf::from(String::from_utf8(out.stdout).ok()?.trim()))
}

fn verify_git_ref(toplevel: &Path, git_ref: &str) -> Result<(), CliErr> {
    if git_ref.starts_with('-') {
        return Err(CliErr::msg(format!(
            "--base-ref: must not start with '-' (got {git_ref:?})"
        )));
    }
    let rev = format!("{git_ref}^{{commit}}");
    let out = probe_output(
        "git",
        Command::new("git")
            .arg("-C")
            .arg(toplevel)
            .args(["rev-parse", "--verify", "--quiet", &rev]),
    )
    .map_err(|e| CliErr::msg(format!("failed to run git rev-parse for --base-ref {git_ref:?}: {e}")))?;
    if !out.status.success() {
        return Err(CliErr::msg(format!(
            "--base-ref {git_ref:?} does not resolve to a commit in {}; ensure the ref is fetched (e.g. fetch-depth: 0)",
            toplevel.display()
        )));
    }
    Ok(())
}

fn repo_rel_path(toplevel: &Path, target: &Path) -> Option<String> {
    let abs_top = fs::canonicalize(toplevel).ok()?;
    let abs_target = if target.is_absolute() {
        target.to_path_buf()
    } else {
        env::current_dir().ok()?.join(target)
    };
    let abs_parent = fs::canonicalize(abs_target.parent()?).ok()?;
    let joined = abs_parent.join(abs_target.file_name()?);
    let rel = joined.strip_prefix(&abs_top).ok()?;
    Some(rel.to_string_lossy().replace('\\', "/"))
}

fn git_show_optional(toplevel: &Path, git_ref: &str, rel: &str) -> Result<Option<String>, CliErr> {
    let obj = format!("{git_ref}:{rel}");
    let exists = probe_output(
        "git",
        Command::new("git")
            .arg("-C")
            .arg(toplevel)
            .args(["cat-file", "-e", &obj]),
    )
    .map_err(|e| CliErr::msg(format!("failed to run git cat-file -e {obj}: {e}")))?;
    if !exists.status.success() {
        return Ok(None);
    }
    let out = probe_output(
        "git",
        Command::new("git")
            .arg("-C")
            .arg(toplevel)
            .args(["show", &obj]),
    )
    .map_err(|e| CliErr::msg(format!("failed to run git show {obj}: {e}")))?;
    if !out.status.success() {
        let err = String::from_utf8_lossy(&out.stderr);
        return Err(CliErr::msg(format!("git show {obj} failed: {}", one_line(&err))));
    }
    let text = String::from_utf8(out.stdout)
        .map_err(|_| CliErr::msg(format!("non-UTF-8 output from git show {obj}")))?;
    Ok(Some(text))
}

fn parse_single_json(stdout: &str) -> Option<Json> {
    let trimmed = stdout.trim();
    if trimmed.is_empty() {
        return None;
    }
    parse_json(trimmed).ok()
}

fn push_domain_or_plugin_args(args: &mut Vec<String>, c: &ContractEntry) {
    if let Some(fp) = &c.frontend_plugin {
        args.push("--frontend-plugin".to_owned());
        args.push(fp.to_string_lossy().into_owned());
    } else if let Some(d) = &c.domain {
        args.push("--domain".to_owned());
        args.push(d.clone());
    }
}

fn run_spec_check(exe: &Path, c: &ContractEntry) -> Result<(CheckResult, Option<Json>), CliErr> {
    let mut args = vec!["check".to_owned(), "--json".to_owned(), "--evidence".to_owned()];
    push_domain_or_plugin_args(&mut args, c);
    args.push(c.spec.to_string_lossy().into_owned());
    let (code, stdout, stderr) = run_subcommand(exe, &args)?;
    let parsed = parse_single_json(&stdout);
    let Some(doc) = parsed else {
        let detail = first_error_line(&stderr)
            .or_else(|| first_nonempty_line(&stdout))
            .unwrap_or_else(|| format!("xiryu check exited {code} without JSON output"));
        return Ok((
            CheckResult {
                kind: "check".into(),
                status: "ERROR".into(),
                exit_code: if code == 0 { 2 } else { code },
                assurance: None,
                scope: "not a proof: check produced no JSON output".into(),
                unmodeled: "specification not verified".into(),
                detail,
                code_refs: c.code_refs.clone(),
                report: None,
            },
            None,
        ));
    };

    let first_res = doc
        .get("results")
        .and_then(Json::as_array)
        .and_then(|a| a.first());
    let status = first_res
        .and_then(|r| json_str(r, "status"))
        .unwrap_or_else(|| result_label(code).to_owned());
    let assurance = first_res.and_then(|r| json_str(r, "assurance"));
    let scope = first_res
        .and_then(|r| json_str(r, "scope"))
        .unwrap_or_else(|| "not a proof: missing scope".into());
    let unmodeled = first_res
        .and_then(|r| json_str(r, "unmodeled"))
        .unwrap_or_else(|| "unspecified".into());
    let detail = first_res
        .and_then(|r| json_str(r, "error").or_else(|| json_str(r, "detail")))
        .filter(|s| !s.is_empty())
        .unwrap_or_else(|| status.clone());
    let evidence = first_res.and_then(|r| r.get("evidence")).cloned();
    let code_refs = merge_code_refs(&c.code_refs, evidence.as_ref());
    let out_code = first_res
        .and_then(|r| r.get("exit_code"))
        .and_then(Json::as_i64)
        .map(|n| n.clamp(0, 255) as u8)
        .unwrap_or(code);
    Ok((
        CheckResult {
            kind: "check".into(),
            status,
            exit_code: out_code,
            assurance,
            scope,
            unmodeled,
            detail: one_line(&detail),
            code_refs,
            report: Some(doc),
        },
        evidence,
    ))
}

fn run_capability_check(exe: &Path, c: &ContractEntry) -> Result<CheckResult, CliErr> {
    let cap = c.capability.as_ref().unwrap();
    let mut args = vec!["capability".to_owned()];
    push_domain_or_plugin_args(&mut args, c);
    args.push("--json".to_owned());
    if let Some(req) = &cap.req {
        args.push("--req".to_owned());
        args.push(req.to_string_lossy().into_owned());
    }
    for item in &cap.capabilities {
        args.push("--capability".to_owned());
        args.push(item.clone());
    }
    for item in &cap.must_enable {
        args.push("--must-enable".to_owned());
        args.push(item.clone());
    }
    if let Some(d) = cap.depth {
        args.push("--depth".to_owned());
        args.push(d.to_string());
    }
    if let Some(m) = cap.max_states {
        args.push("--max-states".to_owned());
        args.push(m.to_string());
    }
    args.push(c.spec.to_string_lossy().into_owned());
    let (code, stdout, stderr) = run_subcommand(exe, &args)?;
    let Some(doc) = parse_single_json(&stdout) else {
        let detail = first_error_line(&stderr)
            .or_else(|| first_nonempty_line(&stdout))
            .unwrap_or_else(|| format!("xiryu capability exited {code} without JSON output"));
        return Ok(CheckResult {
            kind: "capability".into(),
            status: "ERROR".into(),
            exit_code: if code == 0 { 2 } else { code },
            assurance: None,
            scope: "not a proof: capability produced no JSON output".into(),
            unmodeled: "positive requirements not checked".into(),
            detail,
            code_refs: c.code_refs.clone(),
            report: None,
        });
    };
    let status = json_str(&doc, "status").unwrap_or_else(|| result_label(code).to_owned());
    let assurance = json_str(&doc, "evidence");
    let scope = json_str(&doc, "scope")
        .unwrap_or_else(|| "model-level finite executions and reachable states".into());
    let detail = json_str(&doc, "detail").unwrap_or_else(|| status.clone());
    let base_unmodeled = "sequence existence does not guarantee completion regardless of environment; deployed code outside model is unchecked";
    let unmodeled = match json_str(&doc, "unmodeled").filter(|s| !s.is_empty()) {
        Some(child) => format!("{child}; {base_unmodeled}"),
        None => base_unmodeled.to_owned(),
    };
    Ok(CheckResult {
        kind: "capability".into(),
        status,
        exit_code: code,
        assurance,
        scope,
        unmodeled,
        detail: one_line(&detail),
        code_refs: c.code_refs.clone(),
        report: Some(doc),
    })
}

fn run_structure_check(exe: &Path, c: &ContractEntry) -> Result<CheckResult, CliErr> {
    let st = c.structure.as_ref().unwrap();
    let mut args = vec!["structure".to_owned()];
    push_domain_or_plugin_args(&mut args, c);
    if !st.checks.is_empty() {
        args.push("--checks".to_owned());
        args.push(st.checks.join(","));
    }
    if let Some(m) = st.max_states {
        args.push("--max-states".to_owned());
        args.push(m.to_string());
    }
    args.push(c.spec.to_string_lossy().into_owned());
    let (code, stdout, stderr) = run_subcommand(exe, &args)?;
    let status = extract_structure_status(&stdout).unwrap_or_else(|| result_label(code).to_owned());
    let (scope, unmodeled) = extract_scope_line(&stdout).unwrap_or_else(|| {
        (
            "bounded structural audit of the model (no JSON surface on xiryu structure)".into(),
            "deployed code and properties outside selected structural checks".into(),
        )
    });
    let detail = if code == 0 {
        format!("structure {status}")
    } else {
        first_error_line(&stderr)
            .or_else(|| {
                stdout
                    .lines()
                    .find(|l| l.contains("FAIL") || l.contains("VACUOUS") || l.contains("ERROR"))
                    .map(one_line)
            })
            .unwrap_or_else(|| format!("structure exited {code} ({status})"))
    };
    Ok(CheckResult {
        kind: "structure".into(),
        status,
        exit_code: code,
        assurance: None,
        scope,
        unmodeled: if unmodeled.is_empty() {
            "deployed code and properties outside selected structural checks".into()
        } else {
            unmodeled
        },
        detail,
        code_refs: c.code_refs.clone(),
        report: None,
    })
}

enum BaselineSelections {
    Loaded(BTreeMap<String, (Option<String>, Option<String>)>),
    Absent,
    Unavailable(String),
}

fn git_tree_has_path(toplevel: &Path, git_ref: &str, rel: &str) -> Result<bool, CliErr> {
    let out = probe_output(
        "git",
        Command::new("git")
            .arg("-C")
            .arg(toplevel)
            .args(["--literal-pathspecs", "ls-tree", "--name-only", git_ref, "--", rel]),
    )
    .map_err(|e| CliErr::msg(format!("failed to run git ls-tree for {git_ref}:{rel}: {e}")))?;
    if !out.status.success() {
        let err = String::from_utf8_lossy(&out.stderr);
        return Err(CliErr::msg(format!(
            "git ls-tree {git_ref} -- {rel} failed: {}",
            one_line(&err)
        )));
    }
    Ok(!String::from_utf8_lossy(&out.stdout).trim().is_empty())
}

fn load_baseline_selections(
    toplevel: &Path,
    manifest_path: &Path,
    base_ref: &str,
) -> BaselineSelections {
    let Some(mrel) = repo_rel_path(toplevel, manifest_path) else {
        return BaselineSelections::Unavailable("manifest path is outside git repository".to_owned());
    };
    match git_tree_has_path(toplevel, base_ref, &mrel) {
        Ok(false) => return BaselineSelections::Absent,
        Err(e) => return BaselineSelections::Unavailable(one_line(&e.line())),
        Ok(true) => {}
    }
    match git_show_optional(toplevel, base_ref, &mrel) {
        Ok(None) => BaselineSelections::Unavailable(
            "tracked manifest entry exists in git tree, but its object could not be read".to_owned(),
        ),
        Err(e) => BaselineSelections::Unavailable(one_line(&e.line())),
        Ok(Some(raw)) => match manifest::parse_baseline_selections(&raw) {
            Some(map) => BaselineSelections::Loaded(map),
            None => BaselineSelections::Unavailable("invalid TOML or missing [[contract]] array".to_owned()),
        },
    }
}

fn run_diff_check(
    exe: &Path,
    c: &ContractEntry,
    base_ref: &str,
    toplevel: &Path,
    baseline_selections: Option<&BaselineSelections>,
    tmp: &TempDirGuard,
) -> Result<CheckResult, CliErr> {
    let rel = repo_rel_path(toplevel, &c.spec).ok_or_else(|| {
        CliErr::msg(format!(
            "cannot resolve repository-relative path for spec {} under {}",
            c.spec.display(),
            toplevel.display()
        ))
    })?;
    let Some(old_text) = git_show_optional(toplevel, base_ref, &rel)? else {
        return Ok(CheckResult {
            kind: "diff".into(),
            status: "NEW_CONTRACT".into(),
            exit_code: 0,
            assurance: None,
            scope: format!("spec {rel} did not exist at base ref {base_ref}; no behavioral diff performed"),
            unmodeled: "no baseline version to diff against for newly added contract".into(),
            detail: format!("new contract at {rel} (absent in {base_ref})"),
            code_refs: c.code_refs.clone(),
            report: None,
        });
    };
    if c.domain.is_none() && c.frontend_plugin.is_none() {
        return Ok(CheckResult {
            kind: "diff".into(),
            status: "UNSUPPORTED_CORE_DIFF".into(),
            exit_code: 2,
            assurance: None,
            scope: "not a proof: `xiryu diff` supports declarative DSFL, native verified domain, and frontend plugin contracts only".into(),
            unmodeled: "core .xry diff is not supported by `xiryu diff`".into(),
            detail: "cannot run behavioral diff on core .xry spec without --domain or --frontend-plugin".into(),
            code_refs: c.code_refs.clone(),
            report: None,
        });
    }

    let mut domain_changed = false;
    if let Some(df) = &c.domain_file {
        if let Some(drel) = repo_rel_path(toplevel, df) {
            if let Ok(Some(old_dom)) = git_show_optional(toplevel, base_ref, &drel) {
                if let Ok(cur_dom) = fs::read_to_string(df) {
                    domain_changed = old_dom != cur_dom;
                }
            } else {
                domain_changed = true;
            }
        }
    }
    let mut plugin_changed = false;
    if let Some(fp) = &c.frontend_plugin {
        if let Some(frel) = repo_rel_path(toplevel, fp) {
            if let Ok(Some(old_fp)) = git_show_optional(toplevel, base_ref, &frel) {
                if let Ok(cur_fp) = fs::read_to_string(fp) {
                    plugin_changed = old_fp != cur_fp;
                }
            } else {
                plugin_changed = true;
            }
        }
    }

    let safe_name: String = c
        .name
        .chars()
        .map(|ch| if ch.is_ascii_alphanumeric() || ch == '-' || ch == '_' { ch } else { '_' })
        .collect();
    let spec_ext = c
        .spec
        .extension()
        .and_then(|e| e.to_str())
        .filter(|e| !e.is_empty())
        .unwrap_or("dsl");
    let old_path = tmp.path().join(format!("{safe_name}.base.{spec_ext}"));
    fs::write(&old_path, old_text.as_bytes())
        .map_err(|e| CliErr::msg(format!("cannot write temp base spec {}: {e}", old_path.display())))?;

    let mut args = vec!["diff".to_owned()];
    push_domain_or_plugin_args(&mut args, c);
    args.push("--json".to_owned());
    if let Some(df_cfg) = &c.diff {
        if let Some(allow) = &df_cfg.allow {
            args.push("--allow".to_owned());
            args.push(allow.to_string_lossy().into_owned());
        }
        if let Some(d) = df_cfg.depth {
            args.push("--depth".to_owned());
            args.push(d.to_string());
        }
        if let Some(m) = df_cfg.max_states {
            args.push("--max-states".to_owned());
            args.push(m.to_string());
        }
    }
    args.push(old_path.to_string_lossy().into_owned());
    args.push(c.spec.to_string_lossy().into_owned());

    let (code, stdout, stderr) = run_subcommand(exe, &args)?;
    let Some(doc) = parse_single_json(&stdout) else {
        let detail = first_error_line(&stderr)
            .or_else(|| first_nonempty_line(&stdout))
            .unwrap_or_else(|| format!("xiryu diff exited {code} without JSON output"));
        return Ok(CheckResult {
            kind: "diff".into(),
            status: "ERROR".into(),
            exit_code: if code == 0 { 2 } else { code },
            assurance: None,
            scope: "not a proof: diff produced no JSON output".into(),
            unmodeled: "behavioral drift against base ref not checked".into(),
            detail,
            code_refs: c.code_refs.clone(),
            report: None,
        });
    };
    let status = json_str(&doc, "status").unwrap_or_else(|| result_label(code).to_owned());
    let assurance = json_str(&doc, "evidence");
    let scope = json_str(&doc, "scope")
        .unwrap_or_else(|| format!("finite history diff against {base_ref}"));
    let base_unmodeled = "post-allowance continuations, declaration changes (properties/fairness/assumptions), and deployed code outside the model";
    let mut unmodeled = match json_str(&doc, "unmodeled").filter(|s| !s.is_empty()) {
        Some(child) => format!("{child}; {base_unmodeled}"),
        None => base_unmodeled.to_owned(),
    };
    let mut notices = Vec::new();
    match baseline_selections {
        Some(BaselineSelections::Loaded(m)) => match m.get(&c.name) {
            Some((old_dom, old_fp)) => {
                if *old_fp != c.raw_frontend_plugin {
                    notices.push(format!(
                        "frontend_plugin selection changed since {base_ref} (compared both specs under current frontend only)"
                    ));
                }
                if *old_dom != c.raw_domain {
                    notices.push(format!(
                        "domain selection changed since {base_ref} (compared both specs under current domain only)"
                    ));
                }
            }
            None => {
                notices.push(format!(
                    "baseline manifest at {base_ref} did not define contract {} (historical domain/frontend selection not checked)",
                    c.name
                ));
            }
        },
        Some(BaselineSelections::Absent) => {
            notices.push(format!(
                "baseline manifest did not exist at {base_ref} (historical domain/frontend selection not checked)"
            ));
        }
        Some(BaselineSelections::Unavailable(reason)) => {
            notices.push(format!(
                "baseline manifest at {base_ref} could not be read or parsed ({reason}); historical domain/frontend selection could not be determined"
            ));
        }
        None => {}
    }
    if domain_changed {
        notices.push(format!(
            "domain schema file changed since {base_ref} (compared under current domain only; run `xiryu diff --old-domain ... --new-domain ...`)"
        ));
    }
    if plugin_changed {
        notices.push(format!(
            "frontend_plugin manifest changed since {base_ref} (compared under current plugin manifest only)"
        ));
    }
    if c.frontend_plugin.is_some() {
        notices.push(format!(
            "external frontend_plugin executable/script changes since {base_ref} are not re-executed at {base_ref}"
        ));
    }
    if !notices.is_empty() {
        unmodeled = format!("{}; {unmodeled}", notices.join("; "));
    }
    let detail = json_str(&doc, "detail").unwrap_or_else(|| status.clone());
    let code_refs = merge_code_refs(&c.code_refs, Some(&doc));
    Ok(CheckResult {
        kind: "diff".into(),
        status,
        exit_code: code,
        assurance,
        scope,
        unmodeled,
        detail: one_line(&detail),
        code_refs,
        report: Some(doc),
    })
}

fn run_judgment_check(
    exe: &Path,
    c: &ContractEntry,
    base_ref: Option<&str>,
    toplevel: Option<&Path>,
) -> Result<CheckResult, CliErr> {
    let j = c.judgment.as_ref().unwrap();
    let domain = c.domain.as_ref().unwrap();
    let mut args = vec![
        "judgment".to_owned(),
        "--domain".to_owned(),
        domain.clone(),
        "--store".to_owned(),
        j.store.to_string_lossy().into_owned(),
        "--json".to_owned(),
    ];
    let mut baseline_note = String::new();
    if let (Some(bref), Some(top)) = (base_ref, toplevel) {
        if let Some(rel_store) = repo_rel_path(top, &j.store) {
            if git_show_optional(top, bref, &rel_store)?.is_some() {
                args.push("--baseline".to_owned());
                args.push(bref.to_owned());
                if j.allow_judgment_change {
                    args.push("--allow-judgment-change".to_owned());
                }
                baseline_note = format!("baseline compared against {bref}:{rel_store}");
            } else {
                baseline_note = format!("judgment store {rel_store} absent at {bref}; baseline tampering check skipped");
            }
        } else {
            return Err(CliErr::msg(format!(
                "cannot resolve repository-relative path for judgment store {} under {}",
                j.store.display(),
                top.display()
            )));
        }
    }
    if let Some(d) = j.depth {
        args.push("--depth".to_owned());
        args.push(d.to_string());
    }
    if let Some(m) = j.max_states {
        args.push("--max-states".to_owned());
        args.push(m.to_string());
    }
    args.push(c.spec.to_string_lossy().into_owned());
    let (code, stdout, stderr) = run_subcommand(exe, &args)?;
    let Some(doc) = parse_single_json(&stdout) else {
        let detail = first_error_line(&stderr)
            .or_else(|| first_nonempty_line(&stdout))
            .unwrap_or_else(|| format!("xiryu judgment exited {code} without JSON output"));
        return Ok(CheckResult {
            kind: "judgment".into(),
            status: "ERROR".into(),
            exit_code: if code == 0 { 2 } else { code },
            assurance: None,
            scope: "not a proof: judgment produced no JSON output".into(),
            unmodeled: "saved human judgments not checked".into(),
            detail,
            code_refs: c.code_refs.clone(),
            report: None,
        });
    };
    let status = json_str(&doc, "status").unwrap_or_else(|| result_label(code).to_owned());
    let mut scope = json_str(&doc, "scope")
        .unwrap_or_else(|| "model-level saved human judgments".into());
    if !baseline_note.is_empty() {
        scope = format!("{scope}; {baseline_note}");
    }
    let detail = json_str(&doc, "detail").unwrap_or_else(|| status.clone());
    let unmodeled = if baseline_note.contains("skipped") {
        format!("{baseline_note}; concrete exact judgments do not generalize beyond recorded scenarios; deployed code outside model is unchecked")
    } else if base_ref.is_none() {
        "no --base-ref given (judgment baseline tampering check not run); concrete exact judgments do not generalize beyond recorded scenarios".into()
    } else {
        "concrete exact judgments do not generalize beyond recorded scenarios; deployed code outside model is unchecked".into()
    };
    Ok(CheckResult {
        kind: "judgment".into(),
        status,
        exit_code: code,
        assurance: None,
        scope,
        unmodeled,
        detail: one_line(&detail),
        code_refs: c.code_refs.clone(),
        report: Some(doc),
    })
}

fn run_trace_check(exe: &Path, c: &ContractEntry) -> Result<CheckResult, CliErr> {
    let tc = c.trace_check.as_ref().unwrap();
    let mut args = vec!["trace".to_owned(), "check".to_owned(), "--json".to_owned()];
    if let Some(d) = &c.domain {
        args.push("--domain".to_owned());
        args.push(d.clone());
    }
    if let Some(m) = &tc.map {
        args.push("--map".to_owned());
        args.push(m.to_string_lossy().into_owned());
    }
    for act in &tc.require_actions {
        args.push("--require-action".to_owned());
        args.push(act.clone());
    }
    if tc.jsonl {
        args.push("--jsonl".to_owned());
    }
    if tc.expect_violation {
        args.push("--expect-violation".to_owned());
    }
    if tc.no_check_init {
        args.push("--no-check-init".to_owned());
    }
    args.push(c.spec.to_string_lossy().into_owned());
    args.push(tc.log.to_string_lossy().into_owned());
    let (code, stdout, stderr) = run_subcommand(exe, &args)?;
    let Some(doc) = parse_single_json(&stdout) else {
        let detail = first_error_line(&stderr)
            .or_else(|| first_nonempty_line(&stdout))
            .unwrap_or_else(|| format!("xiryu trace check exited {code} without JSON output"));
        return Ok(CheckResult {
            kind: "trace_check".into(),
            status: "ERROR".into(),
            exit_code: if code == 0 { 2 } else { code },
            assurance: None,
            scope: "not a proof: trace check produced no JSON output".into(),
            unmodeled: "runtime trace not verified".into(),
            detail,
            code_refs: c.code_refs.clone(),
            report: None,
        });
    };
    let status = json_str(&doc, "status")
        .or_else(|| json_str(&doc, "verdict"))
        .unwrap_or_else(|| result_label(code).to_owned());
    let scope = json_str(&doc, "scope")
        .unwrap_or_else(|| "not a proof: single recorded trace".into());
    let unmodeled = json_str(&doc, "unmodeled")
        .unwrap_or_else(|| "unlogged executions and code outside recorded traces".into());
    let mut detail = doc
        .get("diagnostic")
        .and_then(|d| json_str(d, "detail"))
        .filter(|s| !s.is_empty())
        .or_else(|| json_str(&doc, "detail").filter(|s| !s.is_empty()))
        .or_else(|| json_str(&doc, "reason").filter(|s| !s.is_empty()))
        .unwrap_or_else(|| status.clone());
    if let Some(reason) = json_str(&doc, "reason").filter(|s| !s.is_empty()) {
        if !detail.contains(&reason) {
            detail = format!("{reason}: {detail}");
        }
    }
    if let Some(cov) = doc.get("coverage") {
        if let Some(missing) = cov.get("missing_required_actions").and_then(Json::as_array) {
            let names: Vec<&str> = missing.iter().filter_map(Json::as_str).collect();
            if !names.is_empty() {
                detail = format!("{detail}; missing required actions: {}", names.join(", "));
            }
        }
        if let Some(unobs) = cov.get("unobserved_actions").and_then(Json::as_array) {
            let names: Vec<&str> = unobs.iter().filter_map(Json::as_str).collect();
            if !names.is_empty() {
                detail = format!("{detail}; unobserved actions: {}", names.join(", "));
            }
        }
    }
    let tv_obs = doc.get("tv_obligations_checked").and_then(Json::as_i64);
    let assurance = tv_obs.map(|n| format!("trace check 1-step TV ({n} obligations checked)"));
    Ok(CheckResult {
        kind: "trace_check".into(),
        status,
        exit_code: code,
        assurance,
        scope,
        unmodeled,
        detail: one_line(&detail),
        code_refs: c.code_refs.clone(),
        report: Some(doc),
    })
}

fn build_report_json(
    manifest: &ContractManifest,
    base_ref: Option<&str>,
    runs: &[ContractRun],
    exit_code: u8,
    scope: &str,
    unmodeled: &str,
) -> Json {
    let mut checks_total = 0i64;
    let mut passed = 0i64;
    let mut failed = 0i64;
    let mut errored = 0i64;
    let mut inconclusive = 0i64;
    let mut rejected = 0i64;
    let mut invalid_trace = 0i64;
    for r in runs {
        for c in &r.checks {
            checks_total += 1;
            match c.exit_code {
                0 => passed += 1,
                1 => failed += 1,
                3 => inconclusive += 1,
                4 => rejected += 1,
                5 => invalid_trace += 1,
                _ => errored += 1,
            }
        }
    }

    let contracts_json: Vec<Json> = runs
        .iter()
        .map(|r| {
            let checks_json: Vec<Json> = r
                .checks
                .iter()
                .map(|c| {
                    Json::Object(vec![
                        ("check".into(), s(&c.kind)),
                        ("status".into(), s(&c.status)),
                        ("exit_code".into(), Json::Int(c.exit_code as i64)),
                        ("assurance".into(), opt_s(&c.assurance)),
                        ("detail".into(), s(&c.detail)),
                        ("code_refs".into(), str_list(&c.code_refs)),
                        ("scope".into(), s(&c.scope)),
                        ("unmodeled".into(), s(&c.unmodeled)),
                        ("report".into(), c.report.clone().unwrap_or(Json::Null)),
                    ])
                })
                .collect();
            let mut fields = vec![
                ("name".into(), s(&r.name)),
                ("description".into(), opt_s(&r.description)),
                ("spec".into(), s(&r.spec)),
                ("domain".into(), opt_s(&r.domain)),
            ];
            if let Some(fp) = &r.frontend_plugin {
                fields.push(("frontend_plugin".into(), s(fp)));
            }
            fields.extend([
                ("code_refs".into(), str_list(&r.code_refs)),
                ("status".into(), s(&r.status)),
                ("exit_code".into(), Json::Int(r.exit_code as i64)),
                ("checks".into(), Json::Array(checks_json)),
                ("evidence".into(), r.evidence.clone().unwrap_or(Json::Null)),
            ]);
            Json::Object(fields)
        })
        .collect();

    Json::Object(vec![
        ("schema".into(), s(REPORT_SCHEMA)),
        ("name".into(), opt_s(&manifest.name)),
        ("manifest".into(), s(manifest.path.to_string_lossy())),
        ("base_ref".into(), base_ref.map_or(Json::Null, s)),
        ("exit_code".into(), Json::Int(exit_code as i64)),
        ("result".into(), s(result_label(exit_code))),
        (
            "summary".into(),
            Json::Object(vec![
                ("contracts_total".into(), Json::Int(runs.len() as i64)),
                ("checks_total".into(), Json::Int(checks_total)),
                ("passed".into(), Json::Int(passed)),
                ("failed".into(), Json::Int(failed)),
                ("errored".into(), Json::Int(errored)),
                ("inconclusive".into(), Json::Int(inconclusive)),
                ("rejected".into(), Json::Int(rejected)),
                ("invalid_trace".into(), Json::Int(invalid_trace)),
            ]),
        ),
        ("contracts".into(), Json::Array(contracts_json)),
        ("scope".into(), s(scope)),
        ("unmodeled".into(), s(unmodeled)),
    ])
}

fn build_evidence_envelope(
    manifest: &ContractManifest,
    base_ref: Option<&str>,
    runs: &[ContractRun],
) -> Json {
    let records: Vec<Json> = runs
        .iter()
        .map(|r| {
            let find_status = |k: &str| {
                r.checks
                    .iter()
                    .find(|c| c.kind == k)
                    .map(|c| s(&c.status))
                    .unwrap_or(Json::Null)
            };
            let mut fields = vec![
                ("contract".into(), s(&r.name)),
                ("spec".into(), s(&r.spec)),
                ("domain".into(), opt_s(&r.domain)),
            ];
            if let Some(fp) = &r.frontend_plugin {
                fields.push(("frontend_plugin".into(), s(fp)));
            }
            fields.extend([
                ("status".into(), s(&r.status)),
                ("exit_code".into(), Json::Int(r.exit_code as i64)),
                ("code_refs".into(), str_list(&r.code_refs)),
                ("diff_status".into(), find_status("diff")),
                ("judgment_status".into(), find_status("judgment")),
                ("trace_check_status".into(), find_status("trace_check")),
                ("evidence".into(), r.evidence.clone().unwrap_or(Json::Null)),
            ]);
            Json::Object(fields)
        })
        .collect();
    Json::Object(vec![
        ("schema".into(), s(EVIDENCE_ENVELOPE_SCHEMA)),
        ("manifest".into(), s(manifest.path.to_string_lossy())),
        ("base_ref".into(), base_ref.map_or(Json::Null, s)),
        ("records".into(), Json::Array(records)),
    ])
}

fn aggregate_scope_and_unmodeled(
    base_ref: Option<&str>,
    runs: &[ContractRun],
) -> (String, String) {
    let total_checks: usize = runs.iter().map(|r| r.checks.len()).sum();
    let base_desc = match base_ref {
        Some(b) => format!("base-ref {b}"),
        None => "no base-ref (diff and judgment baseline comparison skipped)".to_owned(),
    };
    let scope = format!(
        "contract gate over {} contract(s) and {total_checks} check(s) ({base_desc}); each check keeps its own bound and Assurance",
        runs.len()
    );
    let mut unm_set = BTreeSet::new();
    unm_set.insert("author-declared code_refs are hints and do not prove code matches the model".to_owned());
    unm_set.insert("deployed code outside recorded logs and modeled transitions".to_owned());
    if base_ref.is_none() {
        unm_set.insert("behavioral diff and judgment baseline tampering check not run (--base-ref omitted)".to_owned());
    }
    for r in runs {
        for c in &r.checks {
            if !c.unmodeled.is_empty() && c.unmodeled != "unspecified" {
                unm_set.insert(format!("{}/{}: {}", r.name, c.kind, c.unmodeled));
            }
        }
    }
    let unmodeled = unm_set.into_iter().collect::<Vec<_>>().join(" | ");
    (scope, unmodeled)
}

fn build_markdown(
    manifest: &ContractManifest,
    base_ref: Option<&str>,
    runs: &[ContractRun],
    exit_code: u8,
    scope: &str,
    unmodeled: &str,
) -> String {
    let title = manifest.name.as_deref().unwrap_or("xiryu contract gate");
    let mut out = String::new();
    out.push_str(&format!("### {title} — {}\n\n", result_label(exit_code)));
    if let Some(b) = base_ref {
        out.push_str(&format!("Base ref: `{b}`\n\n"));
    }
    out.push_str("| Contract | Check | Status | Exit | Code refs |\n");
    out.push_str("| :--- | :--- | :--- | :---: | :--- |\n");
    for r in runs {
        for c in &r.checks {
            let refs = if c.code_refs.is_empty() {
                "-".to_owned()
            } else {
                c.code_refs.iter().map(|x| format!("`{}`", x.replace('|', "/"))).collect::<Vec<_>>().join(", ")
            };
            out.push_str(&format!(
                "| `{}` | `{}` | `{}` | {} | {} |\n",
                r.name.replace('|', "/"),
                c.kind,
                c.status.replace('|', "/"),
                c.exit_code,
                refs
            ));
        }
    }
    out.push_str(&format!("\n- **Scope**: {scope}\n"));
    out.push_str(&format!("- **Unmodeled**: {unmodeled}\n"));
    out
}

fn print_text_report(
    manifest: &ContractManifest,
    base_ref: Option<&str>,
    runs: &[ContractRun],
    exit_code: u8,
    scope: &str,
    unmodeled: &str,
) {
    let label = manifest.name.as_deref().unwrap_or("xiryu-contract");
    println!("[contract] Manifest: {} ({label})", manifest.path.display());
    if let Some(b) = base_ref {
        println!("[contract] Base ref: {b}");
    }
    for r in runs {
        println!("[contract] === {} ({}) ===", r.name, r.spec);
        for c in &r.checks {
            let tag = if c.exit_code == 0 { "OK" } else { "FAIL" };
            println!("[contract]   {tag} {}: {} (exit {})", c.kind, c.status, c.exit_code);
            if let Some(a) = &c.assurance {
                println!("[contract]     Assurance: {a}");
            }
            if c.exit_code != 0 || !c.detail.is_empty() {
                println!("[contract]     detail: {}", c.detail);
            }
            if c.exit_code != 0 && !c.code_refs.is_empty() {
                println!("[contract]     code_refs: {}", c.code_refs.join(", "));
            }
            println!("[contract]     Scope: {}; unmodeled: {}", c.scope, c.unmodeled);
        }
    }
    let total_checks: usize = runs.iter().map(|r| r.checks.len()).sum();
    let passed_checks: usize = runs
        .iter()
        .flat_map(|r| &r.checks)
        .filter(|c| c.exit_code == 0)
        .count();
    println!(
        "[contract] Summary: {} contract(s), {passed_checks}/{total_checks} check(s) passed",
        runs.len()
    );
    println!("[contract] Result: {}", result_label(exit_code));
    println!("[xiryu] Scope: {scope}; unmodeled: {unmodeled}");
}

fn write_text_file(path: &Path, content: &str) -> Result<(), CliErr> {
    if let Some(parent) = path.parent().filter(|p| !p.as_os_str().is_empty()) {
        fs::create_dir_all(parent)
            .map_err(|e| CliErr::msg(format!("cannot create dir {}: {e}", parent.display())))?;
    }
    let tmp = PathBuf::from(format!("{}.tmp", path.display()));
    fs::write(&tmp, content.as_bytes())
        .and_then(|()| fs::rename(&tmp, path))
        .map_err(|e| CliErr::msg(format!("cannot write {}: {e}", path.display())))
}

fn cmd_contract_check(args: &[String]) -> ExitCode {
    let parsed = match parse_check_args(args) {
        Ok(Some(a)) => a,
        Ok(None) => {
            print!("{HELP}");
            return ExitCode::SUCCESS;
        }
        Err(e) => return e.print_and_exit(),
    };

    let manifest_path = match resolve_manifest_path(parsed.path.as_deref()) {
        Ok(p) => p,
        Err(e) => return e.print_and_exit(),
    };
    let manifest = match load_manifest(&manifest_path) {
        Ok(m) => m,
        Err(e) => return e.print_and_exit(),
    };

    // Refuse output paths colliding with the manifest or any contract input file.
    let read_paths: Vec<String> = manifest
        .input_files()
        .into_iter()
        .map(|p| p.to_string_lossy().into_owned())
        .collect();
    let read_refs: Vec<&str> = read_paths.iter().map(String::as_str).collect();
    let out_checks = [
        ("--json-out", parsed.json_out.as_deref().filter(|p| *p != "-")),
        ("--evidence-out", parsed.evidence_out.as_deref()),
        ("--sarif-out", parsed.sarif_out.as_deref()),
        ("--markdown-out", parsed.markdown_out.as_deref()),
    ];
    if let Err(m) = options::keep_files(&out_checks, &read_refs) {
        return CliErr::msg(m).print_and_exit();
    }

    let toplevel = if let Some(bref) = &parsed.base_ref {
        let Some(top) = git_repo_toplevel(&manifest.path) else {
            return CliErr::msg(format!(
                "--base-ref {bref:?} requested, but {} is not inside a git repository",
                manifest.path.display()
            ))
            .print_and_exit();
        };
        if let Err(e) = verify_git_ref(&top, bref) {
            return e.print_and_exit();
        }
        Some(top)
    } else {
        None
    };

    let exe = match env::current_exe() {
        Ok(p) => p,
        Err(e) => return CliErr::msg(format!("cannot locate xiryu executable: {e}")).print_and_exit(),
    };
    let tmp = match TempDirGuard::new("xiryu-contract") {
        Ok(t) => t,
        Err(e) => return e.print_and_exit(),
    };

    let baseline_selections = if let (Some(bref), Some(top)) = (parsed.base_ref.as_deref(), toplevel.as_deref()) {
        Some(load_baseline_selections(top, &manifest.path, bref))
    } else {
        None
    };

    let mut runs = Vec::with_capacity(manifest.contracts.len());
    let mut overall_code = 0u8;
    for c in &manifest.contracts {
        let mut checks = Vec::new();
        let (check_res, evidence) = match run_spec_check(&exe, c) {
            Ok(v) => v,
            Err(e) => return e.print_and_exit(),
        };
        let mut merged_refs = check_res.code_refs.clone();
        checks.push(check_res);

        if c.capability.is_some() {
            match run_capability_check(&exe, c) {
                Ok(r) => checks.push(r),
                Err(e) => return e.print_and_exit(),
            }
        }
        if c.structure.is_some() {
            match run_structure_check(&exe, c) {
                Ok(r) => checks.push(r),
                Err(e) => return e.print_and_exit(),
            }
        }
        if let (Some(bref), Some(top)) = (parsed.base_ref.as_deref(), toplevel.as_deref()) {
            match run_diff_check(&exe, c, bref, top, baseline_selections.as_ref(), &tmp) {
                Ok(r) => {
                    let s: BTreeSet<String> = merged_refs.into_iter().chain(r.code_refs.iter().cloned()).collect();
                    merged_refs = s.into_iter().collect();
                    checks.push(r);
                }
                Err(e) => return e.print_and_exit(),
            }
        }
        if c.judgment.is_some() {
            match run_judgment_check(&exe, c, parsed.base_ref.as_deref(), toplevel.as_deref()) {
                Ok(r) => checks.push(r),
                Err(e) => return e.print_and_exit(),
            }
        }
        if c.trace_check.is_some() {
            match run_trace_check(&exe, c) {
                Ok(r) => checks.push(r),
                Err(e) => return e.print_and_exit(),
            }
        }

        // Propagate merged code_refs onto failed/drifted checks so every alert points to code.
        for ck in &mut checks {
            if !merged_refs.is_empty() {
                let s: BTreeSet<String> = ck.code_refs.iter().cloned().chain(merged_refs.iter().cloned()).collect();
                ck.code_refs = s.into_iter().collect();
            }
        }

        let contract_code = checks.iter().map(|ck| ck.exit_code).max().unwrap_or(0);
        overall_code = overall_code.max(contract_code);
        runs.push(ContractRun {
            name: c.name.clone(),
            description: c.description.clone(),
            spec: c.spec.to_string_lossy().into_owned(),
            domain: c.domain.clone(),
            frontend_plugin: c
                .frontend_plugin
                .as_ref()
                .map(|p| p.to_string_lossy().into_owned()),
            code_refs: merged_refs,
            status: result_label(contract_code).to_owned(),
            exit_code: contract_code,
            checks,
            evidence,
        });
    }

    let (scope, unmodeled) = aggregate_scope_and_unmodeled(parsed.base_ref.as_deref(), &runs);
    let report = build_report_json(
        &manifest,
        parsed.base_ref.as_deref(),
        &runs,
        overall_code,
        &scope,
        &unmodeled,
    );
    let compact_json = report.to_json_string();

    if let Some(ev_path) = parsed.evidence_out.as_deref() {
        let env_doc = build_evidence_envelope(&manifest, parsed.base_ref.as_deref(), &runs);
        if let Err(e) = write_text_file(Path::new(ev_path), &(env_doc.to_json_string() + "\n")) {
            return e.print_and_exit();
        }
    }
    if let Some(sarif_path) = parsed.sarif_out.as_deref() {
        if let Err(m) = sarif::write_sarif(
            Path::new(sarif_path),
            &manifest.path.to_string_lossy(),
            &runs,
            overall_code,
        ) {
            return CliErr::msg(m).print_and_exit();
        }
    }
    if let Some(md_path) = parsed.markdown_out.as_deref() {
        let md = build_markdown(
            &manifest,
            parsed.base_ref.as_deref(),
            &runs,
            overall_code,
            &scope,
            &unmodeled,
        );
        if let Err(e) = write_text_file(Path::new(md_path), &md) {
            return e.print_and_exit();
        }
    }

    let stdout_json = parsed.json || parsed.json_out.as_deref() == Some("-");
    if let Some(jpath) = parsed.json_out.as_deref().filter(|p| *p != "-") {
        if let Err(e) = write_text_file(Path::new(jpath), &(compact_json.clone() + "\n")) {
            return e.print_and_exit();
        }
    }
    if stdout_json {
        println!("{compact_json}");
    } else {
        print_text_report(
            &manifest,
            parsed.base_ref.as_deref(),
            &runs,
            overall_code,
            &scope,
            &unmodeled,
        );
    }

    ExitCode::from(overall_code)
}

pub(super) fn run(args: &[String]) -> ExitCode {
    const USAGE: &str = "usage: xiryu contract [-h] {check} ...\n";
    let Some(first) = args.first().map(String::as_str) else {
        eprint!("{USAGE}[xiryu] ERROR: contract: a subcommand is required\n");
        return ExitCode::from(2);
    };
    match first {
        "-h" | "--help" => {
            print!("{USAGE}");
            ExitCode::SUCCESS
        }
        "check" => cmd_contract_check(&args[1..]),
        "--" if args.get(1).map(String::as_str) == Some("check") => cmd_contract_check(&args[2..]),
        other => {
            eprint!("{USAGE}[xiryu] ERROR: contract: invalid choice {other:?}\n");
            ExitCode::from(2)
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use manifest::parse_manifest_str;

    #[test]
    fn manifest_rejects_unknown_key_and_missing_schema() {
        let dir = TempDirGuard::new("xiryu-contract-unit").unwrap();
        let spec = dir.path().join("s.xry");
        fs::write(&spec, "mode bmc\nsteps 1\nvar x\ninit not x\nforbid x\n").unwrap();
        let mpath = dir.path().join("xiryu-contract.toml");

        let bad_schema = "schema = \"wrong/v1\"\n[[contract]]\nname = \"a\"\nspec = \"s.xry\"\n";
        assert!(parse_manifest_str(bad_schema, &mpath, dir.path()).is_err());

        let bad_key = "schema = \"xiryu-contract/v1\"\nextra = 1\n[[contract]]\nname = \"a\"\nspec = \"s.xry\"\n";
        assert!(parse_manifest_str(bad_key, &mpath, dir.path()).is_err());

        let py_dsfl = "schema = \"xiryu-contract/v1\"\n[[contract]]\nname = \"a\"\nspec = \"s.xry\"\ndomain = \"approval_flow\"\n";
        let err = parse_manifest_str(py_dsfl, &mpath, dir.path()).unwrap_err();
        assert!(err.contains("Python DSFL"), "got: {err}");

        let native_tier2 = "schema = \"xiryu-contract/v1\"\n[[contract]]\nname = \"a\"\nspec = \"s.xry\"\ndomain = \"sql_migration\"\n";
        let parsed_t2 = parse_manifest_str(native_tier2, &mpath, dir.path()).unwrap();
        assert!(parsed_t2.contracts[0].is_native_verified_domain);
        assert_eq!(parsed_t2.contracts[0].domain.as_deref(), Some("sql_migration"));

        let missing_map = "schema = \"xiryu-contract/v1\"\n[[contract]]\nname = \"a\"\nspec = \"s.xry\"\n[contract.trace_check]\nlog = \"s.xry\"\nrequire_actions = [\"pay\"]\n";
        assert!(parse_manifest_str(missing_map, &mpath, dir.path()).is_err());

        let ok = "schema = \"xiryu-contract/v1\"\nname = \"demo\"\n[[contract]]\nname = \"a\"\nspec = \"s.xry\"\ncode_refs = [\"src/a.rs#fn\"]\n";
        let parsed = parse_manifest_str(ok, &mpath, dir.path()).unwrap();
        assert_eq!(parsed.name.as_deref(), Some("demo"));
        assert_eq!(parsed.contracts.len(), 1);
        assert_eq!(parsed.contracts[0].code_refs, vec!["src/a.rs#fn"]);
    }

    #[test]
    fn scope_and_unmodeled_always_disclosed_without_base_ref() {
        let dir = TempDirGuard::new("xiryu-contract-scope").unwrap();
        let m = ContractManifest {
            path: dir.path().join("xiryu-contract.toml"),
            name: Some("s".into()),
            contracts: vec![],
        };
        let runs = vec![ContractRun {
            name: "payments".into(),
            description: None,
            spec: "payments.dsl".into(),
            domain: Some("workflow".into()),
            frontend_plugin: None,
            code_refs: vec!["src/pay.rs".into()],
            status: "PASS".into(),
            exit_code: 0,
            checks: vec![CheckResult {
                kind: "check".into(),
                status: "VERIFIED".into(),
                exit_code: 0,
                assurance: Some("TV+cross-check".into()),
                scope: "bounded: runs of <= 7 steps".into(),
                unmodeled: "network partitions".into(),
                detail: "VERIFIED".into(),
                code_refs: vec!["src/pay.rs".into()],
                report: None,
            }],
            evidence: None,
        }];
        let (scope, unmodeled) = aggregate_scope_and_unmodeled(None, &runs);
        assert!(scope.contains("no base-ref"));
        assert!(unmodeled.contains("code_refs"));
        assert!(unmodeled.contains("--base-ref omitted"));
        assert!(unmodeled.contains("network partitions"));
        let doc = build_report_json(&m, None, &runs, 0, &scope, &unmodeled);
        assert_eq!(doc.get("schema").and_then(Json::as_str), Some(REPORT_SCHEMA));
        assert_eq!(doc.get("result").and_then(Json::as_str), Some("PASS"));
    }

    #[test]
    fn rejects_base_ref_starting_with_dash() {
        let args = vec!["--base-ref=--all".to_owned()];
        assert!(parse_check_args(&args).is_err());
        let args2 = vec!["--base-ref".to_owned(), "-n".to_owned()];
        assert!(parse_check_args(&args2).is_err());
        assert!(verify_git_ref(Path::new("."), "--all").is_err());
        assert!(verify_git_ref(Path::new("."), "-x").is_err());
    }
}
