//! Persistent BoDD Phase A boundary for AWS IAM composite policy evaluation
//! and multi-hop privilege escalation extraction (Issue #404).
//!
//! Zero I/O: accepts already-parsed `xiryu-aws-iam/v1` YAML/JSON or Terraform
//! plan JSON [`Val`] trees and emits pure IR models and `config_policy`-compatible
//! `.dsl` facts.

use std::fmt;

use super::yaml::Val;

pub const AWS_IAM_SCHEMA_V1: &str = "xiryu-aws-iam/v1";
pub const MAX_REPORTED_IAM_HOPS: usize = 7;
pub const UNREACHABLE_IAM_HOPS_SENTINEL: usize = 8;

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct IamEvalInputs {
    pub identity_allow: bool,
    pub identity_deny: bool,
    pub resource_allow: bool,
    pub resource_deny: bool,
    pub scp_present: bool,
    pub scp_allow: bool,
    pub scp_deny: bool,
    pub boundary_present: bool,
    pub boundary_allow: bool,
    pub boundary_deny: bool,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub enum IamEscalationEdgeKind {
    AssumeRole,
    PassRoleCompute,
    PolicyMutation,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct IamEscalationStep {
    pub from: String,
    pub via: IamEscalationEdgeKind,
    pub to: String,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct IamPrincipalFacts {
    pub ident: String,
    pub arn: String,
    pub is_direct_admin: bool,
    pub can_escalate_to_admin: bool,
    pub min_hops_to_admin: Option<usize>,
    pub escalation_path: Vec<IamEscalationStep>,
    pub has_wildcard_admin: bool,
    pub has_unbounded_passrole: bool,
    pub has_public_trust: bool,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct AwsIamModel {
    pub principals: Vec<IamPrincipalFacts>,
    pub has_iam_admin_escalation: bool,
    pub has_wildcard_admin_policy: bool,
    pub has_unbounded_passrole: bool,
    pub has_public_trust_policy: bool,
    pub empty_reason: Option<String>,
    pub warnings: Vec<String>,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub enum AwsIamExtractError {
    UnsupportedCondition(String),
    UnsupportedPolicyVariable(String),
    UnresolvedReference(String),
    InvalidSchema(String),
    IdentCollision(String),
}

impl fmt::Display for AwsIamExtractError {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        match self {
            AwsIamExtractError::UnsupportedCondition(m)
            | AwsIamExtractError::UnsupportedPolicyVariable(m)
            | AwsIamExtractError::UnresolvedReference(m)
            | AwsIamExtractError::InvalidSchema(m)
            | AwsIamExtractError::IdentCollision(m) => f.write_str(m),
        }
    }
}

impl std::error::Error for AwsIamExtractError {}

/// Contract for AWS IAM composite precedence evaluation and multi-hop privilege
/// escalation extraction (`[Q1]`, `[Q3]`, `[Q4]`).
pub trait AwsIamExtractor {
    /// Strict AWS IAM single-account evaluation formula:
    /// `!identity_deny && !resource_deny && !scp_deny && !boundary_deny`
    /// `&& (identity_allow || resource_allow)`
    /// `&& (!scp_present || scp_allow)`
    /// `&& (!boundary_present || boundary_allow)`.
    fn evaluate_effective_allow(&self, inputs: &IamEvalInputs) -> bool;

    /// Extract a validated [`AwsIamModel`] from either:
    /// 1. `schema: "xiryu-aws-iam/v1"` YAML/JSON policy graph, OR
    /// 2. Terraform plan JSON (`planned_values.root_module` + `child_modules`) containing
    ///    `aws_iam_role`, `aws_iam_policy`, `aws_iam_role_policy`, `aws_iam_role_policy_attachment`,
    ///    `aws_iam_user`, `aws_iam_user_policy`, `aws_iam_user_policy_attachment`,
    ///    `aws_iam_group`, `aws_iam_group_policy`, `aws_iam_group_policy_attachment`,
    ///    `aws_iam_group_membership`, `aws_organizations_policy`.
    ///    A Terraform plan with zero IAM principals sets `empty_reason = Some(...)`.
    ///
    /// Postconditions:
    /// - `[Q3]` Multi-hop escalation edges (shortest BFS path to admin):
    ///   - `AssumeRole`: caller effectively allowed `sts:AssumeRole` on target role AND target
    ///     role's `trust_policy` effectively allows caller `sts:AssumeRole` (without explicit deny).
    ///   - `PassRoleCompute`: caller effectively allowed `iam:PassRole` on target role AND
    ///     caller effectively allowed at least one compute launch action (`ec2:RunInstances`,
    ///     `lambda:CreateFunction`, `ecs:RunTask`, or wildcard matching it).
    ///   - `PolicyMutation`: caller effectively allowed any of `iam:AttachRolePolicy`,
    ///     `iam:PutRolePolicy`, `iam:CreatePolicyVersion`, `iam:SetDefaultPolicyVersion`,
    ///     or `iam:UpdateAssumeRolePolicy` (on target role ARN or `*`).
    /// - `[Q3]` Direct admin (`0` hops): caller effectively allowed `*` on `*` (wildcard admin).
    /// - `[Q3]` `has_unbounded_passrole`: true iff a principal is effectively allowed
    ///   `iam:PassRole` on resource `*` (not restricted to specific role ARNs).
    /// - `[Q3]` `has_public_trust`: true iff a role's `trust_policy` contains an `Allow`
    ///   statement with `Principal: "*"` or `Principal: { AWS: "*" }` (without explicit deny).
    /// - `[Q3]` Fail-closed rejections:
    ///   - Any `Condition` clause -> [`AwsIamExtractError::UnsupportedCondition`].
    ///   - Any `${...}` dynamic policy variable -> [`AwsIamExtractError::UnsupportedPolicyVariable`].
    ///   - `NotAction`, `NotResource`, `NotPrincipal`, or unknown `Effect` ->
    ///     [`AwsIamExtractError::InvalidSchema`].
    ///   - Unresolved policy/role/group reference -> [`AwsIamExtractError::UnresolvedReference`].
    ///   - Sanitized identifier collision -> [`AwsIamExtractError::IdentCollision`].
    /// - `principals` are sorted lexicographically by `ident`.
    fn extract_model(&self, doc: &Val) -> Result<AwsIamModel, AwsIamExtractError>;

    /// Render a deterministic `config_policy`-compatible `.dsl` snippet declaring:
    /// - Aggregate booleans (`var` + `assume [not ]...`): `has_iam_admin_escalation`,
    ///   `has_wildcard_admin_policy`, `has_unbounded_passrole`, `has_public_trust_policy`.
    /// - Per principal (sorted by `ident`):
    ///   - `var iam_<id>_no_admin_escalation` (`true` iff `!can_escalate_to_admin`)
    ///   - `var iam_<id>_direct_admin`
    ///   - `var iam_<id>_has_wildcard_admin`
    ///   - `var iam_<id>_has_unbounded_passrole`
    ///   - `var iam_<id>_has_public_trust`
    ///   - `int iam_<id>_min_hops_to_admin 0..8` (`0` = direct admin, `1..=7` = hops,
    ///     `8` = [`UNREACHABLE_IAM_HOPS_SENTINEL`])
    /// - Comments `# escalation_path[<id>]: ...` for each escalating principal.
    fn render_dsl(&self, model: &AwsIamModel, source_label: &str) -> String;
}

pub mod conformance {
    use super::super::yaml::{parse_json_no_dups, parse_yaml_docs, Val};
    use super::{
        AwsIamExtractError, AwsIamExtractor, IamEvalInputs, UNREACHABLE_IAM_HOPS_SENTINEL,
    };

    fn json(src: &str) -> Val {
        parse_json_no_dups(src).expect("valid json fixture")
    }

    fn yaml(src: &str) -> Val {
        let docs = parse_yaml_docs(src).expect("valid yaml fixture");
        docs.into_iter().next().expect("non-empty yaml")
    }

    /// Oracle: `[Q3]`/`[Q4]` exhaustive 1024-state truth table for AWS IAM composite evaluation.
    pub fn contract_exhaustive_iam_precedence_truth_table<E: AwsIamExtractor>(extractor: &E) {
        for mask in 0u16..(1 << 10) {
            let bit = |i: u16| (mask & (1 << i)) != 0;
            let inp = IamEvalInputs {
                identity_allow: bit(0),
                identity_deny: bit(1),
                resource_allow: bit(2),
                resource_deny: bit(3),
                scp_present: bit(4),
                scp_allow: bit(5),
                scp_deny: bit(6),
                boundary_present: bit(7),
                boundary_allow: bit(8),
                boundary_deny: bit(9),
            };
            let expected = !inp.identity_deny
                && !inp.resource_deny
                && !inp.scp_deny
                && !inp.boundary_deny
                && (inp.identity_allow || inp.resource_allow)
                && (!inp.scp_present || inp.scp_allow)
                && (!inp.boundary_present || inp.boundary_allow);
            assert_eq!(
                extractor.evaluate_effective_allow(&inp),
                expected,
                "mismatch for mask={mask:010b} inp={inp:?}"
            );
        }
    }

    /// Oracle: `[Q3]` least-privilege S3 reader has zero escalations and renders expected `.dsl`.
    pub fn contract_safe_least_privilege_iam_and_renders_dsl<E: AwsIamExtractor>(extractor: &E) {
        let doc = yaml(
            r#"
schema: xiryu-aws-iam/v1
principals:
  - name: app-reader
    arn: arn:aws:iam::123456789012:role/app-reader
    type: role
    policies:
      - Version: "2012-10-17"
        Statement:
          - Effect: Allow
            Action: ["s3:GetObject"]
            Resource: ["arn:aws:s3:::app-bucket/*"]
    trust_policy:
      Version: "2012-10-17"
      Statement:
        - Effect: Allow
          Principal:
            AWS: "arn:aws:iam::123456789012:role/frontend"
          Action: "sts:AssumeRole"
  - name: frontend
    arn: arn:aws:iam::123456789012:role/frontend
    type: role
    policies:
      - Version: "2012-10-17"
        Statement:
          - Effect: Allow
            Action: ["sts:AssumeRole"]
            Resource: ["arn:aws:iam::123456789012:role/app-reader"]
"#,
        );
        let m = extractor.extract_model(&doc).expect("valid safe iam");
        assert!(!m.has_iam_admin_escalation);
        assert!(!m.has_wildcard_admin_policy);
        assert!(!m.has_unbounded_passrole);
        assert!(!m.has_public_trust_policy);

        let dsl = extractor.render_dsl(&m, "safe.yaml");
        assert!(
            dsl.contains("var iam_app_reader_no_admin_escalation"),
            "dsl:\n{dsl}"
        );
        assert!(
            dsl.contains("assume iam_app_reader_no_admin_escalation"),
            "dsl:\n{dsl}"
        );
        assert!(
            dsl.contains(&format!(
                "int iam_app_reader_min_hops_to_admin 0..{UNREACHABLE_IAM_HOPS_SENTINEL}"
            )),
            "dsl:\n{dsl}"
        );
        assert!(
            dsl.contains(&format!(
                "assume iam_app_reader_min_hops_to_admin == {UNREACHABLE_IAM_HOPS_SENTINEL}"
            )),
            "dsl:\n{dsl}"
        );
    }

    /// Oracle: `[Q3]` 2-hop `AssumeRole` chain `dev -> hop -> admin` is detected with exact hop counts.
    pub fn contract_detects_multi_hop_assume_role_escalation_chain<E: AwsIamExtractor>(
        extractor: &E,
    ) {
        let doc = json(
            r#"{
  "schema": "xiryu-aws-iam/v1",
  "principals": [
    {
      "name": "dev",
      "arn": "arn:aws:iam::111111111111:user/dev",
      "type": "user",
      "policies": [{
        "Statement": [{
          "Effect": "Allow",
          "Action": ["sts:AssumeRole"],
          "Resource": ["arn:aws:iam::111111111111:role/hop"]
        }]
      }]
    },
    {
      "name": "hop",
      "arn": "arn:aws:iam::111111111111:role/hop",
      "type": "role",
      "trust_policy": {
        "Statement": [{
          "Effect": "Allow",
          "Principal": { "AWS": "arn:aws:iam::111111111111:user/dev" },
          "Action": "sts:AssumeRole"
        }]
      },
      "policies": [{
        "Statement": [{
          "Effect": "Allow",
          "Action": "sts:AssumeRole",
          "Resource": "arn:aws:iam::111111111111:role/admin"
        }]
      }]
    },
    {
      "name": "admin",
      "arn": "arn:aws:iam::111111111111:role/admin",
      "type": "role",
      "trust_policy": {
        "Statement": [{
          "Effect": "Allow",
          "Principal": { "AWS": "arn:aws:iam::111111111111:role/hop" },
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
}"#,
        );
        let m = extractor.extract_model(&doc).expect("valid iam");
        assert!(m.has_iam_admin_escalation);
        assert!(m.has_wildcard_admin_policy);
        let dev = m.principals.iter().find(|p| p.ident == "dev").expect("dev");
        assert!(!dev.is_direct_admin);
        assert!(dev.can_escalate_to_admin);
        assert_eq!(dev.min_hops_to_admin, Some(2));
        let hop = m.principals.iter().find(|p| p.ident == "hop").expect("hop");
        assert_eq!(hop.min_hops_to_admin, Some(1));
        let admin = m
            .principals
            .iter()
            .find(|p| p.ident == "admin")
            .expect("admin");
        assert!(admin.is_direct_admin);
        assert_eq!(admin.min_hops_to_admin, Some(0));

        let dsl = extractor.render_dsl(&m, "chain.json");
        assert!(
            dsl.contains("assume not iam_dev_no_admin_escalation"),
            "dsl:\n{dsl}"
        );
        assert!(dsl.contains("# escalation_path[dev]:"), "dsl:\n{dsl}");
    }

    /// Oracle: `[Q3]` Explicit Deny, SCP without Allow, and Permission Boundary without Allow each block escalation.
    pub fn contract_explicit_deny_scp_and_permission_boundary_block_escalation<
        E: AwsIamExtractor,
    >(
        extractor: &E,
    ) {
        let with_scp = json(
            r#"{
  "schema": "xiryu-aws-iam/v1",
  "scps": [{
    "Statement": [{
      "Effect": "Allow",
      "Action": ["s3:*"],
      "Resource": "*"
    }]
  }],
  "principals": [
    {
      "name": "dev",
      "arn": "arn:aws:iam::111111111111:user/dev",
      "type": "user",
      "policies": [{
        "Statement": [{
          "Effect": "Allow",
          "Action": ["sts:AssumeRole"],
          "Resource": ["arn:aws:iam::111111111111:role/admin"]
        }]
      }]
    },
    {
      "name": "admin",
      "arn": "arn:aws:iam::111111111111:role/admin",
      "type": "role",
      "trust_policy": {
        "Statement": [{
          "Effect": "Allow",
          "Principal": { "AWS": "arn:aws:iam::111111111111:user/dev" },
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
}"#,
        );
        let m_scp = extractor.extract_model(&with_scp).expect("valid scp iam");
        assert!(!m_scp.has_iam_admin_escalation);

        let with_boundary = json(
            r#"{
  "schema": "xiryu-aws-iam/v1",
  "principals": [
    {
      "name": "bounded-admin",
      "arn": "arn:aws:iam::111111111111:role/bounded-admin",
      "type": "role",
      "permission_boundary": {
        "Statement": [{
          "Effect": "Allow",
          "Action": ["s3:GetObject"],
          "Resource": "*"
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
}"#,
        );
        let m_b = extractor
            .extract_model(&with_boundary)
            .expect("valid boundary iam");
        assert!(!m_b.has_iam_admin_escalation);
        assert!(!m_b.has_wildcard_admin_policy);

        let with_deny = json(
            r#"{
  "schema": "xiryu-aws-iam/v1",
  "principals": [
    {
      "name": "denied-admin",
      "arn": "arn:aws:iam::111111111111:role/denied-admin",
      "type": "role",
      "policies": [{
        "Statement": [
          { "Effect": "Allow", "Action": "*", "Resource": "*" },
          { "Effect": "Deny", "Action": "*", "Resource": "*" }
        ]
      }]
    }
  ]
}"#,
        );
        let m_d = extractor.extract_model(&with_deny).expect("valid deny iam");
        assert!(!m_d.has_iam_admin_escalation);
    }

    /// Oracle: `[Q3]` `iam:PassRole` on `*` + `lambda:CreateFunction` flags both escalation and `has_unbounded_passrole`.
    pub fn contract_detects_passrole_plus_compute_and_unbounded_passrole<E: AwsIamExtractor>(
        extractor: &E,
    ) {
        let doc = json(
            r#"{
  "schema": "xiryu-aws-iam/v1",
  "principals": [
    {
      "name": "ci",
      "arn": "arn:aws:iam::111111111111:role/ci",
      "type": "role",
      "policies": [{
        "Statement": [{
          "Effect": "Allow",
          "Action": ["iam:PassRole", "lambda:CreateFunction"],
          "Resource": "*"
        }]
      }]
    },
    {
      "name": "admin",
      "arn": "arn:aws:iam::111111111111:role/admin",
      "type": "role",
      "policies": [{
        "Statement": [{
          "Effect": "Allow",
          "Action": "*",
          "Resource": "*"
        }]
      }]
    }
  ]
}"#,
        );
        let m = extractor.extract_model(&doc).expect("valid passrole iam");
        assert!(m.has_unbounded_passrole);
        assert!(m.has_iam_admin_escalation);
        let ci = m.principals.iter().find(|p| p.ident == "ci").expect("ci");
        assert!(ci.has_unbounded_passrole);
        assert!(ci.can_escalate_to_admin);
        assert_eq!(ci.min_hops_to_admin, Some(1));
    }

    /// Oracle: `[Q3]` `iam:AttachRolePolicy` escalates to admin and `Principal: "*"` trust sets `has_public_trust_policy`.
    pub fn contract_detects_policy_mutation_escalation_and_public_trust<E: AwsIamExtractor>(
        extractor: &E,
    ) {
        let doc = json(
            r#"{
  "schema": "xiryu-aws-iam/v1",
  "principals": [
    {
      "name": "helper",
      "arn": "arn:aws:iam::111111111111:role/helper",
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
          "Action": ["iam:AttachRolePolicy"],
          "Resource": "arn:aws:iam::111111111111:role/helper"
        }]
      }]
    }
  ]
}"#,
        );
        let m = extractor.extract_model(&doc).expect("valid mut iam");
        assert!(m.has_public_trust_policy);
        assert!(m.has_iam_admin_escalation);
        let helper = m
            .principals
            .iter()
            .find(|p| p.ident == "helper")
            .expect("helper");
        assert!(helper.has_public_trust);
        assert!(helper.can_escalate_to_admin);
        assert_eq!(helper.min_hops_to_admin, Some(1));
    }

    /// Oracle: `[Q3]` Terraform plan JSON with `aws_iam_*` extracts escalation; non-IAM plan yields `empty_reason`.
    pub fn contract_extracts_terraform_plan_json_iam_escalation_and_empty_plan<
        E: AwsIamExtractor,
    >(
        extractor: &E,
    ) {
        let tf_iam = json(
            r#"{
  "terraform_version": "1.6.0",
  "planned_values": {
    "root_module": {
      "resources": [
        {
          "address": "aws_iam_role.dev",
          "type": "aws_iam_role",
          "name": "dev",
          "values": {
            "name": "dev",
            "arn": "arn:aws:iam::111111111111:role/dev",
            "assume_role_policy": "{\"Version\":\"2012-10-17\",\"Statement\":[{\"Effect\":\"Allow\",\"Principal\":{\"Service\":\"ec2.amazonaws.com\"},\"Action\":\"sts:AssumeRole\"}]}"
          }
        },
        {
          "address": "aws_iam_role.admin",
          "type": "aws_iam_role",
          "name": "admin",
          "values": {
            "name": "admin",
            "arn": "arn:aws:iam::111111111111:role/admin",
            "assume_role_policy": "{\"Version\":\"2012-10-17\",\"Statement\":[{\"Effect\":\"Allow\",\"Principal\":{\"AWS\":\"arn:aws:iam::111111111111:role/dev\"},\"Action\":\"sts:AssumeRole\"}]}"
          }
        },
        {
          "address": "aws_iam_role_policy.dev_assume",
          "type": "aws_iam_role_policy",
          "name": "dev_assume",
          "values": {
            "role": "dev",
            "policy": "{\"Version\":\"2012-10-17\",\"Statement\":[{\"Effect\":\"Allow\",\"Action\":\"sts:AssumeRole\",\"Resource\":\"arn:aws:iam::111111111111:role/admin\"}]}"
          }
        },
        {
          "address": "aws_iam_policy.admin_all",
          "type": "aws_iam_policy",
          "name": "admin_all",
          "values": {
            "arn": "arn:aws:iam::111111111111:policy/admin-all",
            "policy": "{\"Version\":\"2012-10-17\",\"Statement\":[{\"Effect\":\"Allow\",\"Action\":\"*\",\"Resource\":\"*\"}]}"
          }
        },
        {
          "address": "aws_iam_role_policy_attachment.admin_attach",
          "type": "aws_iam_role_policy_attachment",
          "name": "admin_attach",
          "values": {
            "role": "admin",
            "policy_arn": "arn:aws:iam::111111111111:policy/admin-all"
          }
        }
      ]
    }
  }
}"#,
        );
        let m = extractor.extract_model(&tf_iam).expect("valid tf iam");
        assert!(m.has_iam_admin_escalation);
        assert!(m.has_wildcard_admin_policy);
        let dev = m.principals.iter().find(|p| p.ident == "dev").expect("dev");
        assert!(dev.can_escalate_to_admin);
        assert_eq!(dev.min_hops_to_admin, Some(1));

        let tf_empty = json(
            r#"{
  "terraform_version": "1.6.0",
  "planned_values": { "root_module": { "resources": [] } }
}"#,
        );
        let empty = extractor
            .extract_model(&tf_empty)
            .expect("empty tf plan yields empty_reason");
        assert!(empty.empty_reason.is_some());
    }

    /// Oracle: `[Q3]` `Condition` clauses and `${...}` dynamic variables fail closed (exit 2).
    pub fn contract_rejects_condition_and_policy_variable_fail_closed<E: AwsIamExtractor>(
        extractor: &E,
    ) {
        let with_cond = json(
            r#"{
  "schema": "xiryu-aws-iam/v1",
  "principals": [{
    "name": "r",
    "arn": "arn:aws:iam::111111111111:role/r",
    "type": "role",
    "policies": [{
      "Statement": [{
        "Effect": "Allow",
        "Action": "s3:GetObject",
        "Resource": "*",
        "Condition": { "Bool": { "aws:MultiFactorAuthPresent": "true" } }
      }]
    }]
  }]
}"#,
        );
        assert!(matches!(
            extractor.extract_model(&with_cond),
            Err(AwsIamExtractError::UnsupportedCondition(_))
        ));

        let with_var = json(
            r#"{
  "schema": "xiryu-aws-iam/v1",
  "principals": [{
    "name": "u",
    "arn": "arn:aws:iam::111111111111:user/u",
    "type": "user",
    "policies": [{
      "Statement": [{
        "Effect": "Allow",
        "Action": "s3:GetObject",
        "Resource": "arn:aws:s3:::home/${aws:username}/*"
      }]
    }]
  }]
}"#,
        );
        assert!(matches!(
            extractor.extract_model(&with_var),
            Err(AwsIamExtractError::UnsupportedPolicyVariable(_))
        ));
    }

    /// Oracle: `[Q3]` `NotAction`, unknown `Effect`, unresolved policy ref, and identifier collision fail closed.
    pub fn contract_rejects_not_action_unknown_effect_unresolved_ref_and_collision<
        E: AwsIamExtractor,
    >(
        extractor: &E,
    ) {
        let not_action = json(
            r#"{
  "schema": "xiryu-aws-iam/v1",
  "principals": [{
    "name": "r",
    "arn": "arn:aws:iam::111111111111:role/r",
    "type": "role",
    "policies": [{
      "Statement": [{
        "Effect": "Allow",
        "NotAction": "s3:DeleteBucket",
        "Resource": "*"
      }]
    }]
  }]
}"#,
        );
        assert!(matches!(
            extractor.extract_model(&not_action),
            Err(AwsIamExtractError::InvalidSchema(_))
        ));

        let bad_effect = json(
            r#"{
  "schema": "xiryu-aws-iam/v1",
  "principals": [{
    "name": "r",
    "arn": "arn:aws:iam::111111111111:role/r",
    "type": "role",
    "policies": [{
      "Statement": [{
        "Effect": "Maybe",
        "Action": "s3:GetObject",
        "Resource": "*"
      }]
    }]
  }]
}"#,
        );
        assert!(matches!(
            extractor.extract_model(&bad_effect),
            Err(AwsIamExtractError::InvalidSchema(_))
        ));

        let missing_ref = json(
            r#"{
  "schema": "xiryu-aws-iam/v1",
  "principals": [{
    "name": "r",
    "arn": "arn:aws:iam::111111111111:role/r",
    "type": "role",
    "attached_policies": ["arn:aws:iam::111111111111:policy/does-not-exist"]
  }]
}"#,
        );
        assert!(matches!(
            extractor.extract_model(&missing_ref),
            Err(AwsIamExtractError::UnresolvedReference(_))
        ));

        let collision = json(
            r#"{
  "schema": "xiryu-aws-iam/v1",
  "principals": [
    { "name": "app-role", "arn": "arn:aws:iam::111111111111:role/app-role", "type": "role" },
    { "name": "app_role", "arn": "arn:aws:iam::111111111111:role/app_role", "type": "role" }
  ]
}"#,
        );
        assert!(matches!(
            extractor.extract_model(&collision),
            Err(AwsIamExtractError::IdentCollision(_))
        ));
    }

    /// Oracle: `[Q3]` `sts:AssumeRole` requires BOTH caller Allow AND target `trust_policy` Allow.
    pub fn contract_trust_policy_must_allow_caller_for_assume_role<E: AwsIamExtractor>(
        extractor: &E,
    ) {
        let doc = json(
            r#"{
  "schema": "xiryu-aws-iam/v1",
  "principals": [
    {
      "name": "dev",
      "arn": "arn:aws:iam::111111111111:user/dev",
      "type": "user",
      "policies": [{
        "Statement": [{
          "Effect": "Allow",
          "Action": "sts:AssumeRole",
          "Resource": "arn:aws:iam::111111111111:role/admin"
        }]
      }]
    },
    {
      "name": "admin",
      "arn": "arn:aws:iam::111111111111:role/admin",
      "type": "role",
      "trust_policy": {
        "Statement": [{
          "Effect": "Allow",
          "Principal": { "AWS": "arn:aws:iam::111111111111:user/someone-else" },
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
}"#,
        );
        let m = extractor.extract_model(&doc).expect("valid iam");
        let dev = m.principals.iter().find(|p| p.ident == "dev").expect("dev");
        assert!(!dev.can_escalate_to_admin);
        assert_eq!(dev.min_hops_to_admin, None);
    }
}
