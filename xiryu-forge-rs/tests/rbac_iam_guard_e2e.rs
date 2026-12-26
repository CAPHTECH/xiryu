//! End-to-end BoDD conformance suite for Issue #404: K8s RBAC (`k8s_rbac`)
//! and AWS IAM (`aws_iam`) multi-hop privilege escalation extraction, built-in
//! `guard` packs, waivers, fail-closed exit 2 rejections, and `diff` detection.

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
        if let Some(parent) = p.parent() {
            std::fs::create_dir_all(parent).expect("create parent dir");
        }
        std::fs::write(&p, body).expect("write temp file");
        p
    }
}

impl Drop for TempDir {
    fn drop(&mut self) {
        let _ = std::fs::remove_dir_all(&self.0);
    }
}

fn run_xiryu(args: &[&str]) -> Output {
    Command::new(env!("CARGO_BIN_EXE_xiryu"))
        .args(args)
        .output()
        .expect("run xiryu")
}

const RBAC_SAFE_SA_ROLE: &str = r#"
apiVersion: v1
kind: ServiceAccount
metadata:
  name: reader
  namespace: prod
---
apiVersion: rbac.authorization.k8s.io/v1
kind: Role
metadata:
  name: cm-read
  namespace: prod
rules:
  - apiGroups: [""]
    resources: ["configmaps"]
    verbs: ["get", "list"]
---
apiVersion: rbac.authorization.k8s.io/v1
kind: RoleBinding
metadata:
  name: bind-cm-read
  namespace: prod
subjects:
  - kind: ServiceAccount
    name: reader
    namespace: prod
roleRef:
  apiGroup: rbac.authorization.k8s.io
  kind: Role
  name: cm-read
"#;

const RBAC_UNSAFE_MULTIHOP: &str = r#"
apiVersion: v1
kind: ServiceAccount
metadata:
  name: helper
  namespace: ops
---
apiVersion: v1
kind: ServiceAccount
metadata:
  name: admin-sa
  namespace: kube-system
---
apiVersion: rbac.authorization.k8s.io/v1
kind: ClusterRole
metadata:
  name: imp-helper
rules:
  - apiGroups: [""]
    resources: ["serviceaccounts"]
    resourceNames: ["helper"]
    verbs: ["impersonate"]
---
apiVersion: rbac.authorization.k8s.io/v1
kind: ClusterRole
metadata:
  name: secret-super
rules:
  - apiGroups: ["*"]
    resources: ["*"]
    verbs: ["*"]
---
apiVersion: rbac.authorization.k8s.io/v1
kind: ClusterRoleBinding
metadata:
  name: dev-imp-helper
subjects:
  - kind: User
    name: dev
roleRef:
  apiGroup: rbac.authorization.k8s.io
  kind: ClusterRole
  name: imp-helper
---
apiVersion: rbac.authorization.k8s.io/v1
kind: ClusterRoleBinding
metadata:
  name: helper-to-super
subjects:
  - kind: ServiceAccount
    name: helper
    namespace: ops
roleRef:
  apiGroup: rbac.authorization.k8s.io
  kind: ClusterRole
  name: secret-super
"#;

const NON_RBAC_DEPLOYMENT: &str = r#"
apiVersion: apps/v1
kind: Deployment
metadata:
  name: web
spec: {}
"#;

const IAM_SAFE: &str = r#"{
  "schema": "xiryu-aws-iam/v1",
  "principals": [
    {
      "name": "reader",
      "arn": "arn:aws:iam::111111111111:role/reader",
      "type": "role",
      "policies": [{
        "Statement": [{
          "Effect": "Allow",
          "Action": ["s3:GetObject"],
          "Resource": ["arn:aws:s3:::data/*"]
        }]
      }]
    }
  ]
}"#;

const IAM_UNSAFE: &str = r#"{
  "schema": "xiryu-aws-iam/v1",
  "principals": [
    {
      "name": "dev",
      "arn": "arn:aws:iam::111111111111:user/dev",
      "type": "user",
      "policies": [{
        "Statement": [
          {
            "Effect": "Allow",
            "Action": ["sts:AssumeRole"],
            "Resource": ["arn:aws:iam::111111111111:role/admin"]
          },
          {
            "Effect": "Allow",
            "Action": ["iam:PassRole"],
            "Resource": "*"
          }
        ]
      }]
    },
    {
      "name": "admin",
      "arn": "arn:aws:iam::111111111111:role/admin",
      "type": "role",
      "trust_policy": {
        "Statement": [{
          "Effect": "Allow",
          "Principal": "*",
          "Action": "sts:AssumeRole"
        }]
      },
      "policies": [{
        "Statement": [{
          "Effect": "Allow",
          "Action": "*",
          "Resource": "*"
        }]
      }]
    }
  ]
}"#;

/// Oracle: `[Q1]`/`[Q2]` `guard k8s_rbac` combines a directory of manifests, passes on safe RBAC,
/// discloses skipped non-RBAC `Deployment` in `unmodeled`, and fails on multi-hop escalation.
#[test]
fn guard_k8s_rbac_directory_safe_passes_and_multihop_unsafe_fails() {
    let dir = TempDir::new("xiryu-rbac-guard");
    let safe_dir = dir.0.join("safe");
    let unsafe_dir = dir.0.join("unsafe");
    dir.write("safe/rbac.yaml", RBAC_SAFE_SA_ROLE);
    dir.write("safe/deploy.yaml", NON_RBAC_DEPLOYMENT);
    dir.write("unsafe/rbac.yaml", RBAC_UNSAFE_MULTIHOP);

    let r_safe = run_xiryu(&[
        "guard",
        "--json",
        "k8s_rbac",
        safe_dir.to_str().expect("utf8"),
    ]);
    assert_eq!(
        r_safe.status.code(),
        Some(0),
        "stderr={}\nstdout={}",
        String::from_utf8_lossy(&r_safe.stderr),
        String::from_utf8_lossy(&r_safe.stdout)
    );
    let safe_out = String::from_utf8(r_safe.stdout).expect("utf8");
    let safe_doc = parse_json(&safe_out).expect("json");
    assert_eq!(safe_doc.get("result").and_then(Json::as_str), Some("PASS"));
    assert!(
        safe_out.contains("Deployment"),
        "expected unmodeled Deployment disclosure:\n{safe_out}"
    );

    let r_bad = run_xiryu(&[
        "guard",
        "--json",
        "k8s_rbac",
        unsafe_dir.to_str().expect("utf8"),
    ]);
    assert_eq!(
        r_bad.status.code(),
        Some(1),
        "stderr={}\nstdout={}",
        String::from_utf8_lossy(&r_bad.stderr),
        String::from_utf8_lossy(&r_bad.stdout)
    );
    let bad_out = String::from_utf8(r_bad.stdout).expect("utf8");
    for cid in [
        "k8s-rbac.no-escalation-to-admin",
        "k8s-rbac.no-wildcard-privilege",
        "k8s-rbac.no-secret-read-escalation",
        "k8s-rbac.no-unrestricted-impersonate",
    ] {
        assert!(bad_out.contains(cid), "missing {cid} in:\n{bad_out}");
    }
}

/// Oracle: `[Q2]` `domain extract k8s_rbac` fails closed (exit 2) on `aggregationRule` and unknown kinds.
#[test]
fn domain_extract_k8s_rbac_fail_closed_on_aggregation_rule_and_unknown_kind() {
    let dir = TempDir::new("xiryu-rbac-err");
    let agg = dir.write(
        "agg.yaml",
        "apiVersion: rbac.authorization.k8s.io/v1\nkind: ClusterRole\nmetadata:\n  name: agg\naggregationRule:\n  clusterRoleSelectors: []\nrules: []\n",
    );
    let dep = dir.write("deploy.yaml", NON_RBAC_DEPLOYMENT);

    for p in [&agg, &dep] {
        let r = run_xiryu(&["domain", "extract", "k8s_rbac", p.to_str().expect("utf8")]);
        assert_eq!(r.status.code(), Some(2), "path={}", p.display());
        assert!(!r.stderr.is_empty());
    }
}

/// Oracle: `[Q1]`/`[Q3]` `guard aws_iam` passes on safe IAM and fails all 4 checks on unsafe multi-hop IAM.
#[test]
fn guard_aws_iam_safe_passes_and_multihop_unsafe_fails_all_four_checks() {
    let dir = TempDir::new("xiryu-iam-guard");
    let safe_p = dir.write("iam_safe.json", IAM_SAFE);
    let unsafe_p = dir.write("iam_unsafe.json", IAM_UNSAFE);

    let r_safe = run_xiryu(&["guard", "--json", "aws_iam", safe_p.to_str().expect("utf8")]);
    assert_eq!(
        r_safe.status.code(),
        Some(0),
        "stderr={}\nstdout={}",
        String::from_utf8_lossy(&r_safe.stderr),
        String::from_utf8_lossy(&r_safe.stdout)
    );

    let r_bad = run_xiryu(&["guard", "--json", "aws_iam", unsafe_p.to_str().expect("utf8")]);
    assert_eq!(
        r_bad.status.code(),
        Some(1),
        "stderr={}\nstdout={}",
        String::from_utf8_lossy(&r_bad.stderr),
        String::from_utf8_lossy(&r_bad.stdout)
    );
    let bad_out = String::from_utf8(r_bad.stdout).expect("utf8");
    for cid in [
        "aws-iam.no-escalation-to-admin",
        "aws-iam.no-wildcard-admin",
        "aws-iam.no-unbounded-passrole",
        "aws-iam.no-public-trust",
    ] {
        assert!(bad_out.contains(cid), "missing {cid} in:\n{bad_out}");
    }
}

/// Oracle: `[Q3]`/`[Q4]` removing an SCP is detected as behavioral drift via `xiryu diff --domain config_policy`.
#[test]
fn aws_iam_scp_mitigation_and_diff_detects_scp_removal() {
    let dir = TempDir::new("xiryu-iam-diff");
    let with_scp = dir.write(
        "with_scp.json",
        r#"{
  "schema": "xiryu-aws-iam/v1",
  "scps": [{ "Statement": [{ "Effect": "Allow", "Action": ["s3:*"], "Resource": "*" }] }],
  "principals": [
    {
      "name": "dev",
      "arn": "arn:aws:iam::111111111111:user/dev",
      "type": "user",
      "policies": [{ "Statement": [{ "Effect": "Allow", "Action": "sts:AssumeRole", "Resource": "arn:aws:iam::111111111111:role/admin" }] }]
    },
    {
      "name": "admin",
      "arn": "arn:aws:iam::111111111111:role/admin",
      "type": "role",
      "trust_policy": { "Statement": [{ "Effect": "Allow", "Principal": { "AWS": "arn:aws:iam::111111111111:user/dev" }, "Action": "sts:AssumeRole" }] },
      "policies": [{ "Statement": [{ "Effect": "Allow", "Action": "*", "Resource": "*" }] }]
    }
  ]
}"#,
    );
    let no_scp = dir.write(
        "no_scp.json",
        r#"{
  "schema": "xiryu-aws-iam/v1",
  "principals": [
    {
      "name": "dev",
      "arn": "arn:aws:iam::111111111111:user/dev",
      "type": "user",
      "policies": [{ "Statement": [{ "Effect": "Allow", "Action": "sts:AssumeRole", "Resource": "arn:aws:iam::111111111111:role/admin" }] }]
    },
    {
      "name": "admin",
      "arn": "arn:aws:iam::111111111111:role/admin",
      "type": "role",
      "trust_policy": { "Statement": [{ "Effect": "Allow", "Principal": { "AWS": "arn:aws:iam::111111111111:user/dev" }, "Action": "sts:AssumeRole" }] },
      "policies": [{ "Statement": [{ "Effect": "Allow", "Action": "*", "Resource": "*" }] }]
    }
  ]
}"#,
    );
    let f1 = dir.0.join("v1_facts.dsl");
    let f2 = dir.0.join("v2_facts.dsl");
    for (src, dst) in [(&with_scp, &f1), (&no_scp, &f2)] {
        let r = run_xiryu(&[
            "domain",
            "extract",
            "aws_iam",
            src.to_str().expect("utf8"),
            "-o",
            dst.to_str().expect("utf8"),
        ]);
        assert_eq!(r.status.code(), Some(0), "{}", String::from_utf8_lossy(&r.stderr));
    }
    let m1 = dir.write(
        "m1.dsl",
        "mode bmc\nsteps 1\ninclude v1_facts.dsl\nvar escalated\ninit not escalated\naction assume_admin: not iam_dev_no_admin_escalation and not escalated => next.escalated\nforbid false\n",
    );
    let m2 = dir.write(
        "m2.dsl",
        "mode bmc\nsteps 1\ninclude v2_facts.dsl\nvar escalated\ninit not escalated\naction assume_admin: not iam_dev_no_admin_escalation and not escalated => next.escalated\nforbid false\n",
    );
    let d = run_xiryu(&[
        "diff",
        "--domain",
        "config_policy",
        "--json",
        m1.to_str().expect("utf8"),
        m2.to_str().expect("utf8"),
    ]);
    assert_eq!(
        d.status.code(),
        Some(1),
        "stderr={}\nstdout={}",
        String::from_utf8_lossy(&d.stderr),
        String::from_utf8_lossy(&d.stdout)
    );
}

/// Oracle: `[Q3]` `Condition` clauses and `${...}` dynamic variables fail closed with exit 2.
#[test]
fn aws_iam_fail_closed_exit_2_on_condition_and_policy_variable() {
    let dir = TempDir::new("xiryu-iam-err");
    let cond = dir.write(
        "cond.json",
        r#"{"schema":"xiryu-aws-iam/v1","principals":[{"name":"r","arn":"arn:aws:iam::111111111111:role/r","type":"role","policies":[{"Statement":[{"Effect":"Allow","Action":"s3:GetObject","Resource":"*","Condition":{"Bool":{"aws:SecureTransport":"true"}}}]}]}]}"#,
    );
    let pvar = dir.write(
        "var.json",
        r#"{"schema":"xiryu-aws-iam/v1","principals":[{"name":"u","arn":"arn:aws:iam::111111111111:user/u","type":"user","policies":[{"Statement":[{"Effect":"Allow","Action":"s3:GetObject","Resource":"arn:aws:s3:::b/${aws:username}/*"}]}]}]}"#,
    );
    for p in [&cond, &pvar] {
        let r_ext = run_xiryu(&["domain", "extract", "aws_iam", p.to_str().expect("utf8")]);
        assert_eq!(r_ext.status.code(), Some(2), "extract {}", p.display());
        let r_grd = run_xiryu(&["guard", "aws_iam", p.to_str().expect("utf8")]);
        assert_eq!(r_grd.status.code(), Some(2), "guard {}", p.display());
    }
}

/// Oracle: `[Q2]` waivers file (`xiryu-guard-waivers/v1`) can waive explicitly approved RBAC escalations.
#[test]
fn guard_k8s_rbac_waiver_allows_explicitly_waived_escalation() {
    let dir = TempDir::new("xiryu-rbac-waiver");
    dir.write("app/rbac.yaml", RBAC_UNSAFE_MULTIHOP);
    dir.write(
        "waivers.toml",
        r#"
schema = "xiryu-guard-waivers/v1"

[[waiver]]
target = "app"
check = "*"
reason = "Break-glass cluster admin test fixture"
expires = 2099-12-31
"#,
    );
    let r = Command::new(env!("CARGO_BIN_EXE_xiryu"))
        .current_dir(&dir.0)
        .args(["guard", "--json", "k8s_rbac", "--waivers", "waivers.toml", "app"])
        .output()
        .expect("run xiryu");
    assert_eq!(
        r.status.code(),
        Some(0),
        "stderr={}\nstdout={}",
        String::from_utf8_lossy(&r.stderr),
        String::from_utf8_lossy(&r.stdout)
    );
}
