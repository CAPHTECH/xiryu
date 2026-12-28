//! End-to-end CLI tests for `xiryu check --audit` (`xiryu-audit/v1`) and grouped `xiryu --help`
//! (Issue #452).

use std::path::PathBuf;
use std::process::Command;

use xiryu_forge_rs::audit_spec::{
    DEFAULT_TOP_HELP_GROUPS, NOT_REQUESTED_STATUS, SKIPPED_STATUS, TOP_HELP_USAGE, TOP_SUBCOMMANDS,
};
use xiryu_forge_rs::json::{parse_json, Json};

fn repo_root() -> PathBuf {
    PathBuf::from(env!("CARGO_MANIFEST_DIR"))
        .parent()
        .expect("workspace root")
        .to_path_buf()
}

fn xiryu_bin() -> PathBuf {
    PathBuf::from(env!("CARGO_BIN_EXE_xiryu"))
}

fn run_xiryu(args: &[&str]) -> (i32, String, String) {
    let mut cmd = Command::new(xiryu_bin());
    cmd.args(args).current_dir(repo_root());
    if let Ok(c) = std::env::var("XIRYU_CADICAL") {
        cmd.env("XIRYU_CADICAL", c);
    }
    let out = cmd.output().expect("failed to execute xiryu");
    (
        out.status.code().unwrap_or(-1),
        String::from_utf8_lossy(&out.stdout).into_owned(),
        String::from_utf8_lossy(&out.stderr).into_owned(),
    )
}

fn extract_brace_choices(help_text: &str) -> Option<Vec<String>> {
    let bytes = help_text.as_bytes();
    let mut i = 0;
    while i < bytes.len() {
        if bytes[i] == b'{' {
            let start = i + 1;
            let mut j = start;
            while j < bytes.len()
                && (bytes[j].is_ascii_lowercase() || bytes[j] == b',' || bytes[j] == b'-')
            {
                j += 1;
            }
            if j > start && j < bytes.len() && bytes[j] == b'}' {
                return Some(help_text[start..j].split(',').map(str::to_owned).collect());
            }
        }
        i += 1;
    }
    None
}

fn require_solver() -> bool {
    let has_cadical = std::env::var_os("XIRYU_CADICAL").is_some_and(|v| !v.is_empty())
        || Command::new("cadical").arg("--version").output().is_ok();
    if !has_cadical {
        assert!(
            std::env::var_os("CI").is_none() && std::env::var_os("XIRYU_REQUIRE_CADICAL").is_none(),
            "cadical required in CI"
        );
        return false;
    }
    true
}

#[test]
fn top_help_is_grouped_and_preserves_usage_choices() {
    let (code, stdout, stderr) = run_xiryu(&["--help"]);
    assert_eq!(code, 0, "{stderr}");
    assert!(stderr.is_empty(), "{stderr}");
    let first_line = stdout.lines().next().expect("non-empty help");
    assert_eq!(first_line, TOP_HELP_USAGE);
    let choices = extract_brace_choices(&stdout).expect("usage choices required");
    let expected: Vec<String> = TOP_SUBCOMMANDS.iter().map(|s| (*s).to_owned()).collect();
    assert_eq!(choices, expected);
    assert_eq!(choices.len(), 18);
    for group in &DEFAULT_TOP_HELP_GROUPS {
        assert!(
            stdout.contains(group.heading),
            "missing heading {:?} in:\n{stdout}",
            group.heading
        );
        for entry in group.commands {
            assert!(
                stdout.contains(entry.name),
                "missing subcommand {:?} in:\n{stdout}",
                entry.name
            );
        }
    }
    let body = stdout.split_once('\n').map_or("", |(_, r)| r);
    assert!(
        extract_brace_choices(body).is_none(),
        "body must not contain another {{...}} choice list:\n{body}"
    );
}

#[test]
fn check_audit_clean_declarative_dsfl_returns_pass_and_not_requested() {
    if !require_solver() {
        return;
    }
    let (code, stdout, stderr) = run_xiryu(&[
        "check",
        "--audit",
        "--json",
        "--domain",
        "workflow",
        "examples/agent_ops/tool_approval_safe.dsl",
    ]);
    assert_eq!(code, 0, "stdout={stdout}\nstderr={stderr}");
    let doc = parse_json(&stdout).expect("valid xiryu-audit/v1 JSON");
    assert_eq!(doc.get("schema").and_then(Json::as_str), Some("xiryu-audit/v1"));
    assert_eq!(doc.get("status").and_then(Json::as_str), Some("PASS"));
    assert_eq!(doc.get("exit_code").and_then(Json::as_i64), Some(0));
    assert_eq!(doc.get("next_action").and_then(Json::as_str), Some("none"));
    let stages = doc.get("stages").expect("stages object");
    let check = stages.get("check").expect("check stage");
    assert_eq!(check.get("executed").and_then(Json::as_bool), Some(true));
    assert_eq!(check.get("status").and_then(Json::as_str), Some("VERIFIED"));
    assert_eq!(check.get("exit_code").and_then(Json::as_i64), Some(0));
    assert!(check.get("assurance").and_then(Json::as_str).is_some_and(|s| !s.is_empty()));
    assert!(check.get("scope").and_then(Json::as_str).is_some_and(|s| !s.is_empty()));
    assert!(check.get("unmodeled").and_then(Json::as_str).is_some_and(|s| !s.is_empty()));

    let top_unmodeled = doc.get("unmodeled").and_then(Json::as_str).unwrap_or("");
    for name in ["capability", "ambiguity", "structure", "meta"] {
        let st = stages.get(name).expect("downstream stage present");
        assert_eq!(st.get("executed").and_then(Json::as_bool), Some(false));
        assert_eq!(st.get("status").and_then(Json::as_str), Some(NOT_REQUESTED_STATUS));
        assert_eq!(st.get("exit_code"), Some(&Json::Null));
        assert!(top_unmodeled.contains(name), "top unmodeled must name {name}: {top_unmodeled}");
    }

    // Human summary mode without --json.
    let (hcode, hstdout, hstderr) = run_xiryu(&[
        "check",
        "--audit",
        "--domain",
        "workflow",
        "examples/agent_ops/tool_approval_safe.dsl",
    ]);
    assert_eq!(hcode, 0, "{hstdout}\n{hstderr}");
    assert!(hstdout.contains("[audit] check: VERIFIED (exit 0)"), "{hstdout}");
    assert!(hstdout.contains("[audit] Next action: none"), "{hstdout}");
    assert!(hstdout.contains("[xiryu] Result: PASS"), "{hstdout}");
}

#[test]
fn check_audit_safety_violation_short_circuits_downstream_as_skipped() {
    if !require_solver() {
        return;
    }
    let (code, stdout, stderr) = run_xiryu(&[
        "check",
        "--audit",
        "--json",
        "--audit-structure",
        "--audit-meta",
        "--domain",
        "workflow",
        "examples/agent_ops/tool_approval_unsafe.dsl",
    ]);
    assert_eq!(code, 1, "stdout={stdout}\nstderr={stderr}");
    let doc = parse_json(&stdout).expect("valid JSON");
    assert_eq!(doc.get("schema").and_then(Json::as_str), Some("xiryu-audit/v1"));
    assert_eq!(doc.get("status").and_then(Json::as_str), Some("VIOLATION"));
    assert_eq!(doc.get("exit_code").and_then(Json::as_i64), Some(1));
    assert_eq!(doc.get("next_action").and_then(Json::as_str), Some("fix_model"));
    let stages = doc.get("stages").expect("stages");
    assert_eq!(
        stages
            .get("check")
            .and_then(|s| s.get("status"))
            .and_then(Json::as_str),
        Some("VIOLATION")
    );
    for name in ["capability", "ambiguity", "structure", "meta"] {
        let st = stages.get(name).expect("downstream stage");
        assert_eq!(st.get("executed").and_then(Json::as_bool), Some(false));
        assert_eq!(st.get("status").and_then(Json::as_str), Some(SKIPPED_STATUS));
        assert_eq!(st.get("exit_code"), Some(&Json::Null));
    }
}

#[test]
fn check_audit_ambiguity_divergent_returns_ask_human_matching_standalone() {
    if !require_solver() {
        return;
    }
    let spec = "examples/api/payment_webhook_ambiguity.dsl";
    let (sa_code, sa_out, sa_err) = run_xiryu(&[
        "ambiguity",
        "--domain",
        "workflow",
        "--input-actions",
        "recv_payment_ok",
        "--internal-actions",
        "ship_order,dedup_ignore",
        "--observe",
        "shipments",
        "--json",
        spec,
    ]);
    assert_eq!(sa_code, 1, "standalone ambiguity failed: {sa_out}\n{sa_err}");
    let sa_doc = parse_json(&sa_out).expect("standalone ambiguity JSON");
    assert_eq!(sa_doc.get("status").and_then(Json::as_str), Some("DIVERGENT"));

    let (code, stdout, stderr) = run_xiryu(&[
        "check",
        "--audit",
        "--json",
        "--audit-observe",
        "shipments",
        "--audit-input-actions",
        "recv_payment_ok",
        "--domain",
        "workflow",
        spec,
    ]);
    assert_eq!(code, 1, "audit stdout={stdout}\nstderr={stderr}");
    let doc = parse_json(&stdout).expect("audit JSON");
    assert_eq!(doc.get("schema").and_then(Json::as_str), Some("xiryu-audit/v1"));
    assert_eq!(doc.get("status").and_then(Json::as_str), Some("DIVERGENT"));
    assert_eq!(doc.get("exit_code").and_then(Json::as_i64), Some(1));
    assert_eq!(doc.get("next_action").and_then(Json::as_str), Some("ask_human"));
    let stages = doc.get("stages").expect("stages");
    let amb = stages.get("ambiguity").expect("ambiguity stage");
    assert_eq!(amb.get("executed").and_then(Json::as_bool), Some(true));
    assert_eq!(amb.get("status").and_then(Json::as_str), Some("DIVERGENT"));
    assert_eq!(amb.get("exit_code").and_then(Json::as_i64), Some(1));
    assert!(
        amb.get("scope")
            .and_then(Json::as_str)
            .is_some_and(|s| s.contains("ship_order") && s.contains("dedup_ignore")),
        "scope must disclose inferred internal actions: {:?}",
        amb.get("scope")
    );
    for name in ["capability", "structure", "meta"] {
        let st = stages.get(name).expect("non-enabled stage");
        assert_eq!(st.get("executed").and_then(Json::as_bool), Some(false));
        assert_eq!(st.get("status").and_then(Json::as_str), Some(NOT_REQUESTED_STATUS));
    }
}

#[test]
fn check_audit_with_req_structure_meta_matches_individual_verdicts() {
    if !require_solver() {
        return;
    }
    let tmp = std::env::temp_dir().join(format!("xiryu-audit-e2e-{}", std::process::id()));
    std::fs::create_dir_all(&tmp).expect("temp dir");
    let req_path = tmp.join("req.txt");
    let json_out = tmp.join("audit.json");
    std::fs::write(&req_path, "capability read: run_readonly by llm_agent\n").expect("write req");
    let req_s = req_path.to_string_lossy().into_owned();
    let out_s = json_out.to_string_lossy().into_owned();
    let spec = "examples/agent_ops/tool_approval_safe.dsl";

    let (cap_code, cap_out, cap_err) = run_xiryu(&[
        "capability",
        "--domain",
        "workflow",
        "--req",
        &req_s,
        "--json",
        spec,
    ]);
    let cap_status = parse_json(&cap_out)
        .ok()
        .and_then(|j| j.get("status").and_then(Json::as_str).map(str::to_owned))
        .unwrap_or_default();
    let (st_code, _, st_err) = run_xiryu(&["structure", "--domain", "workflow", spec]);
    let (meta_code, _, meta_err) = run_xiryu(&["meta", "--domain", "workflow", spec]);

    let (code, stdout, stderr) = run_xiryu(&[
        "check",
        "--audit",
        "--json-out",
        &out_s,
        "--audit-req",
        &req_s,
        "--audit-structure",
        "--audit-meta",
        "--domain",
        "workflow",
        spec,
    ]);
    let file_text = std::fs::read_to_string(&json_out).expect("audit json-out written");
    let _ = std::fs::remove_dir_all(&tmp);

    assert_eq!(cap_code, 0, "{cap_out}\n{cap_err}");
    assert_eq!(st_code, 0, "{st_err}");
    let doc = parse_json(&file_text).expect("valid audit json-out");
    assert_eq!(doc.get("schema").and_then(Json::as_str), Some("xiryu-audit/v1"));
    assert!(stdout.contains("[xiryu] Result:"), "{stdout}");
    assert_eq!(code, cap_code.max(st_code).max(meta_code), "stdout={stdout}\nstderr={stderr}\nmeta_err={meta_err}");
    let stages = doc.get("stages").expect("stages");
    assert_eq!(
        stages.get("capability").and_then(|s| s.get("status")).and_then(Json::as_str),
        Some(cap_status.as_str())
    );
    assert_eq!(
        stages.get("structure").and_then(|s| s.get("exit_code")).and_then(Json::as_i64),
        Some(i64::from(st_code))
    );
    assert_eq!(
        stages.get("meta").and_then(|s| s.get("exit_code")).and_then(Json::as_i64),
        Some(i64::from(meta_code))
    );
    assert_eq!(
        stages.get("ambiguity").and_then(|s| s.get("status")).and_then(Json::as_str),
        Some(NOT_REQUESTED_STATUS)
    );
    for executed_name in ["check", "capability", "structure", "meta"] {
        let st = stages.get(executed_name).expect("stage");
        assert_eq!(st.get("executed").and_then(Json::as_bool), Some(true));
        assert!(st.get("assurance").and_then(Json::as_str).is_some_and(|s| !s.is_empty()));
        assert!(st.get("scope").and_then(Json::as_str).is_some_and(|s| !s.is_empty()));
        assert!(st.get("unmodeled").and_then(Json::as_str).is_some_and(|s| !s.is_empty()));
    }
}

#[test]
fn check_audit_rejects_invalid_combinations_with_exit_2() {
    let spec = "examples/agent_ops/tool_approval_safe.dsl";
    let cases: Vec<Vec<&str>> = vec![
        vec!["check", "--audit", "--domain", "workflow", spec, spec],
        vec!["check", "--audit", "--proof-bundle", "/tmp/xiryu-pb", spec],
        vec!["check", "--audit", "--recheck-bundle", spec],
        vec!["check", "--audit", "--domain", "workflow", "--emit-xry", "/tmp/x.xry", spec],
        vec!["check", "--audit", "--domain", "approval_flow", "examples/approval_flow/approval.aflow"],
        vec!["check", "--audit-meta", "--domain", "workflow", spec],
        vec!["check", "--audit", "--audit-input-actions", "a", "--domain", "workflow", spec],
        vec!["check", "--audit", "--audit-strict", "--domain", "workflow", spec],
    ];
    for args in cases {
        let (code, stdout, stderr) = run_xiryu(&args);
        assert_eq!(
            code, 2,
            "expected exit 2 for {args:?}, got {code}\nstdout={stdout}\nstderr={stderr}"
        );
    }
}

#[test]
fn check_audit_bounded_ltl_beyond_bound_returns_inconclusive_exit_3() {
    if !require_solver() {
        return;
    }
    let tmp = std::env::temp_dir().join(format!("xiryu-audit-ltl-{}", std::process::id()));
    std::fs::create_dir_all(&tmp).expect("temp dir");
    let spec_path = tmp.join("bounded_ltl.dsl");
    std::fs::write(
        &spec_path,
        "\
mode ltl
horizon 2
states s0, s1, s2, bad
initial s0
roles u
transition ok1: s0 -> s1 by u
transition ok_loop: s1 -> s1 by u
transition go2: s0 -> s2 by u
transition go3: s2 -> bad by u
transition bad_loop: bad -> bad by u
always_eventually state == s0 -> state == s1
",
    )
    .expect("write bounded ltl spec");
    let sp = spec_path.to_string_lossy().into_owned();
    let (code, stdout, stderr) = run_xiryu(&[
        "check",
        "--audit",
        "--json",
        "--domain",
        "workflow",
        &sp,
    ]);
    let _ = std::fs::remove_dir_all(&tmp);
    assert_eq!(code, 3, "expected INCONCLUSIVE exit 3, got {code}\nstdout={stdout}\nstderr={stderr}");
    let doc = parse_json(&stdout).expect("valid audit JSON");
    assert_eq!(doc.get("status").and_then(Json::as_str), Some("INCONCLUSIVE"));
    assert_eq!(doc.get("exit_code").and_then(Json::as_i64), Some(3));
    assert_eq!(doc.get("next_action").and_then(Json::as_str), Some("fix_model"));
}

#[test]
fn check_audit_refuses_json_out_overwrite_of_inputs() {
    let tmp = std::env::temp_dir().join(format!("xiryu-audit-overwrite-{}", std::process::id()));
    std::fs::create_dir_all(&tmp).expect("temp dir");
    let spec_path = tmp.join("s.dsl");
    let req_path = tmp.join("r.txt");
    let orig_spec = "mode induction\nhorizon 1\nstates a\ninitial a\nroles u\ntransition go: a -> a by u\nforbid false\n";
    let orig_req = "capability read: go by u\n";
    std::fs::write(&spec_path, orig_spec).expect("write spec");
    std::fs::write(&req_path, orig_req).expect("write req");
    let sp = spec_path.to_string_lossy().into_owned();
    let rp = req_path.to_string_lossy().into_owned();

    let (c1, _, e1) = run_xiryu(&["check", "--audit", "--domain", "workflow", "--json-out", &sp, &sp]);
    assert_eq!(c1, 2, "{e1}");
    assert_eq!(std::fs::read_to_string(&spec_path).unwrap(), orig_spec);

    let (c2, _, e2) = run_xiryu(&[
        "check", "--audit", "--domain", "workflow", "--audit-req", &rp, "--json-out", &rp, &sp,
    ]);
    assert_eq!(c2, 2, "{e2}");
    assert_eq!(std::fs::read_to_string(&req_path).unwrap(), orig_req);
    let _ = std::fs::remove_dir_all(&tmp);
}


#[test]
fn check_audit_accepts_native_verified_domain_sql_migration() {
    if !require_solver() {
        return;
    }
    let (code, stdout, stderr) = run_xiryu(&[
        "check",
        "--audit",
        "--json",
        "--domain",
        "sql_migration",
        "examples/db/expand_contract_safe.sqlm",
    ]);
    assert!(
        !stderr.contains("does not support custom Python DSFL domains"),
        "sql_migration must resolve as native VerifiedDomain, not Python DSFL: {stderr}"
    );
    assert_eq!(code, 0, "stdout={stdout}\nstderr={stderr}");
    let doc = parse_json(&stdout).expect("valid audit JSON");
    assert_eq!(doc.get("schema").and_then(Json::as_str), Some("xiryu-audit/v1"));
    assert_eq!(doc.get("status").and_then(Json::as_str), Some("PASS"));
}

#[test]
fn check_audit_help_scan_exact_flags_preserve_golden_prefix() {
    // Frozen golden case `tests/golden/help_detection.json`: `check --a --help` still exits 0.
    let (c_a, out_a, err_a) = run_xiryu(&["check", "--a", "--help"]);
    assert_eq!(c_a, 0, "{err_a}");
    assert!(out_a.starts_with("usage:"), "{out_a}");

    // Valid `--audit-req value --help` prints usage and exits 0.
    let (c_ok, out_ok, err_ok) = run_xiryu(&["check", "--audit-req", "foo.txt", "--help"]);
    assert_eq!(c_ok, 0, "{err_ok}");
    assert!(out_ok.starts_with("usage:"), "{out_ok}");

    // Missing value or explicit value on flag MUST fail closed with exit 2.
    for args in [
        vec!["check", "--audit-req", "--help"],
        vec!["check", "--audit", "--audit-req", "--help"],
        vec!["check", "--audit-observe", "--help"],
        vec!["check", "--audit-input-actions", "--help"],
        vec!["check", "--audit=bad", "--help"],
        vec!["check", "--audit-structure=bad", "--help"],
    ] {
        let (code, _, stderr) = run_xiryu(&args);
        assert_eq!(code, 2, "expected exit 2 for {args:?}, got {code}, stderr={stderr}");
    }
}

#[test]
fn check_audit_actor_expanded_input_actions_and_json_plus_json_out() {
    if !require_solver() {
        return;
    }
    let tmp = std::env::temp_dir().join(format!("xiryu-audit-both-{}", std::process::id()));
    std::fs::create_dir_all(&tmp).expect("temp dir");
    let json_out = tmp.join("audit.json");
    let out_s = json_out.to_string_lossy().into_owned();

    // M2: actor-expanded action label `run_readonly by llm_agent` resolves cleanly by index.
    // M4: `--json` AND `--json-out` write BOTH stdout and file.
    let (code, stdout, stderr) = run_xiryu(&[
        "check",
        "--audit",
        "--json",
        "--json-out",
        &out_s,
        "--audit-observe",
        "read_done",
        "--audit-input-actions",
        "run_readonly",
        "--domain",
        "workflow",
        "examples/agent_ops/tool_approval_safe.dsl",
    ]);
    let file_text = std::fs::read_to_string(&json_out).expect("json-out file must be written");
    let _ = std::fs::remove_dir_all(&tmp);
    assert_eq!(code, 0, "stdout={stdout}\nstderr={stderr}");
    assert!(!stdout.trim().is_empty(), "--json stdout must not be suppressed by --json-out");
    let sdoc = parse_json(&stdout).expect("valid stdout JSON");
    let fdoc = parse_json(&file_text).expect("valid file JSON");
    assert_eq!(sdoc.get("schema").and_then(Json::as_str), Some("xiryu-audit/v1"));
    assert_eq!(sdoc.get("status").and_then(Json::as_str), fdoc.get("status").and_then(Json::as_str));
    assert_eq!(
        sdoc.get("stages")
            .and_then(|s| s.get("ambiguity"))
            .and_then(|a| a.get("status"))
            .and_then(Json::as_str),
        Some("NO_DIVERGENCE")
    );
}

#[test]
fn check_audit_rejects_m3_and_m5_unsupported_flag_combinations() {
    let spec = "examples/agent_ops/tool_approval_safe.dsl";
    let tmp = std::env::temp_dir().join(format!("xiryu-audit-m5-{}", std::process::id()));
    std::fs::create_dir_all(&tmp).expect("temp dir");
    let xry_path = tmp.join("mini.xry");
    std::fs::write(&xry_path, "mode bmc\nsteps 1\nvar x\ninit not x\ntrans not next.x\nforbid x\n")
        .expect("write xry");
    let xp = xry_path.to_string_lossy().into_owned();
    let cases: Vec<Vec<&str>> = vec![
        vec!["check", "--audit", "--audit-observe", "shipments", "--domain", "workflow", spec],
        vec!["check", "--audit", "--evidence", "--json", "--domain", "workflow", spec],
        vec!["check", "--audit", "--full-trace", "--domain", "workflow", spec],
        vec!["check", "--audit", "--verbose", "--domain", "workflow", spec],
        vec!["check", "--audit", "--no-cache", &xp],
        vec!["check", "--audit", "--require-reference", &xp],
        vec!["check", "--audit", "--audit-strict", "--audit-meta", &xp],
    ];
    for args in cases {
        let (code, stdout, stderr) = run_xiryu(&args);
        assert_eq!(
            code, 2,
            "expected exit 2 for {args:?}, got {code}\nstdout={stdout}\nstderr={stderr}"
        );
    }
    let _ = std::fs::remove_dir_all(&tmp);
}

#[test]
fn check_audit_misleading_rejected_filename_does_not_trigger_exit_4() {
    if !require_solver() {
        return;
    }
    let tmp = std::env::temp_dir().join(format!("xiryu-audit-rejname-{}", std::process::id()));
    std::fs::create_dir_all(&tmp).expect("temp dir");
    let spec_path = tmp.join("REJECTED.xry");
    std::fs::write(
        &spec_path,
        "mode bmc\nsteps 1\nvar x\ninit not x\ntrans not next.x\nforbid x\n",
    )
    .expect("write REJECTED.xry");
    let sp = spec_path.to_string_lossy().into_owned();
    let (code, stdout, stderr) = run_xiryu(&["check", "--audit", "--json", "--audit-meta", &sp]);
    let _ = std::fs::remove_dir_all(&tmp);
    assert_ne!(code, 4, "filename REJECTED.xry must not trigger fake kernel rejection: {stdout}\n{stderr}");
    let doc = parse_json(&stdout).expect("valid audit JSON");
    assert_eq!(
        doc.get("stages")
            .and_then(|s| s.get("meta"))
            .and_then(|m| m.get("status"))
            .and_then(Json::as_str)
            .map(|s| s != "REJECTED"),
        Some(true),
        "meta status must not be REJECTED for REJECTED.xry: {stdout}"
    );
}

#[test]
fn check_audit_refuses_schema_overwrite_and_tier2_plugin_strict_meta() {
    let tmp = std::env::temp_dir().join(format!("xiryu-audit-r3-{}", std::process::id()));
    std::fs::create_dir_all(&tmp).expect("temp dir");
    let schema_path = tmp.join("dom.toml");
    let orig_schema = "[domain]\nname = \"tiny\"\nextends = \"workflow\"\n";
    let spec_path = tmp.join("s.dsl");
    std::fs::write(&schema_path, orig_schema).expect("write schema");
    std::fs::write(
        &spec_path,
        "mode induction\nhorizon 1\nstates a\ninitial a\nroles u\ntransition go: a -> a by u\nforbid false\n",
    )
    .expect("write spec");
    let dp = schema_path.to_string_lossy().into_owned();
    let sp = spec_path.to_string_lossy().into_owned();
    let (c_ov, _, e_ov) = run_xiryu(&[
        "check", "--audit", "--domain", &dp, "--json-out", &dp, &sp,
    ]);
    assert_eq!(c_ov, 2, "{e_ov}");
    assert_eq!(std::fs::read_to_string(&schema_path).unwrap(), orig_schema);

    // Tier 2 frontend plugin manifest with `--audit-strict --audit-meta` must exit 2.
    let manifest_path = tmp.join("plugin.toml");
    std::fs::write(
        &manifest_path,
        "\
protocol = \"xiryu-frontend/v1\"
mode = \"tier2\"
domain = \"fake_tier2\"
translator = [\"true\"]
reference = [\"false\"]
",
    )
    .expect("write tier2 manifest");
    let mp = manifest_path.to_string_lossy().into_owned();
    let (c_t2, _, e_t2) = run_xiryu(&[
        "check",
        "--audit",
        "--frontend-plugin",
        &mp,
        "--audit-strict",
        "--audit-meta",
        &sp,
    ]);
    let _ = std::fs::remove_dir_all(&tmp);
    assert_eq!(c_t2, 2, "{e_t2}");
}
