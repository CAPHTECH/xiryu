//! Native `domain init` scaffolding and `domain list` discovery.

use std::fs;
use std::path::{Path, PathBuf};
use std::process::ExitCode;

use xiryu_decl_ir::templates::BUILTIN_TEMPLATES;

use super::tools::{
    delegate_to_python, domains_dir_if_present, find_python_exe, find_repo_root, CliErr,
};

pub fn valid_domain_name_lower(name: &str) -> bool {
    let b = name.as_bytes();
    if b.is_empty() || b.len() > 64 {
        return false;
    }
    if !b[0].is_ascii_lowercase() {
        return false;
    }
    b.iter().all(|c| c.is_ascii_lowercase() || c.is_ascii_digit() || *c == b'_')
}

pub fn valid_domain_ident(name: &str) -> bool {
    let b = name.as_bytes();
    if b.is_empty() {
        return false;
    }
    if !(b[0].is_ascii_alphabetic() || b[0] == b'_') {
        return false;
    }
    b.iter().all(|c| c.is_ascii_alphanumeric() || *c == b'_')
}

pub fn sanitize_ident_from_stem(stem: &str) -> String {
    let mut s = String::with_capacity(stem.len());
    for ch in stem.chars() {
        if ch.is_ascii_alphanumeric() || ch == '_' {
            s.push(ch);
        } else {
            s.push('_');
        }
    }
    if valid_domain_ident(&s) {
        s
    } else {
        format!("dom_{s}")
    }
}

pub fn render_starter_toml(template: &str, dom_name: &str) -> Result<String, CliErr> {
    let valid = ["db_migration", "protocol", "state_machine", "workflow"];
    if !valid.contains(&template) {
        return Err(CliErr::msg(format!(
            "unknown template {:?} (available: {})",
            template,
            valid.join(", ")
        )));
    }
    let body = match template {
        "workflow" => format!(
            r#"[domain]
name = "{dom_name}"
extends = "workflow"
description = "Starter workflow DSFL (customize roles, flags, counters, and properties)"

[properties.must_be_verified]
kind = "forbid"
params = [{{ name = "target", type = "state" }}, {{ name = "flag", type = "flag" }}]
expr = "state == {{target}} and not {{flag}}"

[[examples]]
name = "safe_flow"
expect = "VERIFIED"
spec = """
mode bmc
horizon 5
states draft, reviewed, done
initial draft
roles author, reviewer
flags approved

transition review: draft -> reviewed by reviewer set approved
transition finish: reviewed -> done by author when approved

must_be_verified done approved
"""

[[examples]]
name = "unsafe_skip"
expect = "VIOLATION"
spec = """
mode bmc
horizon 5
states draft, reviewed, done
initial draft
roles author, reviewer
flags approved

transition fast_finish: draft -> done by author

must_be_verified done approved
"""
"#
        ),
        "protocol" => format!(
            r#"[domain]
name = "{dom_name}"
extends = "protocol"
description = "Starter protocol DSFL supporting induction and complete fair LTL"

[features]
stutter = true

[[examples]]
name = "ping_pong_safe"
expect = "VERIFIED"
spec = """
mode induction
steps 1
var req
var ack
init not req and not ack
action request: not req and not ack => next.req
action respond: req and not ack => next.ack
action clear: req and ack => not next.req and not next.ack
invariant not (not req and ack)
"""

[[examples]]
name = "ping_pong_deadlock"
expect = "VIOLATION"
auto_steps = 5
spec = """
mode ltl_complete
steps 1
var req
var ack
init req and not ack
action clear: req and ack => not next.req and not next.ack
weak_fair clear
leads_to req -> ack
"""
"#
        ),
        "db_migration" => format!(
            r#"[domain]
name = "{dom_name}"
extends = "db_migration"
description = "Starter zero-downtime database migration DSFL (Expand-Contract & rolling pod cutover)"

[[examples]]
name = "expand_contract_safe"
expect = "VERIFIED"
spec = """
mode bmc
steps 4
pool pods 1 {{
  healthy: bool = true
  mode: enum(v1_legacy, v2_new) = v1_legacy
}}
var new_col_present
var old_col_present
init not new_col_present and old_col_present
action expand_col: when not new_col_present set new_col_present
action cutover_pod(p in pods): p.healthy and p.mode == v1_legacy and new_col_present => next(p.mode) == v2_new
action drop_old_col: when old_col_present and new_col_present and all_pods_cutover(pods) clear old_col_present
no_broken_client_io not old_col_present and exists(p in pods: p.healthy and p.mode == v1_legacy)
"""

[[examples]]
name = "premature_drop_unsafe"
expect = "VIOLATION"
spec = """
mode bmc
steps 2
pool pods 1 {{
  healthy: bool = true
  mode: enum(v1_legacy, v2_new) = v1_legacy
}}
var old_col_present
init old_col_present
action premature_drop: when old_col_present clear old_col_present
no_broken_client_io not old_col_present and exists(p in pods: p.healthy and p.mode == v1_legacy)
"""
"#
        ),
        _ => format!(
            r#"[domain]
name = "{dom_name}"
extends = "state_machine"
description = "Starter finite-state machine DSFL"

[[examples]]
name = "reach_safe"
expect = "VERIFIED"
spec = """
mode induction
steps 1
states idle, active, done
initial idle
flags locked
transition start: idle -> active set locked
transition finish: active -> done
invariant (state != done) or locked
"""

[[examples]]
name = "unlock_violation"
expect = "VIOLATION"
spec = """
mode bmc
steps 3
states idle, active, done
initial idle
flags locked
transition jump: idle -> done
invariant (state != done) or locked
"""
"#
        ),
    };
    Ok(body)
}

pub fn run_domain_init(
    out_path: &Path,
    template: &str,
    name: Option<&str>,
    force: bool,
) -> Result<i32, CliErr> {
    let stem = out_path
        .file_stem()
        .map(|s| s.to_string_lossy().into_owned())
        .unwrap_or_default();
    let dom_name = match name {
        Some(n) => n.to_string(),
        None => sanitize_ident_from_stem(&stem),
    };
    if out_path.exists() && !force {
        return Err(CliErr::msg(format!(
            "{} already exists (use --force to overwrite)",
            out_path.display()
        )));
    }
    let content = render_starter_toml(template, &dom_name)?;
    if let Some(parent) = out_path.parent() {
        if !parent.as_os_str().is_empty() {
            fs::create_dir_all(parent).map_err(|e| {
                CliErr::msg(format!("cannot create {}: {e}", parent.display()))
            })?;
        }
    }
    fs::write(out_path, content.as_bytes())
        .map_err(|e| CliErr::msg(format!("cannot write {}: {e}", out_path.display())))?;
    println!("[domain-init] Wrote starter declarative DSFL to {}", out_path.display());
    println!("[domain-init] Next: python3 xiryu.py domain check {}", out_path.display());
    Ok(0)
}

pub fn run_domain_list(raw_args: &[String]) -> ExitCode {
    // `domain list` takes no arguments. Parse them before anything else, as argparse does in xiryu.py,
    // whether or not a checkout is found (Issue #39: without one, the native binary used to ignore
    // `--help` and list): an exact `-h` / `--help` before the first `--` prints the usage (exit 0) even
    // after a stray argument, since argparse acts on it before it reports the leftovers; otherwise any
    // argument, `--` included (no positional consumes it), is `unrecognized arguments` (exit 2).
    let rest = raw_args.get(2..).unwrap_or(&[]);
    if rest
        .iter()
        .take_while(|a| a.as_str() != "--")
        .any(|a| a == "-h" || a == "--help")
    {
        println!("usage: xiryu domain list [-h]");
        return ExitCode::SUCCESS;
    }
    if !rest.is_empty() {
        return CliErr::msg(format!("unrecognized arguments: {}", rest.join(" "))).print_and_exit();
    }
    if let Some(dom_dir) = domains_dir_if_present() {
        let mut has_custom_py = false;
        if let Ok(rd) = fs::read_dir(&dom_dir) {
            for ent in rd.flatten() {
                let p = ent.path();
                if p.is_dir() {
                    let fname = ent.file_name().to_string_lossy().into_owned();
                    if !fname.starts_with('.') && fname != "__pycache__" && !p.join("domain.toml").is_file() {
                        has_custom_py = true;
                        break;
                    }
                }
            }
        }
        if has_custom_py && find_repo_root().is_some() && find_python_exe().is_some() {
            return delegate_to_python(raw_args, "`xiryu domain list` with custom Python DSFLs");
        }
    }

    let mut rows: Vec<(String, String, String)> = Vec::new();
    if let Some(dom_dir) = domains_dir_if_present() {
        if let Ok(rd) = fs::read_dir(&dom_dir) {
            let mut dirs: Vec<PathBuf> = rd.flatten().map(|e| e.path()).collect();
            dirs.sort();
            for p in dirs {
                if !p.is_dir() {
                    continue;
                }
                let Some(dname) = p.file_name().map(|s| s.to_string_lossy().into_owned()) else {
                    continue;
                };
                if dname.starts_with('.') || dname == "__pycache__" {
                    continue;
                }
                let toml_p = p.join("domain.toml");
                if toml_p.is_file() {
                    match super::tools::declarative_schema_mode(&toml_p) {
                        Ok(mode) => rows.push((
                            dname,
                            "READY".to_string(),
                            format!("declarative DSFL (domain.toml; default_mode={mode})"),
                        )),
                        Err(e) => rows.push((
                            dname,
                            "INVALID".to_string(),
                            format!("invalid declarative schema: {e}"),
                        )),
                    }
                } else {
                    rows.push((
                        dname,
                        "PYTHON".to_string(),
                        "custom Python DSFL (requires python3)".to_string(),
                    ));
                }
            }
        }
    }

    let mut tmpls: Vec<&str> = BUILTIN_TEMPLATES.iter().map(|(n, _)| *n).collect();
    tmpls.sort();

    if rows.is_empty() && tmpls.is_empty() {
        println!("(no domains found)");
    } else {
        for (dname, st, reason) in rows {
            println!("{dname}: {st} ({reason})");
        }
        for tname in tmpls {
            println!("{tname}: READY (built-in declarative template: {tname}.toml)");
        }
    }
    ExitCode::SUCCESS
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn renders_all_four_starter_templates() {
        for tmpl in ["workflow", "state_machine", "protocol", "db_migration"] {
            let txt = render_starter_toml(tmpl, "demo").unwrap();
            assert!(txt.contains("name = \"demo\""));
            assert!(txt.contains(&format!("extends = \"{tmpl}\"")));
            assert!(txt.contains("[[examples]]"));
        }
        assert!(render_starter_toml("unknown", "demo").is_err());
    }

    #[test]
    fn validates_domain_names_and_sanitizes_stems() {
        assert!(valid_domain_name_lower("my_dom1"));
        assert!(!valid_domain_name_lower("MyDom"));
        assert!(!valid_domain_name_lower("1dom"));
        assert!(!valid_domain_name_lower(""));
        assert_eq!(sanitize_ident_from_stem("123-flow"), "dom_123_flow");
        assert_eq!(sanitize_ident_from_stem("good_flow"), "good_flow");
    }
}
