//! Native `forge` and `domain new` LLM-assisted spec/DSFL synthesis.

use std::collections::{BTreeMap, BTreeSet};
use std::fs;
use std::path::{Path, PathBuf};

use crate::decl::{handle_decl_gate, make_cli_solver_config};
use crate::json::Json;
use crate::py_text::py_repr;
use crate::solver::{SolverConfig, verify_kernel_protocol};
use crate::verify::verify_spec;
use crate::xry_parser::parse_xry_spec;

use super::domain_init::valid_domain_name_lower;
use super::tools::{
    domains_dir_if_present, find_cadical, find_kernel, print_check_result, run_llm, split_llm_cmd,
    templates_dir_if_present, CliErr, DEFAULT_FRESH_COUNT, DEFAULT_GATE_COUNT, DEFAULT_GATE_SEED,
    MIN_FRESH_COUNT, MIN_GATE_COUNT,
};

const FORGE_SYSTEM_PROMPT: &str = include_str!("../../../xiryu-forge/prompts/forge_system.md");
const DOMAIN_DECLARATIVE_PROMPT: &str =
    include_str!("../../../xiryu-forge/prompts/domain_declarative_system.md");
const DOMAIN_FORGE_PROMPT: &str =
    include_str!("../../../xiryu-forge/prompts/domain_forge_system.md");
const DOMAIN_REFERENCE_PROMPT: &str =
    include_str!("../../../xiryu-forge/prompts/domain_reference_system.md");

const TRANSLATOR_BUNDLE_FILES: &[&str] = &[
    "spec.md",
    "domain.json",
    "translator.py",
    "generator.py",
    "faults.py",
];

fn read_utf8_input(path: &Path) -> Result<String, CliErr> {
    let bytes = fs::read(path)
        .map_err(|e| CliErr::msg(format!("cannot read {}: {e}", path.display())))?;
    String::from_utf8(bytes)
        .map_err(|_| CliErr::msg(format!("{} is not valid UTF-8", path.display())))
}

pub fn run_forge(req_path: &Path, out_xry_path: &Path, llm_cmd_raw: &str) -> Result<i32, CliErr> {
    let llm_cmd = split_llm_cmd(llm_cmd_raw).map_err(|e| {
        CliErr::msg(format!(
            "--llm-cmd cannot be split into a command line ({e}): {}",
            py_repr(llm_cmd_raw)
        ))
    })?;
    if llm_cmd.is_empty() {
        return Err(CliErr::msg(
            "--llm-cmd is empty; give the LLM command line (default: 'claude -p')",
        ));
    }

    let req_text = read_utf8_input(req_path)?;
    let full_prompt = format!("{FORGE_SYSTEM_PROMPT}\n\n---\n# Requirements\n\n{req_text}\n");

    println!("[forge] Generating .xry via: {}", llm_cmd.join(" "));
    let stdout = run_llm(&llm_cmd, &full_prompt)?;

    let mut kept = Vec::new();
    for line in stdout.trim().lines() {
        if !line.trim().starts_with("```") {
            kept.push(line);
        }
    }
    let generated = format!("{}\n", kept.join("\n"));

    if let Some(parent) = out_xry_path.parent() {
        if !parent.as_os_str().is_empty() {
            fs::create_dir_all(parent).map_err(|e| {
                CliErr::msg(format!("cannot write {}: {e}", out_xry_path.display()))
            })?;
        }
    }
    fs::write(out_xry_path, generated.as_bytes()).map_err(|e| {
        CliErr::msg(format!("cannot write {}: {e}", out_xry_path.display()))
    })?;
    println!("[forge] Wrote: {}", out_xry_path.display());

    let spec = match parse_xry_spec(&generated) {
        Ok(s) => s,
        Err(e) => {
            println!("[forge] Generated .xry is invalid: {e}");
            return Ok(2);
        }
    };

    let cadical = find_cadical()?;
    let kernel = find_kernel("XIRYU_KERNEL", "xiryu-kernel")?;
    if let Err(e) = verify_kernel_protocol(&kernel) {
        return Err(CliErr::msg(e.message()));
    }
    let cfg = SolverConfig {
        cadical,
        kernel,
        threads: 1,
        skip_protocol_check: true,
        cancel: None,
        parent_cancel: None,
    };
    let res = verify_spec(&cfg, &spec).map_err(|e| CliErr::msg(e.message()))?;
    Ok(print_check_result(&spec, &res))
}

pub fn extract_toml_output(stdout: &str) -> String {
    let text = if let Some((_rel, body)) = find_first_file_block(stdout) {
        body
    } else {
        stdout.to_string()
    };
    strip_outer_fences(&text)
}

fn find_first_file_block(stdout: &str) -> Option<(String, String)> {
    let mut in_block = false;
    let mut rel = String::new();
    let mut lines = Vec::new();
    for line in stdout.lines() {
        if !in_block {
            if let Some(r) = parse_file_start(line) {
                in_block = true;
                rel = r.to_string();
                continue;
            }
        } else if is_file_end(line) {
            return Some((rel, lines.join("\n")));
        } else {
            lines.push(line);
        }
    }
    None
}

fn parse_file_start(line: &str) -> Option<&str> {
    let t = line.trim();
    let rest = t.strip_prefix("=== FILE:")?;
    let rest = rest.strip_suffix("===")?;
    Some(rest.trim())
}

fn is_file_end(line: &str) -> bool {
    let t = line.trim();
    let Some(rest) = t.strip_prefix("===") else {
        return false;
    };
    let Some(mid) = rest.strip_suffix("===") else {
        return false;
    };
    mid.trim() == "END"
}

fn strip_outer_fences(content: &str) -> String {
    let mut lines: Vec<&str> = content.lines().collect();
    if lines.len() >= 2
        && lines[0].trim().starts_with("```")
        && lines[lines.len() - 1].trim() == "```"
    {
        lines = lines[1..lines.len() - 1].to_vec();
    }
    let text = lines.join("\n");
    if !text.is_empty() && !text.ends_with('\n') {
        format!("{text}\n")
    } else {
        text
    }
}

pub fn run_domain_new_declarative(
    name: &str,
    req_path: &Path,
    llm_cmd_raw: &str,
    out_path: Option<&Path>,
    force: bool,
) -> Result<i32, CliErr> {
    if !valid_domain_name_lower(name) {
        return Err(CliErr::msg(format!(
            "domain name {} must match ^[a-z][a-z0-9_]{{0,63}}$",
            py_repr(name)
        )));
    }
    let dest: PathBuf = match out_path {
        Some(p) => p.to_path_buf(),
        None => {
            let ddir = domains_dir_if_present()
                .or_else(|| std::env::current_dir().ok().map(|c| c.join("domains")))
                .ok_or_else(|| CliErr::msg("cannot determine domains directory"))?;
            ddir.join(name).join("domain.toml")
        }
    };
    if dest.exists() && !force {
        return Err(CliErr::msg(format!(
            "{} already exists (use --force to overwrite)",
            dest.display()
        )));
    }
    let llm_cmd = split_llm_cmd(llm_cmd_raw).map_err(|e| {
        CliErr::msg(format!("--llm-cmd cannot be split ({e}): {}", py_repr(llm_cmd_raw)))
    })?;
    if llm_cmd.is_empty() {
        return Err(CliErr::msg("--llm-cmd is empty"));
    }

    let req_text = read_utf8_input(req_path)?;
    let prompt = format!(
        "{DOMAIN_DECLARATIVE_PROMPT}\n\n---\n# Target Domain Name: {name}\n\n# Domain Requirements\n\n{req_text}\n"
    );
    println!(
        "[domain-forge] Generating declarative DSFL '{name}' via: {}",
        llm_cmd.join(" ")
    );
    let raw_out = run_llm(&llm_cmd, &prompt)?;
    let toml_text = extract_toml_output(&raw_out);
    if toml_text.trim().is_empty() {
        return Err(CliErr::msg("LLM returned empty declarative TOML output"));
    }

    if let Some(parent) = dest.parent() {
        if !parent.as_os_str().is_empty() {
            fs::create_dir_all(parent).map_err(|e| {
                CliErr::msg(format!("cannot create {}: {e}", parent.display()))
            })?;
        }
    }
    fs::write(&dest, toml_text.as_bytes())
        .map_err(|e| CliErr::msg(format!("cannot write {}: {e}", dest.display())))?;
    println!(
        "[domain-forge] Wrote {} (pure TOML, no Python generated)",
        dest.display()
    );

    let cad = find_cadical()?;
    let ker = find_kernel("XIRYU_KERNEL", "xiryu-kernel")?;
    let cfg = make_cli_solver_config(Some(cad), Some(ker), 4).map_err(CliErr::msg)?;
    let mut payload_vec = vec![(
        "schema_source".to_string(),
        Json::Str(dest.to_string_lossy().into_owned()),
    )];
    if let Some(tdir) = templates_dir_if_present() {
        payload_vec.push((
            "templates_dir".to_string(),
            Json::Str(tdir.to_string_lossy().into_owned()),
        ));
    }
    let payload = Json::Object(payload_vec);
    let (ok, resp) = handle_decl_gate(&cfg, &payload);
    if !ok {
        let msg = resp
            .get("message")
            .and_then(Json::as_str)
            .unwrap_or("declarative gate error");
        return Err(CliErr::msg(msg));
    }
    if let Some(logs) = resp.get("logs").and_then(Json::as_array) {
        for item in logs {
            if let Some(line) = item.as_str() {
                println!("{line}");
            }
        }
    }
    // Issue #75: the gate reports the `[domain] name` the LLM wrote; say so when it is not the CLI NAME
    // (mirrors `declarative_gate._warn_generated_name`).
    if let Some(generated) = resp
        .get("report")
        .and_then(|r| r.get("domain"))
        .and_then(Json::as_str)
        .filter(|g| *g != name)
    {
        println!(
            "[domain-forge] WARNING: the generated TOML declares domain name {}, not the requested {}; the gate above checked it under that name (fix `[domain] name` in {} or regenerate)",
            crate::config_extract::py_repr(generated),
            crate::config_extract::py_repr(name),
            dest.display()
        );
    }
    Ok(if resp.get("passed").and_then(Json::as_bool) == Some(true) {
        0
    } else {
        1
    })
}

pub fn sanitize_bundle_relpath(raw_path: &str) -> Result<String, CliErr> {
    let trimmed = raw_path.trim();
    if trimmed.is_empty() || trimmed.starts_with('/') || trimmed.contains('\\') {
        return Err(CliErr::msg(format!(
            "invalid file path in LLM bundle: {}",
            py_repr(raw_path)
        )));
    }
    let parts: Vec<&str> = trimmed.split('/').filter(|p| !p.is_empty()).collect();
    if parts.is_empty()
        || parts
            .iter()
            .any(|p| matches!(*p, "." | ".." | "__pycache__"))
    {
        return Err(CliErr::msg(format!(
            "unsafe file path in LLM bundle: {}",
            py_repr(raw_path)
        )));
    }
    let norm = parts.join("/");
    if norm == ".gate.json" {
        return Err(CliErr::msg("LLM bundle cannot supply '.gate.json'"));
    }
    let allowed_top = [
        "spec.md",
        "domain.json",
        "translator.py",
        "reference.py",
        "generator.py",
        "faults.py",
    ];
    if !allowed_top.contains(&norm.as_str()) && parts[0] != "examples" {
        return Err(CliErr::msg(format!(
            "unexpected file {} in LLM bundle (allowed: ['domain.json', 'faults.py', 'generator.py', 'reference.py', 'spec.md', 'translator.py'] and examples/*)",
            py_repr(&norm)
        )));
    }
    Ok(norm)
}

pub fn parse_domain_bundle(
    stdout: &str,
    required: &[&str],
    forbidden: &[&str],
    need_example: bool,
) -> Result<BTreeMap<String, String>, CliErr> {
    let mut files: BTreeMap<String, String> = BTreeMap::new();
    let mut cur_path: Option<String> = None;
    let mut cur_lines: Vec<&str> = Vec::new();

    for line in stdout.lines() {
        if let Some(raw) = parse_file_start(line) {
            if let Some(prev) = cur_path.take() {
                files.insert(prev, strip_outer_fences(&cur_lines.join("\n")));
            }
            let rel = sanitize_bundle_relpath(raw)?;
            if forbidden.contains(&rel.as_str()) {
                return Err(CliErr::msg(format!(
                    "LLM bundle must not include {} (it is generated by a separate invocation)",
                    py_repr(&rel)
                )));
            }
            if files.contains_key(&rel) {
                return Err(CliErr::msg(format!(
                    "duplicate file in LLM bundle: {}",
                    py_repr(&rel)
                )));
            }
            cur_path = Some(rel);
            cur_lines.clear();
            continue;
        }
        if is_file_end(line) {
            if let Some(prev) = cur_path.take() {
                files.insert(prev, strip_outer_fences(&cur_lines.join("\n")));
                cur_lines.clear();
            }
            continue;
        }
        if cur_path.is_some() {
            cur_lines.push(line);
        }
    }
    if let Some(prev) = cur_path.take() {
        files.insert(prev, strip_outer_fences(&cur_lines.join("\n")));
    }
    if files.is_empty() {
        return Err(CliErr::msg(
            "LLM output contained no '=== FILE: <path> ===' sections",
        ));
    }
    let missing: Vec<&str> = required
        .iter()
        .copied()
        .filter(|r| !files.contains_key(*r))
        .collect();
    if !missing.is_empty() {
        return Err(CliErr::msg(format!(
            "LLM bundle missing required file(s): {}",
            missing.join(", ")
        )));
    }
    let has_example = files
        .keys()
        .any(|k| k.starts_with("examples/") && k != "examples/manifest.json");
    if need_example && !has_example {
        return Err(CliErr::msg(
            "LLM bundle must include at least one example file under examples/",
        ));
    }
    Ok(files)
}

fn valid_python_domain_name(name: &str) -> bool {
    let b = name.as_bytes();
    if b.is_empty() || b.len() > 64 || !b[0].is_ascii_lowercase() {
        return false;
    }
    b.iter()
        .all(|c| c.is_ascii_lowercase() || c.is_ascii_digit() || *c == b'_' || *c == b'-')
}

pub fn synthesize_python_domain_bundle(
    name: &str,
    req_path: &Path,
    llm_cmd_raw: &str,
    count: i64,
    _seed: i64,
    _fresh_seed: Option<i64>,
    fresh_count: Option<i64>,
    force: bool,
) -> Result<(), CliErr> {
    if !valid_python_domain_name(name) {
        return Err(CliErr::msg(format!(
            "invalid domain name {}: must match ^[a-z][a-z0-9_-]{{0,63}}$",
            py_repr(name)
        )));
    }
    if count < MIN_GATE_COUNT {
        return Err(CliErr::msg(format!(
            "gate --count ({count}) must be >= {MIN_GATE_COUNT}"
        )));
    }
    if let Some(fc) = fresh_count {
        if fc < MIN_FRESH_COUNT {
            return Err(CliErr::msg(format!(
                "gate --fresh-count ({fc}) must be >= {MIN_FRESH_COUNT}"
            )));
        }
    }
    let llm_cmd = split_llm_cmd(llm_cmd_raw).map_err(|e| {
        CliErr::msg(format!(
            "--llm-cmd cannot be split into a command line ({e}): {}",
            py_repr(llm_cmd_raw)
        ))
    })?;
    if llm_cmd.is_empty() {
        return Err(CliErr::msg(
            "--llm-cmd is empty; give the LLM command line (default: 'claude -p')",
        ));
    }
    let dom_dir = domains_dir_if_present()
        .or_else(|| std::env::current_dir().ok().map(|c| c.join("domains")))
        .ok_or_else(|| CliErr::msg("cannot determine domains directory"))?
        .join(name);
    if dom_dir.exists() && !force {
        return Err(CliErr::msg(format!(
            "domain '{name}' already exists at {} (use --force to overwrite)",
            dom_dir.display()
        )));
    }

    let req_text = read_utf8_input(req_path)?;
    let trans_prompt = format!(
        "{DOMAIN_FORGE_PROMPT}\n\n---\n# Target Domain Name: {name}\n\n# Domain Requirements\n\n{req_text}\n"
    );
    println!(
        "[domain-forge] Generating domain '{name}' (translator bundle) via: {}",
        llm_cmd.join(" ")
    );
    let mut files = parse_domain_bundle(
        &run_llm(&llm_cmd, &trans_prompt)?,
        TRANSLATOR_BUNDLE_FILES,
        &["reference.py"],
        true,
    )?;

    let spec_md = files.get("spec.md").cloned().unwrap_or_default();
    let ref_prompt = format!(
        "{DOMAIN_REFERENCE_PROMPT}\n\n---\n# Target Domain Name: {name}\n\n# Domain Requirements\n\n{req_text}\n\n# spec.md (the language definition you must implement)\n\n{spec_md}\n"
    );
    println!(
        "[domain-forge] Generating independent reference.py (separate invocation; prompt has spec.md + requirements only, no translator.py) via: {}",
        llm_cmd.join(" ")
    );
    let ref_files = parse_domain_bundle(
        &run_llm(&llm_cmd, &ref_prompt)?,
        &["reference.py"],
        &[],
        false,
    )?;
    let extra: Vec<&str> = ref_files
        .keys()
        .map(String::as_str)
        .filter(|k| *k != "reference.py")
        .collect();
    if !extra.is_empty() {
        return Err(CliErr::msg(format!(
            "reference LLM bundle may only contain reference.py (got also: {})",
            extra.join(", ")
        )));
    }
    if let Some(rf) = ref_files.get("reference.py") {
        files.insert("reference.py".to_string(), rf.clone());
    }

    if dom_dir.exists() && force {
        let _ = fs::remove_dir_all(&dom_dir);
    }
    fs::create_dir_all(&dom_dir)
        .map_err(|e| CliErr::msg(format!("cannot create {}: {e}", dom_dir.display())))?;
    for (rel, content) in &files {
        let dest = dom_dir.join(rel);
        if let Some(parent) = dest.parent() {
            fs::create_dir_all(parent).map_err(|e| {
                CliErr::msg(format!("cannot create {}: {e}", parent.display()))
            })?;
        }
        fs::write(&dest, content.as_bytes())
            .map_err(|e| CliErr::msg(format!("cannot write {}: {e}", dest.display())))?;
    }
    println!(
        "[domain-forge] Wrote {} files to {}",
        files.len(),
        dom_dir.display()
    );
    println!(
        "[domain-forge] WARNING: Immediately running the acceptance gate, which executes AI-generated Python (translator.py, reference.py, generator.py, faults.py) locally without sandboxing."
    );
    let _ = (DEFAULT_GATE_COUNT, DEFAULT_FRESH_COUNT, DEFAULT_GATE_SEED);
    let _keep: BTreeSet<&str> = BTreeSet::new();
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn bundle_parser_rejects_traversal_and_forbidden_reference() {
        assert!(sanitize_bundle_relpath("../escape.py").is_err());
        assert!(sanitize_bundle_relpath(".gate.json").is_err());
        assert!(sanitize_bundle_relpath("evil.py").is_err());
        assert_eq!(sanitize_bundle_relpath("examples/ex1.dsl").unwrap(), "examples/ex1.dsl");

        let bad_bundle = "\
=== FILE: spec.md ===\nhi\n=== END ===\n\
=== FILE: domain.json ===\n{}\n=== END ===\n\
=== FILE: translator.py ===\n\n=== END ===\n\
=== FILE: reference.py ===\n\n=== END ===\n\
=== FILE: generator.py ===\n\n=== END ===\n\
=== FILE: faults.py ===\n\n=== END ===\n\
=== FILE: examples/a.dsl ===\n\n=== END ===\n";
        assert!(
            parse_domain_bundle(bad_bundle, TRANSLATOR_BUNDLE_FILES, &["reference.py"], true)
                .is_err()
        );
    }

    #[test]
    fn extract_toml_strips_markdown_fences_and_file_wrapper() {
        let raw = "=== FILE: domain.toml ===\n```toml\n[domain]\nname = \"x\"\n```\n=== END ===";
        assert_eq!(extract_toml_output(raw), "[domain]\nname = \"x\"\n");
    }
}
