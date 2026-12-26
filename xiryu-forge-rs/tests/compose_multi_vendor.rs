//! End-to-end BoDD conformance suite for Issue #401: `xiryu compose` container
//! components (`struct` / `map` / `set` / `pool`), nondeterministic external API
//! actions, optional `external` manifest classification with strict `xiryu-compose/v1`
//! backward compatibility, `INCOMPLETE` (exit 3) limits, and fail-closed `ERROR` (exit 2).

use std::path::PathBuf;
use std::process::{Command, Output};
use std::sync::atomic::{AtomicUsize, Ordering};

use xiryu_forge_rs::json::{parse_json, Json};

static TMP_SEQ: AtomicUsize = AtomicUsize::new(0);

struct TempDir(PathBuf);

impl TempDir {
    fn new(prefix: &str) -> Self {
        let seq = TMP_SEQ.fetch_add(1, Ordering::Relaxed);
        let dir = std::env::temp_dir().join(format!("{prefix}-{}-{seq}", std::process::id()));
        std::fs::create_dir_all(&dir).expect("create temp dir");
        Self(dir)
    }

    fn write(&self, name: &str, body: &str) -> PathBuf {
        let p = self.0.join(name);
        std::fs::write(&p, body).expect("write temp file");
        p
    }
}

impl Drop for TempDir {
    fn drop(&mut self) {
        let _ = std::fs::remove_dir_all(&self.0);
    }
}

fn run_compose(args: &[&str]) -> Output {
    Command::new(env!("CARGO_BIN_EXE_xiryu"))
        .arg("compose")
        .args(args)
        .output()
        .expect("run xiryu compose")
}

fn write_multi_vendor_files(dir: &TempDir) -> (PathBuf, PathBuf, PathBuf, PathBuf) {
    dir.write(
        "idp.dsl",
        r#"
mode bmc
steps 2
map revoked : alice | bob -> bool = false
action revoke_alice: not revoked[alice] => next.revoked[alice]
forbid false
"#,
    );
    dir.write(
        "pay.dsl",
        r#"
mode bmc
steps 2
enum resp = idle | ok | timeout | err
init resp == idle
action charge_api: resp == idle => (next.resp == ok or next.resp == timeout or next.resp == err)
forbid false
"#,
    );
    dir.write(
        "app.dsl",
        r#"
mode bmc
steps 2
struct cfg {
    fail_closed: bool = true
}
var access
init not access
action grant: not access => next.access
action deny: access => not next.access
forbid false
"#,
    );
    let safe = dir.write(
        "safe.toml",
        r#"
require = ["idp.revoke_alice", "pay.charge_api", "app.grant", "app.deny"]

[components]
idp = { domain = "security_protocol", spec = "idp.dsl" }
pay = { domain = "security_protocol", spec = "pay.dsl" }
app = { domain = "security_protocol", spec = "app.dsl" }

[guards]
"app.grant" = { "idp.revoked[alice]" = false, "pay.resp" = "ok", "app.cfg.fail_closed" = true }

[forbid]
fail_open_timeout = { "pay.resp" = "timeout", "app.access" = true }
"#,
    );
    let unsafe_m = dir.write(
        "unsafe.toml",
        r#"
require = ["idp.revoke_alice", "pay.charge_api", "app.grant", "app.deny"]

[components]
idp = { domain = "security_protocol", spec = "idp.dsl" }
pay = { domain = "security_protocol", spec = "pay.dsl" }
app = { domain = "security_protocol", spec = "app.dsl" }

[guards]
"app.grant" = { "idp.revoked[alice]" = false, "app.cfg.fail_closed" = true }

[forbid]
fail_open_timeout = { "pay.resp" = "timeout", "app.access" = true }
"#,
    );
    let safe_ext = dir.write(
        "safe_ext.toml",
        r#"
require = ["idp.revoke_alice", "pay.charge_api", "app.grant", "app.deny"]
external = ["idp.revoke_alice", "pay.charge_api"]

[components]
idp = { domain = "security_protocol", spec = "idp.dsl" }
pay = { domain = "security_protocol", spec = "pay.dsl" }
app = { domain = "security_protocol", spec = "app.dsl" }

[guards]
"app.grant" = { "idp.revoked[alice]" = false, "pay.resp" = "ok", "app.cfg.fail_closed" = true }

[forbid]
fail_open_timeout = { "pay.resp" = "timeout", "app.access" = true }
"#,
    );
    let unsafe_ext = dir.write(
        "unsafe_ext.toml",
        r#"
require = ["idp.revoke_alice", "pay.charge_api", "app.grant", "app.deny"]
external = ["idp.revoke_alice", "pay.charge_api"]

[components]
idp = { domain = "security_protocol", spec = "idp.dsl" }
pay = { domain = "security_protocol", spec = "pay.dsl" }
app = { domain = "security_protocol", spec = "app.dsl" }

[guards]
"app.grant" = { "idp.revoked[alice]" = false, "app.cfg.fail_closed" = true }

[forbid]
fail_open_timeout = { "pay.resp" = "timeout", "app.access" = true }
"#,
    );
    (safe, unsafe_m, safe_ext, unsafe_ext)
}

fn parse_stdout_json(out: &Output) -> Json {
    let text = String::from_utf8(out.stdout.clone()).expect("utf8 stdout");
    parse_json(&text).unwrap_or_else(|e| panic!("invalid json: {e}\nstdout={text}"))
}

/// Oracle: `[Q1]`/`[Q3]` IdP (`map`) × Payment API (nondeterministic `ok`/`timeout`/`err`) × App (`struct`)
/// yields `SAFE` (exit 0) when Fail-Closed and `VIOLATION` (exit 1) when Fail-Open allows `timeout`.
#[test]
fn compose_containers_and_nondeterministic_api_safe_and_violation() {
    let dir = TempDir::new("xiryu-compose-mv");
    let (safe, unsafe_m, _, _) = write_multi_vendor_files(&dir);

    let out_safe = run_compose(&["--json", "--graph", safe.to_str().expect("utf8")]);
    assert_eq!(
        out_safe.status.code(),
        Some(0),
        "stderr={}",
        String::from_utf8_lossy(&out_safe.stderr)
    );
    let doc_safe = parse_stdout_json(&out_safe);
    assert_eq!(doc_safe.get("result").and_then(Json::as_str), Some("SAFE"));
    let init0 = doc_safe
        .get("model")
        .and_then(|m| m.get("graph"))
        .and_then(|g| g.get("initial"))
        .and_then(Json::as_array)
        .and_then(|a| a.first())
        .expect("initial state");
    assert_eq!(
        init0.get("idp.revoked[alice]").and_then(Json::as_bool),
        Some(false)
    );
    assert_eq!(
        init0.get("app.cfg.fail_closed").and_then(Json::as_bool),
        Some(true)
    );

    let out_bad = run_compose(&["--json", unsafe_m.to_str().expect("utf8")]);
    assert_eq!(
        out_bad.status.code(),
        Some(1),
        "stderr={}",
        String::from_utf8_lossy(&out_bad.stderr)
    );
    let doc_bad = parse_stdout_json(&out_bad);
    assert_eq!(
        doc_bad.get("result").and_then(Json::as_str),
        Some("VIOLATION")
    );
    let trace = doc_bad
        .get("model")
        .and_then(|m| m.get("violations"))
        .and_then(|v| v.get("fail_open_timeout"))
        .and_then(Json::as_array)
        .expect("fail_open_timeout trace");
    let last_state = trace.last().and_then(|s| s.get("state")).expect("last state");
    assert_eq!(
        last_state.get("pay.resp").and_then(Json::as_str),
        Some("timeout")
    );
    assert_eq!(
        last_state.get("app.access").and_then(Json::as_bool),
        Some(true)
    );
}

/// Oracle: `[Q4]` omitting `external` preserves exact `xiryu-compose/v1` keys;
/// specifying `external` adds `model.external_actions`, `delta.impact.external_actions`,
/// and `delta.impact.first_divergence.violations.<rule>.external`.
#[test]
fn compose_external_actions_classification_and_backward_compat() {
    let dir = TempDir::new("xiryu-compose-ext");
    let (safe, unsafe_m, safe_ext, unsafe_ext) = write_multi_vendor_files(&dir);

    let out_plain = run_compose(&[
        "--json",
        safe.to_str().expect("utf8"),
        unsafe_m.to_str().expect("utf8"),
    ]);
    assert_eq!(
        out_plain.status.code(),
        Some(1),
        "stderr={}",
        String::from_utf8_lossy(&out_plain.stderr)
    );
    let doc_plain = parse_stdout_json(&out_plain);
    assert_eq!(
        doc_plain.get("result").and_then(Json::as_str),
        Some("CHANGED")
    );
    assert!(doc_plain.get("model").and_then(|m| m.get("external_actions")).is_none());
    assert!(
        doc_plain
            .get("delta")
            .and_then(|d| d.get("impact"))
            .and_then(|i| i.get("external_actions"))
            .is_none()
    );

    let out_ext = run_compose(&[
        "--json",
        safe_ext.to_str().expect("utf8"),
        unsafe_ext.to_str().expect("utf8"),
    ]);
    assert_eq!(
        out_ext.status.code(),
        Some(1),
        "stderr={}",
        String::from_utf8_lossy(&out_ext.stderr)
    );
    let doc_ext = parse_stdout_json(&out_ext);
    assert_eq!(doc_ext.get("result").and_then(Json::as_str), Some("CHANGED"));
    let ext_ops: Vec<&str> = doc_ext
        .get("model")
        .and_then(|m| m.get("external_actions"))
        .and_then(Json::as_array)
        .expect("model.external_actions")
        .iter()
        .filter_map(Json::as_str)
        .collect();
    assert_eq!(ext_ops, vec!["idp.revoke_alice", "pay.charge_api"]);
    assert!(
        doc_ext
            .get("delta")
            .and_then(|d| d.get("impact"))
            .and_then(|i| i.get("external_actions"))
            .and_then(Json::as_array)
            .is_some()
    );
    let div_ext = doc_ext
        .get("delta")
        .and_then(|d| d.get("impact"))
        .and_then(|i| i.get("first_divergence"))
        .and_then(|f| f.get("violations"))
        .and_then(|v| v.get("fail_open_timeout"))
        .and_then(|r| r.get("external"))
        .and_then(Json::as_bool);
    assert!(div_ext.is_some(), "expected first_divergence...external boolean");
}

/// Oracle: `[Q1]` `pool` and `set` components compose safely with dotted/indexed names.
#[test]
fn compose_pool_and_set_components_within_budget() {
    let dir = TempDir::new("xiryu-compose-ps");
    dir.write(
        "cluster.dsl",
        r#"
mode bmc
steps 2
pool pods 2 {
    healthy: bool = true
}
action drain_0: pods[0].healthy => not next.pods[0].healthy
forbid false
"#,
    );
    dir.write(
        "acl.dsl",
        r#"
mode bmc
steps 2
set members of (alice, bob) = {alice}
action add_bob: when not members[bob] insert members bob
forbid false
"#,
    );
    let manifest = dir.write(
        "ps.toml",
        r#"
require = ["cluster.drain_0", "acl.add_bob"]

[components]
cluster = { domain = "security_protocol", spec = "cluster.dsl" }
acl = { domain = "security_protocol", spec = "acl.dsl" }

[guards]
"cluster.drain_0" = { "acl.members[alice]" = true }

[forbid]
no_member_while_down = { "cluster.pods[0].healthy" = false, "acl.members[alice]" = false }
"#,
    );
    let out = run_compose(&["--json", manifest.to_str().expect("utf8")]);
    assert_eq!(
        out.status.code(),
        Some(0),
        "stderr={}",
        String::from_utf8_lossy(&out.stderr)
    );
    let doc = parse_stdout_json(&out);
    assert_eq!(doc.get("result").and_then(Json::as_str), Some("SAFE"));
}

/// Oracle: `[Q2]` product depth and tuple limits return `INCOMPLETE` (exit 3) with `delta == null`.
#[test]
fn compose_incomplete_exit_3_on_product_limit() {
    let dir = TempDir::new("xiryu-compose-inc");
    let (safe, _, _, _) = write_multi_vendor_files(&dir);

    for limit_args in [["--depth", "1"], ["--max-tuples", "2"]] {
        let out = run_compose(&[
            "--json",
            limit_args[0],
            limit_args[1],
            safe.to_str().expect("utf8"),
        ]);
        assert_eq!(
            out.status.code(),
            Some(3),
            "args={limit_args:?} stderr={}",
            String::from_utf8_lossy(&out.stderr)
        );
        let doc = parse_stdout_json(&out);
        assert_eq!(doc.get("result").and_then(Json::as_str), Some("INCOMPLETE"));
        assert_eq!(doc.get("delta"), Some(&Json::Null));
    }
}

/// Oracle: `[Q1]`/`[Q4]` `queue` components and unknown/duplicate `external` entries fail closed with exit 2.
#[test]
fn compose_error_exit_2_on_queue_bag_and_invalid_external() {
    let dir = TempDir::new("xiryu-compose-err");
    dir.write(
        "q.dsl",
        r#"
mode bmc
steps 1
queue q cap 2 of (a)
action push: enqueue q a
forbid false
"#,
    );
    let q_manifest = dir.write(
        "q.toml",
        r#"
require = ["svc.push"]
[components]
svc = { domain = "security_protocol", spec = "q.dsl" }
"#,
    );
    let out_q = run_compose(&["--json", q_manifest.to_str().expect("utf8")]);
    assert_eq!(out_q.status.code(), Some(2));
    assert!(out_q.stdout.is_empty());
    assert!(!out_q.stderr.is_empty());

    let (safe, _, _, _) = write_multi_vendor_files(&dir);
    let base_text = std::fs::read_to_string(&safe).expect("read safe.toml");
    for (name, line) in [
        ("unknown_ext.toml", "external = [\"idp.no_such_op\"]\n"),
        (
            "dup_ext.toml",
            "external = [\"idp.revoke_alice\", \"idp.revoke_alice\"]\n",
        ),
    ] {
        let p = dir.write(name, &format!("{line}{base_text}"));
        let out = run_compose(&["--json", p.to_str().expect("utf8")]);
        assert_eq!(out.status.code(), Some(2), "{name}");
        assert!(out.stdout.is_empty(), "{name}");
        assert!(!out.stderr.is_empty(), "{name}");
    }
}
