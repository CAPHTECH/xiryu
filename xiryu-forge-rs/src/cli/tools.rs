//! Environment discovery, tool/LLM subprocess execution, formatting, and Python escape hatch.

use std::env;
use std::fs;
use std::path::{Path, PathBuf};
use std::io::{Read, Seek};
use std::process::{Command, ExitCode, Stdio};
use crate::mem_cap::SpawnTracked as _;
use crate::solver::wait_child_cancellable_pred;
#[cfg(windows)]
use crate::win_job;

use xiryu_decl_ir::templates::BUILTIN_TEMPLATES;

use crate::cnf::{Spec, Val};
use crate::decl::load_schema_from_payload;
use crate::json::Json;
use crate::meta_common::printable;
use crate::verify::VerifyOutput;

pub const VERSION: &str = "0.15.0";

pub const MIN_GATE_COUNT: i64 = 50;
pub const MIN_FRESH_COUNT: i64 = 25;
pub const DEFAULT_GATE_COUNT: i64 = 150;
pub const DEFAULT_FRESH_COUNT: i64 = 100;
pub const DEFAULT_GATE_SEED: i64 = 2026;
pub const DEFAULT_REFERENCE_TIMEOUT_S: f64 = 60.0;
pub const DEFAULT_REFERENCE_MEMORY_MB: i64 = 2048;

pub const CADICAL_INSTALL_HINT: &str =
    "install it (Debian/Ubuntu: `sudo apt install cadical`, macOS: `brew install cadical`) or set XIRYU_CADICAL to the cadical binary path";

pub const REFERENCE_WITNESS_TITLE: &str =
    "Counterexample from the independent reference (domain terms):";
pub const TRANSLATOR_TRACE_TITLE: &str =
    "Translator-level .xry trace (NOT independently confirmed):";

#[derive(Debug, Clone)]
pub enum CliErr {
    Spec(String),
    Msg(String),
}

impl CliErr {
    pub fn spec(msg: impl Into<String>) -> Self {
        Self::Spec(msg.into())
    }
    pub fn msg(msg: impl Into<String>) -> Self {
        Self::Msg(msg.into())
    }
    /// The stderr line `print_and_exit` writes (without the newline).
    pub fn line(&self) -> String {
        match self {
            CliErr::Spec(m) => format!("[xiryu] SPEC ERROR: {}", one_line(m)),
            CliErr::Msg(m) => format!("[xiryu] ERROR: {}", one_line(m)),
        }
    }
    pub fn print_and_exit(&self) -> ExitCode {
        if !crate::solver::is_interrupted() {
            eprintln!("{}", self.line());
        }
        ExitCode::from(2)
    }
}

/// `xiryu meta` / `refine` / `structure` do not handle maps yet (Issue #119): a spec that declares a
/// `map` / `set` is a spec error (exit 2), with the same text as the Python commands.
pub fn maps_unsupported_message(cmd: &str) -> String {
    format!("`xiryu {cmd}` does not support `map` / `set` declarations yet (Issue #119); use `xiryu check`")
}

pub fn reject_maps(spec: &crate::cnf::Spec, cmd: &str) -> Result<(), CliErr> {
    if spec.maps.is_empty() {
        Ok(())
    } else {
        Err(CliErr::spec(maps_unsupported_message(cmd)))
    }
}

pub fn printable_str(s: &str) -> String {
    printable(s)
}

pub fn one_line(msg: &str) -> String {
    let collapsed = msg.split_whitespace().collect::<Vec<_>>().join(" ");
    printable(&collapsed)
}

pub fn is_executable_file(path: &Path) -> bool {
    if !path.is_file() {
        return false;
    }
    #[cfg(unix)]
    {
        use std::os::unix::fs::PermissionsExt;
        if let Ok(meta) = fs::metadata(path) {
            return (meta.permissions().mode() & 0o111) != 0;
        }
        false
    }
    #[cfg(not(unix))]
    {
        true
    }
}

pub fn find_on_path_names(names: &[&str]) -> Option<PathBuf> {
    let path_var = env::var_os("PATH")?;
    for dir in env::split_paths(&path_var) {
        if dir.as_os_str().is_empty() {
            continue;
        }
        for name in names {
            let cand = dir.join(name);
            if is_executable_file(&cand) {
                return Some(cand);
            }
        }
    }
    None
}

/// The files the delegated commands need: a checkout, or the `share/xiryu` directory of a release
/// archive. `XIRYU_HOME` wins, then the bundle next to this executable (same version as the binary),
/// then the nearest directory above the executable.
pub fn find_repo_root() -> Option<PathBuf> {
    if let Some(v) = env::var_os("XIRYU_HOME").filter(|s| !s.is_empty()) {
        let p = PathBuf::from(v);
        if p.join("xiryu-forge/delegate.py").is_file() {
            return Some(p);
        }
    }
    if let Ok(exe) = env::current_exe() {
        if let Some(bundle) = exe.parent().map(|d| d.join("share").join("xiryu")) {
            if bundle.join("xiryu-forge/delegate.py").is_file() {
                return Some(bundle);
            }
        }
        for anc in exe.ancestors() {
            if anc.join("xiryu-forge/delegate.py").is_file() {
                return Some(anc.to_path_buf());
            }
        }
    }
    None
}

pub fn templates_dir_if_present() -> Option<PathBuf> {
    find_repo_root()
        .map(|r| r.join("xiryu-forge").join("declarative_templates"))
        .filter(|p| p.is_dir())
}

pub fn domains_dir_if_present() -> Option<PathBuf> {
    find_repo_root()
        .map(|r| r.join("domains"))
        .filter(|p| p.is_dir())
}

/// `cadical` (`cadical.exe`) in the same directory as the running executable, as shipped in
/// the single release archive (`xiryu-<platform>.tar.gz` / `.zip`; Issue #24).
pub fn sibling_cadical() -> Option<PathBuf> {
    let exe_name = format!("cadical{}", env::consts::EXE_SUFFIX);
    let exe = env::current_exe().ok()?;
    let sib = exe.parent()?.join(exe_name);
    is_executable_file(&sib).then_some(sib)
}

/// Solver lookup order: `XIRYU_CADICAL`, then `cadical` next to this executable, then `PATH`.
pub fn find_cadical() -> Result<PathBuf, CliErr> {
    if let Some(env_val) = env::var_os("XIRYU_CADICAL").filter(|s| !s.is_empty()) {
        let pb = PathBuf::from(&env_val);
        if is_executable_file(&pb) {
            return Ok(pb.canonicalize().unwrap_or(pb));
        }
        return Err(CliErr::msg(format!(
            "XIRYU_CADICAL={} is not an executable file; {CADICAL_INSTALL_HINT}",
            pb.display()
        )));
    }
    if let Some(sib) = sibling_cadical() {
        return Ok(sib);
    }
    let exe_name = format!("cadical{}", env::consts::EXE_SUFFIX);
    if let Some(found) = find_on_path_names(&[&exe_name]) {
        return Ok(found.canonicalize().unwrap_or(found));
    }
    Err(CliErr::msg(format!(
        "CaDiCaL SAT solver not found on PATH; {CADICAL_INSTALL_HINT}"
    )))
}

/// True when this executable runs from `xiryu-forge-rs/target/<profile>/` of a checkout.
fn exe_in_repo_target() -> bool {
    env::current_exe().ok().is_some_and(|exe| {
        exe.parent()
            .and_then(|d| d.parent())
            .and_then(|t| t.parent())
            .is_some_and(|cr| cr.join("Cargo.toml").is_file() && cr.file_name().is_some_and(|n| n == "xiryu-forge-rs"))
    })
}

/// `bin_name` (`xiryu-kernel` / `xiryu-tt`) next to this executable when it is not a checkout build:
/// the flat release-archive layout (Issue #24), where `find_kernel` uses it first.
fn standalone_sibling_kernel(bin_name: &str) -> Option<PathBuf> {
    if exe_in_repo_target() {
        return None;
    }
    let exe = env::current_exe().ok()?;
    let sib = exe.parent()?.join(format!("{bin_name}{}", env::consts::EXE_SUFFIX));
    is_executable_file(&sib).then_some(sib)
}

/// Whether the checkout at `root` has an executable `<target_dir>/{release,debug}/<bin>` (what
/// `runner._resolve_default_kernel` / `rust_bridge.resolve_forge_bin` look for).
fn checkout_has_build(root: &Path, target_dir: &str, bin_name: &str) -> bool {
    let exe_name = format!("{bin_name}{}", env::consts::EXE_SUFFIX);
    ["release", "debug"]
        .iter()
        .any(|prof| is_executable_file(&root.join(target_dir).join(prof).join(&exe_name)))
}

pub fn find_kernel(env_var: &str, bin_name: &str) -> Result<PathBuf, CliErr> {
    if let Some(env_val) = env::var_os(env_var).filter(|s| !s.is_empty()) {
        let pb = PathBuf::from(&env_val);
        if is_executable_file(&pb) {
            return Ok(pb);
        }
        return Err(CliErr::msg(format!(
            "kernel binary not built: {} (run `cd xiryu-kernel && cargo build`)",
            pb.display()
        )));
    }

    let exe_name = format!("{bin_name}{}", env::consts::EXE_SUFFIX);

    // 1. Sibling binary in standalone install directory (e.g. ~/.local/share/xiryu/bin or <prefix>/bin).
    // If inside repo target/<profile>, resolve release/debug recency below first so rebuilding
    // xiryu-kernel overrides an older sibling.
    if let Some(sib) = standalone_sibling_kernel(bin_name) {
        return Ok(sib);
    }

    // 2. Repo checkout lookup matching `runner._resolve_default_kernel`.
    if let Some(root) = find_repo_root() {
        let rel = root.join("xiryu-kernel/target/release").join(&exe_name);
        let dbg = root.join("xiryu-kernel/target/debug").join(&exe_name);
        let rel_ok = is_executable_file(&rel);
        let dbg_ok = is_executable_file(&dbg);
        match (rel_ok, dbg_ok) {
            (true, true) => {
                let rel_m = fs::metadata(&rel).and_then(|m| m.modified()).ok();
                let dbg_m = fs::metadata(&dbg).and_then(|m| m.modified()).ok();
                if matches!((dbg_m, rel_m), (Some(d), Some(r)) if d > r) {
                    return Ok(dbg);
                }
                return Ok(rel);
            }
            (true, false) => return Ok(rel),
            (false, true) => return Ok(dbg),
            (false, false) => {}
        }
    }

    // 3. Sibling fallback (e.g. binaries copied into a target folder) & PATH.
    if let Ok(exe) = env::current_exe() {
        if let Some(dir) = exe.parent() {
            let sib = dir.join(&exe_name);
            if is_executable_file(&sib) {
                return Ok(sib);
            }
        }
    }
    if let Some(found) = find_on_path_names(&[&exe_name]) {
        return Ok(found);
    }

    let hint = find_repo_root()
        .map(|r| r.join("xiryu-kernel/target/debug").join(&exe_name))
        .unwrap_or_else(|| PathBuf::from(exe_name));
    Err(CliErr::msg(format!(
        "kernel binary not built: {} (run `cd xiryu-kernel && cargo build`)",
        hint.display()
    )))
}

pub fn check_exit_code(status: &str) -> i32 {
    match status {
        "VERIFIED" => 0,
        "VIOLATION" => 1,
        "INCONCLUSIVE" | "VACUOUS" => 3,
        "REJECTED" => 4,
        _ => 2,
    }
}

fn format_val_py(v: &Val) -> String {
    match v {
        Val::Bool(true) => "True".to_string(),
        Val::Bool(false) => "False".to_string(),
        Val::Int(n) => n.to_string(),
        Val::Enum(s) => s.clone(),
    }
}

pub fn format_trace_xry(
    spec: &Spec,
    trace: &[Vec<Val>],
    loop_start: Option<usize>,
    title: &str,
) -> String {
    let mut lines = vec![title.to_string()];
    for (t, row) in trace.iter().enumerate() {
        let mut shown = Vec::new();
        for (decl, val) in spec.decls.iter().zip(row.iter()) {
            match val {
                Val::Bool(true) => shown.push(decl.name.clone()),
                Val::Bool(false) => {}
                Val::Int(n) => shown.push(format!("{}=={n}", decl.name)),
                Val::Enum(s) => shown.push(format!("{}=={s}", decl.name)),
            }
        }
        let body = if shown.is_empty() {
            "(none)".to_string()
        } else {
            shown.join(", ")
        };
        let prefix = if loop_start == Some(t) {
            "  [LOOP START] "
        } else {
            "               "
        };
        lines.push(format!("{prefix}Step {t}: {body}"));
    }
    if let Some(ls) = loop_start {
        if !trace.is_empty() {
            let last = trace.len() - 1;
            let end_loop = last.saturating_sub(1);
            lines.push(format!(
                "  ---> Step {last} equals Step {ls}: Steps {ls}..{end_loop} repeat forever (Liveness violated)"
            ));
        }
    }
    lines.join("\n")
}

pub(crate) fn json_scalar_py_str(v: &Json) -> String {
    match v {
        Json::Null => "None".to_string(),
        Json::Bool(true) => "True".to_string(),
        Json::Bool(false) => "False".to_string(),
        Json::Int(n) => n.to_string(),
        Json::Float(f) => format!("{f}"),
        Json::Str(s) => s.clone(),
        Json::Array(arr) => {
            let items: Vec<String> = arr.iter().map(json_scalar_py_str).collect();
            format!("{{{}}}", items.join(", "))
        }
        Json::Object(entries) => {
            let items: Vec<String> = entries
                .iter()
                .map(|(k, val)| format!("{k}={}", json_scalar_py_str(val)))
                .collect();
            format!("{{{}}}", items.join(", "))
        }
    }
}

pub fn print_check_result(spec: &Spec, out: &VerifyOutput) -> i32 {
    print_check_result_opts(spec, out, false)
}

/// `check` result printer: diff-compressed trace unless `full_trace`, then the mandatory
/// one-line scope contract (Issue #26; mirrors `runner.print_check_result`).
/// The whole output is built before any of it is written: the memory cap (`mem_cap.rs`) can end the
/// process inside any allocation, and must not do so after the verdict line is out.
pub fn print_check_result_opts(spec: &Spec, out: &VerifyOutput, full_trace: bool) -> i32 {
    print!("{}", render_check_result(spec, out, full_trace));
    check_exit_code(out.status)
}

pub fn print_check_result_with_extra(
    spec: &Spec,
    out: &VerifyOutput,
    full_trace: bool,
    extra_line: Option<&str>,
) -> i32 {
    print!("{}", render_check_result_inner(spec, out, full_trace, extra_line));
    check_exit_code(out.status)
}

/// The text [`print_check_result_opts`] writes.
fn render_check_result(spec: &Spec, out: &VerifyOutput, full_trace: bool) -> String {
    render_check_result_inner(spec, out, full_trace, None)
}

fn render_check_result_inner(
    spec: &Spec,
    out: &VerifyOutput,
    full_trace: bool,
    extra_line: Option<&str>,
) -> String {
    let mut text = format!("[xiryu] Result: {}\n", out.status);
    if let Some(ref trace) = out.trace {
        if !trace.is_empty() {
            let title = if out.status == "INCONCLUSIVE" {
                if out.phase == "ltl_completeness" {
                    "Simple Product Path Witness (completeness bound not yet reached):"
                } else {
                    "Counterexample-to-Induction (CTI) Trace (Step 0 may be unreachable):"
                }
            } else {
                "Counterexample Trace:"
            };
            text.push_str(&super::agent::format_trace(spec, trace, out.loop_start, title, full_trace));
            text.push('\n');
        }
    }
    if !out.detail.is_empty() {
        text.push_str(&format!("[xiryu] Detail: {}\n", out.detail));
    }
    if let Some(extra) = extra_line {
        text.push_str(extra);
        text.push('\n');
    }
    let trace_len = out.trace.as_ref().filter(|t| !t.is_empty()).map(Vec::len);
    let (scope, unmodeled) =
        super::agent::scope_contract(out.status, out.mode, spec.steps, &out.phase, trace_len);
    text.push_str(&super::agent::scope_line(&scope, &unmodeled));
    text.push('\n');
    let _ = format_val_py;
    text
}

/// Domain `check` result printer (Issue #36; mirrors `domain_engine.print_domain_check_result`):
/// Result, Assurance, the domain-terms witness (diff-compressed unless `full_trace`), the
/// unconfirmed translator trace with `verbose`, Detail, then the one-line scope contract.
/// Every block is rendered before anything is printed; a renderer failure is an exit-2 error.
pub fn print_domain_check_response(resp: &Json, verbose: bool, full_trace: bool) -> i32 {
    let status = resp.get("status").and_then(Json::as_str).unwrap_or("ERROR");
    let assurance = resp.get("assurance").and_then(Json::as_str).unwrap_or("none");
    let detail = resp.get("detail").and_then(Json::as_str).unwrap_or("");
    let mode = resp.get("mode").and_then(Json::as_str).unwrap_or("");
    let phase = resp.get("phase").and_then(Json::as_str).unwrap_or("");
    let steps = resp.get("steps").and_then(Json::as_i64).map(|n| n.max(0) as usize);
    let mut blocks: Vec<String> = Vec::new();
    let witness = resp
        .get("reference_witness")
        .and_then(Json::as_array)
        .filter(|w| !w.is_empty());
    if let Some(witness) = witness {
        let title = resp
            .get("witness_title")
            .and_then(Json::as_str)
            .filter(|s| !s.is_empty())
            .unwrap_or(REFERENCE_WITNESS_TITLE);
        match super::agent::format_domain_witness(witness, title, full_trace) {
            Ok(b) => blocks.push(b),
            Err(m) => {
                eprintln!("[xiryu] ERROR: {m}");
                return 2;
            }
        }
    }
    let ttrace = resp
        .get("translator_trace")
        .and_then(Json::as_array)
        .filter(|t| !t.is_empty());
    if verbose || witness.is_none() {
        if let Some(ttrace) = ttrace {
            let tloop = resp
                .get("translator_loop_start")
                .and_then(Json::as_i64)
                .map(|n| n as usize);
            match super::agent::format_trace_json_states(ttrace, tloop, TRANSLATOR_TRACE_TITLE, full_trace) {
                Ok(b) => blocks.push(b),
                Err(m) => {
                    eprintln!("[xiryu] ERROR: {m}");
                    return 2;
                }
            }
        }
    }
    let Some(steps) = steps else {
        eprintln!("[xiryu] ERROR: internal error: declarative check result has no `steps` bound");
        return 2;
    };
    let suffix = if assurance == "declarative_tv" || assurance == "native_domain_tv" {
        super::agent::TV_ONLY
    } else if assurance == "tv" {
        " (2-implementation agreement; explicit reference skipped)"
    } else {
        ""
    };
    let is_tier2_plugin = resp.get("frontend_plugin_mode").and_then(Json::as_str) == Some("tier2");
    // Built whole before it is written, as in `print_check_result_opts`.
    let mut text = format!("[xiryu] Result: {status}{suffix}\n");
    let frontend_origins: Vec<String> = resp
        .get("frontend_origins")
        .and_then(Json::as_array)
        .map(|arr| {
            arr.iter()
                .filter_map(Json::as_str)
                .map(str::to_owned)
                .collect()
        })
        .unwrap_or_default();
    // A REJECTED passthrough (the kernel refused a certificate) has no Assurance line, as in
    // `domain_engine.print_domain_check_result` (a plain VerifyResult) and docs/agent-output.en.md.
    if status != "REJECTED" {
        use crate::meta_origin_impl::DefaultMetaOriginPolicy;
        use crate::meta_origin_spec::MetaOriginPolicy;
        let assurance_line = match (assurance, is_tier2_plugin) {
            ("declarative_tv_explore", _) => {
                "declarative+tv+explore (shared declarative frontend lowered to .xry and BSemantics; 1-step DRAT TV passed and explicit-state explore() agreed)"
            }
            ("declarative_tv", _) => {
                "declarative+tv (shared declarative frontend lowered to .xry and BSemantics; 1-step DRAT TV passed; explicit-state explore() skipped or over budget)"
            }
            ("native_domain_tv_explore", true) => {
                "native_domain+tv+explore (external Tier 2 plugin translator returned declarative DSL parsed to .xry and a separate command supplied BSemantics; distinct commands do not prove independent implementations; 1-step DRAT TV passed and explicit-state explore() agreed)"
            }
            ("native_domain_tv", true) => {
                "native_domain+tv (external Tier 2 plugin translator returned declarative DSL parsed to .xry and a separate command supplied BSemantics; distinct commands do not prove independent implementations; 1-step DRAT TV passed; explicit-state explore() skipped or over budget)"
            }
            ("native_domain_tv_explore", false) => {
                use crate::verified_domain_impl::DefaultVerifiedDomainEngine;
                use crate::verified_domain_spec::{Tier2Assurance, VerifiedDomainEngine};
                DefaultVerifiedDomainEngine.assurance_line(Tier2Assurance::NativeDomainTvExplore)
            }
            ("native_domain_tv", false) => {
                use crate::verified_domain_impl::DefaultVerifiedDomainEngine;
                use crate::verified_domain_spec::{Tier2Assurance, VerifiedDomainEngine};
                DefaultVerifiedDomainEngine.assurance_line(Tier2Assurance::NativeDomainTv)
            }
            ("none", _) => "none (not a verdict)",
            (other, _) => other,
        };
        let tier2_domain = resp.get("domain_name").and_then(Json::as_str);
        let assurance_line = if let Some(dname) = tier2_domain
            .filter(|_| matches!(assurance, "native_domain_tv_explore" | "native_domain_tv"))
        {
            if is_tier2_plugin {
                format!("{assurance_line} [domain: {dname}]")
            } else {
                use crate::verified_domain_impl::DefaultVerifiedDomainEngine;
                use crate::verified_domain_spec::{Tier2Assurance, VerifiedDomainEngine};
                let lvl = if assurance == "native_domain_tv_explore" {
                    Tier2Assurance::NativeDomainTvExplore
                } else {
                    Tier2Assurance::NativeDomainTv
                };
                DefaultVerifiedDomainEngine.apply_tier2_to_assurance("", dname, lvl)
            }
        } else {
            DefaultMetaOriginPolicy.apply_origin_to_assurance(assurance_line, &frontend_origins)
        };
        text.push_str(&format!("[xiryu] Assurance: {assurance_line}\n"));
    }
    for b in &blocks {
        text.push_str(b);
        text.push('\n');
    }
    if !detail.is_empty() {
        text.push_str(&format!("[xiryu] Detail: {detail}\n"));
    }
    let trace_len = ttrace.map(<[Json]>::len).or(witness.map(<[Json]>::len));
    let (scope, unmodeled) = super::agent::domain_scope_contract_with_plugin(
        status,
        mode,
        steps,
        phase,
        assurance,
        trace_len,
        is_tier2_plugin,
    );
    let unmodeled = if let Some(dname) = resp
        .get("domain_name")
        .and_then(Json::as_str)
        .filter(|_| matches!(assurance, "native_domain_tv_explore" | "native_domain_tv"))
    {
        if is_tier2_plugin {
            format!(
                "{unmodeled}; residual correlated-misreading risk for external Tier 2 plugin {dname} (DRAT TV checks Path A == Path B on the parsed semantics, not against external runtime/specification intent)"
            )
        } else {
            use crate::verified_domain_impl::DefaultVerifiedDomainEngine;
            use crate::verified_domain_spec::VerifiedDomainEngine;
            let base_unmodeled = super::agent::strip_generic_native_domain_risk(&unmodeled);
            DefaultVerifiedDomainEngine.apply_tier2_to_unmodeled(base_unmodeled, dname)
        }
    } else {
        use crate::meta_origin_impl::DefaultMetaOriginPolicy;
        use crate::meta_origin_spec::MetaOriginPolicy;
        DefaultMetaOriginPolicy.apply_origin_to_unmodeled(&unmodeled, &frontend_origins)
    };
    text.push_str(&super::agent::scope_line(&scope, &unmodeled));
    text.push('\n');
    print!("{text}");
    check_exit_code(status)
}

/// Split a command line such as `--cmd` or `--llm-cmd` as the platform does.
pub fn split_llm_cmd(raw: &str) -> Result<Vec<String>, String> {
    if cfg!(not(windows)) {
        split_shlex_posix(raw)
    } else {
        split_windows_cmd(raw)
    }
}

/// Python's `shlex.split`. A backslash in double quotes only escapes `"` and itself.
fn split_shlex_posix(raw: &str) -> Result<Vec<String>, String> {
    let mut out = Vec::new();
    // The word being read. An empty pair of quotes is a word too.
    let mut word: Option<String> = None;
    let mut chars = raw.chars();
    while let Some(c) = chars.next() {
        match c {
            ' ' | '\t' | '\r' | '\n' => out.extend(word.take()),
            '\'' | '"' => {
                let buf = word.get_or_insert_default();
                loop {
                    match chars.next().ok_or("No closing quotation")? {
                        q if q == c => break,
                        '\\' if c == '"' => match chars.next().ok_or("No escaped character")? {
                            e @ ('"' | '\\') => buf.push(e),
                            other => buf.extend(['\\', other]),
                        },
                        other => buf.push(other),
                    }
                }
            }
            '\\' => word.get_or_insert_default().push(chars.next().ok_or("No escaped character")?),
            c => word.get_or_insert_default().push(c),
        }
    }
    out.extend(word);
    Ok(out)
}

fn split_windows_cmd(raw: &str) -> Result<Vec<String>, String> {
    let mut out = Vec::new();
    let chars: Vec<char> = raw.chars().collect();
    let n = chars.len();
    let mut i = 0usize;
    while i < n {
        while i < n && chars[i].is_whitespace() {
            i += 1;
        }
        if i >= n {
            break;
        }
        let mut buf = String::new();
        let mut quote: Option<char> = None;
        while i < n {
            let ch = chars[i];
            if quote.is_none() && ch.is_whitespace() {
                break;
            }
            if ch == '\\' && quote != Some('\'') {
                let mut bs = 0usize;
                while i < n && chars[i] == '\\' {
                    bs += 1;
                    i += 1;
                }
                if i < n && chars[i] == '"' {
                    for _ in 0..(bs / 2) {
                        buf.push('\\');
                    }
                    if bs % 2 == 1 {
                        buf.push('"');
                        i += 1;
                        continue;
                    }
                    continue;
                }
                for _ in 0..bs {
                    buf.push('\\');
                }
                continue;
            }
            if quote.is_none() && (ch == '"' || ch == '\'') {
                quote = Some(ch);
                i += 1;
                continue;
            }
            if Some(ch) == quote {
                if quote == Some('"') && i + 1 < n && chars[i + 1] == '"' {
                    buf.push('"');
                    i += 2;
                    continue;
                }
                quote = None;
                i += 1;
                continue;
            }
            buf.push(ch);
            i += 1;
        }
        if quote.is_some() {
            return Err("No closing quotation".to_string());
        }
        out.push(buf);
    }
    Ok(out)
}

pub fn run_llm(llm_cmd: &[String], prompt: &str) -> Result<String, CliErr> {
    let Some((prog, rest)) = llm_cmd.split_first() else {
        return Err(CliErr::msg("--llm-cmd is empty"));
    };
    let child = Command::new(prog)
        .args(rest)
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .stderr(Stdio::piped())
        .spawn_tracked()
        .map_err(|e| {
            if e.kind() == std::io::ErrorKind::NotFound {
                CliErr::msg(format!("LLM command not found: {prog}"))
            } else {
                CliErr::msg(format!("cannot run LLM command {prog}: {e}"))
            }
        })?
        .ended_gently();
    let (status, stdout, stderr) =
        wait_child_cancellable_pred(prog, child, Some(prompt.as_bytes()), crate::solver::is_interrupted)
            .map_err(|e| CliErr::msg(format!("cannot run LLM command {prog}: {}", e.message())))?;
    let output = std::process::Output { status, stdout, stderr };
    let stdout = String::from_utf8(output.stdout).map_err(|_| {
        CliErr::msg(format!("LLM command wrote non-UTF-8 output: {prog}"))
    })?;
    let stderr = String::from_utf8(output.stderr).map_err(|_| {
        CliErr::msg(format!("LLM command wrote non-UTF-8 output: {prog}"))
    })?;
    if !output.status.success() {
        let last = stderr.trim().lines().last().unwrap_or("");
        let how = match output.status.code() {
            Some(c) => format!("exited with code {c}"),
            None => "was terminated by signal".to_string(),
        };
        let tail = if last.is_empty() {
            String::new()
        } else {
            format!(": {last}")
        };
        return Err(CliErr::msg(format!(
            "LLM command failed ({prog} {how}){tail}"
        )));
    }
    Ok(stdout)
}

pub fn looks_like_schema_path(domain: &str) -> bool {
    domain.ends_with(".toml") || domain.contains('/') || domain.contains('\\')
}

pub fn resolve_schema_source_arg(domain: &str) -> String {
    if !looks_like_schema_path(domain) {
        if BUILTIN_TEMPLATES.iter().any(|(n, _)| *n == domain) {
            return domain.to_string();
        }
        if let Some(dom_dir) = domains_dir_if_present() {
            let toml_path = dom_dir.join(domain).join("domain.toml");
            if toml_path.is_file() {
                return toml_path.to_string_lossy().into_owned();
            }
        }
    }
    domain.to_string()
}

pub fn is_declarative_domain_arg(domain: &str) -> bool {
    if !looks_like_schema_path(domain) {
        if BUILTIN_TEMPLATES.iter().any(|(n, _)| *n == domain) {
            return true;
        }
        if let Some(dom_dir) = domains_dir_if_present() {
            if dom_dir.join(domain).join("domain.toml").is_file() {
                return true;
            }
        }
    }
    let p = Path::new(domain);
    if looks_like_schema_path(domain) && p.is_file() {
        return true;
    }
    p.is_dir() && p.join("domain.toml").is_file()
}

/// `unknown domain "<name>"`, plus a hint when no xiryu checkout is reachable: Python DSFLs
/// (`domains/<name>/`, e.g. `approval_flow` and custom DSFLs) are only visible from a checkout,
/// so from a bare release archive they would otherwise look nonexistent. (`sql_migration` is a
/// built-in native Tier 2 `VerifiedDomain` since Issue #425.)
pub fn unknown_domain_err(domain: &str) -> CliErr {
    if find_repo_root().is_none() {
        CliErr::msg(format!(
            "unknown domain {domain:?} (no xiryu checkout found: Python DSFLs such as approval_flow and custom DSFLs live in domains/<name>/ of a checkout and run through xiryu-forge/delegate.py; set XIRYU_HOME)"
        ))
    } else {
        CliErr::msg(format!("unknown domain {domain:?}"))
    }
}

pub fn is_python_domain_dir(domain: &str) -> bool {
    let Some(dom_dir) = domains_dir_if_present() else {
        return false;
    };
    let d = dom_dir.join(domain);
    d.is_dir() && !d.join("domain.toml").is_file()
}

pub fn declarative_schema_mode(toml_path: &Path) -> Result<String, String> {
    let src = toml_path.to_string_lossy().into_owned();
    let payload = Json::Object(vec![("schema_source".to_string(), Json::Str(src))]);
    // Ensure templates_dir is passed via resolve; load_schema_from_payload falls back cleanly.
    let mut payload_vec = vec![("schema_source".to_string(), Json::Str(toml_path.to_string_lossy().into_owned()))];
    if let Some(tdir) = templates_dir_if_present() {
        payload_vec.push((
            "templates_dir".to_string(),
            Json::Str(tdir.to_string_lossy().into_owned()),
        ));
    }
    let p2 = Json::Object(payload_vec);
    let _ = payload;
    load_schema_from_payload(&p2)
        .map(|s| s.default_mode)
        .map_err(|e| format!("{e:?}"))
}

fn python_is_ge_311(py: &Path) -> bool {
    let check = "import sys; raise SystemExit(0 if sys.version_info >= (3, 11) else 1)";
    crate::solver::probe_output("python", Command::new(py).args(["-c", check])).is_ok_and(|out| out.status.success())
}

pub fn find_python_exe() -> Option<PathBuf> {
    if let Some(v) = env::var_os("XIRYU_PYTHON").filter(|s| !s.is_empty()) {
        let pb = PathBuf::from(v);
        if (pb.is_file() || pb.components().count() == 1) && python_is_ge_311(&pb) {
            return Some(pb);
        }
    }
    let names: &[&str] = if cfg!(windows) {
        &["python.exe", "python3.exe"]
    } else {
        &["python3", "python"]
    };
    let path_var = env::var_os("PATH")?;
    for dir in env::split_paths(&path_var) {
        if dir.as_os_str().is_empty() {
            continue;
        }
        for name in names {
            let cand = dir.join(name);
            if is_executable_file(&cand) && python_is_ge_311(&cand) {
                return Some(cand);
            }
        }
    }
    None
}

/// Spawn `cmd` and wait for it, keeping the child tied to this process (Issue #40): a `kill -TERM`
/// aimed at the native PID alone must not leave a delegated `python3 xiryu-forge/delegate.py` running.
/// * Unix: SIGTERM / SIGINT / SIGHUP received while the child runs are forwarded to it (signals this
///   process ignores, e.g. SIGHUP under `nohup`, stay ignored and are inherited by the child as before).
///   If the child dies by that signal, this process then dies by it too (the shell shows 128+N).
/// * Windows: the child is in the Job Object of this process (`win_job::contain`), so it is terminated when this
///   process is ended by force (best effort: if the job cannot be set up the child still runs);
///   Ctrl-C / Ctrl-Break are left to the child while it runs.
pub(crate) fn run_forwarding_signals(cmd: &mut Command) -> std::io::Result<std::process::ExitStatus> {
    #[cfg(unix)]
    {
        sigfwd::run(cmd)
    }
    #[cfg(windows)]
    {
        let mut child = cmd.spawn()?;
        win_job::ignore_console_interrupts();
        child.wait()
    }
    #[cfg(not(any(unix, windows)))]
    {
        cmd.status()
    }
}

#[cfg(unix)]
mod sigfwd {
    //! Plain `extern "C"` declarations of POSIX `signal(2)` / `kill(2)` from the C library that `std`
    //! already links, so no crate (e.g. `libc`) is added. SIGHUP=1, SIGINT=2, SIGTERM=15 on Linux,
    //! macOS and the BSDs; `pid_t` is `i32` there.
    use std::process::{Command, ExitStatus};
    use std::sync::atomic::{AtomicI32, Ordering};

    const SIGHUP: i32 = 1;
    const SIGINT: i32 = 2;
    const SIGTERM: i32 = 15;
    const FORWARDED: [i32; 3] = [SIGTERM, SIGINT, SIGHUP];
    const SIG_DFL: usize = 0;
    const SIG_IGN: usize = 1;

    extern "C" {
        fn signal(signum: i32, handler: usize) -> usize;
        fn kill(pid: i32, sig: i32) -> i32;
    }

    /// PID of the running child (0: none yet / reaped).
    static CHILD: AtomicI32 = AtomicI32::new(0);
    /// A forwarded signal that arrived before the child's PID was known.
    static PENDING: AtomicI32 = AtomicI32::new(0);
    /// The last of the forwarded signals this process received.
    static RECEIVED: AtomicI32 = AtomicI32::new(0);

    // Async-signal-safe: atomics and kill(2) only.
    extern "C" fn forward(sig: i32) {
        RECEIVED.store(sig, Ordering::SeqCst);
        let pid = CHILD.load(Ordering::SeqCst);
        if pid > 0 {
            unsafe {
                kill(pid, sig);
            }
        } else {
            PENDING.store(sig, Ordering::SeqCst);
        }
    }

    pub fn run(cmd: &mut Command) -> std::io::Result<ExitStatus> {
        // Install before spawning so no signal falls between spawn and install. A caught signal is reset
        // to the default action in the child on exec; an ignored one would stay ignored, so signals that
        // were ignored here are put back to SIG_IGN before spawning (the child inherits that, as before).
        for sig in FORWARDED {
            let old = unsafe { signal(sig, forward as extern "C" fn(i32) as usize) };
            if old == SIG_IGN {
                unsafe {
                    signal(sig, SIG_IGN);
                }
            }
        }
        let result = cmd.spawn().and_then(|mut child| {
            CHILD.store(child.id() as i32, Ordering::SeqCst);
            let early = PENDING.swap(0, Ordering::SeqCst);
            if early != 0 {
                unsafe {
                    kill(child.id() as i32, early);
                }
            }
            let st = child.wait();
            CHILD.store(0, Ordering::SeqCst);
            st
        });
        crate::ending::listen();
        // A signal that arrived while no child was running (spawn failed) still ends this process.
        let late = PENDING.swap(0, Ordering::SeqCst);
        if late != 0 && result.is_err() {
            unsafe {
                signal(late, SIG_DFL);
                kill(std::process::id() as i32, late);
            }
        }
        // If the child died by a signal that this process received and forwarded, die by the same
        // signal (its handler is back to the default now), as this process did before forwarding
        // existed: a shell then sees a signal death and stops, e.g., a `for` loop on Ctrl-C (an
        // ordinary exit 130 would look like the command handled the interrupt). The shell still
        // shows 128+N. A child killed by a signal this process did not receive gives exit 128+N.
        if let Ok(st) = &result {
            use std::os::unix::process::ExitStatusExt;
            let got = RECEIVED.swap(0, Ordering::SeqCst);
            if got != 0 && st.signal() == Some(got) && FORWARDED.contains(&got) {
                use std::io::Write;
                let _ = std::io::stdout().flush();
                let _ = std::io::stderr().flush();
                unsafe {
                    signal(got, SIG_DFL);
                    kill(std::process::id() as i32, got);
                }
            }
        }
        result
    }
}

pub(super) fn configure_python_tools(cmd: &mut Command, repo_root: &Path) {
    // Hand the bundled solver next to this binary to the Python runner, so delegated commands
    // resolve CaDiCaL exactly as the native ones do (an explicit XIRYU_CADICAL still wins).
    if env::var_os("XIRYU_CADICAL").filter(|s| !s.is_empty()).is_none() {
        if let Some(sib) = sibling_cadical() {
            cmd.env("XIRYU_CADICAL", sib);
        }
    }
    // Same for the kernels of a release archive (Issue #43), but only for a checkout without its own
    // kernel build: a plain clone in XIRYU_HOME has no `xiryu-kernel/target/`, so the delegated run
    // could not find any kernel. A checkout that has a build keeps using it (the env vars would take
    // precedence over `runner._resolve_default_kernel`), and a user-set value is never replaced.
    // The forge too (Issue #137): xiryu-forge/delegate.py needs `xiryu-forge` (there is no pure-Python fallback any more).
    for (var, target_dir, bin_name) in [
        ("XIRYU_KERNEL", "xiryu-kernel/target", "xiryu-kernel"),
        ("XIRYU_TT", "xiryu-kernel/target", "xiryu-tt"),
        ("XIRYU_FORGE", "xiryu-forge-rs/target", "xiryu-forge"),
    ] {
        if env::var_os(var).filter(|s| !s.is_empty()).is_none() && !checkout_has_build(repo_root, target_dir, bin_name) {
            if let Some(sib) = standalone_sibling_kernel(bin_name) {
                cmd.env(var, sib);
            }
        }
    }
}

/// `python3 xiryu-forge/delegate.py <raw_args>` with the tools of this binary; see `delegate_to_python`.
fn python_command(raw_args: &[String], what: &str) -> Result<Command, String> {
    let Some(repo_root) = find_repo_root() else {
        return Err(format!(
            "{what} is not implemented in the native binary and runs through xiryu-forge/delegate.py, which needs a xiryu repository checkout containing xiryu-forge/delegate.py (set XIRYU_HOME if running from an installed location)"
        ));
    };
    let xiryu_py = repo_root.join("xiryu-forge/delegate.py");
    let Some(py) = find_python_exe() else {
        return Err(format!(
            "{what} is not implemented in the native binary and runs through xiryu-forge/delegate.py, which needs Python 3.11+ (python3 on PATH or XIRYU_PYTHON), but none was found"
        ));
    };

    let mut cmd = Command::new(&py);
    cmd.arg(&xiryu_py).args(raw_args);
    configure_python_tools(&mut cmd, &repo_root);
    let first_pos = raw_args.iter().find(|a| !a.starts_with('-')).map(String::as_str);
    if first_pos == Some("test") {
        // Nested capability checks and replays must use the invoking binary, including installed builds.
        cmd.env("XIRYU_TEST_CLI", env::current_exe().map_err(|e| format!("cannot locate the invoking test CLI: {e}"))?);
    }
    let needs_hashseed = first_pos == Some("domain")
        || raw_args.iter().any(|a| {
            let head = a.split('=').next().unwrap_or("");
            head.len() >= 3 && "--domain".starts_with(head)
        });
    if needs_hashseed && env::var_os("PYTHONHASHSEED").is_none() {
        cmd.env("PYTHONHASHSEED", "0");
    }
    Ok(cmd)
}

/// The exit code and standard output of such a run.
pub(super) fn python_output(raw_args: &[String], what: &str) -> Result<(u8, String), String> {
    let mut cmd = python_command(raw_args, what)?;
    let folder = crate::solver::TempDirGuard::new().map_err(|e| e.message().to_owned())?;
    let failed = |e: std::io::Error| format!("cannot run {what}: {e}");
    // A file takes any amount without a reader.
    let path = folder.path().join("output");
    let mut output = std::fs::File::options().read(true).write(true).create_new(true).open(&path).map_err(failed)?;
    cmd.stdout(output.try_clone().map_err(failed)?);
    // A signal ends this process below without cleaning up. The open file needs no name.
    #[cfg(unix)]
    drop(folder);
    // Unlike a delegated command, this process goes on, so Windows must keep its Ctrl-C.
    #[cfg(unix)]
    let status = sigfwd::run(&mut cmd);
    #[cfg(windows)]
    let status = cmd.spawn().and_then(|mut child| {
        let status = child.wait();
        // Python had its own Ctrl-C and has cleaned up.
        crate::ending::exit_if_interrupted();
        status
    });
    #[cfg(not(any(unix, windows)))]
    let status = cmd.status();
    let status = status.map_err(failed)?;
    let mut shown = String::new();
    output.rewind().and_then(|()| output.read_to_string(&mut shown)).map_err(failed)?;
    Ok((status.code().and_then(|c| u8::try_from(c).ok()).unwrap_or(2), shown))
}

/// Re-run the invocation as `python3 xiryu-forge/delegate.py <raw_args>` (stdout/stderr inherited, exit code passed
/// through). `what` names the part of the CLI that is only implemented in xiryu-forge/delegate.py (e.g. "`xiryu
/// trace`" or "custom Python DSFL \"sql_migration\""); it appears in the exit-2 error when the
/// checkout or Python is missing. The native-vs-xiryu-forge/delegate.py coverage contract is the table in
/// README.md "Native `xiryu` vs `python3 xiryu-forge/delegate.py`", enforced by tests/test_cli_coverage.py.
pub fn delegate_to_python(raw_args: &[String], what: &str) -> ExitCode {
    let mut cmd = match python_command(raw_args, what) {
        Ok(cmd) => cmd,
        Err(e) => return CliErr::msg(e).print_and_exit(),
    };
    if crate::solver::is_interrupted() {
        return ExitCode::from(130);
    }

    match run_forwarding_signals(&mut cmd) {
        Ok(st) => {
            if let Some(code) = st.code() {
                // Unix codes are always 0..=255. A Windows code outside that range (e.g. a negative
                // NTSTATUS from a crash) cannot be passed through as u8; clamping could turn it into 0,
                // so report it as an error instead.
                match u8::try_from(code) {
                    Ok(c) => ExitCode::from(c),
                    Err(_) => {
                        eprintln!("[xiryu] ERROR: xiryu-forge/delegate.py exited with code {code}, outside 0..=255");
                        ExitCode::from(2)
                    }
                }
            } else {
                #[cfg(unix)]
                {
                    use std::os::unix::process::ExitStatusExt;
                    let sig = st.signal().unwrap_or(1);
                    ExitCode::from((128 + sig).clamp(0, 255) as u8)
                }
                #[cfg(not(unix))]
                {
                    ExitCode::from(2)
                }
            }
        }
        Err(e) => {
            eprintln!("[xiryu] ERROR: cannot launch Python fallback {}: {e}", cmd.get_program().to_string_lossy());
            ExitCode::from(2)
        }
    }
}

/// Extract and validate `x.frontend.origin` values from a declarative `.dsl` spec's `#:`
/// annotations, failing closed with [`CliErr`] on invalid annotations or origin/meta keys.
pub(crate) fn extract_dsl_frontend_origins(
    text: &str,
    schema: &xiryu_decl_ir::DeclarativeSchema,
    base_dir: Option<&Path>,
    source_name: Option<&str>,
) -> Result<Vec<String>, CliErr> {
    use crate::annotations::{read_dsl_annotations, DslAnnotationError};
    use crate::meta_origin_impl::DefaultMetaOriginPolicy;
    use crate::meta_origin_spec::MetaOriginPolicy;

    let anns = read_dsl_annotations(text, schema, base_dir, source_name).map_err(|e| match e {
        DslAnnotationError::Spec(se) => CliErr::spec(se.message),
        DslAnnotationError::Annotation(ae) => CliErr::msg(format!("ANNOTATION ERROR: {ae}")),
    })?;
    let meta = DefaultMetaOriginPolicy
        .extract_spec_origin(&anns)
        .map_err(|e| CliErr::msg(format!("ANNOTATION ERROR: {e}")))?;
    Ok(meta.frontend_origins)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn split_posix_and_windows_cmd() {
        assert_eq!(
            split_shlex_posix(r#"claude -p --model "sonnet 4""#).unwrap(),
            vec!["claude", "-p", "--model", "sonnet 4"]
        );
        assert!(split_shlex_posix("claude 'unclosed").is_err());
        // Each result is what Python's `shlex.split` returns.
        for (raw, want) in [
            (r#"x "a\$b" "a\`b" "a\"b" "a\\b""#, &["x", r"a\$b", r"a\`b", r#"a"b"#, r"a\b"][..]),
            ("x '' \"\" a''b", &["x", "", "", "ab"]),
            ("x a\\ b \"p\\\nq\" p\\\nq", &["x", "a b", "p\\\nq", "p\nq"]),
            ("x\u{a0}y\tz\r\nw", &["x\u{a0}y", "z", "w"]),
        ] {
            assert_eq!(split_shlex_posix(raw).unwrap(), want, "{raw}");
        }
        assert!(split_shlex_posix("x \\").is_err() && split_shlex_posix("x \"a\\").is_err());
        assert_eq!(
            split_windows_cmd(r#"C:\tools\llm.exe "arg with spaces" 'single'"#).unwrap(),
            vec![r"C:\tools\llm.exe", "arg with spaces", "single"]
        );
        assert!(split_windows_cmd(r#"llm "unclosed"#).is_err());
        // The quoting tests/archive_e2e.py `_win_quote` relies on (Issue #43): paths with spaces or `'`.
        assert_eq!(
            split_windows_cmd(r#"C:\Windows\system32\cmd.exe /c type "C:\Users\RUNNER~1\a b\O'Brien\llm.txt""#)
                .unwrap(),
            vec![r"C:\Windows\system32\cmd.exe", "/c", "type", r"C:\Users\RUNNER~1\a b\O'Brien\llm.txt"]
        );
    }
}
