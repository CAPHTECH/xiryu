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
    if let Ok(p) = xiryu_forge_rs::cli::tools::find_cadical() {
        return Some(p.to_string_lossy().into_owned());
    }
    let home_local = std::env::var("HOME").ok().map(|h| {
        PathBuf::from(h).join(format!(
            ".local/bin/cadical{}",
            std::env::consts::EXE_SUFFIX
        ))
    });
    home_local
        .filter(|p| p.is_file())
        .map(|p| p.to_string_lossy().into_owned())
}

fn kernel_env() -> Option<String> {
    if let Ok(p) = xiryu_forge_rs::cli::tools::find_kernel("XIRYU_KERNEL", "xiryu-kernel") {
        return Some(p.to_string_lossy().into_owned());
    }
    let cand = repo_root().join(format!(
        "xiryu-kernel/target/release/xiryu-kernel{}",
        std::env::consts::EXE_SUFFIX
    ));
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
    assert_eq!(fp.get("distinct_commands").and_then(Json::as_bool), Some(true));
    assert!(
        fp.get("separate_executables").is_none(),
        "must not emit overclaiming separate_executables field"
    );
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
        String::from_utf8_lossy(&out.stderr).contains("distinct argv lists"),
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

#[test]
fn tier2_bounded_ltl_beyond_bound_returns_inconclusive_exit_3() {
    let tmp = TempDir::new("tier2-ltl-beyond");
    let tr_py = tmp.path.join("ltl_translator.py");
    let ref_py = tmp.path.join("ltl_reference.py");
    let dummy_spec = tmp.path.join("beyond.ltl");
    fs::write(&dummy_spec, "placeholder\n").unwrap();

    fs::write(
        &tr_py,
        r#"import json, sys
req = json.loads(sys.stdin.read())
assert req["mode"] == "tier2" and req["op"] == "lower"
schema = """\
[domain]
name = "beyond_ltl_sm"
description = "Minimal bounded-LTL state machine"
default_mode = "ltl"
allowed_modes = ["ltl", "ltl_complete"]
default_steps = 2

[limits]
max_steps = 16
max_states = 16
max_enums = 4
max_enum_values = 16
max_flags = 4
max_ints = 2
max_int_width = 8
max_roles = 1
max_users = 0
max_records = 0
max_transitions = 16

[features]
state_machine = true
initial_required = true
roles = true
users = false
flags = false
vars = false
ints = false
enums = false
init = true
assume = false
actions = true
raw_trans = false
raw_forbid = false
raw_liveness = false
fairness = false
includes = false
stutter = false
default_fairness = "none"

[properties.must_settle]
kind = "always_eventually"
params = [{ name = "from_state", type = "state" }, { name = "to_state", type = "state" }]
trigger = "state == {from_state}"
goal = "state == {to_state}"
"""
dsl = """\
mode ltl
steps 2
states s0, s1, s2, bad
initial s0
roles u
transition ok1: s0 -> s1 by u
transition ok_loop: s1 -> s1 by u
transition go2: s0 -> s2 by u
transition go3: s2 -> bad by u
transition bad_loop: bad -> bad by u
must_settle s0 -> s1
"""
print(json.dumps({"protocol": "xiryu-frontend/v1", "ok": True, "schema_toml": schema, "dsl_text": dsl}))
"#,
    )
    .unwrap();

    fs::write(
        &ref_py,
        r#"import json, sys
req = json.loads(sys.stdin.read())
assert req["mode"] == "tier2" and req["op"] == "semantics"
def tr(name, src, dst):
    return {
        "name": name,
        "label": name[4:] if name.startswith("act_") else name,
        "rel": ["and", [["cur", "wf_state", src], ["next", "wf_state", dst]]],
    }
sem = {
    "mode": "ltl",
    "horizon": 2,
    "vars": [{"name": "wf_state", "kind": "enum", "values": ["st_s0", "st_s1", "st_s2", "st_bad"]}],
    "transitions": [
        tr("act_ok1", "st_s0", "st_s1"),
        tr("act_ok_loop", "st_s1", "st_s1"),
        tr("act_go2", "st_s0", "st_s2"),
        tr("act_go3", "st_s2", "st_bad"),
        tr("act_bad_loop", "st_bad", "st_bad"),
    ],
    "init": ["cur", "wf_state", "st_s0"],
    "assume": ["const", True],
    "bad": ["const", False],
    "eventuallies": [],
    "always_eventuallies": [[["cur", "wf_state", "st_s0"], ["cur", "wf_state", "st_s1"]]],
    "justices": [],
    "compassions": [],
}
print(json.dumps({"protocol": "xiryu-frontend/v1", "ok": True, "semantics": sem}))
"#,
    )
    .unwrap();

    let manifest = tmp.path.join("beyond_tier2.toml");
    fs::write(
        &manifest,
        format!(
            "[plugin]\nprotocol = \"xiryu-frontend/v1\"\nmode = \"tier2\"\ndomain = \"beyond_ltl_sm\"\ntranslator = [{py:?}, {tr:?}]\nreference = [{py:?}, {rf:?}]\n",
            py = python3(),
            tr = tr_py.to_string_lossy(),
            rf = ref_py.to_string_lossy(),
        ),
    )
    .unwrap();

    let out = make_cmd(&[
        "check",
        "--frontend-plugin",
        manifest.to_str().unwrap(),
        "--json",
        "--evidence",
        dummy_spec.to_str().unwrap(),
    ])
    .output()
    .expect("run xiryu tier2 bounded ltl");
    let stdout = String::from_utf8_lossy(&out.stdout);
    let stderr = String::from_utf8_lossy(&out.stderr);
    assert_eq!(out.status.code(), Some(3), "stdout:\n{stdout}\nstderr:\n{stderr}");
    let doc = parse_json(stdout.trim()).expect("valid json");
    let res = doc
        .get("results")
        .and_then(Json::as_array)
        .and_then(|a| a.first())
        .expect("one result");
    assert_eq!(res.get("status").and_then(Json::as_str), Some("INCONCLUSIVE"));
    assert_eq!(
        res.get("phase").and_then(Json::as_str),
        Some("bounded_ltl_beyond_bound")
    );
    assert_eq!(res.get("assurance").and_then(Json::as_str), Some("none"));
    let ev = res.get("evidence").expect("evidence present");
    let exp = ev
        .get("stages")
        .and_then(|s| s.get("explicit_search"))
        .expect("explicit_search stage");
    assert_eq!(exp.get("status").and_then(Json::as_str), Some("checked"));
    assert_eq!(
        exp.get("explicit_verdict").and_then(Json::as_str),
        Some("VIOLATION")
    );
    let assumptions: Vec<&str> = ev
        .get("assumptions")
        .and_then(Json::as_array)
        .expect("assumptions array")
        .iter()
        .filter_map(Json::as_str)
        .collect();
    assert!(
        assumptions.contains(&"bounded_ltl_counterexample_beyond_bound"),
        "assumptions: {assumptions:?}"
    );
    assert!(assumptions.contains(&"no_verdict"), "assumptions: {assumptions:?}");
}

#[cfg(unix)]
#[test]
fn relative_manifest_with_dot_slash_executable_resolves_against_manifest_dir() {
    use std::os::unix::fs::PermissionsExt;

    let tmp = TempDir::new("rel-manifest");
    let plugins_dir = tmp.path.join("plugins");
    fs::create_dir_all(&plugins_dir).unwrap();

    let src_py = repo_root().join("examples/plugins/tier1_plugin.py");
    let exec_path = plugins_dir.join("frontend");
    fs::write(
        &exec_path,
        format!("#!/bin/sh\nexec {:?} {:?}\n", python3(), src_py.to_string_lossy()),
    )
    .unwrap();
    let mut perms = fs::metadata(&exec_path).unwrap().permissions();
    perms.set_mode(0o755);
    fs::set_permissions(&exec_path, perms).unwrap();

    fs::write(
        plugins_dir.join("tier1.toml"),
        "[plugin]\nprotocol = \"xiryu-frontend/v1\"\nmode = \"tier1\"\ncommand = [\"./frontend\"]\n",
    )
    .unwrap();

    let sample = repo_root().join("examples/plugins/sample.kv");
    let mut cmd = Command::new(xiryu_bin());
    cmd.args([
        "check",
        "--frontend-plugin",
        "plugins/tier1.toml",
        sample.to_str().unwrap(),
    ])
    .current_dir(&tmp.path);
    if let Some(c) = cadical_env() {
        cmd.env("XIRYU_CADICAL", c);
    }
    if let Some(k) = kernel_env() {
        cmd.env("XIRYU_KERNEL", k);
    }
    let out = cmd.output().expect("run xiryu with relative manifest");
    let stdout = String::from_utf8_lossy(&out.stdout);
    let stderr = String::from_utf8_lossy(&out.stderr);
    assert_eq!(out.status.code(), Some(0), "stdout:\n{stdout}\nstderr:\n{stderr}");
    assert!(stdout.contains("[xiryu] Result: VERIFIED"), "stdout:\n{stdout}");
}

#[test]
fn tier2_reserved_variable_name_step_is_nested_under_variables() {
    let tmp = TempDir::new("tier2-reserved-var");
    let kv = tmp.path.join("reserved_step.kv");
    fs::write(
        &kv,
        "steps 1\nstates s0, s1\ninitial s0\nflag step\nstep go: s0 -> s1\ninvariant state != s1 or step\n",
    )
    .unwrap();

    let out = make_cmd(&[
        "check",
        "--frontend-plugin",
        "examples/plugins/tier2.toml",
        "--json",
        kv.to_str().unwrap(),
    ])
    .output()
    .expect("run xiryu tier2 reserved var");
    let stdout = String::from_utf8_lossy(&out.stdout);
    let stderr = String::from_utf8_lossy(&out.stderr);
    assert_eq!(out.status.code(), Some(1), "stdout:\n{stdout}\nstderr:\n{stderr}");
    // `parse_json` rejects duplicate object keys strictly.
    let doc = parse_json(stdout.trim()).expect("valid JSON with no duplicate keys");
    let res = doc
        .get("results")
        .and_then(Json::as_array)
        .and_then(|a| a.first())
        .expect("one result");
    assert_eq!(res.get("status").and_then(Json::as_str), Some("VIOLATION"));
    assert!(res.get("witness").is_some_and(|w| matches!(w, Json::Null)));
    let tt = res.get("translator_trace").expect("translator_trace field");
    let init = tt.get("initial").expect("translator_trace.initial");
    assert!(
        init.get("step").is_none(),
        "synthetic step counter must not appear in translator_trace: {init:?}"
    );
    assert_eq!(
        init.get("variables")
            .and_then(|v| v.get("step"))
            .and_then(Json::as_bool),
        Some(false)
    );
    let changes = tt
        .get("changes")
        .and_then(Json::as_array)
        .expect("translator_trace.changes");
    assert_eq!(changes.len(), 1);
    assert!(
        changes[0].get("step").is_none(),
        "synthetic step counter must not appear in translator_trace diff: {:?}",
        changes[0]
    );
}

#[test]
fn tier2_stuttering_translator_trace_omits_synthetic_step_counter() {
    let tmp = TempDir::new("tier2-stutter-trace");
    let tr_py = tmp.path.join("stutter_tr.py");
    let ref_py = tmp.path.join("stutter_ref.py");
    let dummy_spec = tmp.path.join("stutter.st");
    fs::write(&dummy_spec, "stutter\n").unwrap();

    fs::write(
        &tr_py,
        r#"import json, sys
req = json.loads(sys.stdin.read())
assert req["mode"] == "tier2" and req["op"] == "lower"
schema = """
[domain]
name = "stutter_step_sm"
description = "Stuttering Tier 2 test domain"
default_mode = "ltl"
allowed_modes = ["ltl"]
default_steps = 1

[limits]
max_steps = 8
max_states = 8
max_enums = 4
max_enum_values = 8
max_flags = 4
max_ints = 0
max_int_width = 0
max_roles = 1
max_users = 1
max_records = 0
max_transitions = 8

[features]
state_machine = true
initial_required = true
roles = true
users = true
flags = true
vars = false
ints = false
enums = false
init = true
assume = false
actions = true
raw_trans = false
raw_forbid = false
raw_liveness = false
fairness = false
includes = false
stutter = false
default_fairness = "none"

[properties.must_reach]
kind = "always_eventually"
params = [{ name = "from_state", type = "state" }, { name = "to_state", type = "state" }]
trigger = "state == {from_state}"
goal = "state == {to_state}"
"""
dsl = """
mode ltl
steps 1
roles u
states s0, s1
initial s0
flags step
transition idle: s0 -> s0 by u
must_reach s0 -> s1
"""
print(json.dumps({"protocol": "xiryu-frontend/v1", "ok": True, "schema_toml": schema, "dsl_text": dsl}))
"#,
    )
    .unwrap();

    fs::write(
        &ref_py,
        r#"import json, sys
req = json.loads(sys.stdin.read())
assert req["mode"] == "tier2" and req["op"] == "semantics"
sem = {
    "mode": "ltl",
    "horizon": 1,
    "vars": [
        {"name": "wf_state", "kind": "enum", "values": ["st_s0", "st_s1"]},
        {"name": "flg_step", "kind": "bool", "values": [True, False]},
    ],
    "transitions": [{
        "name": "act_idle",
        "label": "idle",
        "rel": ["and", [
            ["cur", "wf_state", "st_s0"],
            ["next", "wf_state", "st_s0"],
            ["or", [
                ["and", [["cur", "flg_step", True], ["next", "flg_step", True]]],
                ["and", [["cur", "flg_step", False], ["next", "flg_step", False]]],
            ]],
        ]],
    }],
    "init": ["and", [["cur", "wf_state", "st_s0"], ["cur", "flg_step", False]]],
    "assume": ["const", True],
    "bad": ["const", False],
    "eventuallies": [],
    "always_eventuallies": [[["cur", "wf_state", "st_s0"], ["cur", "wf_state", "st_s1"]]],
    "justices": [],
    "compassions": [],
}
print(json.dumps({"protocol": "xiryu-frontend/v1", "ok": True, "semantics": sem}))
"#,
    )
    .unwrap();

    let manifest = tmp.path.join("stutter_tier2.toml");
    fs::write(
        &manifest,
        format!(
            "[plugin]\nprotocol = \"xiryu-frontend/v1\"\nmode = \"tier2\"\ndomain = \"stutter_step_sm\"\ntranslator = [{py:?}, {tr:?}]\nreference = [{py:?}, {rf:?}]\n",
            py = python3(),
            tr = tr_py.to_string_lossy(),
            rf = ref_py.to_string_lossy(),
        ),
    )
    .unwrap();

    // JSON output: no synthetic `step` counter, real `variables.step` preserved, empty stutter diff.
    let j_out = make_cmd(&[
        "check",
        "--frontend-plugin",
        manifest.to_str().unwrap(),
        "--json",
        dummy_spec.to_str().unwrap(),
    ])
    .output()
    .expect("run stuttering tier2 json");
    let j_stdout = String::from_utf8_lossy(&j_out.stdout);
    let j_stderr = String::from_utf8_lossy(&j_out.stderr);
    assert_eq!(j_out.status.code(), Some(1), "stdout:\n{j_stdout}\nstderr:\n{j_stderr}");
    let doc = parse_json(j_stdout.trim()).expect("valid json");
    let res = doc
        .get("results")
        .and_then(Json::as_array)
        .and_then(|a| a.first())
        .expect("one result");
    assert_eq!(res.get("status").and_then(Json::as_str), Some("VIOLATION"));
    let tt = res.get("translator_trace").expect("translator_trace");
    let init = tt.get("initial").expect("translator_trace.initial");
    assert!(init.get("step").is_none(), "init: {init:?}");
    assert_eq!(
        init.get("variables")
            .and_then(|v| v.get("step"))
            .and_then(Json::as_bool),
        Some(false)
    );
    let changes = tt
        .get("changes")
        .and_then(Json::as_array)
        .expect("translator_trace.changes");
    assert_eq!(changes.len(), 1);
    let Json::Object(delta) = &changes[0] else {
        panic!("expected object diff, got {:?}", changes[0]);
    };
    assert!(delta.is_empty(), "stuttering step must have empty diff, got {delta:?}");

    // Human output: prints `(no change)` and never `step==1`.
    let t_out = make_cmd(&[
        "check",
        "--frontend-plugin",
        manifest.to_str().unwrap(),
        dummy_spec.to_str().unwrap(),
    ])
    .output()
    .expect("run stuttering tier2 text");
    let t_stdout = String::from_utf8_lossy(&t_out.stdout);
    let t_stderr = String::from_utf8_lossy(&t_out.stderr);
    assert_eq!(t_out.status.code(), Some(1), "stdout:\n{t_stdout}\nstderr:\n{t_stderr}");
    assert!(
        t_stdout.contains("Step 1: (no change)"),
        "expected stuttering '(no change)' line:\n{t_stdout}"
    );
    assert!(!t_stdout.contains("step==1"), "unexpected synthetic step==1:\n{t_stdout}");
}

#[test]
fn tier2_meta_rejects_unsupported_flags_including_verify_mutants_tv() {
    let cases: &[(&[&str], &str)] = &[
        (&["--verify-mutants-tv"], "--verify-mutants-tv"),
        (&["--auto-steps", "8"], "--auto-steps"),
        (&["--strict"], "--strict"),
        (&["--no-reachability"], "--no-reachability"),
        (&["--include-synthetic"], "--include-synthetic"),
    ];
    for (flags, expected) in cases {
        let mut args = vec!["meta", "--frontend-plugin", "examples/plugins/tier2.toml"];
        args.extend_from_slice(flags);
        args.push("examples/plugins/sample.kv");
        let out = make_cmd(&args).output().expect("run tier2 meta with unsupported flag");
        let stdout = String::from_utf8_lossy(&out.stdout);
        let stderr = String::from_utf8_lossy(&out.stderr);
        assert_eq!(
            out.status.code(),
            Some(2),
            "flags={flags:?}: stdout:\n{stdout}\nstderr:\n{stderr}"
        );
        assert!(
            stderr.contains(expected) && stderr.contains("not supported with Tier 2 --frontend-plugin"),
            "flags={flags:?}: unexpected stderr:\n{stderr}"
        );
        assert!(
            !stderr.contains("WARNING: unsandboxed external stdio plugin execution"),
            "flags={flags:?}: must fail before spawning plugin:\n{stderr}"
        );
    }
}

#[test]
fn tier2_meta_zero_step_bmc_rejects_transition_effect_mismatch() {
    let tmp = TempDir::new("tier2-meta-zero-step-tv");
    let tr_py = tmp.path.join("zero_tr.py");
    let ref_py = tmp.path.join("zero_ref.py");
    let dummy_spec = tmp.path.join("zero.z");
    fs::write(&dummy_spec, "zero\n").unwrap();

    fs::write(
        &tr_py,
        r#"import json, sys
req = json.loads(sys.stdin.read())
assert req["mode"] == "tier2" and req["op"] == "lower"
schema = """
[domain]
name = "zero_step_mismatch_sm"
description = "Zero-step BMC Tier 2 TV mismatch regression domain"
default_mode = "bmc"
allowed_modes = ["bmc"]
default_steps = 0

[limits]
max_steps = 4
max_states = 8
max_enums = 4
max_enum_values = 8
max_flags = 4
max_ints = 0
max_int_width = 0
max_roles = 0
max_users = 0
max_records = 0
max_transitions = 8

[features]
state_machine = true
initial_required = true
roles = false
users = false
flags = true
vars = false
ints = false
enums = false
init = true
assume = false
actions = true
raw_trans = false
raw_forbid = true
raw_liveness = false
fairness = false
includes = false
stutter = false
default_fairness = "none"

[properties.invariant]
kind = "forbid"
params = [{ name = "cond", type = "expr" }]
expr = "not ({cond})"
"""
dsl = """
mode bmc
steps 0
states s0, s1
initial s0
flags ok
transition go: s0 -> s1 set ok
invariant state != s1 or ok
"""
print(json.dumps({"protocol": "xiryu-frontend/v1", "ok": True, "schema_toml": schema, "dsl_text": dsl}))
"#,
    )
    .unwrap();

    // Path B matches init, assume, and bad, but disagrees on action `go`'s effect on `flg_ok`.
    fs::write(
        &ref_py,
        r#"import json, sys
req = json.loads(sys.stdin.read())
assert req["mode"] == "tier2" and req["op"] == "semantics"
sem = {
    "mode": "bmc",
    "horizon": 0,
    "vars": [
        {"name": "wf_state", "kind": "enum", "values": ["st_s0", "st_s1"]},
        {"name": "flg_ok", "kind": "bool", "values": [True, False]},
    ],
    "transitions": [{
        "name": "act_go",
        "label": "go",
        "rel": ["and", [
            ["cur", "wf_state", "st_s0"],
            ["next", "wf_state", "st_s1"],
            ["next", "flg_ok", False],
        ]],
    }],
    "init": ["and", [["cur", "wf_state", "st_s0"], ["cur", "flg_ok", False]]],
    "assume": ["const", True],
    "bad": ["not", ["or", [["not", ["cur", "wf_state", "st_s1"]], ["cur", "flg_ok", True]]]],
    "eventuallies": [],
    "always_eventuallies": [],
    "justices": [],
    "compassions": [],
}
print(json.dumps({"protocol": "xiryu-frontend/v1", "ok": True, "semantics": sem}))
"#,
    )
    .unwrap();

    let manifest = tmp.path.join("zero_tier2.toml");
    fs::write(
        &manifest,
        format!(
            "[plugin]\nprotocol = \"xiryu-frontend/v1\"\nmode = \"tier2\"\ndomain = \"zero_step_mismatch_sm\"\ntranslator = [{py:?}, {tr:?}]\nreference = [{py:?}, {rf:?}]\n",
            py = python3(),
            tr = tr_py.to_string_lossy(),
            rf = ref_py.to_string_lossy(),
        ),
    )
    .unwrap();

    let out = make_cmd(&[
        "meta",
        "--frontend-plugin",
        manifest.to_str().unwrap(),
        dummy_spec.to_str().unwrap(),
    ])
    .output()
    .expect("run zero-step tier2 meta");
    let stdout = String::from_utf8_lossy(&out.stdout);
    let stderr = String::from_utf8_lossy(&out.stderr);
    assert_eq!(
        out.status.code(),
        Some(2),
        "stdout:\n{stdout}\nstderr:\n{stderr}"
    );
    assert!(
        stderr.contains("DOMAIN MISMATCH"),
        "expected DOMAIN MISMATCH in stderr:\n{stderr}"
    );
    assert!(
        !stdout.contains("[meta] Base spec:"),
        "meta must fail closed before verifying lowered spec:\n{stdout}"
    );
}

#[test]
fn tier2_meta_preserves_vacuous_exit_code() {
    let tmp = TempDir::new("tier2-meta-vacuous");
    let tr_py = tmp.path.join("vac_tr.py");
    let ref_py = tmp.path.join("vac_ref.py");
    let dummy_spec = tmp.path.join("vac.v");
    fs::write(&dummy_spec, "vac\n").unwrap();

    fs::write(
        &tr_py,
        r#"import json, sys
req = json.loads(sys.stdin.read())
assert req["mode"] == "tier2" and req["op"] == "lower"
schema = """
[domain]
name = "vacuous_meta_sm"
description = "Vacuous base Tier 2 meta exit-code regression domain"
default_mode = "bmc"
allowed_modes = ["bmc"]
default_steps = 1

[limits]
max_steps = 4
max_states = 8
max_enums = 4
max_enum_values = 8
max_flags = 4
max_ints = 0
max_int_width = 0
max_roles = 0
max_users = 0
max_records = 0
max_transitions = 8

[features]
state_machine = true
initial_required = true
roles = false
users = false
flags = true
vars = false
ints = false
enums = false
init = true
assume = true
actions = true
raw_trans = false
raw_forbid = true
raw_liveness = false
fairness = false
includes = false
stutter = false
default_fairness = "none"

[properties.invariant]
kind = "forbid"
params = [{ name = "cond", type = "expr" }]
expr = "not ({cond})"
"""
dsl = """
mode bmc
steps 1
states s0, s1
initial s0
flags ok
assume state == s1
transition go: s0 -> s1 set ok
invariant state != s1 or ok
"""
print(json.dumps({"protocol": "xiryu-frontend/v1", "ok": True, "schema_toml": schema, "dsl_text": dsl}))
"#,
    )
    .unwrap();

    fs::write(
        &ref_py,
        r#"import json, sys
req = json.loads(sys.stdin.read())
assert req["mode"] == "tier2" and req["op"] == "semantics"
sem = {
    "mode": "bmc",
    "horizon": 1,
    "vars": [
        {"name": "wf_state", "kind": "enum", "values": ["st_s0", "st_s1"]},
        {"name": "flg_ok", "kind": "bool", "values": [True, False]},
    ],
    "transitions": [{
        "name": "act_go",
        "label": "go",
        "rel": ["and", [
            ["cur", "wf_state", "st_s0"],
            ["next", "wf_state", "st_s1"],
            ["next", "flg_ok", True],
        ]],
    }],
    "init": ["and", [["cur", "wf_state", "st_s0"], ["cur", "flg_ok", False]]],
    "assume": ["cur", "wf_state", "st_s1"],
    "bad": ["not", ["or", [["not", ["cur", "wf_state", "st_s1"]], ["cur", "flg_ok", True]]]],
    "eventuallies": [],
    "always_eventuallies": [],
    "justices": [],
    "compassions": [],
}
print(json.dumps({"protocol": "xiryu-frontend/v1", "ok": True, "semantics": sem}))
"#,
    )
    .unwrap();

    let manifest = tmp.path.join("vac_tier2.toml");
    fs::write(
        &manifest,
        format!(
            "[plugin]\nprotocol = \"xiryu-frontend/v1\"\nmode = \"tier2\"\ndomain = \"vacuous_meta_sm\"\ntranslator = [{py:?}, {tr:?}]\nreference = [{py:?}, {rf:?}]\n",
            py = python3(),
            tr = tr_py.to_string_lossy(),
            rf = ref_py.to_string_lossy(),
        ),
    )
    .unwrap();

    let out = make_cmd(&[
        "meta",
        "--frontend-plugin",
        manifest.to_str().unwrap(),
        dummy_spec.to_str().unwrap(),
    ])
    .output()
    .expect("run vacuous tier2 meta");
    let stdout = String::from_utf8_lossy(&out.stdout);
    let stderr = String::from_utf8_lossy(&out.stderr);
    assert_eq!(
        out.status.code(),
        Some(3),
        "expected exit 3 for VACUOUS base, stdout:\n{stdout}\nstderr:\n{stderr}"
    );
    assert!(
        stdout.contains("[meta] Base spec: VACUOUS"),
        "stdout:\n{stdout}"
    );
    assert!(
        stdout.contains("[meta] FAIL: Base spec must be VERIFIED before meta-check."),
        "stdout:\n{stdout}"
    );
}

#[test]
fn tier2_violation_labels_pipeline_trace_as_translator_trace_not_reference() {
    let tmp = TempDir::new("tier2-trace-source");
    let kv = tmp.path.join("viol.kv");
    fs::write(
        &kv,
        "steps 1\nstates s0, s1\ninitial s0\nflag ok\nstep go: s0 -> s1\ninvariant state != s1 or ok\n",
    )
    .unwrap();

    // (a) Truncated explicit exploration must never claim independent reference counterexample.
    let text_trunc = make_cmd(&[
        "check",
        "--frontend-plugin",
        "examples/plugins/tier2.toml",
        "--reference-timeout",
        "0",
        kv.to_str().unwrap(),
    ])
    .output()
    .expect("run xiryu tier2 truncated text");
    let t_out = String::from_utf8_lossy(&text_trunc.stdout);
    let t_err = String::from_utf8_lossy(&text_trunc.stderr);
    assert_eq!(text_trunc.status.code(), Some(1), "stdout:\n{t_out}\nstderr:\n{t_err}");
    assert!(
        !t_out.contains("Counterexample from the independent reference"),
        "stdout:\n{t_out}"
    );
    assert!(
        t_out.contains("Translator-level .xry trace (NOT independently confirmed):"),
        "stdout:\n{t_out}"
    );

    // (b) JSON output puts the pipeline trace under `translator_trace`, not `witness`.
    let j_trunc = make_cmd(&[
        "check",
        "--frontend-plugin",
        "examples/plugins/tier2.toml",
        "--reference-timeout",
        "0",
        "--json",
        kv.to_str().unwrap(),
    ])
    .output()
    .expect("run xiryu tier2 truncated json");
    let j_out = String::from_utf8_lossy(&j_trunc.stdout);
    let j_err = String::from_utf8_lossy(&j_trunc.stderr);
    assert_eq!(j_trunc.status.code(), Some(1), "stdout:\n{j_out}\nstderr:\n{j_err}");
    assert!(
        !j_out.contains("Counterexample from the independent reference"),
        "stdout:\n{j_out}"
    );
    let doc = parse_json(j_out.trim()).expect("valid json");
    let res = doc
        .get("results")
        .and_then(Json::as_array)
        .and_then(|a| a.first())
        .expect("one result");
    assert_eq!(res.get("status").and_then(Json::as_str), Some("VIOLATION"));
    assert!(res.get("witness").is_some_and(|w| matches!(w, Json::Null)));
    let tt = res.get("translator_trace").expect("translator_trace field");
    assert!(matches!(tt, Json::Object(_)), "translator_trace: {tt:?}");
    assert_eq!(tt.get("kind").and_then(Json::as_str), Some("counterexample"));

    // (c) Normal Tier 2 VIOLATION without --verbose still labels trace as translator-level.
    let text_ok = make_cmd(&[
        "check",
        "--frontend-plugin",
        "examples/plugins/tier2.toml",
        kv.to_str().unwrap(),
    ])
    .output()
    .expect("run xiryu tier2 violation text");
    let ok_out = String::from_utf8_lossy(&text_ok.stdout);
    assert_eq!(text_ok.status.code(), Some(1), "stdout:\n{ok_out}");
    assert!(
        !ok_out.contains("Counterexample from the independent reference"),
        "stdout:\n{ok_out}"
    );
    assert!(
        ok_out.contains("Translator-level .xry trace (NOT independently confirmed):"),
        "stdout:\n{ok_out}"
    );
}

#[test]
fn tier1_evidence_spec_sha256_binds_to_original_input_file() {
    let input_path = repo_root().join("examples/plugins/sample.kv");
    let expected_sha_out = Command::new(python3())
        .args([
            "-c",
            "import hashlib, pathlib, sys; print(hashlib.sha256(pathlib.Path(sys.argv[1]).read_bytes()).hexdigest())",
            input_path.to_str().unwrap(),
        ])
        .output()
        .expect("compute expected sha256");
    assert!(
        expected_sha_out.status.success(),
        "stderr: {}",
        String::from_utf8_lossy(&expected_sha_out.stderr)
    );
    let expected_sha = String::from_utf8_lossy(&expected_sha_out.stdout)
        .trim()
        .to_string();
    assert_eq!(expected_sha.len(), 64);

    let out = make_cmd(&[
        "check",
        "--frontend-plugin",
        "examples/plugins/tier1.toml",
        "--json",
        "--evidence",
        "examples/plugins/sample.kv",
    ])
    .output()
    .expect("run xiryu tier1 json evidence");
    let stdout = String::from_utf8_lossy(&out.stdout);
    let stderr = String::from_utf8_lossy(&out.stderr);
    assert_eq!(
        out.status.code(),
        Some(0),
        "stdout:\n{stdout}\nstderr:\n{stderr}"
    );
    let doc = parse_json(stdout.trim()).expect("valid json");
    let res = doc
        .get("results")
        .and_then(Json::as_array)
        .and_then(|a| a.first())
        .expect("one result");
    let ev = res.get("evidence").expect("evidence present");
    assert_eq!(
        ev.get("spec_sha256").and_then(Json::as_str),
        Some(expected_sha.as_str()),
        "Tier 1 evidence.spec_sha256 must match SHA-256 of original input sample.kv"
    );
}

#[test]
fn frontend_plugin_manifest_protected_from_output_overwrites() {
    let tmp = TempDir::new("plugin-manifest-overwrite");
    let manifest_copy = tmp.path.join("tier1.toml");
    let orig_bytes = fs::read(repo_root().join("examples/plugins/tier1.toml")).unwrap();
    fs::write(&manifest_copy, &orig_bytes).unwrap();
    let manifest_s = manifest_copy.to_str().unwrap();

    // check --emit-xry <manifest> must fail closed with exit 2 and leave manifest untouched.
    let out_emit = make_cmd(&[
        "check",
        "--frontend-plugin",
        manifest_s,
        "--emit-xry",
        manifest_s,
        "examples/plugins/sample.kv",
    ])
    .output()
    .expect("run check --emit-xry manifest");
    assert_eq!(
        out_emit.status.code(),
        Some(2),
        "stderr={}",
        String::from_utf8_lossy(&out_emit.stderr)
    );
    assert!(
        String::from_utf8_lossy(&out_emit.stderr).contains("would overwrite the input"),
        "stderr={}",
        String::from_utf8_lossy(&out_emit.stderr)
    );
    assert_eq!(fs::read(&manifest_copy).unwrap(), orig_bytes);

    // check --json-out <manifest> must fail closed with exit 2 and leave manifest untouched.
    let out_json = make_cmd(&[
        "check",
        "--frontend-plugin",
        manifest_s,
        "--json-out",
        manifest_s,
        "examples/plugins/sample.kv",
    ])
    .output()
    .expect("run check --json-out manifest");
    assert_eq!(
        out_json.status.code(),
        Some(2),
        "stderr={}",
        String::from_utf8_lossy(&out_json.stderr)
    );
    assert!(
        String::from_utf8_lossy(&out_json.stderr).contains("would overwrite the input"),
        "stderr={}",
        String::from_utf8_lossy(&out_json.stderr)
    );
    assert_eq!(fs::read(&manifest_copy).unwrap(), orig_bytes);

    // meta --json-out <manifest> must fail closed with exit 2 and leave manifest untouched.
    let out_meta = make_cmd(&[
        "meta",
        "--frontend-plugin",
        manifest_s,
        "--json-out",
        manifest_s,
        "examples/plugins/sample.kv",
    ])
    .output()
    .expect("run meta --json-out manifest");
    assert_eq!(
        out_meta.status.code(),
        Some(2),
        "stderr={}",
        String::from_utf8_lossy(&out_meta.stderr)
    );
    assert!(
        String::from_utf8_lossy(&out_meta.stderr).contains("would overwrite the input"),
        "stderr={}",
        String::from_utf8_lossy(&out_meta.stderr)
    );
    assert_eq!(fs::read(&manifest_copy).unwrap(), orig_bytes);
}

#[test]
fn tier2_emit_xry_suppressed_on_require_reference_truncation() {
    let tmp = TempDir::new("tier2-emit-trunc");
    let emit_path = tmp.path.join("out.xry");
    let out = make_cmd(&[
        "check",
        "--frontend-plugin",
        "examples/plugins/tier2.toml",
        "--reference-timeout",
        "0",
        "--require-reference",
        "--emit-xry",
        emit_path.to_str().unwrap(),
        "examples/plugins/sample.kv",
    ])
    .output()
    .expect("run tier2 truncated with --emit-xry");
    let stdout = String::from_utf8_lossy(&out.stdout);
    let stderr = String::from_utf8_lossy(&out.stderr);
    assert_eq!(out.status.code(), Some(3), "stdout:\n{stdout}\nstderr:\n{stderr}");
    assert!(stdout.contains("[xiryu] Result: INCONCLUSIVE"), "stdout:\n{stdout}");
    assert!(
        !emit_path.exists(),
        "out.xry must not be created when explicit exploration truncates under --require-reference"
    );

    // Direct API check_tier2_plugin_spec must return INCONCLUSIVE (exit 3) and omit `xry`.
    let manifest = xiryu_forge_rs::frontend_plugin_stdio::load_manifest(
        &repo_root().join("examples/plugins/tier2.toml"),
    )
    .expect("load tier2 manifest");
    let src = fs::read_to_string(repo_root().join("examples/plugins/sample.kv")).unwrap();
    let cfg = xiryu_forge_rs::solver::SolverConfig {
        cadical: PathBuf::from(cadical_env().expect("cadical required")),
        kernel: PathBuf::from(kernel_env().expect("kernel required")),
        threads: 1,
        skip_protocol_check: false,
        cancel: None,
        parent_cancel: None,
    };
    let (ok, resp, code) = xiryu_forge_rs::frontend_plugin_stdio::check_tier2_plugin_spec(
        &cfg,
        &manifest,
        &src,
        "sample.kv",
        None,
        Some(0.0),
        true,
        true,
        false,
    );
    assert!(ok && code == 3, "resp={resp:?}");
    assert_eq!(resp.get("status").and_then(Json::as_str), Some("INCONCLUSIVE"));
    assert_eq!(resp.get("phase").and_then(Json::as_str), Some("explicit_budget"));
    assert_eq!(resp.get("assurance").and_then(Json::as_str), Some("none"));
    assert!(
        resp.get("xry").is_none(),
        "xry must be omitted on non-verdict INCONCLUSIVE status: {resp:?}"
    );
}

#[test]
fn tier2_auto_steps_emits_final_horizon_xry_and_evidence() {
    let tmp = TempDir::new("tier2-auto-steps");
    let tr_py = tmp.path.join("ind_tr.py");
    let ref_py = tmp.path.join("ind_ref.py");
    let dummy_spec = tmp.path.join("ind.kv");
    fs::write(&dummy_spec, "induction\n").unwrap();

    fs::write(
        &tr_py,
        r#"import json, sys
req = json.loads(sys.stdin.read())
assert req["mode"] == "tier2" and req["op"] == "lower"
schema = """
[domain]
name = "auto_steps_ind_sm"
description = "Minimal induction domain for --auto-steps horizon parity"
default_mode = "induction"
allowed_modes = ["induction"]
default_steps = 0

[limits]
max_steps = 8
max_states = 8
max_enums = 4
max_enum_values = 8
max_flags = 4
max_ints = 0
max_int_width = 0
max_roles = 0
max_users = 0
max_records = 0
max_transitions = 8

[features]
state_machine = true
initial_required = true
roles = false
users = false
flags = false
vars = false
ints = false
enums = false
init = true
assume = false
actions = true
raw_trans = false
raw_forbid = true
raw_liveness = false
fairness = false
includes = false
stutter = false
default_fairness = "none"

[properties.invariant]
kind = "forbid"
params = [{ name = "cond", type = "expr" }]
expr = "not ({cond})"
"""
dsl = """
mode induction
steps 0
states s0, s1, bad1, bad2
initial s0
transition advance: s0 -> s1
transition leak: bad1 -> bad2
invariant state != bad2
"""
print(json.dumps({"protocol": "xiryu-frontend/v1", "ok": True, "schema_toml": schema, "dsl_text": dsl}))
"#,
    )
    .unwrap();

    fs::write(
        &ref_py,
        r#"import json, sys
req = json.loads(sys.stdin.read())
assert req["mode"] == "tier2" and req["op"] == "semantics"
sem = {
    "mode": "induction",
    "horizon": 0,
    "vars": [{"name": "wf_state", "kind": "enum", "values": ["st_s0", "st_s1", "st_bad1", "st_bad2"]}],
    "transitions": [
        {"name": "act_advance", "label": "advance", "rel": ["and", [["cur", "wf_state", "st_s0"], ["next", "wf_state", "st_s1"]]]},
        {"name": "act_leak", "label": "leak", "rel": ["and", [["cur", "wf_state", "st_bad1"], ["next", "wf_state", "st_bad2"]]]},
    ],
    "init": ["cur", "wf_state", "st_s0"],
    "assume": ["const", True],
    "bad": ["cur", "wf_state", "st_bad2"],
    "eventuallies": [],
    "always_eventuallies": [],
    "justices": [],
    "compassions": [],
}
print(json.dumps({"protocol": "xiryu-frontend/v1", "ok": True, "semantics": sem}))
"#,
    )
    .unwrap();

    let manifest = tmp.path.join("ind_tier2.toml");
    fs::write(
        &manifest,
        format!(
            "[plugin]\nprotocol = \"xiryu-frontend/v1\"\nmode = \"tier2\"\ndomain = \"auto_steps_ind_sm\"\ntranslator = [{py:?}, {tr:?}]\nreference = [{py:?}, {rf:?}]\n",
            py = python3(),
            tr = tr_py.to_string_lossy(),
            rf = ref_py.to_string_lossy(),
        ),
    )
    .unwrap();

    let emit_path = tmp.path.join("out.xry");
    let out = make_cmd(&[
        "check",
        "--frontend-plugin",
        manifest.to_str().unwrap(),
        "--auto-steps",
        "2",
        "--emit-xry",
        emit_path.to_str().unwrap(),
        "--json",
        "--evidence",
        dummy_spec.to_str().unwrap(),
    ])
    .output()
    .expect("run tier2 auto-steps");
    let stdout = String::from_utf8_lossy(&out.stdout);
    let stderr = String::from_utf8_lossy(&out.stderr);
    assert_eq!(out.status.code(), Some(0), "stdout:\n{stdout}\nstderr:\n{stderr}");
    assert!(
        stderr.contains("[xiryu] steps=0:"),
        "expected auto_steps_log retry line on stderr even in --json mode:\n{stderr}"
    );

    let doc = parse_json(stdout.trim()).expect("valid json");
    let res = doc
        .get("results")
        .and_then(Json::as_array)
        .and_then(|a| a.first())
        .expect("one result");
    assert_eq!(res.get("status").and_then(Json::as_str), Some("VERIFIED"));
    assert_eq!(res.get("steps").and_then(Json::as_i64), Some(1));

    let emitted = fs::read_to_string(&emit_path).expect("read emitted xry");
    assert!(
        emitted.contains("steps 1\n") || emitted.contains("steps 1\r\n"),
        "emitted .xry must record final auto-steps horizon (steps 1):\n{emitted}"
    );
    assert!(
        !emitted.contains("steps 0\n") && !emitted.contains("steps 0\r\n"),
        "emitted .xry must not keep initial horizon (steps 0):\n{emitted}"
    );

    // Rechecking the emitted .xry directly must reproduce VERIFIED (exit 0).
    let recheck = make_cmd(&["check", emit_path.to_str().unwrap()])
        .output()
        .expect("recheck emitted xry");
    assert_eq!(
        recheck.status.code(),
        Some(0),
        "recheck stdout:\n{}\nstderr:\n{}",
        String::from_utf8_lossy(&recheck.stdout),
        String::from_utf8_lossy(&recheck.stderr)
    );

    let ev = res.get("evidence").expect("evidence present");
    assert_eq!(ev.get("bound_steps").and_then(Json::as_i64), Some(1));
    let raw_ev = ev.to_json_string();
    assert!(
        !raw_ev.contains("steps_0_not_1step"),
        "evidence must be computed from final_steps=1, not initial steps=0: {raw_ev}"
    );
}

#[test]
fn failing_tier1_and_tier2_plugins_emit_failure_evidence() {
    let tmp = TempDir::new("r7-fail-ev");
    let spec = tmp.path.join("sample.kv");
    fs::write(&spec, "dummy input\n").unwrap();

    // 1. Tier 1 failing plugin
    let t1_fail = tmp.path.join("t1_fail.py");
    fs::write(
        &t1_fail,
        r#"import json, sys
print(json.dumps({"protocol": "xiryu-frontend/v1", "ok": False, "error_kind": "spec", "message": "bad syntax"}))
"#,
    )
    .unwrap();
    let t1_manifest = tmp.path.join("t1_fail.toml");
    fs::write(
        &t1_manifest,
        format!(
            "[plugin]\nprotocol = \"xiryu-frontend/v1\"\nmode = \"tier1\"\ncommand = [{py:?}, {sc:?}]\n",
            py = python3(),
            sc = t1_fail.to_string_lossy(),
        ),
    )
    .unwrap();

    let out1 = make_cmd(&[
        "check",
        "--frontend-plugin",
        t1_manifest.to_str().unwrap(),
        "--json",
        "--evidence",
        spec.to_str().unwrap(),
    ])
    .output()
    .expect("run failing tier1 plugin");
    let stdout1 = String::from_utf8_lossy(&out1.stdout);
    let stderr1 = String::from_utf8_lossy(&out1.stderr);
    assert_eq!(out1.status.code(), Some(2), "stdout={stdout1}\nstderr={stderr1}");
    let doc1 = parse_json(stdout1.trim()).expect("valid json");
    let res1 = doc1
        .get("results")
        .and_then(Json::as_array)
        .and_then(|a| a.first())
        .expect("one result");
    let ev1 = res1.get("evidence").expect("tier1 failure evidence present");
    assert_eq!(ev1.get("schema").and_then(Json::as_str), Some("xiryu-evidence/v1"));
    assert_eq!(ev1.get("kernel_certified").and_then(Json::as_bool), Some(false));
    assert_eq!(
        ev1.get("external_frontend")
            .and_then(|e| e.get("translation_validated"))
            .and_then(Json::as_bool),
        Some(false)
    );
    assert_eq!(
        ev1.get("frontend_plugin")
            .and_then(|p| p.get("mode"))
            .and_then(Json::as_str),
        Some("tier1")
    );
    assert!(
        ev1.get("spec_sha256")
            .and_then(Json::as_str)
            .is_some_and(|s| s.len() == 64),
        "expected spec_sha256: {ev1:?}"
    );

    // 2. Tier 2 failing plugin (DOMAIN MISMATCH between Path A and Path B)
    let tr_py = tmp.path.join("t2_tr.py");
    let rf_py = tmp.path.join("t2_rf.py");
    let sm_schema = include_str!("../../xiryu-forge/declarative_templates/state_machine.toml");
    fs::write(
        &tr_py,
        format!(
            r#"import json
schema = {schema:?}
dsl = """
mode bmc
steps 1
states s0, s1
initial s0
transition go: s0 -> s1
invariant state != s1
"""
print(json.dumps({{"protocol": "xiryu-frontend/v1", "ok": True, "schema_toml": schema, "dsl_text": dsl}}))
"#,
            schema = sm_schema,
        ),
    )
    .unwrap();
    fs::write(
        &rf_py,
        r#"import json, sys
sem = {
    "mode": "bmc",
    "horizon": 1,
    "vars": [{"name": "wf_state", "kind": "enum", "values": ["st_s0", "st_s1"]}],
    "transitions": [
        {"name": "act_go", "label": "go", "rel": ["and", [["cur", "wf_state", "st_s0"], ["next", "wf_state", "st_s0"]]]},
    ],
    "init": ["cur", "wf_state", "st_s0"],
    "assume": ["const", True],
    "bad": ["cur", "wf_state", "st_s1"],
    "eventuallies": [],
    "always_eventuallies": [],
    "justices": [],
    "compassions": [],
}
print(json.dumps({"protocol": "xiryu-frontend/v1", "ok": True, "semantics": sem}))
"#,
    )
    .unwrap();
    let t2_manifest = tmp.path.join("t2_fail.toml");
    fs::write(
        &t2_manifest,
        format!(
            "[plugin]\nprotocol = \"xiryu-frontend/v1\"\nmode = \"tier2\"\ndomain = \"mismatch_plug\"\ntranslator = [{py:?}, {tr:?}]\nreference = [{py:?}, {rf:?}]\n",
            py = python3(),
            tr = tr_py.to_string_lossy(),
            rf = rf_py.to_string_lossy(),
        ),
    )
    .unwrap();

    let out2 = make_cmd(&[
        "check",
        "--frontend-plugin",
        t2_manifest.to_str().unwrap(),
        "--json",
        "--evidence",
        spec.to_str().unwrap(),
    ])
    .output()
    .expect("run failing tier2 plugin");
    let stdout2 = String::from_utf8_lossy(&out2.stdout);
    let stderr2 = String::from_utf8_lossy(&out2.stderr);
    assert_eq!(out2.status.code(), Some(2), "stdout={stdout2}\nstderr={stderr2}");
    let doc2 = parse_json(stdout2.trim()).expect("valid json");
    let res2 = doc2
        .get("results")
        .and_then(Json::as_array)
        .and_then(|a| a.first())
        .expect("one result");
    assert_eq!(
        res2.get("status").and_then(Json::as_str),
        Some("DOMAIN MISMATCH"),
        "stdout2={stdout2}\nstderr2={stderr2}"
    );
    let ev2 = res2.get("evidence").expect("tier2 failure evidence present");
    assert_eq!(ev2.get("schema").and_then(Json::as_str), Some("xiryu-evidence/v1"));
    assert_eq!(
        ev2.get("surface").and_then(Json::as_str),
        Some("native_verified_domain")
    );
    assert_eq!(ev2.get("kernel_certified").and_then(Json::as_bool), Some(false));
    assert_eq!(
        ev2.get("stages")
            .and_then(|s| s.get("dsfl_translation"))
            .and_then(|t| t.get("tv_status"))
            .and_then(Json::as_str),
        Some("FAIL")
    );
    assert_eq!(
        ev2.get("stages")
            .and_then(|s| s.get("dsfl_translation"))
            .and_then(|t| t.get("evidence_kind"))
            .and_then(Json::as_str),
        Some("tv_counterexample")
    );
    assert_eq!(
        ev2.get("native_domain")
            .and_then(|nd| nd.get("translation_validated"))
            .and_then(Json::as_bool),
        Some(false)
    );
    assert_eq!(
        ev2.get("frontend_plugin")
            .and_then(|p| p.get("mode"))
            .and_then(Json::as_str),
        Some("tier2")
    );
    assert!(
        ev2.get("spec_sha256")
            .and_then(Json::as_str)
            .is_some_and(|s| s.len() == 64),
        "expected spec_sha256: {ev2:?}"
    );
}

#[test]
fn tier2_plugin_invalid_auto_steps_reports_unexecuted_solver_stages() {
    let manifest = repo_root().join("examples/plugins/tier2.toml");
    let spec = repo_root().join("examples/plugins/sample.kv");
    let out = make_cmd(&[
        "check",
        "--frontend-plugin",
        manifest.to_str().unwrap(),
        "--auto-steps",
        "4",
        "--json",
        "--evidence",
        spec.to_str().unwrap(),
    ])
    .output()
    .expect("run tier2 plugin with invalid --auto-steps");
    let stdout = String::from_utf8_lossy(&out.stdout);
    let stderr = String::from_utf8_lossy(&out.stderr);
    assert_eq!(out.status.code(), Some(2), "stdout={stdout}\nstderr={stderr}");

    let doc = parse_json(stdout.trim()).expect("valid json");
    let res = doc
        .get("results")
        .and_then(Json::as_array)
        .and_then(|a| a.first())
        .expect("one result");
    assert_eq!(res.get("status").and_then(Json::as_str), Some("ERROR"));
    let ev = res.get("evidence").expect("evidence present");
    assert_eq!(ev.get("kernel_certified").and_then(Json::as_bool), Some(false));
    assert_eq!(ev.get("scope_kind").and_then(Json::as_str), Some("no_verdict"));
    let stages = ev.get("stages").expect("stages present");
    assert_eq!(
        stages.get("dsfl_translation").and_then(|t| t.get("tv_status")).and_then(Json::as_str),
        Some("PASS")
    );
    assert_eq!(
        stages.get("cnf_encoding").and_then(|c| c.get("status")).and_then(Json::as_str),
        Some("not_run"),
        "{ev:?}"
    );
    assert_eq!(
        stages.get("solver").and_then(|s| s.get("status")).and_then(Json::as_str),
        Some("not_run"),
        "{ev:?}"
    );
}

#[test]
fn frontend_plugin_emit_xry_write_failure_emits_json_error_for_tier1_and_tier2() {
    let tmp = TempDir::new("r8-plugin-emit-err");
    let existing_dir = tmp.path.join("emit_target_dir");
    fs::create_dir_all(&existing_dir).unwrap();
    let spec = repo_root().join("examples/plugins/sample.kv");

    for (tier, manifest_rel) in [
        ("tier1", "examples/plugins/tier1.toml"),
        ("tier2", "examples/plugins/tier2.toml"),
    ] {
        let report = tmp.path.join(format!("report_{tier}.json"));
        fs::write(
            &report,
            r#"{"schema":"xiryu-domain-check/v1","exit_code":0,"stale":true}"#,
        )
        .unwrap();
        let manifest = repo_root().join(manifest_rel);
        let out = make_cmd(&[
            "check",
            "--frontend-plugin",
            manifest.to_str().unwrap(),
            "--emit-xry",
            existing_dir.to_str().unwrap(),
            "--json",
            "--json-out",
            report.to_str().unwrap(),
            "--evidence",
            spec.to_str().unwrap(),
        ])
        .output()
        .unwrap_or_else(|e| panic!("run {tier} emit-xry failure: {e}"));
        let stdout = String::from_utf8_lossy(&out.stdout);
        let stderr = String::from_utf8_lossy(&out.stderr);
        assert_eq!(
            out.status.code(),
            Some(2),
            "{tier}: stdout={stdout}\nstderr={stderr}"
        );
        let report_text = fs::read_to_string(&report).expect("read report.json");
        for (label, text) in [("stdout", stdout.trim()), ("report.json", report_text.trim())] {
            let doc = parse_json(text)
                .unwrap_or_else(|e| panic!("{tier}/{label} invalid json ({e}): {text}"));
            assert_eq!(
                doc.get("schema").and_then(Json::as_str),
                Some("xiryu-domain-check/v1"),
                "{tier}/{label}: {doc:?}"
            );
            assert_eq!(
                doc.get("exit_code").and_then(Json::as_i64),
                Some(2),
                "{tier}/{label}: {doc:?}"
            );
            assert!(
                doc.get("stale").is_none(),
                "{tier}/{label}: stale report was not overwritten"
            );
            let rec = doc
                .get("results")
                .and_then(Json::as_array)
                .and_then(|a| a.first())
                .expect("one result");
            assert_eq!(
                rec.get("status").and_then(Json::as_str),
                Some("ERROR"),
                "{tier}/{label}: {rec:?}"
            );
            assert_eq!(
                rec.get("exit_code").and_then(Json::as_i64),
                Some(2),
                "{tier}/{label}: {rec:?}"
            );
            assert!(
                rec.get("error")
                    .and_then(Json::as_str)
                    .is_some_and(|s| s.contains("--emit-xry")),
                "{tier}/{label}: {rec:?}"
            );
            let ev = rec.get("evidence").expect("evidence present");
            assert_eq!(
                ev.get("kernel_certified").and_then(Json::as_bool),
                Some(false),
                "{tier}/{label}: {ev:?}"
            );
            assert_eq!(
                ev.get("scope_kind").and_then(Json::as_str),
                Some("no_verdict"),
                "{tier}/{label}: {ev:?}"
            );
            let assumptions: Vec<&str> = ev
                .get("assumptions")
                .and_then(Json::as_array)
                .expect("assumptions array")
                .iter()
                .filter_map(Json::as_str)
                .collect();
            assert!(
                assumptions.contains(&"emit_xry_export_failed")
                    && assumptions.contains(&"no_verdict"),
                "{tier}/{label}: {assumptions:?}"
            );
        }
    }
}

#[test]
fn plugin_large_flat_json_array_fails_fast_on_node_budget() {
    use xiryu_forge_rs::frontend_plugin_impl::DefaultFrontendPluginEngine;
    use xiryu_forge_rs::frontend_plugin_spec::{
        FrontendPluginEngine, FrontendPluginError, PluginLimits, PluginRole,
    };

    let mut payload = String::with_capacity(400_016);
    payload.push_str("{\"a\":[");
    for i in 0..200_000 {
        if i > 0 {
            payload.push(',');
        }
        payload.push('0');
    }
    payload.push_str("]}");

    let limits = PluginLimits {
        max_json_nodes: 128,
        ..PluginLimits::default()
    };
    assert!(
        payload.len() < limits.max_stdout_bytes,
        "payload length {} should be below max_stdout_bytes {}",
        payload.len(),
        limits.max_stdout_bytes
    );

    let err = DefaultFrontendPluginEngine
        .parse_response_json(PluginRole::Tier1, payload.as_bytes(), &limits)
        .expect_err("large flat array must exceed json_nodes budget");
    assert_eq!(err.exit_code(), 2);
    assert!(
        matches!(
            err,
            FrontendPluginError::OutputLimitExceeded {
                role: PluginRole::Tier1,
                stream: "json_nodes",
                limit_bytes: 128,
            }
        ),
        "unexpected error: {err:?}"
    );
}

#[test]
fn plugin_deadline_clamps_sleep_and_rejects_expired_completion() {
    use xiryu_forge_rs::frontend_plugin_impl::DefaultFrontendPluginEngine;
    use xiryu_forge_rs::frontend_plugin_spec::{
        FrontendPluginEngine, FrontendPluginError, PluginCommand, PluginLimits, PluginRole,
        PluginRunner,
    };
    use xiryu_forge_rs::frontend_plugin_stdio::StdioPluginRunner;

    let tmp = TempDir::new("r13-deadline-clamp");
    let script = tmp.path.join("slow_valid_tier1.py");
    fs::write(
        &script,
        r#"import json, sys, time
_ = sys.stdin.read()
time.sleep(0.06)
print(json.dumps({
    "protocol": "xiryu-frontend/v1",
    "ok": True,
    "schema_toml": "[domain]\nname = \"late_sm\"\n",
    "dsl_text": "states s0\ninitial s0\n",
    "origin": "late-plugin/1.0",
}))
"#,
    )
    .unwrap();

    let limits = PluginLimits {
        timeout_ms: 25,
        ..PluginLimits::default()
    };
    let cmd = PluginCommand {
        argv: vec![python3(), script.to_string_lossy().into_owned()],
    };
    let mut runner = StdioPluginRunner::silent(Some(tmp.path.clone()));
    let output = runner
        .run(
            PluginRole::Tier1,
            &cmd,
            r#"{"protocol":"xiryu-frontend/v1","mode":"tier1","op":"compile","source":"","source_name":"s.kv"}"#,
            &limits,
        )
        .expect("runner should return timed-out output");

    assert!(output.timed_out, "expected timed_out=true, got {output:?}");
    assert!(
        output.exit_code.is_none(),
        "expected exit_code=None on timeout, got {:?}",
        output.exit_code
    );
    let err = DefaultFrontendPluginEngine
        .decode_tier1_output(&output, &limits)
        .expect_err("expired completion must be rejected as Timeout");
    assert_eq!(err.exit_code(), 2);
    assert!(
        matches!(
            err,
            FrontendPluginError::Timeout {
                role: PluginRole::Tier1,
                timeout_ms: 25,
            }
        ),
        "unexpected error: {err:?}"
    );
}

#[test]
fn tier1_diff_hashes_original_inputs_and_preserves_distinct_origins() {
    let sha256_file = |p: &Path| -> String {
        let out = Command::new(python3())
            .args([
                "-c",
                "import hashlib, pathlib, sys; print(hashlib.sha256(pathlib.Path(sys.argv[1]).read_bytes()).hexdigest())",
                p.to_str().unwrap(),
            ])
            .output()
            .expect("compute sha256");
        assert!(
            out.status.success(),
            "stderr: {}",
            String::from_utf8_lossy(&out.stderr)
        );
        let hex = String::from_utf8_lossy(&out.stdout).trim().to_string();
        assert_eq!(hex.len(), 64);
        hex
    };

    let sample_path = repo_root().join("examples/plugins/sample.kv");
    let sample_v2_path = repo_root().join("examples/plugins/sample_v2.kv");
    let expected_old_sha = sha256_file(&sample_path);
    let expected_new_sha = sha256_file(&sample_v2_path);
    assert_ne!(expected_old_sha, expected_new_sha);

    // 1. diff --json with examples/plugins/tier1.toml hashes original .kv inputs.
    let diff = make_cmd(&[
        "diff",
        "--frontend-plugin",
        "examples/plugins/tier1.toml",
        "--json",
        "examples/plugins/sample.kv",
        "examples/plugins/sample_v2.kv",
    ])
    .output()
    .expect("run tier1 diff --json");
    let d_out = String::from_utf8_lossy(&diff.stdout);
    let d_err = String::from_utf8_lossy(&diff.stderr);
    assert!(
        matches!(diff.status.code(), Some(0 | 1)),
        "diff exit {:?}\nstdout:\n{d_out}\nstderr:\n{d_err}",
        diff.status.code()
    );
    let d_doc = parse_json(d_out.trim()).expect("diff json");
    assert_eq!(
        d_doc.get("old_spec_sha256").and_then(Json::as_str),
        Some(expected_old_sha.as_str()),
        "old_spec_sha256 must match SHA-256 of sample.kv, got:\n{d_out}"
    );
    assert_eq!(
        d_doc.get("new_spec_sha256").and_then(Json::as_str),
        Some(expected_new_sha.as_str()),
        "new_spec_sha256 must match SHA-256 of sample_v2.kv, got:\n{d_out}"
    );

    // 2. Temporary Tier 1 plugin returning distinct origins preserves both in diff (JSON + text) and refine.
    let tmp = TempDir::new("r14-dual-origins");
    let plugin_dir = repo_root().join("examples/plugins");
    let script = tmp.path.join("dual_origin_tier1.py");
    fs::write(
        &script,
        format!(
            r#"import json, sys
sys.dont_write_bytecode = True
sys.path.insert(0, {plugin_dir:?})
import tier1_plugin

req = json.loads(sys.stdin.read())
name = req.get("source_name", "")
dsl_text = tier1_plugin.lower_kv(req.get("source", ""))
origin = "origin-new/2.0" if (name.endswith("sample_v2.kv") or name.endswith("req.kv")) else "origin-old/1.0"
print(json.dumps({{
    "protocol": "xiryu-frontend/v1",
    "ok": True,
    "schema_toml": tier1_plugin.SCHEMA_TOML,
    "dsl_text": dsl_text,
    "origin": origin,
}}))
"#,
            plugin_dir = plugin_dir.to_string_lossy()
        ),
    )
    .unwrap();
    let manifest = tmp.path.join("dual_origin.toml");
    fs::write(
        &manifest,
        format!(
            "[plugin]\nprotocol = \"xiryu-frontend/v1\"\nmode = \"tier1\"\ncommand = [\"{}\", \"-B\", \"{}\"]\n",
            python3().replace('\\', "\\\\").replace('"', "\\\""),
            script.to_string_lossy().replace('\\', "\\\\").replace('"', "\\\""),
        ),
    )
    .unwrap();

    // diff --json
    let diff_json = make_cmd(&[
        "diff",
        "--frontend-plugin",
        manifest.to_str().unwrap(),
        "--json",
        "examples/plugins/sample.kv",
        "examples/plugins/sample_v2.kv",
    ])
    .output()
    .expect("run dual-origin diff --json");
    let dj_out = String::from_utf8_lossy(&diff_json.stdout);
    let dj_err = String::from_utf8_lossy(&diff_json.stderr);
    assert!(
        matches!(diff_json.status.code(), Some(0 | 1)),
        "dual-origin diff --json exit {:?}\nstdout:\n{dj_out}\nstderr:\n{dj_err}",
        diff_json.status.code()
    );
    let dj_doc = parse_json(dj_out.trim()).expect("dual-origin diff json");
    let origins: Vec<&str> = dj_doc
        .get("frontend_origins")
        .and_then(Json::as_array)
        .expect("frontend_origins array")
        .iter()
        .map(|v| v.as_str().expect("origin string"))
        .collect();
    assert_eq!(origins, vec!["origin-new/2.0", "origin-old/1.0"], "{dj_out}");
    let unmodeled = dj_doc
        .get("unmodeled")
        .and_then(Json::as_str)
        .expect("unmodeled string");
    assert!(
        unmodeled.contains("origin-new/2.0") && unmodeled.contains("origin-old/1.0"),
        "unmodeled must contain both origins: {unmodeled}"
    );

    // diff text
    let diff_txt = make_cmd(&[
        "diff",
        "--frontend-plugin",
        manifest.to_str().unwrap(),
        "examples/plugins/sample.kv",
        "examples/plugins/sample_v2.kv",
    ])
    .output()
    .expect("run dual-origin diff text");
    let dt_out = String::from_utf8_lossy(&diff_txt.stdout);
    let dt_err = String::from_utf8_lossy(&diff_txt.stderr);
    assert!(
        matches!(diff_txt.status.code(), Some(0 | 1)),
        "dual-origin diff text exit {:?}\nstdout:\n{dt_out}\nstderr:\n{dt_err}",
        diff_txt.status.code()
    );
    let assurance_line = dt_out
        .lines()
        .find(|l| l.starts_with("[xiryu] Assurance:"))
        .expect("assurance line");
    let scope_line = dt_out
        .lines()
        .find(|l| l.starts_with("[xiryu] Scope:"))
        .expect("scope line");
    assert!(
        assurance_line.contains("origin-new/2.0") && assurance_line.contains("origin-old/1.0"),
        "Assurance line must contain both origins: {assurance_line}"
    );
    assert!(
        scope_line.contains("origin-new/2.0") && scope_line.contains("origin-old/1.0"),
        "Scope line must contain both origins: {scope_line}"
    );

    // refine with distinct origins for design vs requirement
    let design_kv = tmp.path.join("design.kv");
    let req_kv = tmp.path.join("req.kv");
    let sample_bytes = fs::read(&sample_path).unwrap();
    fs::write(&design_kv, &sample_bytes).unwrap();
    fs::write(&req_kv, &sample_bytes).unwrap();
    let map_path = tmp.path.join("map.txt");
    fs::write(
        &map_path,
        "state := case (state == s0) -> s0 | (state == s1) -> s1\nok := ok\n",
    )
    .unwrap();
    let refine = make_cmd(&[
        "refine",
        "--frontend-plugin",
        manifest.to_str().unwrap(),
        design_kv.to_str().unwrap(),
        req_kv.to_str().unwrap(),
        map_path.to_str().unwrap(),
    ])
    .output()
    .expect("run dual-origin refine");
    let r_out = String::from_utf8_lossy(&refine.stdout);
    let r_err = String::from_utf8_lossy(&refine.stderr);
    assert_eq!(
        refine.status.code(),
        Some(0),
        "refine stdout:\n{r_out}\nstderr:\n{r_err}"
    );
    assert!(r_out.contains("REFINES"), "{r_out}");
    assert!(
        r_out.contains("origin-new/2.0") && r_out.contains("origin-old/1.0"),
        "refine output must disclose both origins:\n{r_out}"
    );
}

#[test]
fn plugin_early_stdin_close_with_exit_zero_fails_closed() {
    use xiryu_forge_rs::frontend_plugin_spec::{
        FrontendPluginError, PluginCommand, PluginLimits, PluginRole, PluginRunner,
    };
    use xiryu_forge_rs::frontend_plugin_stdio::StdioPluginRunner;

    let tmp = TempDir::new("r15-early-stdin-close");
    let script = tmp.path.join("early_close_tier1.py");
    fs::write(
        &script,
        r#"import json, sys
sys.stdin.close()
print(json.dumps({
    "protocol": "xiryu-frontend/v1",
    "ok": True,
    "schema_toml": "[domain]\nname = \"early_close_sm\"\n",
    "dsl_text": "states s0\ninitial s0\n",
    "origin": "early-close/1.0",
}))
sys.stdout.flush()
"#,
    )
    .unwrap();

    let cmd = PluginCommand {
        argv: vec![
            python3(),
            "-B".to_string(),
            script.to_string_lossy().into_owned(),
        ],
    };
    let large_source = "a".repeat(2 * 1024 * 1024);
    let request = format!(
        r#"{{"protocol":"xiryu-frontend/v1","mode":"tier1","op":"compile","source":"{large_source}","source_name":"big.kv"}}"#
    );
    let mut runner = StdioPluginRunner::silent(Some(tmp.path.clone()));
    let err = runner
        .run(PluginRole::Tier1, &cmd, &request, &PluginLimits::default())
        .expect_err("early stdin close with exit 0 must fail closed");
    assert_eq!(err.exit_code(), 2);
    assert!(
        matches!(err, FrontendPluginError::Io { ref detail } if detail.contains("failed writing request to tier1 plugin stdin")),
        "unexpected error: {err:?}"
    );
}

#[test]
fn plugin_grandchild_holding_stdout_open_fails_closed() {
    use xiryu_forge_rs::frontend_plugin_spec::{
        FrontendPluginError, PluginCommand, PluginLimits, PluginRole, PluginRunner,
    };
    use xiryu_forge_rs::frontend_plugin_stdio::StdioPluginRunner;

    let tmp = TempDir::new("r15-grandchild-stdout");
    let script = tmp.path.join("grandchild_stdout_tier1.py");
    fs::write(
        &script,
        r#"import json, subprocess, sys
_ = sys.stdin.read()
subprocess.Popen(
    [sys.executable, "-B", "-c", "import time; time.sleep(5)"],
    stdin=subprocess.DEVNULL,
    stdout=sys.stdout,
    stderr=subprocess.DEVNULL,
)
print(json.dumps({
    "protocol": "xiryu-frontend/v1",
    "ok": True,
    "schema_toml": "[domain]\nname = \"grandchild_stdout_sm\"\n",
    "dsl_text": "states s0\ninitial s0\n",
    "origin": "grandchild-stdout/1.0",
}))
sys.stdout.flush()
"#,
    )
    .unwrap();

    let cmd = PluginCommand {
        argv: vec![
            python3(),
            "-B".to_string(),
            script.to_string_lossy().into_owned(),
        ],
    };
    let request = r#"{"protocol":"xiryu-frontend/v1","mode":"tier1","op":"compile","source":"","source_name":"s.kv"}"#;
    let mut runner = StdioPluginRunner::silent(Some(tmp.path.clone()));
    let err = runner
        .run(PluginRole::Tier1, &cmd, request, &PluginLimits::default())
        .expect_err("grandchild holding stdout open after exit 0 must fail closed");
    assert_eq!(err.exit_code(), 2);
    assert!(
        matches!(err, FrontendPluginError::Io { ref detail } if detail.contains("tier1 plugin stdout did not close cleanly before drain timeout")),
        "unexpected error: {err:?}"
    );
}

#[test]
fn plugin_grandchild_holding_stdin_open_terminates_group_and_fails_closed() {
    use xiryu_forge_rs::frontend_plugin_spec::{
        FrontendPluginError, PluginCommand, PluginLimits, PluginRole, PluginRunner,
    };
    use xiryu_forge_rs::frontend_plugin_stdio::StdioPluginRunner;

    let tmp = TempDir::new("r16-grandchild-stdin");
    let pid_file = tmp.path.join("grandchild.pid");
    let script = tmp.path.join("grandchild_stdin_tier1.py");
    fs::write(
        &script,
        r#"import json, subprocess, sys
child = subprocess.Popen(
    [sys.executable, "-B", "-c", "import time; time.sleep(5)"],
    stdin=0,
    stdout=subprocess.DEVNULL,
    stderr=subprocess.DEVNULL,
)
with open(sys.argv[1], "w", encoding="utf-8") as fh:
    fh.write(str(child.pid))
print(json.dumps({
    "protocol": "xiryu-frontend/v1",
    "ok": True,
    "schema_toml": "[domain]\nname = \"grandchild_stdin_sm\"\n",
    "dsl_text": "states s0\ninitial s0\n",
    "origin": "grandchild-stdin/1.0",
}))
sys.stdout.flush()
"#,
    )
    .unwrap();

    let cmd = PluginCommand {
        argv: vec![
            python3(),
            "-B".to_string(),
            script.to_string_lossy().into_owned(),
            pid_file.to_string_lossy().into_owned(),
        ],
    };
    let large_source = "a".repeat(2 * 1024 * 1024);
    let request = format!(
        r#"{{"protocol":"xiryu-frontend/v1","mode":"tier1","op":"compile","source":"{large_source}","source_name":"big.kv"}}"#
    );
    let mut runner = StdioPluginRunner::silent(Some(tmp.path.clone()));
    let err = runner
        .run(PluginRole::Tier1, &cmd, &request, &PluginLimits::default())
        .expect_err("grandchild holding stdin open after exit 0 must fail closed");
    assert_eq!(err.exit_code(), 2);
    assert!(
        matches!(err, FrontendPluginError::Io { ref detail } if detail.contains("tier1 plugin request delivery did not finish cleanly")),
        "unexpected error: {err:?}"
    );

    #[cfg(unix)]
    {
        extern "C" {
            fn kill(pid: i32, sig: i32) -> i32;
        }
        let pid_str = fs::read_to_string(&pid_file).expect("grandchild pid file written");
        let pid: i32 = pid_str.trim().parse().expect("valid grandchild pid");
        assert!(pid > 0, "unexpected pid: {pid}");

        let is_alive = |p: i32| -> bool {
            // Treat zombie processes on Linux as terminated even if PID 1 hasn't reaped them yet.
            if let Ok(stat) = fs::read_to_string(format!("/proc/{p}/stat")) {
                if let Some(after_comm) = stat.rsplit_once(") ").map(|(_, rest)| rest) {
                    if after_comm.starts_with('Z') {
                        return false;
                    }
                }
            }
            // SAFETY: signal 0 only checks whether the process exists.
            unsafe { kill(p, 0) == 0 }
        };

        let deadline = std::time::Instant::now() + std::time::Duration::from_secs(2);
        while is_alive(pid) && std::time::Instant::now() < deadline {
            std::thread::sleep(std::time::Duration::from_millis(25));
        }
        assert!(
            !is_alive(pid),
            "grandchild pid {pid} should have been terminated with the plugin process group"
        );
    }
}

#[test]
fn tier2_sample_plugin_frames_flag_declared_after_step() {
    let tmp = TempDir::new("tier2-late-flag-frame");
    let kv = tmp.path.join("late_flag.kv");
    fs::write(
        &kv,
        "steps 1\nstates s0, s1\ninitial s0\nstep wait: s0 -> s0\nflag ok\nstep go: s0 -> s1 set ok\ninvariant state != s1 or ok\n",
    )
    .unwrap();

    let out = make_cmd(&[
        "check",
        "--frontend-plugin",
        "examples/plugins/tier2.toml",
        "--json",
        kv.to_str().unwrap(),
    ])
    .output()
    .expect("run xiryu tier2 check with flag declared after step");
    let stdout = String::from_utf8_lossy(&out.stdout);
    let stderr = String::from_utf8_lossy(&out.stderr);
    assert_eq!(
        out.status.code(),
        Some(0),
        "stdout:\n{stdout}\nstderr:\n{stderr}"
    );
    assert!(
        !stderr.contains("DOMAIN MISMATCH") && !stdout.contains("DOMAIN MISMATCH"),
        "unexpected DOMAIN MISMATCH:\nstdout:\n{stdout}\nstderr:\n{stderr}"
    );
    let doc = parse_json(stdout.trim()).expect("valid json");
    let res = doc
        .get("results")
        .and_then(Json::as_array)
        .and_then(|a| a.first())
        .expect("one result");
    assert_eq!(res.get("status").and_then(Json::as_str), Some("VERIFIED"));
}

#[test]
fn tier2_capability_resolves_reordered_enum_labels_by_value() {
    let tmp = TempDir::new("tier2-reordered-enum");
    let tr_py = repo_root().join("examples/plugins/tier2_translator.py");
    let ref_py = repo_root().join("examples/plugins/tier2_reference.py");
    let wrapper_py = tmp.path.join("reordered_reference.py");
    fs::write(
        &wrapper_py,
        format!(
            r#"import importlib.util
import json
import sys

sys.dont_write_bytecode = True
spec = importlib.util.spec_from_file_location("tier2_reference", {ref_py:?})
mod = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mod)

req = json.loads(sys.stdin.read())
sem = mod.build_semantics(req.get("source", ""))
for var in sem["vars"]:
    if var["name"] == "wf_state":
        var["values"] = list(reversed(var["values"]))
sys.stdout.write(json.dumps({{"protocol": mod.PROTOCOL, "ok": True, "semantics": sem}}) + "\n")
sys.stdout.flush()
"#,
            ref_py = ref_py.to_string_lossy(),
        ),
    )
    .unwrap();

    let manifest = tmp.path.join("reordered_tier2.toml");
    fs::write(
        &manifest,
        format!(
            "[plugin]\nprotocol = \"xiryu-frontend/v1\"\nmode = \"tier2\"\ndomain = \"sample_kv_sm\"\ntranslator = [{py:?}, {tr:?}]\nreference = [{py:?}, \"-B\", {rf:?}]\n",
            py = python3(),
            tr = tr_py.to_string_lossy(),
            rf = wrapper_py.to_string_lossy(),
        ),
    )
    .unwrap();

    let out = make_cmd(&[
        "capability",
        "--frontend-plugin",
        manifest.to_str().unwrap(),
        "--capability",
        "go",
        "--json",
        "examples/plugins/sample.kv",
    ])
    .output()
    .expect("run xiryu tier2 capability with reordered enum values");
    let stdout = String::from_utf8_lossy(&out.stdout);
    let stderr = String::from_utf8_lossy(&out.stderr);
    assert_eq!(
        out.status.code(),
        Some(0),
        "stdout:\n{stdout}\nstderr:\n{stderr}"
    );
    let doc = parse_json(stdout.trim()).expect("capability json");
    let witness = doc
        .get("checks")
        .and_then(Json::as_array)
        .and_then(|a| a.first())
        .and_then(|c| c.get("witness"))
        .and_then(Json::as_array)
        .expect("capability witness trace");
    assert_eq!(witness.len(), 2, "expected 2-step trace, got:\n{stdout}");
    let start_state = witness[0]
        .get("state")
        .and_then(|s| s.get("state"))
        .and_then(Json::as_str);
    let end_state = witness[1]
        .get("state")
        .and_then(|s| s.get("state"))
        .and_then(Json::as_str);
    assert_eq!(
        start_state,
        Some("s0"),
        "expected witness to start in s0, got:\n{stdout}"
    );
    assert_eq!(
        end_state,
        Some("s1"),
        "expected witness to end in s1, got:\n{stdout}"
    );
    assert_eq!(
        witness[1].get("action").and_then(Json::as_str),
        Some("go"),
        "expected action go, got:\n{stdout}"
    );
}

#[test]
fn tier2_rejects_non_leading_frontend_origin_annotation_key() {
    let tmp = TempDir::new("tier2-non-leading-origin");
    let tr_py = repo_root().join("examples/plugins/tier2_translator.py");
    let ref_py = repo_root().join("examples/plugins/tier2_reference.py");
    let wrapper_py = tmp.path.join("annotated_translator.py");
    fs::write(
        &wrapper_py,
        format!(
            r#"import importlib.util
import json
import sys

sys.dont_write_bytecode = True
spec = importlib.util.spec_from_file_location("tier2_translator", {tr_py:?})
mod = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mod)

annotation_line = sys.argv[1]
req = json.loads(sys.stdin.read())
dsl_text = mod.lower_kv(req.get("source", ""))
assert "invariant " in dsl_text
dsl_text = dsl_text.replace("invariant ", f"{{annotation_line}}\ninvariant ", 1)
sys.stdout.write(json.dumps({{
    "protocol": mod.PROTOCOL,
    "ok": True,
    "schema_toml": mod.SCHEMA_TOML,
    "dsl_text": dsl_text,
}}) + "\n")
sys.stdout.flush()
"#,
            tr_py = tr_py.to_string_lossy(),
        ),
    )
    .unwrap();

    let write_manifest = |label: &str, annotation_line: &str| -> PathBuf {
        let manifest = tmp.path.join(format!("{label}.toml"));
        fs::write(
            &manifest,
            format!(
                "[plugin]\nprotocol = \"xiryu-frontend/v1\"\nmode = \"tier2\"\ndomain = \"sample_kv_sm\"\ntranslator = [{py:?}, \"-B\", {tr:?}, {ann:?}]\nreference = [{py:?}, {rf:?}]\n",
                py = python3(),
                tr = wrapper_py.to_string_lossy(),
                ann = annotation_line,
                rf = ref_py.to_string_lossy(),
            ),
        )
        .unwrap();
        manifest
    };

    // 1. Quoted literal containing `x.frontend.origin:` is NOT an annotation key -> VERIFIED (exit 0).
    let quoted_manifest = write_manifest(
        "quoted_literal",
        "#: id: P1 src: \"foo x.frontend.origin: bar\"",
    );
    let q_out = make_cmd(&[
        "check",
        "--frontend-plugin",
        quoted_manifest.to_str().unwrap(),
        "--json",
        "examples/plugins/sample.kv",
    ])
    .output()
    .expect("run xiryu tier2 check with quoted literal");
    let q_stdout = String::from_utf8_lossy(&q_out.stdout);
    let q_stderr = String::from_utf8_lossy(&q_out.stderr);
    assert_eq!(
        q_out.status.code(),
        Some(0),
        "quoted literal should pass:\nstdout:\n{q_stdout}\nstderr:\n{q_stderr}"
    );
    assert!(
        !q_stderr.contains("TIER CONFLICT") && !q_stdout.contains("TIER CONFLICT"),
        "unexpected TIER CONFLICT on quoted literal:\nstdout:\n{q_stdout}\nstderr:\n{q_stderr}"
    );
    let q_doc = parse_json(q_stdout.trim()).expect("valid json");
    let q_res = q_doc
        .get("results")
        .and_then(Json::as_array)
        .and_then(|a| a.first())
        .expect("one result");
    assert_eq!(
        q_res.get("status").and_then(Json::as_str),
        Some("VERIFIED"),
        "quoted literal should yield VERIFIED:\nstdout:\n{q_stdout}\nstderr:\n{q_stderr}"
    );

    // 2. Non-leading `x.frontend.origin:` annotation key MUST fail closed with TIER CONFLICT (exit 2).
    let bad_manifest = write_manifest(
        "non_leading_origin",
        "#: id: P1 x.frontend.origin: generator",
    );
    let out = make_cmd(&[
        "check",
        "--frontend-plugin",
        bad_manifest.to_str().unwrap(),
        "examples/plugins/sample.kv",
    ])
    .output()
    .expect("run xiryu tier2 check with non-leading origin key");
    let stdout = String::from_utf8_lossy(&out.stdout);
    let stderr = String::from_utf8_lossy(&out.stderr);
    assert_eq!(
        out.status.code(),
        Some(2),
        "non-leading x.frontend.origin key must fail closed:\nstdout:\n{stdout}\nstderr:\n{stderr}"
    );
    assert!(
        stderr.contains("TIER CONFLICT") || stdout.contains("TIER CONFLICT"),
        "expected TIER CONFLICT for non-leading x.frontend.origin key:\nstdout:\n{stdout}\nstderr:\n{stderr}"
    );
    assert!(
        !stdout.contains("VERIFIED"),
        "non-leading x.frontend.origin key must not return VERIFIED:\nstdout:\n{stdout}\nstderr:\n{stderr}"
    );
}

#[test]
fn tier2_meta_overwrites_stale_report_on_violation_and_marks_generated_xry() {
    let tmp = TempDir::new("tier2-meta-r21");
    let report_path = tmp.path.join("report.json");

    // 1. Run meta on the safe Tier 2 sample -> VERIFIED, generated .xry source labeling.
    let ok_out = make_cmd(&[
        "meta",
        "--frontend-plugin",
        "examples/plugins/tier2.toml",
        "--json-out",
        report_path.to_str().unwrap(),
        "examples/plugins/sample.kv",
    ])
    .output()
    .expect("run xiryu tier2 meta on sample.kv");
    let ok_stdout = String::from_utf8_lossy(&ok_out.stdout);
    let ok_stderr = String::from_utf8_lossy(&ok_out.stderr);
    assert!(
        matches!(ok_out.status.code(), Some(0 | 1)),
        "expected exit 0 or 1 on sample.kv:\nstdout:\n{ok_stdout}\nstderr:\n{ok_stderr}"
    );
    assert!(
        ok_stdout.contains("[meta] Base spec: VERIFIED"),
        "expected VERIFIED base spec on sample.kv:\nstdout:\n{ok_stdout}"
    );
    assert!(
        ok_stdout.contains("(generated .xry)"),
        "expected console mutant location to label generated .xry:\nstdout:\n{ok_stdout}"
    );
    assert!(
        !ok_stdout.contains("sample.kv:7:"),
        "console mutant location must not be misattributed to bare sample.kv:7:\nstdout:\n{ok_stdout}"
    );
    let ok_text = fs::read_to_string(&report_path).expect("read VERIFIED report.json");
    let ok_doc = parse_json(ok_text.trim()).expect("parse VERIFIED report.json");
    assert_eq!(
        ok_doc.get("base_status").and_then(Json::as_str),
        Some("VERIFIED"),
        "report:\n{ok_text}"
    );
    let mutants = ok_doc
        .get("weakening_mutants")
        .and_then(Json::as_array)
        .expect("weakening_mutants array");
    assert!(!mutants.is_empty(), "expected at least one weakening mutant:\n{ok_text}");
    for m in mutants {
        let label = m.get("label").and_then(Json::as_str).unwrap_or("");
        assert!(
            label.contains("(generated .xry)"),
            "expected mutant label to reference (generated .xry), got: {label:?}"
        );
        assert!(
            !label.contains("sample.kv:7:"),
            "mutant label must not attribute generated line to bare sample.kv:7: {label:?}"
        );
    }

    // 2. Rerun against a violating copy reusing the exact same --json-out path.
    let bad_kv = tmp.path.join("bad.kv");
    let sample_text = fs::read_to_string(repo_root().join("examples/plugins/sample.kv"))
        .expect("read sample.kv");
    let bad_text = sample_text.replace("invariant state != s1 or ok", "invariant ok");
    assert_ne!(sample_text, bad_text, "expected invariant replacement to apply");
    fs::write(&bad_kv, bad_text).expect("write bad.kv");

    let bad_out = make_cmd(&[
        "meta",
        "--frontend-plugin",
        "examples/plugins/tier2.toml",
        "--json-out",
        report_path.to_str().unwrap(),
        bad_kv.to_str().unwrap(),
    ])
    .output()
    .expect("run xiryu tier2 meta on bad.kv");
    let bad_stdout = String::from_utf8_lossy(&bad_out.stdout);
    let bad_stderr = String::from_utf8_lossy(&bad_out.stderr);
    assert_eq!(
        bad_out.status.code(),
        Some(1),
        "expected exit 1 (VIOLATION) on bad.kv:\nstdout:\n{bad_stdout}\nstderr:\n{bad_stderr}"
    );
    assert!(
        bad_stdout.contains("[meta] Base spec: VIOLATION"),
        "expected VIOLATION base spec on bad.kv:\nstdout:\n{bad_stdout}"
    );
    let bad_report_text = fs::read_to_string(&report_path).expect("read overwritten report.json");
    let bad_doc = parse_json(bad_report_text.trim()).expect("parse overwritten report.json");
    assert_eq!(
        bad_doc.get("base_status").and_then(Json::as_str),
        Some("VIOLATION"),
        "stale report was not overwritten:\n{bad_report_text}"
    );
    assert!(
        bad_doc.get("weakening_mutants").is_none(),
        "failure report must replace stale VERIFIED report:\n{bad_report_text}"
    );
    assert_eq!(
        bad_doc.get("assurance").and_then(Json::as_str),
        Some("none"),
        "expected assurance field on failure report:\n{bad_report_text}"
    );
    assert!(
        bad_doc.get("unmodeled").and_then(Json::as_str).is_some(),
        "expected unmodeled field on failure report:\n{bad_report_text}"
    );
    assert_eq!(
        bad_doc.get("source").and_then(Json::as_str),
        Some("bad.kv"),
        "expected source field on failure report:\n{bad_report_text}"
    );
    let fp = bad_doc
        .get("frontend_plugin")
        .expect("frontend_plugin present on failure report");
    assert_eq!(fp.get("protocol").and_then(Json::as_str), Some("xiryu-frontend/v1"));
    assert_eq!(fp.get("mode").and_then(Json::as_str), Some("tier2"));
    assert_eq!(fp.get("domain").and_then(Json::as_str), Some("sample_kv_sm"));
    assert_eq!(
        bad_doc
            .get("native_domain")
            .and_then(|nd| nd.get("present"))
            .and_then(Json::as_bool),
        Some(true),
        "expected native_domain evidence on failure report:\n{bad_report_text}"
    );
}

#[test]
fn tier2_meta_records_no_mutant_failure_in_json_report() {
    let tmp = TempDir::new("tier2-meta-no-mutants-r22");
    let tr_py = tmp.path.join("nomut_tr.py");
    let ref_py = tmp.path.join("nomut_ref.py");
    let spec_path = tmp.path.join("nomut.kv");
    let report_path = tmp.path.join("report.json");
    fs::write(&spec_path, "const\n").unwrap();
    fs::write(
        &report_path,
        "{\"stale\":true,\"base_status\":\"VERIFIED\",\"assurance\":\"native_domain+tv\"}\n",
    )
    .unwrap();

    fs::write(
        &tr_py,
        r#"import json, sys
sys.dont_write_bytecode = True
req = json.loads(sys.stdin.read())
assert req["mode"] == "tier2" and req["op"] == "lower"
schema = """
[domain]
name = "no_mutant_sm"
description = "Constant state machine with no mutable transitions"
default_mode = "bmc"
allowed_modes = ["bmc"]
default_steps = 1

[limits]
max_steps = 4
max_states = 4
max_enums = 4
max_enum_values = 4
max_flags = 4
max_ints = 0
max_int_width = 0
max_roles = 0
max_users = 0
max_records = 0
max_transitions = 4

[features]
state_machine = false
initial_required = false
roles = false
users = false
flags = true
vars = false
ints = false
enums = false
init = true
assume = false
actions = true
raw_trans = false
raw_forbid = true
raw_liveness = false
fairness = false
includes = false
stutter = false
default_fairness = "none"

[properties.invariant]
kind = "forbid"
params = [{ name = "cond", type = "expr" }]
expr = "not ({cond})"
"""
dsl = """
mode bmc
steps 1
flags ok
action stay:
invariant not ok
"""
print(json.dumps({"protocol": "xiryu-frontend/v1", "ok": True, "schema_toml": schema, "dsl_text": dsl}))
"#,
    )
    .unwrap();

    fs::write(
        &ref_py,
        r#"import json, sys
sys.dont_write_bytecode = True
req = json.loads(sys.stdin.read())
assert req["mode"] == "tier2" and req["op"] == "semantics"
sem = {
    "mode": "bmc",
    "horizon": 1,
    "vars": [{"name": "flg_ok", "kind": "bool", "values": [True, False]}],
    "transitions": [
        {
            "name": "act_stay",
            "label": "stay",
            "rel": [
                "or",
                [
                    ["and", [["cur", "flg_ok", True], ["next", "flg_ok", True]]],
                    ["and", [["cur", "flg_ok", False], ["next", "flg_ok", False]]],
                ],
            ],
        },
    ],
    "init": ["cur", "flg_ok", False],
    "assume": ["const", True],
    "bad": ["cur", "flg_ok", True],
    "eventuallies": [],
    "always_eventuallies": [],
    "justices": [],
    "compassions": [],
}
print(json.dumps({"protocol": "xiryu-frontend/v1", "ok": True, "semantics": sem}))
"#,
    )
    .unwrap();

    let manifest = tmp.path.join("nomut_tier2.toml");
    fs::write(
        &manifest,
        format!(
            "[plugin]\nprotocol = \"xiryu-frontend/v1\"\nmode = \"tier2\"\ndomain = \"no_mutant_sm\"\ntranslator = [{py:?}, \"-B\", {tr:?}]\nreference = [{py:?}, \"-B\", {rf:?}]\n",
            py = python3(),
            tr = tr_py.to_string_lossy(),
            rf = ref_py.to_string_lossy(),
        ),
    )
    .unwrap();

    let out = make_cmd(&[
        "meta",
        "--frontend-plugin",
        manifest.to_str().unwrap(),
        "--json-out",
        report_path.to_str().unwrap(),
        spec_path.to_str().unwrap(),
    ])
    .output()
    .expect("run xiryu tier2 meta with zero mutants");
    let stdout = String::from_utf8_lossy(&out.stdout);
    let stderr = String::from_utf8_lossy(&out.stderr);
    assert_eq!(
        out.status.code(),
        Some(1),
        "expected exit 1 on no-mutant meta failure:\nstdout:\n{stdout}\nstderr:\n{stderr}"
    );
    assert!(
        stdout.contains("[meta] Base spec: VERIFIED"),
        "expected VERIFIED base spec:\nstdout:\n{stdout}"
    );
    assert!(
        stdout.contains("[meta] FAIL: no mutants generated"),
        "expected no-mutants failure log:\nstdout:\n{stdout}"
    );
    assert!(
        stdout.contains("mutation audit failed without generating mutants"),
        "expected Scope line to report mutation audit failure:\nstdout:\n{stdout}"
    );
    assert!(
        stdout.contains("[xiryu] Assurance: none"),
        "expected none assurance on failed meta audit:\nstdout:\n{stdout}"
    );

    let report_text = fs::read_to_string(&report_path).expect("read overwritten report.json");
    let doc = parse_json(report_text.trim()).expect("parse overwritten report.json");
    assert!(
        doc.get("stale").is_none(),
        "stale report must be overwritten:\n{report_text}"
    );
    assert_eq!(
        doc.get("base_status").and_then(Json::as_str),
        Some("VERIFIED"),
        "report:\n{report_text}"
    );
    assert_eq!(
        doc.get("meta_status").and_then(Json::as_str),
        Some("FAILED"),
        "report:\n{report_text}"
    );
    let meta_error = doc
        .get("meta_error")
        .and_then(Json::as_str)
        .unwrap_or("");
    assert!(
        !meta_error.is_empty() && meta_error.contains("no mutants generated"),
        "expected non-empty meta_error explaining no mutants generated, got {meta_error:?} in:\n{report_text}"
    );
    assert_eq!(
        doc.get("assurance").and_then(Json::as_str),
        Some("none"),
        "report:\n{report_text}"
    );
    assert_eq!(
        doc.get("frontend_plugin")
            .and_then(|fp| fp.get("mode"))
            .and_then(Json::as_str),
        Some("tier2"),
        "report:\n{report_text}"
    );
    assert_eq!(
        doc.get("native_domain")
            .and_then(|nd| nd.get("present"))
            .and_then(Json::as_bool),
        Some(true),
        "report:\n{report_text}"
    );
}

#[test]
fn tier2_meta_check_properties_zero_checks_marks_failed_and_none_assurance() {
    let tmp = TempDir::new("tier2-meta-check-props-zero-checks-r23");
    let tr_py = tmp.path.join("nomut_tr.py");
    let ref_py = tmp.path.join("nomut_ref.py");
    let spec_path = tmp.path.join("nomut.kv");
    let report_path = tmp.path.join("report.json");
    fs::write(&spec_path, "const\n").unwrap();

    fs::write(
        &tr_py,
        r#"import json, sys
sys.dont_write_bytecode = True
req = json.loads(sys.stdin.read())
assert req["mode"] == "tier2" and req["op"] == "lower"
schema = """
[domain]
name = "no_mutant_sm"
description = "Constant state machine with no mutable transitions"
default_mode = "bmc"
allowed_modes = ["bmc"]
default_steps = 1

[limits]
max_steps = 4
max_states = 4
max_enums = 4
max_enum_values = 4
max_flags = 4
max_ints = 0
max_int_width = 0
max_roles = 0
max_users = 0
max_records = 0
max_transitions = 4

[features]
state_machine = false
initial_required = false
roles = false
users = false
flags = true
vars = false
ints = false
enums = false
init = true
assume = false
actions = true
raw_trans = false
raw_forbid = true
raw_liveness = false
fairness = false
includes = false
stutter = false
default_fairness = "none"

[properties.invariant]
kind = "forbid"
params = [{ name = "cond", type = "expr" }]
expr = "not ({cond})"
"""
dsl = """
mode bmc
steps 1
flags ok
action stay:
invariant not ok
"""
print(json.dumps({"protocol": "xiryu-frontend/v1", "ok": True, "schema_toml": schema, "dsl_text": dsl}))
"#,
    )
    .unwrap();

    fs::write(
        &ref_py,
        r#"import json, sys
sys.dont_write_bytecode = True
req = json.loads(sys.stdin.read())
assert req["mode"] == "tier2" and req["op"] == "semantics"
sem = {
    "mode": "bmc",
    "horizon": 1,
    "vars": [{"name": "flg_ok", "kind": "bool", "values": [True, False]}],
    "transitions": [
        {
            "name": "act_stay",
            "label": "stay",
            "rel": [
                "or",
                [
                    ["and", [["cur", "flg_ok", True], ["next", "flg_ok", True]]],
                    ["and", [["cur", "flg_ok", False], ["next", "flg_ok", False]]],
                ],
            ],
        },
    ],
    "init": ["cur", "flg_ok", False],
    "assume": ["const", True],
    "bad": ["cur", "flg_ok", True],
    "eventuallies": [],
    "always_eventuallies": [],
    "justices": [],
    "compassions": [],
}
print(json.dumps({"protocol": "xiryu-frontend/v1", "ok": True, "semantics": sem}))
"#,
    )
    .unwrap();

    let manifest = tmp.path.join("nomut_tier2.toml");
    fs::write(
        &manifest,
        format!(
            "[plugin]\nprotocol = \"xiryu-frontend/v1\"\nmode = \"tier2\"\ndomain = \"no_mutant_sm\"\ntranslator = [{py:?}, \"-B\", {tr:?}]\nreference = [{py:?}, \"-B\", {rf:?}]\n",
            py = python3(),
            tr = tr_py.to_string_lossy(),
            rf = ref_py.to_string_lossy(),
        ),
    )
    .unwrap();

    let out = make_cmd(&[
        "meta",
        "--frontend-plugin",
        manifest.to_str().unwrap(),
        "--check-properties",
        "--json-out",
        report_path.to_str().unwrap(),
        spec_path.to_str().unwrap(),
    ])
    .output()
    .expect("run xiryu tier2 meta with --check-properties and zero checks");
    let stdout = String::from_utf8_lossy(&out.stdout);
    let stderr = String::from_utf8_lossy(&out.stderr);
    assert_eq!(
        out.status.code(),
        Some(1),
        "expected exit 1 on zero-checks meta failure:\nstdout:\n{stdout}\nstderr:\n{stderr}"
    );
    assert!(
        stdout.contains("[meta] Base spec: VERIFIED"),
        "expected VERIFIED base spec:\nstdout:\n{stdout}"
    );
    assert!(
        stdout.contains("[meta] FAIL: no checks executed"),
        "expected no-checks-executed failure log:\nstdout:\n{stdout}"
    );
    assert!(
        stdout.contains("mutation audit failed without executing checks"),
        "expected Scope line to say without executing checks:\nstdout:\n{stdout}"
    );
    assert!(
        stdout.contains("[xiryu] Assurance: none"),
        "expected none assurance on zero-checks meta audit:\nstdout:\n{stdout}"
    );

    let report_text = fs::read_to_string(&report_path).expect("read report.json");
    let doc = parse_json(report_text.trim()).expect("parse report.json");
    assert_eq!(
        doc.get("meta_status").and_then(Json::as_str),
        Some("FAILED"),
        "report:\n{report_text}"
    );
    let meta_error = doc
        .get("meta_error")
        .and_then(Json::as_str)
        .unwrap_or("");
    assert!(
        meta_error.contains("no checks executed"),
        "expected meta_error containing 'no checks executed', got {meta_error:?} in:\n{report_text}"
    );
    assert_eq!(
        doc.get("assurance").and_then(Json::as_str),
        Some("none"),
        "report:\n{report_text}"
    );
    assert_eq!(
        doc.get("frontend_plugin")
            .and_then(|fp| fp.get("mode"))
            .and_then(Json::as_str),
        Some("tier2"),
        "report:\n{report_text}"
    );
    assert_eq!(
        doc.get("native_domain")
            .and_then(|nd| nd.get("present"))
            .and_then(Json::as_bool),
        Some(true),
        "report:\n{report_text}"
    );

    if let Json::Object(ref entries) = doc {
        let mut seen = std::collections::BTreeSet::new();
        for (k, _) in entries {
            assert!(
                seen.insert(k.as_str()),
                "duplicate top-level JSON key {k:?} in:\n{report_text}"
            );
        }
    } else {
        panic!("expected top-level JSON object in:\n{report_text}");
    }
}

#[test]
fn unsandboxed_warning_caps_long_argv_to_max_diagnostic_chars() {
    let tmp = TempDir::new("warn-cap");
    let plugin_py = tmp.path.join("cap_tier1.py");
    let spec_path = tmp.path.join("cap.kv");
    fs::write(&spec_path, "placeholder\n").unwrap();

    fs::write(
        &plugin_py,
        r#"import json, sys
sys.dont_write_bytecode = True
req = json.loads(sys.stdin.read())
assert req["mode"] == "tier1" and req["op"] == "compile"
schema = """
[domain]
name = "cap_warn_sm"
description = "Minimal tier1 schema for warning cap test"
default_mode = "bmc"
allowed_modes = ["bmc"]
default_steps = 1

[limits]
max_steps = 4
max_states = 4
max_enums = 4
max_enum_values = 4
max_flags = 4
max_ints = 0
max_int_width = 0
max_roles = 0
max_users = 0
max_records = 0
max_transitions = 4

[features]
state_machine = false
initial_required = false
roles = false
users = false
flags = true
vars = false
ints = false
enums = false
init = true
assume = false
actions = true
raw_trans = false
raw_forbid = true
raw_liveness = false
fairness = false
includes = false
stutter = false
default_fairness = "none"

[properties.invariant]
kind = "forbid"
params = [{ name = "cond", type = "expr" }]
expr = "not ({cond})"
"""
dsl = """
mode bmc
steps 1
flags ok
action stay:
invariant not ok
"""
print(json.dumps({"protocol": "xiryu-frontend/v1", "ok": True, "origin": "cap-warn-plugin/1.0", "schema_toml": schema, "dsl_text": dsl}))
"#,
    )
    .unwrap();

    let long_arg = "a".repeat(200);
    let manifest = tmp.path.join("cap_tier1.toml");
    fs::write(
        &manifest,
        format!(
            "[plugin]\nprotocol = \"xiryu-frontend/v1\"\nmode = \"tier1\"\ncommand = [{py:?}, \"-B\", {sc:?}, \"--extra\", {extra:?}]\n[limits]\nmax_diagnostic_chars = 48\n",
            py = python3(),
            sc = plugin_py.to_string_lossy(),
            extra = long_arg,
        ),
    )
    .unwrap();

    let out = make_cmd(&[
        "check",
        "--frontend-plugin",
        manifest.to_str().unwrap(),
        spec_path.to_str().unwrap(),
    ])
    .output()
    .expect("run xiryu with long argv and max_diagnostic_chars = 48");
    let stdout = String::from_utf8_lossy(&out.stdout);
    let stderr = String::from_utf8_lossy(&out.stderr);
    assert_eq!(
        out.status.code(),
        Some(0),
        "stdout:\n{stdout}\nstderr:\n{stderr}"
    );
    assert!(
        stdout.contains("[xiryu] Result: VERIFIED"),
        "stdout:\n{stdout}"
    );

    let head = "[xiryu] WARNING: unsandboxed external stdio plugin execution (tier1): ";
    let tail = " (xiryu provides no OS sandbox";
    let warn_line = stderr
        .lines()
        .find(|line| line.starts_with(head))
        .unwrap_or_else(|| panic!("missing unsandboxed warning line in stderr:\n{stderr}"));
    let rest = warn_line.strip_prefix(head).unwrap();
    let end = rest
        .rfind(tail)
        .unwrap_or_else(|| panic!("missing suffix marker in warning line: {warn_line:?}"));
    let cmd = &rest[..end];
    assert!(
        cmd.chars().count() <= 48,
        "expected capped command <= 48 chars, got {}: {cmd:?}",
        cmd.chars().count()
    );
    assert!(
        !cmd.chars().any(|c| c.is_control()),
        "capped command contained control char: {cmd:?}"
    );
    assert!(
        !stderr.contains(&"a".repeat(60)),
        "stderr leaked uncapped long argv:\n{stderr}"
    );
}

#[test]
fn tier2_check_zero_bmc_steps_still_validates_transitions() {
    let tmp = TempDir::new("tier2-zero-bmc-tv");
    let tr_py = tmp.path.join("zero_bmc_translator.py");
    let ref_py = tmp.path.join("zero_bmc_reference.py");
    let spec_path = tmp.path.join("zero.kv");
    fs::write(&spec_path, "placeholder\n").unwrap();

    fs::write(
        &tr_py,
        r#"import json, sys
sys.dont_write_bytecode = True
req = json.loads(sys.stdin.read())
assert req["mode"] == "tier2" and req["op"] == "lower"
schema = """\
[domain]
name = "zero_bmc_tv_sm"
description = "Minimal tier2 BMC-0 state machine for transition TV regression"
default_mode = "bmc"
allowed_modes = ["bmc"]
default_steps = 0

[limits]
max_steps = 4
max_states = 4
max_enums = 4
max_enum_values = 4
max_flags = 4
max_ints = 0
max_int_width = 0
max_roles = 0
max_users = 0
max_records = 0
max_transitions = 4

[features]
state_machine = true
initial_required = true
roles = false
users = false
flags = true
vars = false
ints = false
enums = false
init = true
assume = false
actions = true
raw_trans = false
raw_forbid = true
raw_liveness = false
fairness = false
includes = false
stutter = false
default_fairness = "none"

[properties.invariant]
kind = "forbid"
params = [{ name = "cond", type = "expr" }]
expr = "not ({cond})"
"""
dsl = """\
mode bmc
steps 0
states s0, s1
initial s0
flags ok
transition go: s0 -> s1 set ok
invariant state != s1 or ok
"""
print(json.dumps({"protocol": "xiryu-frontend/v1", "ok": True, "schema_toml": schema, "dsl_text": dsl}))
"#,
    )
    .unwrap();

    fs::write(
        &ref_py,
        r#"import json, sys
sys.dont_write_bytecode = True
req = json.loads(sys.stdin.read())
assert req["mode"] == "tier2" and req["op"] == "semantics"
sem = {
    "mode": "bmc",
    "horizon": 0,
    "vars": [
        {"name": "wf_state", "kind": "enum", "values": ["st_s0", "st_s1"]},
        {"name": "flg_ok", "kind": "bool", "values": [True, False]},
    ],
    "transitions": [
        {
            "name": "act_go",
            "label": "go",
            "rel": [
                "and",
                [
                    ["cur", "wf_state", "st_s0"],
                    ["next", "wf_state", "st_s1"],
                    ["next", "flg_ok", False],
                ],
            ],
        }
    ],
    "init": ["and", [["cur", "wf_state", "st_s0"], ["cur", "flg_ok", False]]],
    "assume": ["const", True],
    "bad": [
        "not",
        ["or", [["not", ["cur", "wf_state", "st_s1"]], ["cur", "flg_ok", True]]],
    ],
    "eventuallies": [],
    "always_eventuallies": [],
    "justices": [],
    "compassions": [],
}
print(json.dumps({"protocol": "xiryu-frontend/v1", "ok": True, "semantics": sem}))
"#,
    )
    .unwrap();

    let manifest = tmp.path.join("zero_bmc_tier2.toml");
    fs::write(
        &manifest,
        format!(
            "[plugin]\nprotocol = \"xiryu-frontend/v1\"\nmode = \"tier2\"\ndomain = \"zero_bmc_tv_sm\"\ntranslator = [{py:?}, \"-B\", {tr:?}]\nreference = [{py:?}, \"-B\", {rf:?}]\n",
            py = python3(),
            tr = tr_py.to_string_lossy(),
            rf = ref_py.to_string_lossy(),
        ),
    )
    .unwrap();

    let out = make_cmd(&[
        "check",
        "--frontend-plugin",
        manifest.to_str().unwrap(),
        spec_path.to_str().unwrap(),
    ])
    .output()
    .expect("run xiryu tier2 zero-bmc check");
    let stdout = String::from_utf8_lossy(&out.stdout);
    let stderr = String::from_utf8_lossy(&out.stderr);
    assert_eq!(
        out.status.code(),
        Some(2),
        "expected exit 2 (DOMAIN MISMATCH), got {:?}\nstdout:\n{stdout}\nstderr:\n{stderr}",
        out.status.code()
    );
    assert!(
        stdout.contains("DOMAIN MISMATCH") || stderr.contains("DOMAIN MISMATCH"),
        "stdout:\n{stdout}\nstderr:\n{stderr}"
    );
    assert!(
        !stdout.contains("Result: VERIFIED"),
        "must not report VERIFIED when transition semantics disagree:\nstdout:\n{stdout}"
    );

    let jout = make_cmd(&[
        "check",
        "--frontend-plugin",
        manifest.to_str().unwrap(),
        "--json",
        "--evidence",
        spec_path.to_str().unwrap(),
    ])
    .output()
    .expect("run xiryu tier2 zero-bmc check --json");
    let jstdout = String::from_utf8_lossy(&jout.stdout);
    let jstderr = String::from_utf8_lossy(&jout.stderr);
    assert_eq!(
        jout.status.code(),
        Some(2),
        "expected exit 2 (DOMAIN MISMATCH) for --json, got {:?}\nstdout:\n{jstdout}\nstderr:\n{jstderr}",
        jout.status.code()
    );
    let doc = parse_json(jstdout.trim()).expect("valid json");
    let res = doc
        .get("results")
        .and_then(Json::as_array)
        .and_then(|a| a.first())
        .expect("one result");
    assert_eq!(
        res.get("status").and_then(Json::as_str),
        Some("DOMAIN MISMATCH"),
        "json:\n{jstdout}"
    );
    assert_eq!(res.get("exit_code").and_then(Json::as_i64), Some(2));
    assert!(
        res.get("error")
            .or_else(|| res.get("message"))
            .and_then(Json::as_str)
            .is_some_and(|m| m.contains("DOMAIN MISMATCH")),
        "json:\n{jstdout}"
    );
    let ev = res.get("evidence").expect("evidence present");
    assert_eq!(ev.get("kernel_certified").and_then(Json::as_bool), Some(false));
    assert_eq!(
        ev.get("stages")
            .and_then(|s| s.get("dsfl_translation"))
            .and_then(|t| t.get("tv_status"))
            .and_then(Json::as_str),
        Some("FAIL")
    );
    assert_eq!(
        ev.get("native_domain")
            .and_then(|nd| nd.get("translation_validated"))
            .and_then(Json::as_bool),
        Some(false)
    );
    assert!(
        !repo_root().join("examples/plugins/__pycache__").exists(),
        "examples/plugins/__pycache__ must not exist"
    );
}

#[test]
fn tier2_violation_hint_and_timeout_trace_kind() {
    // 1. Timeout override under --require-reference must preserve translator_trace.kind == "counterexample".
    let timeout_out = make_cmd(&[
        "check",
        "--frontend-plugin",
        "examples/plugins/tier2.toml",
        "--reference-timeout",
        "0",
        "--require-reference",
        "--json",
        "examples/plugins/sample_v2.kv",
    ])
    .output()
    .expect("run xiryu tier2 timeout override");
    let t_stdout = String::from_utf8_lossy(&timeout_out.stdout);
    let t_stderr = String::from_utf8_lossy(&timeout_out.stderr);
    assert_eq!(
        timeout_out.status.code(),
        Some(3),
        "stdout:\n{t_stdout}\nstderr:\n{t_stderr}"
    );
    let t_doc = parse_json(t_stdout.trim()).expect("valid timeout json");
    let t_res = t_doc
        .get("results")
        .and_then(Json::as_array)
        .and_then(|a| a.first())
        .expect("one result");
    assert_eq!(
        t_res.get("status").and_then(Json::as_str),
        Some("INCONCLUSIVE"),
        "json:\n{t_stdout}"
    );
    assert_eq!(
        t_res.get("phase").and_then(Json::as_str),
        Some("explicit_budget"),
        "json:\n{t_stdout}"
    );
    assert_eq!(
        t_res
            .get("translator_trace")
            .and_then(|tr| tr.get("kind"))
            .and_then(Json::as_str),
        Some("counterexample"),
        "timeout override must preserve original counterexample kind, json:\n{t_stdout}"
    );

    // 2. VIOLATION with null witness must point hint at translator_trace (not "read the witness").
    let viol_out = make_cmd(&[
        "check",
        "--frontend-plugin",
        "examples/plugins/tier2.toml",
        "--json",
        "examples/plugins/sample_v2.kv",
    ])
    .output()
    .expect("run xiryu tier2 violation");
    let v_stdout = String::from_utf8_lossy(&viol_out.stdout);
    let v_stderr = String::from_utf8_lossy(&viol_out.stderr);
    assert_eq!(
        viol_out.status.code(),
        Some(1),
        "stdout:\n{v_stdout}\nstderr:\n{v_stderr}"
    );
    let v_doc = parse_json(v_stdout.trim()).expect("valid violation json");
    let v_res = v_doc
        .get("results")
        .and_then(Json::as_array)
        .and_then(|a| a.first())
        .expect("one result");
    assert_eq!(
        v_res.get("status").and_then(Json::as_str),
        Some("VIOLATION"),
        "json:\n{v_stdout}"
    );
    assert_eq!(
        v_res.get("witness"),
        Some(&Json::Null),
        "tier2 violation must keep witness null, json:\n{v_stdout}"
    );
    assert_eq!(
        v_res
            .get("translator_trace")
            .and_then(|tr| tr.get("kind"))
            .and_then(Json::as_str),
        Some("counterexample"),
        "json:\n{v_stdout}"
    );
    let hint = v_res
        .get("hint")
        .and_then(Json::as_str)
        .expect("hint present");
    assert!(
        hint.contains("translator_trace") && !hint.contains("read the witness"),
        "unexpected hint: {hint:?}\njson:\n{v_stdout}"
    );

    assert!(
        !repo_root().join("examples/plugins/__pycache__").exists(),
        "examples/plugins/__pycache__ must not exist"
    );
}

#[test]
fn tier2_check_scope_and_json_disclose_external_plugin() {
    let out = make_cmd(&[
        "check",
        "--frontend-plugin",
        "examples/plugins/tier2.toml",
        "examples/plugins/sample.kv",
    ])
    .output()
    .expect("run xiryu tier2 text");
    let stdout = String::from_utf8_lossy(&out.stdout);
    let stderr = String::from_utf8_lossy(&out.stderr);
    assert_eq!(out.status.code(), Some(0), "stdout:\n{stdout}\nstderr:\n{stderr}");
    assert!(stdout.contains("[xiryu] Result: VERIFIED"), "stdout:\n{stdout}");

    let assurance_line = stdout
        .lines()
        .find(|l| l.starts_with("[xiryu] Assurance:"))
        .expect("Assurance line present");
    assert!(
        assurance_line.contains("native_domain+tv+explore"),
        "assurance_line={assurance_line}"
    );
    assert!(
        assurance_line.contains("[domain: sample_kv_sm]"),
        "assurance_line={assurance_line}"
    );
    assert!(
        !assurance_line.contains("native domain frontend lowered directly"),
        "assurance_line={assurance_line}"
    );
    assert!(
        !assurance_line.contains("independent source-syntax BSemantics"),
        "assurance_line={assurance_line}"
    );
    assert!(
        assurance_line.contains("external Tier 2 plugin"),
        "assurance_line={assurance_line}"
    );
    assert!(
        assurance_line.contains("distinct commands do not prove independent implementations"),
        "assurance_line={assurance_line}"
    );

    let scope_line = stdout
        .lines()
        .find(|l| l.starts_with("[xiryu] Scope:"))
        .expect("Scope line present");
    assert!(
        !scope_line.contains("native domain frontend lowered directly"),
        "scope_line={scope_line}"
    );
    assert!(
        !scope_line.contains("independent source-syntax BSemantics"),
        "scope_line={scope_line}"
    );
    assert!(
        scope_line.contains("external Tier 2 plugin"),
        "scope_line={scope_line}"
    );
    assert!(
        scope_line.contains("distinct commands do not prove independent implementations"),
        "scope_line={scope_line}"
    );

    let jout = make_cmd(&[
        "check",
        "--frontend-plugin",
        "examples/plugins/tier2.toml",
        "--json",
        "examples/plugins/sample.kv",
    ])
    .output()
    .expect("run xiryu tier2 json without evidence");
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
    assert_eq!(
        res.get("assurance").and_then(Json::as_str),
        Some("native_domain+tv+explore")
    );
    let jscope = res.get("scope").and_then(Json::as_str).expect("scope present");
    assert!(
        !jscope.contains("native domain frontend lowered directly"),
        "scope={jscope}"
    );
    assert!(
        !jscope.contains("independent source-syntax BSemantics"),
        "scope={jscope}"
    );
    assert!(jscope.contains("external Tier 2 plugin"), "scope={jscope}");
    assert!(
        jscope.contains("distinct commands do not prove independent implementations"),
        "scope={jscope}"
    );
    let junmodeled = res
        .get("unmodeled")
        .and_then(Json::as_str)
        .expect("unmodeled present");
    assert!(
        junmodeled.contains("correlated bugs") && junmodeled.contains("shared declarative parser"),
        "unmodeled={junmodeled}"
    );
    assert!(
        res.get("evidence").is_none(),
        "test must run without --evidence"
    );
    let fp = res
        .get("frontend_plugin")
        .expect("frontend_plugin metadata present even without --evidence");
    assert_eq!(
        fp.get("protocol").and_then(Json::as_str),
        Some("xiryu-frontend/v1")
    );
    assert_eq!(fp.get("mode").and_then(Json::as_str), Some("tier2"));
    assert_eq!(fp.get("domain").and_then(Json::as_str), Some("sample_kv_sm"));
    assert_eq!(fp.get("sandboxed").and_then(Json::as_bool), Some(false));
    assert_eq!(
        fp.get("distinct_commands").and_then(Json::as_bool),
        Some(true)
    );
    assert!(
        !repo_root().join("examples/plugins/__pycache__").exists(),
        "examples/plugins/__pycache__ must not exist"
    );
}

#[test]
fn tier2_error_json_without_evidence_preserves_frontend_plugin() {
    let tmp = TempDir::new("tier2-err-no-ev");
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
        "--json",
        "examples/plugins/sample.kv",
    ])
    .output()
    .expect("run xiryu tier2 faulty json without evidence");
    let stdout = String::from_utf8_lossy(&out.stdout);
    let stderr = String::from_utf8_lossy(&out.stderr);
    assert_eq!(out.status.code(), Some(2), "stdout:\n{stdout}\nstderr:\n{stderr}");
    let doc = parse_json(stdout.trim()).expect("valid json");
    let res = doc
        .get("results")
        .and_then(Json::as_array)
        .and_then(|a| a.first())
        .expect("one result");
    assert_eq!(
        res.get("status").and_then(Json::as_str),
        Some("DOMAIN MISMATCH")
    );
    assert_eq!(res.get("exit_code").and_then(Json::as_i64), Some(2));
    assert!(res.get("error").and_then(Json::as_str).is_some(), "{stdout}");
    assert!(res.get("evidence").is_none(), "must run without --evidence");
    let fp = res
        .get("frontend_plugin")
        .expect("frontend_plugin metadata must be preserved on error records without --evidence");
    assert_eq!(
        fp.get("protocol").and_then(Json::as_str),
        Some("xiryu-frontend/v1")
    );
    assert_eq!(fp.get("mode").and_then(Json::as_str), Some("tier2"));
    assert_eq!(fp.get("domain").and_then(Json::as_str), Some("sample_kv_sm"));
    assert_eq!(fp.get("sandboxed").and_then(Json::as_bool), Some(false));
    assert_eq!(
        fp.get("distinct_commands").and_then(Json::as_bool),
        Some(true)
    );
    assert!(
        !repo_root().join("examples/plugins/__pycache__").exists(),
        "examples/plugins/__pycache__ must not exist"
    );
}

#[test]
fn tier1_and_tier2_refine_violation_print_disclosures() {
    let tmp = TempDir::new("refine-violation-disclosures");
    let map_path = tmp.path.join("map.txt");
    fs::write(
        &map_path,
        "state := case (state == s0) -> s0 | (state == s1) -> s1\nok := ok\n",
    )
    .unwrap();

    let t1 = make_cmd(&[
        "refine",
        "--frontend-plugin",
        "examples/plugins/tier1.toml",
        "examples/plugins/sample_v2.kv",
        "examples/plugins/sample.kv",
        map_path.to_str().unwrap(),
    ])
    .output()
    .expect("run tier1 refine violation");
    let t1_out = String::from_utf8_lossy(&t1.stdout);
    let t1_err = String::from_utf8_lossy(&t1.stderr);
    assert_eq!(
        t1.status.code(),
        Some(1),
        "tier1 stdout:\n{t1_out}\nstderr:\n{t1_err}"
    );
    assert!(t1_out.contains("REFINEMENT VIOLATION"), "tier1 stdout:\n{t1_out}");
    assert!(t1_out.contains("[xiryu] Assurance:"), "tier1 stdout:\n{t1_out}");
    assert!(t1_out.contains("[xiryu] Scope:"), "tier1 stdout:\n{t1_out}");
    assert!(t1_out.contains("sample-kv-frontend/1.0"), "tier1 stdout:\n{t1_out}");

    let t2 = make_cmd(&[
        "refine",
        "--frontend-plugin",
        "examples/plugins/tier2.toml",
        "examples/plugins/sample_v2.kv",
        "examples/plugins/sample.kv",
        map_path.to_str().unwrap(),
    ])
    .output()
    .expect("run tier2 refine violation");
    let t2_out = String::from_utf8_lossy(&t2.stdout);
    let t2_err = String::from_utf8_lossy(&t2.stderr);
    assert_eq!(
        t2.status.code(),
        Some(1),
        "tier2 stdout:\n{t2_out}\nstderr:\n{t2_err}"
    );
    assert!(t2_out.contains("REFINEMENT VIOLATION"), "tier2 stdout:\n{t2_out}");
    assert!(t2_out.contains("[xiryu] Assurance:"), "tier2 stdout:\n{t2_out}");
    assert!(t2_out.contains("[xiryu] Scope:"), "tier2 stdout:\n{t2_out}");
    assert!(t2_out.contains("sample_kv_sm"), "tier2 stdout:\n{t2_out}");
    assert!(t2_out.contains("1-step DRAT TV"), "tier2 stdout:\n{t2_out}");
    assert!(
        !repo_root().join("examples/plugins/__pycache__").exists(),
        "examples/plugins/__pycache__ must not exist"
    );
}

#[test]
fn tier2_tv_failure_on_bad_preserves_completed_obligations_checked() {
    let tmp = TempDir::new("tier2-tv-fail-obs");
    let tr_py = tmp.path.join("bad_obs_translator.py");
    let ref_py = tmp.path.join("bad_obs_reference.py");
    let spec_path = tmp.path.join("obs.kv");
    fs::write(&spec_path, "placeholder\n").unwrap();

    fs::write(
        &tr_py,
        r#"import json, sys
sys.dont_write_bytecode = True
req = json.loads(sys.stdin.read())
assert req["mode"] == "tier2" and req["op"] == "lower"
schema = """\
[domain]
name = "tv_fail_obs_sm"
description = "Minimal tier2 state machine where Path B disagrees only on bad"
default_mode = "bmc"
allowed_modes = ["bmc"]
default_steps = 1

[limits]
max_steps = 4
max_states = 4
max_enums = 4
max_enum_values = 4
max_flags = 4
max_ints = 0
max_int_width = 0
max_roles = 0
max_users = 0
max_records = 0
max_transitions = 4

[features]
state_machine = true
initial_required = true
roles = false
users = false
flags = true
vars = false
ints = false
enums = false
init = true
assume = false
actions = true
raw_trans = false
raw_forbid = true
raw_liveness = false
fairness = false
includes = false
stutter = false
default_fairness = "none"

[properties.invariant]
kind = "forbid"
params = [{ name = "cond", type = "expr" }]
expr = "not ({cond})"
"""
dsl = """\
mode bmc
steps 1
states s0, s1
initial s0
flags ok
transition go: s0 -> s1 set ok
invariant state != s1 or ok
"""
print(json.dumps({"protocol": "xiryu-frontend/v1", "ok": True, "schema_toml": schema, "dsl_text": dsl}))
"#,
    )
    .unwrap();

    fs::write(
        &ref_py,
        r#"import json, sys
sys.dont_write_bytecode = True
req = json.loads(sys.stdin.read())
assert req["mode"] == "tier2" and req["op"] == "semantics"
sem = {
    "mode": "bmc",
    "horizon": 1,
    "vars": [
        {"name": "wf_state", "kind": "enum", "values": ["st_s0", "st_s1"]},
        {"name": "flg_ok", "kind": "bool", "values": [True, False]},
    ],
    "transitions": [
        {
            "name": "act_go",
            "label": "go",
            "rel": [
                "and",
                [
                    ["cur", "wf_state", "st_s0"],
                    ["next", "wf_state", "st_s1"],
                    ["next", "flg_ok", True],
                ],
            ],
        }
    ],
    "init": ["and", [["cur", "wf_state", "st_s0"], ["cur", "flg_ok", False]]],
    "assume": ["const", True],
    "bad": ["const", True],
    "eventuallies": [],
    "always_eventuallies": [],
    "justices": [],
    "compassions": [],
}
print(json.dumps({"protocol": "xiryu-frontend/v1", "ok": True, "semantics": sem}))
"#,
    )
    .unwrap();

    let manifest = tmp.path.join("tv_fail_obs_tier2.toml");
    fs::write(
        &manifest,
        format!(
            "[plugin]\nprotocol = \"xiryu-frontend/v1\"\nmode = \"tier2\"\ndomain = \"tv_fail_obs_sm\"\ntranslator = [{py:?}, \"-B\", {tr:?}]\nreference = [{py:?}, \"-B\", {rf:?}]\n",
            py = python3(),
            tr = tr_py.to_string_lossy(),
            rf = ref_py.to_string_lossy(),
        ),
    )
    .unwrap();

    let jout = make_cmd(&[
        "check",
        "--frontend-plugin",
        manifest.to_str().unwrap(),
        "--json",
        "--evidence",
        spec_path.to_str().unwrap(),
    ])
    .output()
    .expect("run xiryu tier2 tv-fail-obs check --json --evidence");
    let jstdout = String::from_utf8_lossy(&jout.stdout);
    let jstderr = String::from_utf8_lossy(&jout.stderr);
    assert_eq!(
        jout.status.code(),
        Some(2),
        "expected exit 2 (DOMAIN MISMATCH), got {:?}\nstdout:\n{jstdout}\nstderr:\n{jstderr}",
        jout.status.code()
    );
    let doc = parse_json(jstdout.trim()).expect("valid json");
    let res = doc
        .get("results")
        .and_then(Json::as_array)
        .and_then(|a| a.first())
        .expect("one result");
    assert_eq!(
        res.get("status").and_then(Json::as_str),
        Some("DOMAIN MISMATCH"),
        "json:\n{jstdout}"
    );
    let ev = res.get("evidence").expect("evidence present");
    let stage = ev
        .get("stages")
        .and_then(|s| s.get("dsfl_translation"))
        .expect("dsfl_translation stage present");
    assert_eq!(
        stage.get("tv_status").and_then(Json::as_str),
        Some("FAIL"),
        "json:\n{jstdout}"
    );
    let checked = stage
        .get("obligations_checked")
        .and_then(Json::as_i64)
        .expect("obligations_checked integer");
    assert_eq!(
        checked, 3,
        "expected 3 completed UNSAT obligations (Init, Assume, Trans(go)) before Bad failed, got {checked}\njson:\n{jstdout}"
    );
    assert_eq!(
        ev.get("native_domain")
            .and_then(|nd| nd.get("tv_obligations"))
            .and_then(Json::as_i64),
        Some(checked),
        "json:\n{jstdout}"
    );
    assert_eq!(
        ev.get("native_domain")
            .and_then(|nd| nd.get("translation_validated"))
            .and_then(Json::as_bool),
        Some(false),
        "json:\n{jstdout}"
    );
    assert!(
        !tmp.path.join("__pycache__").exists(),
        "temp plugin __pycache__ must not exist"
    );
    assert!(
        !repo_root().join("examples/plugins/__pycache__").exists(),
        "examples/plugins/__pycache__ must not exist"
    );
}

#[test]
fn plugin_steps_over_max_steps_reports_error_not_spec_error_for_tier1_and_tier2() {
    let tmp = TempDir::new("plugin-limit-r40");
    let over_limit_kv = tmp.path.join("over_limit.kv");
    fs::write(
        &over_limit_kv,
        "steps 17\nstates s0, s1\ninitial s0\nflag ok\nstep go: s0 -> s1 set ok\ninvariant state != s1 or ok\n",
    )
    .unwrap();
    let spec_arg = over_limit_kv.to_str().unwrap();

    for manifest in ["examples/plugins/tier1.toml", "examples/plugins/tier2.toml"] {
        // Text mode
        let out = make_cmd(&["check", "--frontend-plugin", manifest, spec_arg])
            .env("PYTHONDONTWRITEBYTECODE", "1")
            .output()
            .expect("run xiryu check text mode");
        let stdout = String::from_utf8_lossy(&out.stdout);
        let stderr = String::from_utf8_lossy(&out.stderr);
        let combined = format!("{stdout}\n{stderr}");
        assert_eq!(
            out.status.code(),
            Some(2),
            "manifest={manifest} text exit={:?}\nstdout:\n{stdout}\nstderr:\n{stderr}",
            out.status.code()
        );
        assert!(
            stderr.contains("[xiryu] ERROR:"),
            "manifest={manifest} expected `[xiryu] ERROR:` on stderr\nstdout:\n{stdout}\nstderr:\n{stderr}"
        );
        assert!(
            !combined.contains("SPEC ERROR"),
            "manifest={manifest} must not report SPEC ERROR\nstdout:\n{stdout}\nstderr:\n{stderr}"
        );
        let (_, detail) = combined
            .split_once("LIMIT ERROR (plugin):")
            .unwrap_or_else(|| {
                panic!(
                    "manifest={manifest} expected LIMIT ERROR (plugin):\nstdout:\n{stdout}\nstderr:\n{stderr}"
                )
            });
        assert!(
            detail.contains("max_steps") && detail.contains("16") && detail.contains("17"),
            "manifest={manifest} expected max_steps, 16, and 17 after LIMIT ERROR (plugin): prefix, got {detail:?}\nstdout:\n{stdout}\nstderr:\n{stderr}"
        );

        // JSON mode
        let jout = make_cmd(&["check", "--json", "--frontend-plugin", manifest, spec_arg])
            .env("PYTHONDONTWRITEBYTECODE", "1")
            .output()
            .expect("run xiryu check json mode");
        let jstdout = String::from_utf8_lossy(&jout.stdout);
        let jstderr = String::from_utf8_lossy(&jout.stderr);
        assert_eq!(
            jout.status.code(),
            Some(2),
            "manifest={manifest} json exit={:?}\nstdout:\n{jstdout}\nstderr:\n{jstderr}",
            jout.status.code()
        );
        let doc = parse_json(jstdout.trim()).expect("valid json");
        let res = doc
            .get("results")
            .and_then(Json::as_array)
            .and_then(|a| a.first())
            .expect("one result");
        assert_eq!(
            res.get("status").and_then(Json::as_str),
            Some("ERROR"),
            "manifest={manifest} json:\n{jstdout}"
        );
        let err_msg = res
            .get("error")
            .and_then(Json::as_str)
            .or_else(|| res.get("message").and_then(Json::as_str))
            .unwrap_or("");
        assert!(
            !err_msg.contains("SPEC ERROR"),
            "manifest={manifest} json error must not mention SPEC ERROR: {err_msg:?}"
        );
        let (_, jdetail) = err_msg
            .split_once("LIMIT ERROR (plugin):")
            .unwrap_or_else(|| {
                panic!(
                    "manifest={manifest} json error expected LIMIT ERROR (plugin): {err_msg:?}\nfull:\n{jstdout}"
                )
            });
        assert!(
            jdetail.contains("max_steps") && jdetail.contains("16") && jdetail.contains("17"),
            "manifest={manifest} json error expected max_steps, 16, and 17 after LIMIT ERROR (plugin): prefix, got {jdetail:?}\nfull:\n{jstdout}"
        );
    }

    assert!(
        !repo_root().join("examples/plugins/__pycache__").exists(),
        "examples/plugins/__pycache__ must not exist"
    );
}

#[test]
fn plugin_manifest_load_error_emits_json_and_overwrites_stale_json_out() {
    let tmp = TempDir::new("plugin-manifest-err-r41");
    let spec_file = tmp.path.join("sample.kv");
    fs::write(
        &spec_file,
        "steps 1\nstates s0, s1\ninitial s0\nflag ok\nstep go: s0 -> s1 set ok\ninvariant state != s1 or ok\n",
    )
    .unwrap();
    let spec_arg = spec_file.to_str().unwrap();

    let missing_manifest = tmp.path.join("missing_manifest.toml");
    let bad_manifest = tmp.path.join("bad_manifest.toml");
    fs::write(&bad_manifest, "[plugin\nnot valid toml = = =").unwrap();

    let stale_payload = r#"{"schema":"xiryu-domain-check/v1","exit_code":0,"domain":"sample_kv_sm","results":[{"status":"VERIFIED"}]}"#;

    for (label, manifest_path) in [
        ("missing", &missing_manifest),
        ("malformed", &bad_manifest),
    ] {
        let manifest_arg = manifest_path.to_str().unwrap();

        // --json
        let jout = make_cmd(&["check", "--json", "--frontend-plugin", manifest_arg, spec_arg])
            .env("PYTHONDONTWRITEBYTECODE", "1")
            .output()
            .expect("run xiryu check --json on bad manifest");
        let jstdout = String::from_utf8_lossy(&jout.stdout);
        let jstderr = String::from_utf8_lossy(&jout.stderr);
        assert_eq!(
            jout.status.code(),
            Some(2),
            "case={label} --json exit={:?}\nstdout:\n{jstdout}\nstderr:\n{jstderr}",
            jout.status.code()
        );
        let doc = parse_json(jstdout.trim()).unwrap_or_else(|e| {
            panic!("case={label} expected valid JSON on stdout: {e}\nstdout:\n{jstdout}\nstderr:\n{jstderr}")
        });
        assert_eq!(
            doc.get("schema").and_then(Json::as_str),
            Some("xiryu-domain-check/v1"),
            "case={label} json:\n{jstdout}"
        );
        assert_eq!(
            doc.get("exit_code").and_then(Json::as_i64),
            Some(2),
            "case={label} json:\n{jstdout}"
        );
        let res = doc
            .get("results")
            .and_then(Json::as_array)
            .and_then(|a| a.first())
            .expect("one result");
        assert_eq!(
            res.get("status").and_then(Json::as_str),
            Some("ERROR"),
            "case={label} json:\n{jstdout}"
        );
        assert!(
            res.get("error").and_then(Json::as_str).is_some_and(|s| !s.is_empty()),
            "case={label} expected non-null error string\njson:\n{jstdout}"
        );

        // --json-out overwriting stale report
        let json_out_path = tmp.path.join(format!("out-{label}.json"));
        fs::write(&json_out_path, stale_payload).unwrap();
        let json_out_arg = json_out_path.to_str().unwrap();
        let fout = make_cmd(&[
            "check",
            "--json-out",
            json_out_arg,
            "--frontend-plugin",
            manifest_arg,
            spec_arg,
        ])
        .env("PYTHONDONTWRITEBYTECODE", "1")
        .output()
        .expect("run xiryu check --json-out on bad manifest");
        let fstdout = String::from_utf8_lossy(&fout.stdout);
        let fstderr = String::from_utf8_lossy(&fout.stderr);
        assert_eq!(
            fout.status.code(),
            Some(2),
            "case={label} --json-out exit={:?}\nstdout:\n{fstdout}\nstderr:\n{fstderr}",
            fout.status.code()
        );
        let file_text = fs::read_to_string(&json_out_path).expect("read overwritten json-out");
        let fdoc = parse_json(file_text.trim()).unwrap_or_else(|e| {
            panic!("case={label} expected valid JSON in --json-out: {e}\ncontent:\n{file_text}")
        });
        assert_eq!(
            fdoc.get("schema").and_then(Json::as_str),
            Some("xiryu-domain-check/v1"),
            "case={label} file:\n{file_text}"
        );
        assert_eq!(
            fdoc.get("exit_code").and_then(Json::as_i64),
            Some(2),
            "case={label} file:\n{file_text}"
        );
        let fres = fdoc
            .get("results")
            .and_then(Json::as_array)
            .and_then(|a| a.first())
            .expect("one result in json-out");
        assert_eq!(
            fres.get("status").and_then(Json::as_str),
            Some("ERROR"),
            "case={label} file:\n{file_text}"
        );
        assert_ne!(
            fres.get("status").and_then(Json::as_str),
            Some("VERIFIED"),
            "case={label} stale VERIFIED report must be overwritten\nfile:\n{file_text}"
        );

        // --json --evidence
        let eout = make_cmd(&[
            "check",
            "--json",
            "--evidence",
            "--frontend-plugin",
            manifest_arg,
            spec_arg,
        ])
        .env("PYTHONDONTWRITEBYTECODE", "1")
        .output()
        .expect("run xiryu check --json --evidence on bad manifest");
        let estdout = String::from_utf8_lossy(&eout.stdout);
        let estderr = String::from_utf8_lossy(&eout.stderr);
        assert_eq!(
            eout.status.code(),
            Some(2),
            "case={label} --json --evidence exit={:?}\nstdout:\n{estdout}\nstderr:\n{estderr}",
            eout.status.code()
        );
        let edoc = parse_json(estdout.trim()).expect("valid evidence json");
        let eres = edoc
            .get("results")
            .and_then(Json::as_array)
            .and_then(|a| a.first())
            .expect("one result");
        let ev = eres.get("evidence").expect("evidence object present");
        assert_eq!(
            ev.get("kernel_certified").and_then(Json::as_bool),
            Some(false),
            "case={label} evidence:\n{estdout}"
        );
        assert_eq!(
            ev.get("scope_kind").and_then(Json::as_str),
            Some("no_verdict"),
            "case={label} evidence:\n{estdout}"
        );
        assert_eq!(
            ev.get("stages")
                .and_then(|s| s.get("parsing"))
                .and_then(|p| p.get("status"))
                .and_then(Json::as_str),
            Some("not_run"),
            "case={label} parsing stage must be not_run on manifest load failure\nevidence:\n{estdout}"
        );
    }

    assert!(
        !repo_root().join("examples/plugins/__pycache__").exists(),
        "examples/plugins/__pycache__ must not exist"
    );
}

#[test]
fn plugin_solver_setup_failure_marks_solver_not_run_for_tier1_and_tier2() {
    for (label, manifest_arg) in [
        ("tier1", "examples/plugins/tier1.toml"),
        ("tier2", "examples/plugins/tier2.toml"),
    ] {
        let out = make_cmd(&[
            "check",
            "--json",
            "--evidence",
            "--frontend-plugin",
            manifest_arg,
            "examples/plugins/sample.kv",
        ])
        .env("PYTHONDONTWRITEBYTECODE", "1")
        .env("XIRYU_KERNEL", "/nonexistent/xiryu-kernel")
        .output()
        .expect("run xiryu check with missing kernel");
        let stdout = String::from_utf8_lossy(&out.stdout);
        let stderr = String::from_utf8_lossy(&out.stderr);
        assert_eq!(
            out.status.code(),
            Some(2),
            "case={label} exit={:?}\nstdout:\n{stdout}\nstderr:\n{stderr}",
            out.status.code()
        );
        let doc = parse_json(stdout.trim()).unwrap_or_else(|e| {
            panic!("case={label} expected valid JSON on stdout: {e}\nstdout:\n{stdout}\nstderr:\n{stderr}")
        });
        let res = doc
            .get("results")
            .and_then(Json::as_array)
            .and_then(|a| a.first())
            .expect("one result");
        assert_eq!(
            res.get("status").and_then(Json::as_str),
            Some("ERROR"),
            "case={label} json:\n{stdout}"
        );
        let ev = res.get("evidence").expect("evidence object present");
        assert_eq!(
            ev.get("kernel_certified").and_then(Json::as_bool),
            Some(false),
            "case={label} evidence:\n{stdout}"
        );
        assert_eq!(
            ev.get("scope_kind").and_then(Json::as_str),
            Some("no_verdict"),
            "case={label} evidence:\n{stdout}"
        );
        let stages = ev.get("stages").expect("stages object present");
        assert_eq!(
            stages
                .get("parsing")
                .and_then(|p| p.get("status"))
                .and_then(Json::as_str),
            Some("not_run"),
            "case={label} parsing stage must be not_run on solver setup failure\nevidence:\n{stdout}"
        );
        assert_eq!(
            stages
                .get("solver")
                .and_then(|s| s.get("status"))
                .and_then(Json::as_str),
            Some("not_run"),
            "case={label} solver stage must be not_run on solver setup failure\nevidence:\n{stdout}"
        );
    }

    assert!(
        !repo_root().join("examples/plugins/__pycache__").exists(),
        "examples/plugins/__pycache__ must not exist"
    );
}

fn write_temp_tier2_plugin(
    tmp: &TempDir,
    domain_name: &str,
    schema_toml: &str,
    spoof_labels: bool,
) -> (PathBuf, PathBuf) {
    let translator = tmp.path.join("translator.py");
    let reference = tmp.path.join("reference.py");
    let manifest = tmp.path.join("plugin.toml");
    let spec = tmp.path.join("sample.kv");

    let translator_src = format!(
        r#"#!/usr/bin/env python3
import json, sys

PROTOCOL = "xiryu-frontend/v1"
SCHEMA_TOML = {schema_toml_json}

DSL = """\
mode bmc
steps 2
states s0, s1
initial s0
transition go: s0 -> s1
transition stay: s0 -> s0
invariant state == s0 or state == s1
"""

req = json.loads(sys.stdin.read())
assert req["protocol"] == PROTOCOL and req["mode"] == "tier2" and req["op"] == "lower"
sys.stdout.write(json.dumps({{
    "protocol": PROTOCOL,
    "ok": True,
    "schema_toml": SCHEMA_TOML,
    "dsl_text": DSL,
}}) + "\n")
"#,
        schema_toml_json = Json::Str(schema_toml.to_string()).to_json_string()
    );

    let go_label = if spoof_labels { "spoofed_other" } else { "go" };
    let stay_label = if spoof_labels { "spoofed_other" } else { "stay" };
    let reference_src = format!(
        r#"#!/usr/bin/env python3
import json, sys

PROTOCOL = "xiryu-frontend/v1"
req = json.loads(sys.stdin.read())
assert req["protocol"] == PROTOCOL and req["mode"] == "tier2" and req["op"] == "semantics"

sem = {{
    "mode": "bmc",
    "horizon": 2,
    "vars": [
        {{"name": "wf_state", "kind": "enum", "values": ["st_s0", "st_s1"]}},
    ],
    "transitions": [
        {{
            "name": "act_go",
            "label": "{go_label}",
            "rel": ["and", [["cur", "wf_state", "st_s0"], ["next", "wf_state", "st_s1"]]],
        }},
        {{
            "name": "act_stay",
            "label": "{stay_label}",
            "rel": ["and", [["cur", "wf_state", "st_s0"], ["next", "wf_state", "st_s0"]]],
        }},
    ],
    "init": ["cur", "wf_state", "st_s0"],
    "assume": ["const", True],
    "bad": ["not", ["or", [["cur", "wf_state", "st_s0"], ["cur", "wf_state", "st_s1"]]]],
    "eventuallies": [],
    "always_eventuallies": [],
    "justices": [],
    "compassions": [],
}}

sys.stdout.write(json.dumps({{
    "protocol": PROTOCOL,
    "ok": True,
    "semantics": sem,
}}) + "\n")
"#
    );

    let py = python3();
    let manifest_src = format!(
        r#"[plugin]
protocol = "xiryu-frontend/v1"
mode = "tier2"
domain = "{domain_name}"
translator = [{py_json}, {tr_json}]
reference = [{py_json}, {rf_json}]

[limits]
timeout_ms = 10000
max_stdout_bytes = 1048576
max_stderr_bytes = 65536
max_json_depth = 64
max_json_nodes = 65536
max_diagnostic_chars = 512
"#,
        py_json = Json::Str(py).to_json_string(),
        tr_json = Json::Str(translator.to_string_lossy().into_owned()).to_json_string(),
        rf_json = Json::Str(reference.to_string_lossy().into_owned()).to_json_string(),
    );

    fs::write(&translator, translator_src).unwrap();
    fs::write(&reference, reference_src).unwrap();
    fs::write(&manifest, manifest_src).unwrap();
    fs::write(&spec, "states s0, s1\n").unwrap();
    (manifest, spec)
}

const R45_MIN_SCHEMA: &str = r#"[domain]
name = "r45_sm"
description = "Minimal Tier 2 state machine schema for R45 tests"
default_mode = "bmc"
allowed_modes = ["bmc", "induction"]
default_steps = 2

[features]
state_machine = true
initial_required = true
roles = false
users = false
flags = false
vars = false
ints = false
enums = false
init = true
assume = true
actions = true
raw_trans = false
raw_forbid = true
raw_liveness = false
fairness = false
includes = false
stutter = false
default_fairness = "none"

[properties.invariant]
kind = "forbid"
params = [{ name = "cond", type = "expr" }]
expr = "not ({cond})"
"#;

#[test]
fn tier2_capability_resolves_validated_dsl_labels_and_allows_duplicate_ref_labels() {
    let tmp = TempDir::new("r45-cap-labels");
    let (manifest, spec) = write_temp_tier2_plugin(&tmp, "r45_sm", R45_MIN_SCHEMA, true);
    let m_arg = manifest.to_str().unwrap();
    let s_arg = spec.to_str().unwrap();

    // Spoofed/duplicate reference label must NOT be accepted by capability.
    let bad = make_cmd(&[
        "capability",
        "--frontend-plugin",
        m_arg,
        "--capability",
        "spoofed_other",
        s_arg,
    ])
    .env("PYTHONDONTWRITEBYTECODE", "1")
    .output()
    .expect("run capability with spoofed_other");
    let bad_out = String::from_utf8_lossy(&bad.stdout);
    let bad_err = String::from_utf8_lossy(&bad.stderr);
    assert_eq!(
        bad.status.code(),
        Some(2),
        "expected exit 2 for spoofed_other\nstdout:\n{bad_out}\nstderr:\n{bad_err}"
    );
    assert!(
        !bad_out.contains("SATISFIED"),
        "spoofed_other must not satisfy\nstdout:\n{bad_out}\nstderr:\n{bad_err}"
    );
    assert!(
        bad_err.contains("spoofed_other") || bad_out.contains("spoofed_other"),
        "expected unknown action diagnostic mentioning spoofed_other\nstdout:\n{bad_out}\nstderr:\n{bad_err}"
    );

    // Validated Path A DSL labels must work despite duplicate mismatched Path B labels.
    let good = make_cmd(&[
        "capability",
        "--frontend-plugin",
        m_arg,
        "--capability",
        "go",
        "--capability",
        "stay",
        s_arg,
    ])
    .env("PYTHONDONTWRITEBYTECODE", "1")
    .output()
    .expect("run capability with go and stay");
    let good_out = String::from_utf8_lossy(&good.stdout);
    let good_err = String::from_utf8_lossy(&good.stderr);
    assert_eq!(
        good.status.code(),
        Some(0),
        "expected exit 0 for go/stay\nstdout:\n{good_out}\nstderr:\n{good_err}"
    );
    assert!(
        good_out.contains("SATISFIED"),
        "expected SATISFIED for go/stay\nstdout:\n{good_out}\nstderr:\n{good_err}"
    );

    assert!(
        !tmp.path.join("__pycache__").exists(),
        "temp plugin dir must not contain __pycache__"
    );
    assert!(
        !repo_root().join("examples/plugins/__pycache__").exists(),
        "examples/plugins/__pycache__ must not exist"
    );
}

#[test]
fn tier2_capability_must_enable_resolves_schema_expr_macro() {
    let tmp = TempDir::new("r45-cap-schema-macro");
    let schema_with_expr = format!(
        "{R45_MIN_SCHEMA}\n[exprs.ready_state]\nexpr = \"state == s0\"\n"
    );
    let (manifest, spec) = write_temp_tier2_plugin(&tmp, "r45_sm", &schema_with_expr, false);
    let m_arg = manifest.to_str().unwrap();
    let s_arg = spec.to_str().unwrap();

    let out = make_cmd(&[
        "capability",
        "--frontend-plugin",
        m_arg,
        "--must-enable",
        "go when ready_state",
        s_arg,
    ])
    .env("PYTHONDONTWRITEBYTECODE", "1")
    .output()
    .expect("run capability --must-enable with schema expr macro");
    let stdout = String::from_utf8_lossy(&out.stdout);
    let stderr = String::from_utf8_lossy(&out.stderr);
    assert_eq!(
        out.status.code(),
        Some(0),
        "expected exit 0 for schema expr macro\nstdout:\n{stdout}\nstderr:\n{stderr}"
    );
    assert!(
        stdout.contains("SATISFIED"),
        "expected SATISFIED for schema expr macro\nstdout:\n{stdout}\nstderr:\n{stderr}"
    );

    assert!(
        !tmp.path.join("__pycache__").exists(),
        "temp plugin dir must not contain __pycache__"
    );
    assert!(
        !repo_root().join("examples/plugins/__pycache__").exists(),
        "examples/plugins/__pycache__ must not exist"
    );
}

#[test]
fn domain_and_frontend_plugin_conflict_clears_stale_json_out() {
    let tmp = TempDir::new("r46-domain-plugin-conflict");
    let json_out = tmp.path.join("report.json");
    fs::write(
        &json_out,
        r#"{"schema":"xiryu-domain-check/v1","exit_code":0,"domain":"sample_kv_sm","results":[{"status":"VERIFIED"}]}"#,
    )
    .expect("seed stale json-out");

    let out = make_cmd(&[
        "check",
        "--domain",
        "workflow",
        "--frontend-plugin",
        "examples/plugins/tier1.toml",
        "--json-out",
        json_out.to_str().unwrap(),
        "examples/plugins/sample.kv",
    ])
    .env("PYTHONDONTWRITEBYTECODE", "1")
    .output()
    .expect("run conflicting --domain and --frontend-plugin");
    let stdout = String::from_utf8_lossy(&out.stdout);
    let stderr = String::from_utf8_lossy(&out.stderr);
    assert_eq!(out.status.code(), Some(2), "stdout:\n{stdout}\nstderr:\n{stderr}");
    assert!(
        stderr.contains("--domain and --frontend-plugin cannot be used together"),
        "stderr:\n{stderr}"
    );
    assert!(
        !json_out.exists(),
        "stale --json-out report must be removed on --domain + --frontend-plugin conflict"
    );
    assert!(
        !repo_root().join("examples/plugins/__pycache__").exists(),
        "examples/plugins/__pycache__ must not exist"
    );
}

#[test]
fn frontend_plugin_batch_prints_summary_lines() {
    let tmp = TempDir::new("r48-plugin-batch-sum");
    let missing = tmp.path.join("missing.kv");
    let missing_s = missing.to_string_lossy().into_owned();
    let out = make_cmd(&[
        "check",
        "--frontend-plugin",
        "examples/plugins/tier1.toml",
        "examples/plugins/sample.kv",
        &missing_s,
    ])
    .env("PYTHONDONTWRITEBYTECODE", "1")
    .output()
    .expect("run frontend plugin batch");
    let stdout = String::from_utf8_lossy(&out.stdout);
    let stderr = String::from_utf8_lossy(&out.stderr);
    assert_eq!(out.status.code(), Some(2), "stdout:\n{stdout}\nstderr:\n{stderr}");
    assert!(
        stdout.contains("[xiryu] Summary: exit 0 VERIFIED: examples/plugins/sample.kv"),
        "missing VERIFIED summary line:\n{stdout}"
    );
    assert!(
        stdout.contains(&format!("[xiryu] Summary: exit 2 ERROR: {missing_s}")),
        "missing ERROR summary line:\n{stdout}"
    );
    assert!(
        !repo_root().join("examples/plugins/__pycache__").exists(),
        "examples/plugins/__pycache__ must not exist"
    );
}

#[test]
fn tier1_meta_overwrites_stale_json_out_on_violation_or_no_mutants() {
    let tmp = TempDir::new("r50-tier1-meta-stale-json");
    let report_path = tmp.path.join("report.json");
    let stale_json = "{\"stale\":true,\"base_status\":\"VERIFIED\",\"assurance\":\"declarative+tv+explore\"}\n";

    // 1. Violating .kv spec with shipped Tier 1 plugin overwrites stale --json-out.
    let bad_kv = tmp.path.join("bad.kv");
    let sample_text = fs::read_to_string(repo_root().join("examples/plugins/sample.kv"))
        .expect("read sample.kv");
    let bad_text = sample_text.replace("invariant state != s1 or ok", "invariant ok");
    assert_ne!(sample_text, bad_text, "expected invariant replacement to apply");
    fs::write(&bad_kv, bad_text).expect("write bad.kv");
    fs::write(&report_path, stale_json).expect("seed stale report.json");

    let bad_out = make_cmd(&[
        "meta",
        "--frontend-plugin",
        "examples/plugins/tier1.toml",
        "--json-out",
        report_path.to_str().unwrap(),
        bad_kv.to_str().unwrap(),
    ])
    .env("PYTHONDONTWRITEBYTECODE", "1")
    .output()
    .expect("run Tier 1 meta on bad.kv");
    let bad_stdout = String::from_utf8_lossy(&bad_out.stdout);
    let bad_stderr = String::from_utf8_lossy(&bad_out.stderr);
    assert_eq!(
        bad_out.status.code(),
        Some(1),
        "expected exit 1 on violating Tier 1 spec:\nstdout:\n{bad_stdout}\nstderr:\n{bad_stderr}"
    );
    let bad_report_text = fs::read_to_string(&report_path).expect("read overwritten bad report");
    let bad_doc = parse_json(bad_report_text.trim()).expect("parse overwritten bad report");
    assert!(bad_doc.get("stale").is_none(), "stale report not overwritten:\n{bad_report_text}");
    assert_eq!(bad_doc.get("schema").and_then(Json::as_str), Some("xiryu-meta/v1"));
    assert_eq!(bad_doc.get("base_status").and_then(Json::as_str), Some("VIOLATION"));
    assert_eq!(bad_doc.get("meta_status").and_then(Json::as_str), Some("SKIPPED"));
    assert_eq!(bad_doc.get("assurance").and_then(Json::as_str), Some("none"));
    assert!(
        bad_doc
            .get("frontend_origins")
            .and_then(Json::as_array)
            .is_some_and(|a| !a.is_empty()),
        "expected frontend_origins on overwritten violation report:\n{bad_report_text}"
    );

    // 2. No-mutant VERIFIED Tier 1 plugin overwrites stale --json-out with meta_status=FAILED.
    let nomut_py = tmp.path.join("tier1_nomut.py");
    let nomut_manifest = tmp.path.join("tier1_nomut.toml");
    let nomut_spec = tmp.path.join("nomut.kv");
    fs::write(&nomut_spec, "const\n").unwrap();
    fs::write(
        &nomut_py,
        r#"import json, sys
sys.dont_write_bytecode = True
req = json.loads(sys.stdin.read())
assert req["mode"] == "tier1"
schema = """
[domain]
name = "tier1_nomut_sm"
default_mode = "bmc"
allowed_modes = ["bmc"]
default_steps = 1

[features]
state_machine = false
flags = true
init = true
actions = true
raw_forbid = true
"""
dsl = """
mode bmc
steps 1
flags ok
forbid ok
"""
print(json.dumps({
    "protocol": "xiryu-frontend/v1",
    "mode": "tier1",
    "ok": True,
    "origin": "tier1-nomut/1.0",
    "schema_toml": schema,
    "dsl_text": dsl,
}))
"#,
    )
    .unwrap();
    let py = python3();
    fs::write(
        &nomut_manifest,
        format!(
            "[plugin]\nprotocol = \"xiryu-frontend/v1\"\nmode = \"tier1\"\ncommand = [{py:?}, {:?}]\n",
            nomut_py.to_string_lossy()
        ),
    )
    .unwrap();
    fs::write(&report_path, stale_json).expect("re-seed stale report.json");

    let nomut_out = make_cmd(&[
        "meta",
        "--frontend-plugin",
        nomut_manifest.to_str().unwrap(),
        "--json-out",
        report_path.to_str().unwrap(),
        nomut_spec.to_str().unwrap(),
    ])
    .env("PYTHONDONTWRITEBYTECODE", "1")
    .output()
    .expect("run Tier 1 meta on no-mutant spec");
    let nomut_stdout = String::from_utf8_lossy(&nomut_out.stdout);
    let nomut_stderr = String::from_utf8_lossy(&nomut_out.stderr);
    assert_eq!(
        nomut_out.status.code(),
        Some(1),
        "expected exit 1 on no-mutant Tier 1 spec:\nstdout:\n{nomut_stdout}\nstderr:\n{nomut_stderr}"
    );
    let nomut_report_text = fs::read_to_string(&report_path).expect("read overwritten nomut report");
    let nomut_doc = parse_json(nomut_report_text.trim()).expect("parse overwritten nomut report");
    assert!(
        nomut_doc.get("stale").is_none(),
        "stale report not overwritten on no-mutants:\n{nomut_report_text}"
    );
    assert_eq!(nomut_doc.get("schema").and_then(Json::as_str), Some("xiryu-meta/v1"));
    assert_eq!(nomut_doc.get("base_status").and_then(Json::as_str), Some("VERIFIED"));
    assert_eq!(nomut_doc.get("meta_status").and_then(Json::as_str), Some("FAILED"));
    assert_eq!(nomut_doc.get("assurance").and_then(Json::as_str), Some("none"));
    assert!(
        nomut_doc.get("meta_error").and_then(Json::as_str).is_some_and(|s| !s.is_empty()),
        "expected meta_error on no-mutant report:\n{nomut_report_text}"
    );
    assert!(
        nomut_doc
            .get("frontend_origins")
            .and_then(Json::as_array)
            .is_some_and(|a| a.iter().any(|v| v.as_str() == Some("tier1-nomut/1.0"))),
        "expected tier1-nomut/1.0 in frontend_origins:\n{nomut_report_text}"
    );
}

#[test]
fn tier2_meta_uses_plugin_specific_assurance_and_base_only_tv_disclosure() {
    let tmp = TempDir::new("r50-tier2-meta-wording");
    let report_path = tmp.path.join("meta.json");
    let out = make_cmd(&[
        "meta",
        "--frontend-plugin",
        "examples/plugins/tier2.toml",
        "--json-out",
        report_path.to_str().unwrap(),
        "examples/plugins/sample.kv",
    ])
    .env("PYTHONDONTWRITEBYTECODE", "1")
    .output()
    .expect("run Tier 2 meta on sample.kv");
    let stdout = String::from_utf8_lossy(&out.stdout);
    let stderr = String::from_utf8_lossy(&out.stderr);
    assert!(
        matches!(out.status.code(), Some(0 | 1)),
        "expected exit 0 or 1:\nstdout:\n{stdout}\nstderr:\n{stderr}"
    );
    let report_text = fs::read_to_string(&report_path).expect("read meta.json");
    let doc = parse_json(report_text.trim()).expect("parse meta.json");
    let all = format!("{stdout}\n{stderr}\n{report_text}");
    assert!(
        !all.contains("native frontend"),
        "Tier 2 meta output must not claim 'native frontend':\n{all}"
    );
    assert!(
        !all.contains("independent source-syntax BSemantics"),
        "Tier 2 meta output must not claim 'independent source-syntax BSemantics':\n{all}"
    );
    assert!(
        stdout.contains("external Tier 2 plugin"),
        "stdout must disclose external Tier 2 plugin:\n{stdout}"
    );
    assert!(
        stdout.contains("distinct commands do not prove independent implementations"),
        "stdout must disclose distinct commands limitation:\n{stdout}"
    );
    assert!(
        stdout.contains("without per-mutant Path B TV"),
        "stdout must disclose base-only TV limitation:\n{stdout}"
    );
    assert_eq!(
        doc.get("tv_scope").and_then(Json::as_str),
        Some("base_model_only"),
        "meta JSON must record tv_scope: base_model_only:\n{report_text}"
    );
    let unmodeled = doc.get("unmodeled").and_then(Json::as_str).unwrap_or("");
    assert!(
        unmodeled.contains("external Tier 2 plugin")
            && unmodeled.contains("shared declarative parser")
            && unmodeled.contains("per-mutant Path B"),
        "meta JSON unmodeled must disclose plugin risk and per-mutant Path B limitation: {unmodeled:?}"
    );
}

#[test]
fn tier1_meta_non_null_no_mutant_report_marked_failed() {
    let tmp = TempDir::new("r51-tier1-meta-nonnull-nomut");
    let report_path = tmp.path.join("report.json");
    let stale_json = "{\"stale\":true,\"base_status\":\"VERIFIED\",\"assurance\":\"declarative+tv+explore\"}\n";
    let plugin_py = tmp.path.join("tier1_all_synth.py");
    let manifest_path = tmp.path.join("tier1_all_synth.toml");
    let spec_path = tmp.path.join("all_synth.kv");
    fs::write(&spec_path, "synth\n").unwrap();
    fs::write(
        &plugin_py,
        r#"import json, sys
sys.dont_write_bytecode = True
req = json.loads(sys.stdin.read())
assert req["mode"] == "tier1"
schema = """
[domain]
name = "tier1_all_synth_sm"
default_mode = "bmc"
allowed_modes = ["bmc"]
default_steps = 2

[features]
state_machine = true
roles = true
flags = true
init = true
actions = true
raw_forbid = true
"""
dsl = """
mode bmc
steps 2
states s0, s1
initial s0
roles r
flags ok
#: x.frontend.origin: synth-gen/1.0
#: x.meta.role: synthetic
action go: ok => next.state == s1
#: x.frontend.origin: synth-gen/1.0
#: x.meta.role: synthetic
forbid state == s1 and not ok
"""
print(json.dumps({
    "protocol": "xiryu-frontend/v1",
    "mode": "tier1",
    "ok": True,
    "origin": "tier1-all-synth/1.0",
    "schema_toml": schema,
    "dsl_text": dsl,
}))
"#,
    )
    .unwrap();
    let py = python3();
    fs::write(
        &manifest_path,
        format!(
            "[plugin]\nprotocol = \"xiryu-frontend/v1\"\nmode = \"tier1\"\ncommand = [{py:?}, {:?}]\n",
            plugin_py.to_string_lossy()
        ),
    )
    .unwrap();
    fs::write(&report_path, stale_json).expect("seed stale report.json");

    let out = make_cmd(&[
        "meta",
        "--frontend-plugin",
        manifest_path.to_str().unwrap(),
        "--json-out",
        report_path.to_str().unwrap(),
        spec_path.to_str().unwrap(),
    ])
    .env("PYTHONDONTWRITEBYTECODE", "1")
    .output()
    .expect("run Tier 1 meta on all-synthetic spec");
    let stdout = String::from_utf8_lossy(&out.stdout);
    let stderr = String::from_utf8_lossy(&out.stderr);
    assert_eq!(
        out.status.code(),
        Some(1),
        "expected exit 1 on all-synthetic Tier 1 spec:\nstdout:\n{stdout}\nstderr:\n{stderr}"
    );
    let report_text = fs::read_to_string(&report_path).expect("read overwritten report.json");
    let doc = parse_json(report_text.trim()).expect("parse overwritten report.json");
    assert!(
        doc.get("stale").is_none(),
        "stale report must be overwritten:\n{report_text}"
    );
    assert_eq!(doc.get("base_status").and_then(Json::as_str), Some("VERIFIED"));
    assert_eq!(doc.get("meta_status").and_then(Json::as_str), Some("FAILED"));
    assert_eq!(doc.get("assurance").and_then(Json::as_str), Some("none"));
    assert!(
        doc.get("meta_error")
            .and_then(Json::as_str)
            .is_some_and(|s| !s.is_empty()),
        "expected non-empty meta_error:\n{report_text}"
    );
    assert_eq!(
        doc.get("excluded_synthetic_count").and_then(Json::as_i64),
        Some(1),
        "expected excluded_synthetic_count preserved:\n{report_text}"
    );
    assert_eq!(
        doc.get("include_synthetic").and_then(Json::as_bool),
        Some(false),
        "expected include_synthetic preserved:\n{report_text}"
    );
    let origins: Vec<&str> = doc
        .get("frontend_origins")
        .and_then(Json::as_array)
        .expect("frontend_origins array")
        .iter()
        .filter_map(Json::as_str)
        .collect();
    assert!(
        origins.contains(&"synth-gen/1.0") && origins.contains(&"tier1-all-synth/1.0"),
        "expected both frontend origins preserved, got {origins:?}:\n{report_text}"
    );
    assert!(
        !tmp.path.join("__pycache__").exists(),
        "temp plugin __pycache__ must not exist"
    );
}

#[test]
fn frontend_plugin_source_name_consistent_across_check_meta_diff_structure() {
    let tmp = TempDir::new("r52-src-name-consistent");
    let spec_path = tmp.path.join("sample.kv");
    let log_path = tmp.path.join("source_names.log");
    let plugin_py = tmp.path.join("record_tier1.py");
    let manifest_path = tmp.path.join("record_tier1.toml");
    let map_path = tmp.path.join("map.txt");

    fs::copy(repo_root().join("examples/plugins/sample.kv"), &spec_path).unwrap();
    fs::write(
        &map_path,
        "state := case (state == s0) -> s0 | (state == s1) -> s1\nok := ok\n",
    )
    .unwrap();
    fs::write(
        &plugin_py,
        format!(
            r#"import json, sys
sys.dont_write_bytecode = True
req = json.loads(sys.stdin.read())
assert req["mode"] == "tier1"
with open({log:?}, "a", encoding="utf-8") as f:
    f.write(req["source_name"] + "\n")
schema = """
[domain]
name = "sample_kv_sm"
default_mode = "bmc"
allowed_modes = ["bmc"]
default_steps = 1

[features]
state_machine = true
roles = true
flags = true
init = true
actions = true
raw_forbid = true
"""
dsl = """
mode bmc
steps 1
states s0, s1
initial s0
roles r
flags ok
action go: state == s0 => next.state == s1 and next.ok
forbid state == s1 and not ok
"""
print(json.dumps({{
    "protocol": "xiryu-frontend/v1",
    "mode": "tier1",
    "ok": True,
    "origin": "record-tier1/1.0",
    "schema_toml": schema,
    "dsl_text": dsl,
}}))
"#,
            log = log_path.to_string_lossy(),
        ),
    )
    .unwrap();
    let py = python3();
    fs::write(
        &manifest_path,
        format!(
            "[plugin]\nprotocol = \"xiryu-frontend/v1\"\nmode = \"tier1\"\ncommand = [{py:?}, {:?}]\n",
            plugin_py.to_string_lossy()
        ),
    )
    .unwrap();

    let spec_str = spec_path.to_str().unwrap();
    let manifest_str = manifest_path.to_str().unwrap();
    let map_str = map_path.to_str().unwrap();

    let check = make_cmd(&["check", "--frontend-plugin", manifest_str, spec_str])
        .env("PYTHONDONTWRITEBYTECODE", "1")
        .output()
        .expect("run check");
    assert_eq!(
        check.status.code(),
        Some(0),
        "check failed:\nstdout:\n{}\nstderr:\n{}",
        String::from_utf8_lossy(&check.stdout),
        String::from_utf8_lossy(&check.stderr)
    );

    let meta = make_cmd(&["meta", "--frontend-plugin", manifest_str, spec_str])
        .env("PYTHONDONTWRITEBYTECODE", "1")
        .output()
        .expect("run meta");
    assert!(
        matches!(meta.status.code(), Some(0 | 1)),
        "meta failed ({:?}):\nstdout:\n{}\nstderr:\n{}",
        meta.status.code(),
        String::from_utf8_lossy(&meta.stdout),
        String::from_utf8_lossy(&meta.stderr)
    );

    let diff = make_cmd(&[
        "diff",
        "--frontend-plugin",
        manifest_str,
        "--json",
        spec_str,
        spec_str,
    ])
    .env("PYTHONDONTWRITEBYTECODE", "1")
    .output()
    .expect("run diff");
    assert_eq!(
        diff.status.code(),
        Some(0),
        "diff failed:\nstdout:\n{}\nstderr:\n{}",
        String::from_utf8_lossy(&diff.stdout),
        String::from_utf8_lossy(&diff.stderr)
    );

    let structure = make_cmd(&[
        "structure",
        "--frontend-plugin",
        manifest_str,
        "--checks",
        "coverage",
        spec_str,
    ])
    .env("PYTHONDONTWRITEBYTECODE", "1")
    .output()
    .expect("run structure");
    assert_eq!(
        structure.status.code(),
        Some(0),
        "structure failed:\nstdout:\n{}\nstderr:\n{}",
        String::from_utf8_lossy(&structure.stdout),
        String::from_utf8_lossy(&structure.stderr)
    );

    let refine = make_cmd(&[
        "refine",
        "--frontend-plugin",
        manifest_str,
        spec_str,
        spec_str,
        map_str,
    ])
    .env("PYTHONDONTWRITEBYTECODE", "1")
    .output()
    .expect("run refine");
    assert_eq!(
        refine.status.code(),
        Some(0),
        "refine failed:\nstdout:\n{}\nstderr:\n{}",
        String::from_utf8_lossy(&refine.stdout),
        String::from_utf8_lossy(&refine.stderr)
    );

    let recorded: Vec<String> = fs::read_to_string(&log_path)
        .expect("read source_names.log")
        .lines()
        .map(str::to_string)
        .collect();
    assert_eq!(
        recorded.len(),
        7,
        "expected 7 plugin calls (check, meta, diff x2, structure, refine x2), got {recorded:?}"
    );
    for (idx, got) in recorded.iter().enumerate() {
        assert_eq!(
            got, spec_str,
            "plugin call #{idx} received source_name {got:?}, expected full path {spec_str:?}"
        );
        assert_ne!(
            got, "sample.kv",
            "plugin call #{idx} stripped source_name to basename"
        );
    }
    assert!(
        !tmp.path.join("__pycache__").exists(),
        "temp plugin __pycache__ must not exist"
    );
}

#[test]
fn sample_plugins_reject_duplicate_singleton_directives() {
    let tmp = TempDir::new("sample-dup-directives");
    let cases = [
        (
            "dup_steps.kv",
            "steps 1\nsteps 0\nstates s0, s1\ninitial s0\nflag ok\nstep go: s0 -> s1\ninvariant state != s1 or ok\n",
            "duplicate steps directive",
        ),
        (
            "dup_states.kv",
            "steps 1\nstates s0, s1\nstates s0, s1\ninitial s0\nflag ok\nstep go: s0 -> s1 set ok\ninvariant state != s1 or ok\n",
            "duplicate states directive",
        ),
        (
            "dup_initial.kv",
            "steps 1\nstates s0, s1\ninitial s0\ninitial s0\nflag ok\nstep go: s0 -> s1 set ok\ninvariant state != s1 or ok\n",
            "duplicate initial directive",
        ),
    ];

    for manifest in ["examples/plugins/tier1.toml", "examples/plugins/tier2.toml"] {
        for (filename, content, expected_msg) in cases {
            let spec_path = tmp.path.join(filename);
            fs::write(&spec_path, content).unwrap();
            let out = make_cmd(&[
                "check",
                "--frontend-plugin",
                manifest,
                spec_path.to_str().unwrap(),
            ])
            .env("PYTHONDONTWRITEBYTECODE", "1")
            .output()
            .expect("run xiryu");
            let stdout = String::from_utf8_lossy(&out.stdout);
            let stderr = String::from_utf8_lossy(&out.stderr);
            assert_eq!(
                out.status.code(),
                Some(2),
                "{manifest} {filename}: expected exit 2, got {:?}\nstdout:\n{stdout}\nstderr:\n{stderr}",
                out.status.code()
            );
            assert!(
                stderr.contains(expected_msg),
                "{manifest} {filename}: expected stderr to contain {expected_msg:?}\nstdout:\n{stdout}\nstderr:\n{stderr}"
            );
            assert!(
                stderr.contains("duplicate"),
                "{manifest} {filename}: expected stderr to mention duplicate\nstdout:\n{stdout}\nstderr:\n{stderr}"
            );
        }
    }
    assert!(
        !repo_root().join("examples/plugins/__pycache__").exists(),
        "examples/plugins/__pycache__ must not exist"
    );
}
