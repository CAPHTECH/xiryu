//! SARIF 2.1.0 writer for `xiryu contract check`.
use std::fs;
use std::path::{Path, PathBuf};

use crate::cli::tools::VERSION;
use crate::json::Json;
use crate::py_text::py_strerror;
use crate::sha256::sha256_hex;

use super::ContractRun;

macro_rules! obj {
    ($($key:literal : $value:expr),* $(,)?) => {
        Json::Object(vec![$(($key.into(), $value)),*])
    };
}

fn s(value: impl AsRef<str>) -> Json {
    Json::Str(value.as_ref().to_owned())
}

fn uri(path: &Path) -> String {
    let mut text = path.to_string_lossy().into_owned();
    if cfg!(windows) {
        text = text.replace('\\', "/");
    }
    let mut out = String::new();
    if path.is_absolute() {
        out.push_str("file:");
        if !cfg!(windows) || !text.starts_with("//") {
            out.push_str("//");
            if cfg!(windows) {
                out.push('/');
            }
        }
    }
    for (i, c) in text.bytes().enumerate() {
        if c.is_ascii_alphanumeric()
            || b"/-._~".contains(&c)
            || (cfg!(windows) && i == 1 && c == b':')
        {
            out.push(c as char);
        } else {
            out += &format!("%{c:02X}");
        }
    }
    out
}

fn pretty(v: &Json, level: usize) -> String {
    let (left, right, items) = match v {
        Json::Array(a) if !a.is_empty() => (
            "[",
            "]",
            a.iter().map(|x| pretty(x, level + 1)).collect::<Vec<_>>(),
        ),
        Json::Object(fields) if !fields.is_empty() => (
            "{",
            "}",
            fields
                .iter()
                .map(|(k, v)| format!("{}: {}", s(k).to_json_string(), pretty(v, level + 1)))
                .collect(),
        ),
        _ => return v.to_json_string(),
    };
    let space = "  ".repeat(level);
    format!(
        "{left}\n{space}  {}\n{space}{right}",
        items.join(&format!(",\n{space}  "))
    )
}

fn ensure_rule(rules: &mut Vec<Json>, id: &str, desc: &str) -> usize {
    if let Some(i) = rules
        .iter()
        .position(|r| r.get("id").and_then(Json::as_str) == Some(id))
    {
        return i;
    }
    rules.push(obj! {
        "id": s(id),
        "name": s(id),
        "shortDescription": obj! {"text": s(desc)},
        "defaultConfiguration": obj! {"level": s("error")},
    });
    rules.len() - 1
}

fn rule_meta(check_kind: &str) -> (&'static str, &'static str) {
    match check_kind {
        "check" => ("xiryu-contract/check", "Specification health check failed"),
        "capability" => (
            "xiryu-contract/capability",
            "Required capability or must_enable condition failed",
        ),
        "structure" => ("xiryu-contract/structure", "Model structure audit failed"),
        "diff" => (
            "xiryu-contract/diff",
            "Contract behavioral drift detected against base ref",
        ),
        "judgment" => (
            "xiryu-contract/judgment",
            "Saved human judgment failed, undecided, or tampered",
        ),
        "trace_check" => (
            "xiryu-contract/trace-check",
            "Runtime trace check failed or drifted",
        ),
        "meta" => (
            "xiryu-contract/meta",
            "Model mutation audit failed (surviving mutant, hollow spec, or strict warning)",
        ),
        "conformance" => (
            "xiryu-contract/conformance",
            "Implementation conformance check failed or drifted",
        ),
        "extracted_source" => (
            "xiryu-contract/extracted-source",
            "Committed extracted spec drifted from deterministic source extraction",
        ),
        _ => ("xiryu-contract/check", "Contract check failed"),
    }
}

pub(super) fn write_sarif(path: &Path, manifest: &str, runs: &[ContractRun], code: u8) -> Result<(), String> {
    let mut rules = Vec::new();
    let mut results = Vec::new();
    for cr in runs {
        for ck in &cr.checks {
            if ck.exit_code == 0 {
                continue;
            }
            let (id, desc) = rule_meta(&ck.kind);
            let idx = ensure_rule(&mut rules, id, desc);
            let level = if ck.exit_code == 3 { "warning" } else { "error" };
            let mut msg = format!("[{}/{}] {}: {}", cr.name, ck.kind, ck.status, ck.detail);
            if !ck.code_refs.is_empty() {
                msg += &format!(" (code_refs: {})", ck.code_refs.join(", "));
            }
            let spec_path = Path::new(&cr.spec);
            let artifact = if spec_path.is_absolute() {
                obj! {"uri": s(uri(spec_path))}
            } else {
                obj! {"uri": s(uri(spec_path)), "uriBaseId": s("%SRCROOT%")}
            };
            let fingerprint = sha256_hex(format!("{id}|{}|{}|{}", cr.name, ck.kind, ck.status).as_bytes());
            results.push(obj! {
                "ruleId": s(id),
                "ruleIndex": Json::Int(idx as i64),
                "level": s(level),
                "message": obj! {"text": s(msg)},
                "locations": Json::Array(vec![obj! {
                    "physicalLocation": obj! {
                        "artifactLocation": artifact,
                        "region": obj! {"startLine": Json::Int(1)},
                    },
                }]),
                "partialFingerprints": obj! {"xiryuContract/v1": s(fingerprint)},
                "properties": obj! {
                    "xiryuContract": s(&cr.name),
                    "xiryuCheck": s(&ck.kind),
                    "xiryuStatus": s(&ck.status),
                    "xiryuExitCode": Json::Int(ck.exit_code as i64),
                    "xiryuAssurance": ck.assurance.as_deref().map_or(Json::Null, s),
                    "xiryuScope": s(&ck.scope),
                    "xiryuUnmodeled": s(&ck.unmodeled),
                    "codeRefs": Json::Array(ck.code_refs.iter().map(s).collect()),
                },
            });
        }
    }

    let cwd = std::env::current_dir().map_err(|e| e.to_string())?;
    let doc = obj! {
        "$schema": s("https://json.schemastore.org/sarif-2.1.0.json"),
        "version": s("2.1.0"),
        "runs": Json::Array(vec![obj! {
            "tool": obj! {
                "driver": obj! {
                    "name": s("xiryu-contract"),
                    "version": s(VERSION),
                    "informationUri": s("https://github.com/CAPHTECH/xiryu"),
                    "rules": Json::Array(rules),
                },
            },
            "originalUriBaseIds": obj! {"%SRCROOT%": obj! {"uri": s(uri(&cwd) + "/")}},
            "results": Json::Array(results),
            "invocations": Json::Array(vec![obj! {
                "executionSuccessful": Json::Bool(code <= 1),
                "exitCode": Json::Int(code as i64),
            }]),
            "properties": obj! {
                "xiryuManifest": s(manifest),
            },
        }]),
    };

    let tmp = PathBuf::from(format!("{}.tmp", path.display()));
    let err = |e: std::io::Error| format!("cannot write {}: {}", path.display(), py_strerror(&e));
    if let Some(dir) = path.parent().filter(|p| !p.as_os_str().is_empty()) {
        fs::create_dir_all(dir).map_err(err)?;
    }
    fs::write(&tmp, pretty(&doc, 0) + "\n")
        .and_then(|()| fs::rename(&tmp, path))
        .map_err(err)
}
