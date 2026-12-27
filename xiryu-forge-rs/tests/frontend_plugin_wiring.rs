//! End-to-end stdio integration tests for `xiryu-frontend/v1` plugin wiring (Issue #426 Phase C).

use std::fs;
use std::path::{Path, PathBuf};
use std::process::Command;

use xiryu_forge_rs::json::{parse_json, Json};

fn repo_root() -> PathBuf {
    Path::new(env!("CARGO_MANIFEST_DIR"))
        .parent()
        .expect("repo root")
        .to_path_buf()
}

fn xiryu_bin() -> PathBuf {
    PathBuf::from(env!("CARGO_BIN_EXE_xiryu"))
}

fn python3() -> String {
    std::env::var("XIRYU_PYTHON").unwrap_or_else(|_| "python3".to_string())
}

fn cadical_env() -> Option<String> {
    if let Ok(p) = std::env::var("XIRYU_CADICAL") {
        if !p.is_empty() {
            return Some(p);
        }
    }
    let home_local = std::env::var("HOME")
        .ok()
        .map(|h| PathBuf::from(h).join(".local/bin/cadical"));
    home_local
        .filter(|p| p.is_file())
        .map(|p| p.to_string_lossy().into_owned())
}

fn kernel_env() -> Option<String> {
    if let Ok(p) = std::env::var("XIRYU_KERNEL") {
        if !p.is_empty() {
            return Some(p);
        }
    }
    let cand = repo_root().join("xiryu-kernel/target/release/xiryu-kernel");
    cand.is_file().then(|| cand.to_string_lossy().into_owned())
}

fn make_cmd(args: &[&str]) -> Command {
    let mut cmd = Command::new(xiryu_bin());
    cmd.args(args).current_dir(repo_root());
    if let Some(c) = cadical_env() {
        cmd.env("XIRYU_CADICAL", c);
    }
    if let Some(k) = kernel_env() {
        cmd.env("XIRYU_KERNEL", k);
    }
    cmd
}

struct TempDir {
    path: PathBuf,
}

impl TempDir {
    fn new(label: &str) -> Self {
        let nanos = std::time::SystemTime::now()
            .duration_since(std::time::UNIX_EPOCH)
            .unwrap()
            .as_nanos();
        let path = std::env::temp_dir().join(format!(
            "xiryu-plugin-wiring-{label}-{}-{nanos}",
            std::process::id()
        ));
        fs::create_dir_all(&path).unwrap();
        Self { path }
    }
}

impl Drop for TempDir {
    fn drop(&mut self) {
        let _ = fs::remove_dir_all(&self.path);
    }
}

#[test]
fn tier1_check_text_and_json_evidence_disclose_origin_and_warn() {
    let out = make_cmd(&[
        "check",
        "--frontend-plugin",
        "examples/plugins/tier1.toml",
        "examples/plugins/sample.kv",
    ])
    .output()
    .expect("run xiryu");
    let stdout = String::from_utf8_lossy(&out.stdout);
    let stderr = String::from_utf8_lossy(&out.stderr);
    assert_eq!(out.status.code(), Some(0), "stdout:\n{stdout}\nstderr:\n{stderr}");
    assert!(stdout.contains("[xiryu] Result: VERIFIED"), "stdout:\n{stdout}");
    assert!(
        stderr.contains("[xiryu] WARNING: unsandboxed external stdio plugin execution (tier1):"),
        "stderr:\n{stderr}"
    );
    assert!(stdout.contains("sample-kv-frontend/1.0"), "stdout:\n{stdout}");
    assert!(stdout.contains("external_frontend") || stdout.contains("unproved") || stdout.contains("NOT independently"), "stdout:\n{stdout}");

    let jout = make_cmd(&[
        "check",
        "--frontend-plugin",
        "examples/plugins/tier1.toml",
        "--json",
        "--evidence",
        "examples/plugins/sample.kv",
    ])
    .output()
    .expect("run xiryu json");
    let jstdout = String::from_utf8_lossy(&jout.stdout);
    let jstderr = String::from_utf8_lossy(&jout.stderr);
    assert_eq!(jout.status.code(), Some(0), "stdout:\n{jstdout}\nstderr:\n{jstderr}");
    let doc = parse_json(jstdout.trim()).expect("valid json");
    let res = doc
        .get("results")
        .and_then(Json::as_array)
        .and_then(|a| a.first())
        .expect("one result");
    assert_eq!(res.get("status").and_then(Json::as_str), Some("VERIFIED"));
    let ev = res.get("evidence").expect("evidence present");
    assert_eq!(
        ev.get("external_frontend")
            .and_then(|v| v.get("present"))
            .and_then(Json::as_bool),
        Some(true)
    );
    let fp = ev.get("frontend_plugin").expect("frontend_plugin present");
    assert_eq!(fp.get("protocol").and_then(Json::as_str), Some("xiryu-frontend/v1"));
    assert_eq!(fp.get("mode").and_then(Json::as_str), Some("tier1"));
    assert_eq!(fp.get("origin").and_then(Json::as_str), Some("sample-kv-frontend/1.0"));
    assert_eq!(fp.get("sandboxed").and_then(Json::as_bool), Some(false));
    assert!(ev.get("native_domain").is_none());
}

#[test]
fn tier1_meta_diff_structure_capability_ambiguity_refine_work() {
    let tmp = TempDir::new("tier1-cmds");
    let meta_json = tmp.path.join("meta.json");
    let meta = make_cmd(&[
        "meta",
        "--frontend-plugin",
        "examples/plugins/tier1.toml",
        "--json-out",
        meta_json.to_str().unwrap(),
        "examples/plugins/sample.kv",
    ])
    .output()
    .unwrap();
    let m_out = String::from_utf8_lossy(&meta.stdout);
    let m_err = String::from_utf8_lossy(&meta.stderr);
    assert!(
        matches!(meta.status.code(), Some(0 | 1)),
        "meta exit {:?}\nstdout:\n{m_out}\nstderr:\n{m_err}",
        meta.status.code()
    );
    assert!(m_err.contains("unsandboxed external stdio plugin execution (tier1)"), "{m_err}");
    assert!(m_out.contains("sample-kv-frontend/1.0"), "{m_out}");

    let diff = make_cmd(&[
        "diff",
        "--frontend-plugin",
        "examples/plugins/tier1.toml",
        "--json",
        "examples/plugins/sample.kv",
        "examples/plugins/sample.kv",
    ])
    .output()
    .unwrap();
    let d_out = String::from_utf8_lossy(&diff.stdout);
    let d_err = String::from_utf8_lossy(&diff.stderr);
    assert_eq!(diff.status.code(), Some(0), "diff:\n{d_out}\nstderr:\n{d_err}");
    let d_doc = parse_json(d_out.trim()).expect("diff json");
    assert_eq!(d_doc.get("status").and_then(Json::as_str), Some("MATCH"));
    assert!(d_doc.get("frontend_origins").is_some(), "{d_out}");

    let structure = make_cmd(&[
        "structure",
        "--frontend-plugin",
        "examples/plugins/tier1.toml",
        "--checks",
        "coverage",
        "examples/plugins/sample.kv",
    ])
    .output()
    .unwrap();
    let s_out = String::from_utf8_lossy(&structure.stdout);
    assert_eq!(structure.status.code(), Some(0), "structure:\n{s_out}\nstderr:\n{}", String::from_utf8_lossy(&structure.stderr));
    assert!(s_out.contains("sample-kv-frontend/1.0"), "{s_out}");

    let cap = make_cmd(&[
        "capability",
        "--frontend-plugin",
        "examples/plugins/tier1.toml",
        "--capability",
        "go",
        "--json",
        "examples/plugins/sample.kv",
    ])
    .output()
    .unwrap();
    let c_out = String::from_utf8_lossy(&cap.stdout);
    assert_eq!(cap.status.code(), Some(0), "capability:\n{c_out}\nstderr:\n{}", String::from_utf8_lossy(&cap.stderr));
    let c_doc = parse_json(c_out.trim()).expect("capability json");
    assert!(c_doc.get("frontend_origins").is_some(), "{c_out}");

    let amb = make_cmd(&[
        "ambiguity",
        "--frontend-plugin",
        "examples/plugins/tier1.toml",
        "--input-actions",
        "go",
        "--observe",
        "ok",
        "examples/plugins/sample.kv",
    ])
    .output()
    .unwrap();
    let a_out = String::from_utf8_lossy(&amb.stdout);
    assert_eq!(amb.status.code(), Some(0), "ambiguity:\n{a_out}\nstderr:\n{}", String::from_utf8_lossy(&amb.stderr));
    assert!(a_out.contains("sample-kv-frontend/1.0"), "{a_out}");

    let map_path = tmp.path.join("map.txt");
    fs::write(
        &map_path,
        "state := case (state == s0) -> s0 | (state == s1) -> s1\nok := ok\n",
    )
    .unwrap();
    let refine = make_cmd(&[
        "refine",
        "--frontend-plugin",
        "examples/plugins/tier1.toml",
        "examples/plugins/sample.kv",
        "examples/plugins/sample.kv",
        map_path.to_str().unwrap(),
    ])
    .output()
    .unwrap();
    let r_out = String::from_utf8_lossy(&refine.stdout);
    assert_eq!(refine.status.code(), Some(0), "refine:\n{r_out}\nstderr:\n{}", String::from_utf8_lossy(&refine.stderr));
    assert!(r_out.contains("REFINES"), "{r_out}");
    assert!(r_out.contains("sample-kv-frontend/1.0"), "{r_out}");
}

#[test]
fn tier2_meta_diff_structure_capability_ambiguity_refine_work() {
    let tmp = TempDir::new("tier2-cmds");
    let meta_json = tmp.path.join("meta.json");
    let meta = make_cmd(&[
        "meta",
        "--frontend-plugin",
        "examples/plugins/tier2.toml",
        "--json-out",
        meta_json.to_str().unwrap(),
        "examples/plugins/sample.kv",
    ])
    .output()
    .unwrap();
    let m_out = String::from_utf8_lossy(&meta.stdout);
    let m_err = String::from_utf8_lossy(&meta.stderr);
    assert!(
        matches!(meta.status.code(), Some(0 | 1)),
        "meta exit {:?}\nstdout:\n{m_out}\nstderr:\n{m_err}",
        meta.status.code()
    );
    assert!(m_err.contains("tier2_translator") && m_err.contains("tier2_reference"), "{m_err}");
    assert!(m_out.contains("sample_kv_sm"), "{m_out}");

    let diff = make_cmd(&[
        "diff",
        "--frontend-plugin",
        "examples/plugins/tier2.toml",
        "--json",
        "examples/plugins/sample.kv",
        "examples/plugins/sample.kv",
    ])
    .output()
    .unwrap();
    let d_out = String::from_utf8_lossy(&diff.stdout);
    assert_eq!(diff.status.code(), Some(0), "diff:\n{d_out}\nstderr:\n{}", String::from_utf8_lossy(&diff.stderr));
    let d_doc = parse_json(d_out.trim()).expect("diff json");
    assert_eq!(d_doc.get("status").and_then(Json::as_str), Some("MATCH"));
    assert_eq!(d_doc.get("domain").and_then(Json::as_str), Some("sample_kv_sm"));

    let structure = make_cmd(&[
        "structure",
        "--frontend-plugin",
        "examples/plugins/tier2.toml",
        "--checks",
        "coverage",
        "examples/plugins/sample.kv",
    ])
    .output()
    .unwrap();
    let s_out = String::from_utf8_lossy(&structure.stdout);
    assert_eq!(structure.status.code(), Some(0), "structure:\n{s_out}\nstderr:\n{}", String::from_utf8_lossy(&structure.stderr));
    assert!(s_out.contains("sample_kv_sm"), "{s_out}");

    let cap = make_cmd(&[
        "capability",
        "--frontend-plugin",
        "examples/plugins/tier2.toml",
        "--capability",
        "go",
        "--json",
        "examples/plugins/sample.kv",
    ])
    .output()
    .unwrap();
    let c_out = String::from_utf8_lossy(&cap.stdout);
    assert_eq!(cap.status.code(), Some(0), "capability:\n{c_out}\nstderr:\n{}", String::from_utf8_lossy(&cap.stderr));
    let c_doc = parse_json(c_out.trim()).expect("capability json");
    assert_eq!(c_doc.get("domain").and_then(Json::as_str), Some("sample_kv_sm"));

    let amb = make_cmd(&[
        "ambiguity",
        "--frontend-plugin",
        "examples/plugins/tier2.toml",
        "--input-actions",
        "go",
        "--observe",
        "ok",
        "examples/plugins/sample.kv",
    ])
    .output()
    .unwrap();
    let a_out = String::from_utf8_lossy(&amb.stdout);
    assert_eq!(amb.status.code(), Some(0), "ambiguity:\n{a_out}\nstderr:\n{}", String::from_utf8_lossy(&amb.stderr));
    assert!(a_out.contains("sample_kv_sm"), "{a_out}");

    let map_path = tmp.path.join("map.txt");
    fs::write(
        &map_path,
        "state := case (state == s0) -> s0 | (state == s1) -> s1\nok := ok\n",
    )
    .unwrap();
    let refine = make_cmd(&[
        "refine",
        "--frontend-plugin",
        "examples/plugins/tier2.toml",
        "examples/plugins/sample.kv",
        "examples/plugins/sample.kv",
        map_path.to_str().unwrap(),
    ])
    .output()
    .unwrap();
    let r_out = String::from_utf8_lossy(&refine.stdout);
    assert_eq!(refine.status.code(), Some(0), "refine:\n{r_out}\nstderr:\n{}", String::from_utf8_lossy(&refine.stderr));
    assert!(r_out.contains("REFINES"), "{r_out}");
    assert!(r_out.contains("sample_kv_sm"), "{r_out}");
}

#[test]
fn tier2_check_passes_direct_tv_and_discloses_native_domain() {
    let out = make_cmd(&[
        "check",
        "--frontend-plugin",
        "examples/plugins/tier2.toml",
        "--json",
        "--evidence",
        "examples/plugins/sample.kv",
    ])
    .output()
    .expect("run xiryu tier2");
    let stdout = String::from_utf8_lossy(&out.stdout);
    let stderr = String::from_utf8_lossy(&out.stderr);
    assert_eq!(out.status.code(), Some(0), "stdout:\n{stdout}\nstderr:\n{stderr}");
    assert!(
        stderr.contains("unsandboxed external stdio plugin execution (tier2_translator):"),
        "stderr:\n{stderr}"
    );
    assert!(
        stderr.contains("unsandboxed external stdio plugin execution (tier2_reference):"),
        "stderr:\n{stderr}"
    );
    let doc = parse_json(stdout.trim()).expect("valid json");
    let res = doc
        .get("results")
        .and_then(Json::as_array)
        .and_then(|a| a.first())
        .expect("one result");
    assert_eq!(res.get("status").and_then(Json::as_str), Some("VERIFIED"));
    let ev = res.get("evidence").expect("evidence present");
    assert_eq!(
        ev.get("surface").and_then(Json::as_str),
        Some("native_verified_domain")
    );
    assert_eq!(
        ev.get("native_domain")
            .and_then(|v| v.get("present"))
            .and_then(Json::as_bool),
        Some(true)
    );
    let fp = ev.get("frontend_plugin").expect("frontend_plugin present");
    assert_eq!(fp.get("protocol").and_then(Json::as_str), Some("xiryu-frontend/v1"));
    assert_eq!(fp.get("mode").and_then(Json::as_str), Some("tier2"));
    assert_eq!(fp.get("domain").and_then(Json::as_str), Some("sample_kv_sm"));
    assert_eq!(fp.get("sandboxed").and_then(Json::as_bool), Some(false));
    assert_eq!(fp.get("separate_executables").and_then(Json::as_bool), Some(true));
    assert!(ev.get("external_frontend").is_none());
}

#[test]
fn tier2_fault_injected_translator_reports_domain_mismatch_exit_2() {
    let tmp = TempDir::new("tier2-fault");
    let bad_tr = tmp.path.join("faulty_translator.py");
    let ref_py = repo_root().join("examples/plugins/tier2_reference.py");
    let good_tr = repo_root().join("examples/plugins/tier2_translator.py");
    let faulty_src = fs::read_to_string(&good_tr)
        .unwrap()
        .replace(
            "            if set_flag:\n                tr += f\" set {set_flag}\"",
            "            if False:\n                tr += f\" set {set_flag}\"",
        );
    fs::write(&bad_tr, faulty_src).unwrap();

    let manifest = tmp.path.join("faulty_tier2.toml");
    fs::write(
        &manifest,
        format!(
            "[plugin]\nprotocol = \"xiryu-frontend/v1\"\nmode = \"tier2\"\ndomain = \"sample_kv_sm\"\ntranslator = [{py:?}, {tr:?}]\nreference = [{py:?}, {rf:?}]\n",
            py = python3(),
            tr = bad_tr.to_string_lossy(),
            rf = ref_py.to_string_lossy(),
        ),
    )
    .unwrap();

    let out = make_cmd(&[
        "check",
        "--frontend-plugin",
        manifest.to_str().unwrap(),
        "examples/plugins/sample.kv",
    ])
    .output()
    .unwrap();
    let stdout = String::from_utf8_lossy(&out.stdout);
    let stderr = String::from_utf8_lossy(&out.stderr);
    assert_eq!(out.status.code(), Some(2), "stdout:\n{stdout}\nstderr:\n{stderr}");
    assert!(stdout.contains("DOMAIN MISMATCH") || stderr.contains("DOMAIN MISMATCH"), "stdout:\n{stdout}\nstderr:\n{stderr}");
    assert!(stderr.contains("tier2_translator"), "{stderr}");
    assert!(stderr.contains("tier2_reference"), "{stderr}");
}

#[test]
fn timeout_stdout_cap_bad_json_wrong_protocol_and_prove_rejection() {
    let tmp = TempDir::new("limits");
    let spec = repo_root().join("examples/plugins/sample.kv");

    // 1. Timeout kill
    let sleep_py = tmp.path.join("sleep_plugin.py");
    fs::write(&sleep_py, "import time\ntime.sleep(30)\n").unwrap();
    let sleep_toml = tmp.path.join("sleep.toml");
    fs::write(
        &sleep_toml,
        format!(
            "[plugin]\nprotocol = \"xiryu-frontend/v1\"\nmode = \"tier1\"\ncommand = [{py:?}, {sc:?}]\n[limits]\ntimeout_ms = 200\n",
            py = python3(),
            sc = sleep_py.to_string_lossy(),
        ),
    )
    .unwrap();
    let start = std::time::Instant::now();
    let out = make_cmd(&[
        "check",
        "--frontend-plugin",
        sleep_toml.to_str().unwrap(),
        spec.to_str().unwrap(),
    ])
    .output()
    .unwrap();
    let elapsed = start.elapsed();
    let combined = format!(
        "{}\n{}",
        String::from_utf8_lossy(&out.stdout),
        String::from_utf8_lossy(&out.stderr)
    );
    assert_eq!(out.status.code(), Some(2), "{combined}");
    assert!(combined.contains("PLUGIN TIMEOUT"), "{combined}");
    assert!(elapsed < std::time::Duration::from_secs(10), "took {elapsed:?}");

    // 2. Stdout byte-cap kill
    let flood_py = tmp.path.join("flood_plugin.py");
    fs::write(&flood_py, "import sys\nwhile True:\n    sys.stdout.write('A' * 65536)\n    sys.stdout.flush()\n").unwrap();
    let flood_toml = tmp.path.join("flood.toml");
    fs::write(
        &flood_toml,
        format!(
            "[plugin]\nprotocol = \"xiryu-frontend/v1\"\nmode = \"tier1\"\ncommand = [{py:?}, {sc:?}]\n[limits]\ntimeout_ms = 5000\nmax_stdout_bytes = 4096\n",
            py = python3(),
            sc = flood_py.to_string_lossy(),
        ),
    )
    .unwrap();
    let out = make_cmd(&[
        "check",
        "--frontend-plugin",
        flood_toml.to_str().unwrap(),
        spec.to_str().unwrap(),
    ])
    .output()
    .unwrap();
    let combined = format!(
        "{}\n{}",
        String::from_utf8_lossy(&out.stdout),
        String::from_utf8_lossy(&out.stderr)
    );
    assert_eq!(out.status.code(), Some(2), "{combined}");
    assert!(combined.contains("PLUGIN LIMIT EXCEEDED"), "{combined}");

    // 3. Invalid JSON
    let bad_json_py = tmp.path.join("bad_json.py");
    fs::write(&bad_json_py, "import sys\nsys.stdout.write('{not-json')\n").unwrap();
    let bad_json_toml = tmp.path.join("bad_json.toml");
    fs::write(
        &bad_json_toml,
        format!(
            "[plugin]\nprotocol = \"xiryu-frontend/v1\"\nmode = \"tier1\"\ncommand = [{py:?}, {sc:?}]\n",
            py = python3(),
            sc = bad_json_py.to_string_lossy(),
        ),
    )
    .unwrap();
    let out = make_cmd(&[
        "check",
        "--frontend-plugin",
        bad_json_toml.to_str().unwrap(),
        spec.to_str().unwrap(),
    ])
    .output()
    .unwrap();
    let combined = format!(
        "{}\n{}",
        String::from_utf8_lossy(&out.stdout),
        String::from_utf8_lossy(&out.stderr)
    );
    assert_eq!(out.status.code(), Some(2), "{combined}");
    assert!(combined.contains("INVALID PLUGIN JSON"), "{combined}");

    // 4. Wrong protocol version
    let wrong_proto_py = tmp.path.join("wrong_proto.py");
    fs::write(
        &wrong_proto_py,
        "import json, sys\nprint(json.dumps({'protocol':'xiryu-frontend/v99','ok':True}))\n",
    )
    .unwrap();
    let wrong_proto_toml = tmp.path.join("wrong_proto.toml");
    fs::write(
        &wrong_proto_toml,
        format!(
            "[plugin]\nprotocol = \"xiryu-frontend/v1\"\nmode = \"tier1\"\ncommand = [{py:?}, {sc:?}]\n",
            py = python3(),
            sc = wrong_proto_py.to_string_lossy(),
        ),
    )
    .unwrap();
    let out = make_cmd(&[
        "check",
        "--frontend-plugin",
        wrong_proto_toml.to_str().unwrap(),
        spec.to_str().unwrap(),
    ])
    .output()
    .unwrap();
    let combined = format!(
        "{}\n{}",
        String::from_utf8_lossy(&out.stdout),
        String::from_utf8_lossy(&out.stderr)
    );
    assert_eq!(out.status.code(), Some(2), "{combined}");
    assert!(combined.contains("PROTOCOL MISMATCH"), "{combined}");

    // 5. prove rejects --frontend-plugin cleanly exit 2 without spawning plugin
    let out = make_cmd(&[
        "prove",
        "--frontend-plugin",
        "examples/plugins/tier1.toml",
        "--equiv",
        "a",
        "a",
    ])
    .output()
    .unwrap();
    let stderr = String::from_utf8_lossy(&out.stderr);
    assert_eq!(out.status.code(), Some(2), "stderr:\n{stderr}");
    assert!(stderr.contains("does not support `--frontend-plugin`"), "stderr:\n{stderr}");
    assert!(!stderr.contains("unsandboxed external stdio plugin execution"), "prove must not spawn plugin: {stderr}");

    // 6. Tier 2 manifest with identical translator and reference argv rejected exit 2
    let same_toml = tmp.path.join("same_exec.toml");
    fs::write(
        &same_toml,
        format!(
            "[plugin]\nprotocol = \"xiryu-frontend/v1\"\nmode = \"tier2\"\ndomain = \"sample_kv_sm\"\ntranslator = [{py:?}, \"same.py\"]\nreference = [{py:?}, \"same.py\"]\n",
            py = python3(),
        ),
    )
    .unwrap();
    let out = make_cmd(&[
        "check",
        "--frontend-plugin",
        same_toml.to_str().unwrap(),
        spec.to_str().unwrap(),
    ])
    .output()
    .unwrap();
    assert_eq!(out.status.code(), Some(2));
    assert!(
        String::from_utf8_lossy(&out.stderr).contains("distinct executables"),
        "{}",
        String::from_utf8_lossy(&out.stderr)
    );

    // 7. Combining --domain and --frontend-plugin rejected exit 2
    let out = make_cmd(&[
        "check",
        "--domain",
        "workflow",
        "--frontend-plugin",
        "examples/plugins/tier1.toml",
        spec.to_str().unwrap(),
    ])
    .output()
    .unwrap();
    assert_eq!(out.status.code(), Some(2));
}
