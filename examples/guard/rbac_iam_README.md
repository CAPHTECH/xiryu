# K8s RBAC & AWS IAM Multi-Hop Privilege Escalation (`examples/guard/`)

Runnable safe/unsafe fixtures for `xiryu guard k8s_rbac` and `xiryu guard aws_iam` (Issue #404).

## Fixtures

| Path | Expected Verdict | What It Demonstrates |
| :--- | :---: | :--- |
| `k8s_rbac_safe/` | `PASS` (exit `0`) | Least-privilege ConfigMap reader (`ServiceAccount` + `Role` + `RoleBinding`) |
| `k8s_rbac_unsafe/` | `FAIL` (exit `1`) | Multi-hop escalation (`ci-runner` → pod create → `ops-helper` → `impersonate` → `admin-sa` wildcard `*/*/*`) |
| `aws_iam_safe/iam_safe.json` | `PASS` (exit `0`) | Least-privilege S3 reader with scoped `AssumeRole` |
| `aws_iam_safe/iam_scp_blocked.json` | `PASS` (exit `0`) | Admin role escalation blocked by SCP (`s3:*` allowlist) |
| `aws_iam_unsafe/iam_multihop_unsafe.json` | `FAIL` (exit `1`) | 2-hop `AssumeRole` chain (`dev` → `hop` → `admin`), wildcard admin, unbounded `iam:PassRole`, and `Principal: "*"` trust |
| `aws_iam_unsafe/tf_iam_plan_unsafe.json` | `FAIL` (exit `1`) | Terraform plan JSON `aws_iam_*` role assumption escalation to wildcard admin |

## Commands (run from repository root)

```sh
XIRYU_BIN=./xiryu-forge-rs/target/release/xiryu

# K8s RBAC
"$XIRYU_BIN" guard k8s_rbac examples/guard/k8s_rbac_safe     # PASS (exit 0)
"$XIRYU_BIN" guard k8s_rbac examples/guard/k8s_rbac_unsafe   # FAIL (exit 1)

# AWS IAM (JSON/YAML policy graph and Terraform plan JSON)
"$XIRYU_BIN" guard aws_iam examples/guard/aws_iam_safe       # PASS (exit 0)
"$XIRYU_BIN" guard aws_iam examples/guard/aws_iam_unsafe     # FAIL (exit 1)

# JSON & SARIF output
"$XIRYU_BIN" guard --json --sarif /tmp/rbac.sarif k8s_rbac examples/guard/k8s_rbac_unsafe
"$XIRYU_BIN" guard --json --sarif /tmp/iam.sarif aws_iam examples/guard/aws_iam_unsafe
```

## Scope / unmodeled

- Evaluates static Kubernetes RBAC manifests (`ServiceAccount`, `Role`, `ClusterRole`, `RoleBinding`,
  `ClusterRoleBinding`, `*List`) and static AWS IAM policies (`xiryu-aws-iam/v1` and Terraform plan JSON
  `aws_iam_*` / `aws_organizations_policy`).
- **No live API calls**: `xiryu` never runs `kubectl` or AWS STS.
- **Fail-closed (exit `2`)**: dynamic `ClusterRole.aggregationRule`, AWS `Condition` clauses, `${...}`
  policy variables, `NotAction`/`NotResource`/`NotPrincipal`, unresolved references, and identifier collisions.
- Cross-account AWS resource policies, session policies, runtime pod admission controllers, and mutating
  webhooks are unmodeled.
