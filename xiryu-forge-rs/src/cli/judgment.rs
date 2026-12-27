//! Store, present, and re-check explicit human judgments on concrete execution examples
//! discovered by `diff` (#159) or `ambiguity` (#162), integrating with `capability` (#160),
//! `annotations` (`#: id:`), and `--baseline` git/file tampering detection (#164).
use super::*;
use crate::solver::probe_output;
use crate::annotations::{
    read_dsl_annotations, read_xry_annotations, SpecAnnotations, TargetAnnotation,
};
use crate::cnf::{
    build_concrete_sequence_cnf, eval_ast, sanity_cnf, BoolAst, DeclKind, Mode, Spec, Val,
};
use crate::explore::{fold, models, subst, ExploreError, Layer};
use crate::json::parse_json;
use crate::solver::{solve_and_certify, SolveOutcome};
use crate::tv::{eval_b, BExpr, BSemantics};
use crate::verify::verify_spec;
use crate::xry_parser::StateExpr;
use std::collections::{BTreeMap, BTreeSet, HashMap};
use std::process::Command;
use xiryu_decl_ir::{DeclarativeSchema, DeclarativeSpec, VarValues};

type State = Vec<usize>;

const STORE_SCHEMA: &str = "xiryu-judgments/v1";
const REPORT_SCHEMA: &str = "xiryu-judgment/v1";
const SCOPE: &str = "model-level finite executions, reachable states, and spec safety/capability checks under declared assumptions; undecided entries are never treated as approved";

// ---------------------------------------------------------------------------
// Pretty JSON writer for version-controlled judgment artifacts
// ---------------------------------------------------------------------------

fn write_pretty_json(j: &Json, indent: usize, out: &mut String) {
    match j {
        Json::Array(items) if items.is_empty() => out.push_str("[]"),
        Json::Array(items) => {
            out.push_str("[\n");
            for (idx, item) in items.iter().enumerate() {
                if idx > 0 {
                    out.push_str(",\n");
                }
                for _ in 0..(indent + 2) {
                    out.push(' ');
                }
                write_pretty_json(item, indent + 2, out);
            }
            out.push('\n');
            for _ in 0..indent {
                out.push(' ');
            }
            out.push(']');
        }
        Json::Object(entries) if entries.is_empty() => out.push_str("{}"),
        Json::Object(entries) => {
            out.push_str("{\n");
            for (idx, (k, v)) in entries.iter().enumerate() {
                if idx > 0 {
                    out.push_str(",\n");
                }
                for _ in 0..(indent + 2) {
                    out.push(' ');
                }
                crate::json::write_json_str(k, out);
                out.push_str(": ");
                write_pretty_json(v, indent + 2, out);
            }
            out.push('\n');
            for _ in 0..indent {
                out.push(' ');
            }
            out.push('}');
        }
        _ => j.write_to(out),
    }
}

pub(super) fn to_pretty_json(j: &Json) -> String {
    let mut out = String::with_capacity(512);
    write_pretty_json(j, 0, &mut out);
    out.push('\n');
    out
}

// ---------------------------------------------------------------------------
// Judgment Store Data Model (`xiryu-judgments/v1`)
// ---------------------------------------------------------------------------

#[derive(Debug, Clone, PartialEq)]
struct Provenance {
    source_tool: String,
    source_spec: Option<String>,
    source_domain: Option<String>,
    source_ref: Option<String>,
    comparison_point: Option<String>,
    diff_status: Option<String>,
    observed_vars: Vec<String>,
}

impl Provenance {
    fn to_json(&self) -> Json {
        Json::Object(vec![
            ("source_tool".into(), Json::Str(self.source_tool.clone())),
            (
                "source_spec".into(),
                self.source_spec
                    .as_ref()
                    .map_or(Json::Null, |s| Json::Str(s.clone())),
            ),
            (
                "source_domain".into(),
                self.source_domain
                    .as_ref()
                    .map_or(Json::Null, |s| Json::Str(s.clone())),
            ),
            (
                "source_ref".into(),
                self.source_ref
                    .as_ref()
                    .map_or(Json::Null, |s| Json::Str(s.clone())),
            ),
            (
                "comparison_point".into(),
                self.comparison_point
                    .as_ref()
                    .map_or(Json::Null, |s| Json::Str(s.clone())),
            ),
            (
                "diff_status".into(),
                self.diff_status
                    .as_ref()
                    .map_or(Json::Null, |s| Json::Str(s.clone())),
            ),
            (
                "observed_vars".into(),
                Json::Array(self.observed_vars.iter().cloned().map(Json::Str).collect()),
            ),
        ])
    }

    fn from_json(j: &Json, loc: &str) -> Result<Self, CliErr> {
        let obj = as_obj(j, loc)?;
        let source_tool = opt_str(obj, "source_tool", loc)?.unwrap_or_else(|| "manual".into());
        let source_spec = opt_str(obj, "source_spec", loc)?;
        let source_domain = opt_str(obj, "source_domain", loc)?;
        let source_ref = opt_str(obj, "source_ref", loc)?;
        let comparison_point = opt_str(obj, "comparison_point", loc)?;
        let diff_status = opt_str(obj, "diff_status", loc)?;
        let observed_vars = opt_str_list(obj, "observed_vars", loc)?;
        Ok(Self {
            source_tool,
            source_spec,
            source_domain,
            source_ref,
            comparison_point,
            diff_status,
            observed_vars,
        })
    }
}

#[derive(Debug, Clone, PartialEq)]
struct Precondition {
    initial_state: Option<Vec<(String, Json)>>,
    when: Option<String>,
}

impl Precondition {
    fn to_json(&self) -> Json {
        Json::Object(vec![
            (
                "initial_state".into(),
                self.initial_state
                    .as_ref()
                    .map_or(Json::Null, |m| Json::Object(m.clone())),
            ),
            (
                "when".into(),
                self.when
                    .as_ref()
                    .map_or(Json::Null, |s| Json::Str(s.clone())),
            ),
        ])
    }

    fn from_json(j: &Json, loc: &str) -> Result<Self, CliErr> {
        let obj = as_obj(j, loc)?;
        let initial_state = match obj_get(obj, "initial_state") {
            Some(Json::Null) | None => None,
            Some(Json::Object(fields)) => Some(fields.clone()),
            Some(_) => {
                return Err(CliErr::spec(format!(
                    "{loc}.precondition.initial_state: expected object or null"
                )))
            }
        };
        let when = opt_str(obj, "when", loc)?;
        Ok(Self {
            initial_state,
            when,
        })
    }
}

#[derive(Debug, Clone, PartialEq)]
struct ChoiceOption {
    choice_id: String,
    label: String,
    observation: Option<Vec<(String, Json)>>,
    action_sequence: Vec<String>,
    trace: Option<Vec<Json>>,
}

impl ChoiceOption {
    fn to_json(&self) -> Json {
        Json::Object(vec![
            ("choice_id".into(), Json::Str(self.choice_id.clone())),
            ("label".into(), Json::Str(self.label.clone())),
            (
                "observation".into(),
                self.observation
                    .as_ref()
                    .map_or(Json::Null, |m| Json::Object(m.clone())),
            ),
            (
                "action_sequence".into(),
                Json::Array(
                    self.action_sequence
                        .iter()
                        .cloned()
                        .map(Json::Str)
                        .collect(),
                ),
            ),
            (
                "trace".into(),
                self.trace
                    .as_ref()
                    .map_or(Json::Null, |t| Json::Array(t.clone())),
            ),
        ])
    }

    fn from_json(j: &Json, loc: &str) -> Result<Self, CliErr> {
        let obj = as_obj(j, loc)?;
        let choice_id = req_str(obj, "choice_id", loc)?;
        let label = opt_str(obj, "label", loc)?.unwrap_or_else(|| choice_id.clone());
        let observation = match obj_get(obj, "observation") {
            Some(Json::Null) | None => None,
            Some(Json::Object(fields)) => Some(fields.clone()),
            Some(_) => {
                return Err(CliErr::spec(format!(
                    "{loc}.observation: expected object or null"
                )))
            }
        };
        let action_sequence = opt_str_list(obj, "action_sequence", loc)?;
        let trace = match obj_get(obj, "trace") {
            Some(Json::Null) | None => None,
            Some(Json::Array(arr)) => Some(arr.clone()),
            Some(_) => return Err(CliErr::spec(format!("{loc}.trace: expected array or null"))),
        };
        Ok(Self {
            choice_id,
            label,
            observation,
            action_sequence,
            trace,
        })
    }
}

#[derive(Debug, Clone, PartialEq)]
struct DecisionSpec {
    selected_choice: Option<String>,
    observation: Option<Vec<(String, Json)>>,
    generalization: String,
    generalize_scope: Option<String>,
    spec_expr: Option<String>,
    spec_expr_kind: Option<String>,
    capability_spec: Option<String>,
    must_enable_spec: Option<String>,
    annotation_id: Option<String>,
    decided_by: Option<String>,
    rationale: Option<String>,
}

impl DecisionSpec {
    fn empty() -> Self {
        Self {
            selected_choice: None,
            observation: None,
            generalization: "exact".into(),
            generalize_scope: None,
            spec_expr: None,
            spec_expr_kind: None,
            capability_spec: None,
            must_enable_spec: None,
            annotation_id: None,
            decided_by: None,
            rationale: None,
        }
    }

    fn normative_key(&self) -> Json {
        Json::Object(vec![
            (
                "selected_choice".into(),
                self.selected_choice
                    .as_ref()
                    .map_or(Json::Null, |s| Json::Str(s.clone())),
            ),
            (
                "observation".into(),
                self.observation
                    .as_ref()
                    .map_or(Json::Null, |m| Json::Object(sorted_kv(m))),
            ),
            (
                "generalization".into(),
                Json::Str(self.generalization.clone()),
            ),
            (
                "generalize_scope".into(),
                self.generalize_scope
                    .as_ref()
                    .map_or(Json::Null, |s| Json::Str(s.clone())),
            ),
            (
                "spec_expr".into(),
                self.spec_expr
                    .as_ref()
                    .map_or(Json::Null, |s| Json::Str(s.clone())),
            ),
            (
                "spec_expr_kind".into(),
                self.spec_expr_kind
                    .as_ref()
                    .map_or(Json::Null, |s| Json::Str(s.clone())),
            ),
            (
                "capability_spec".into(),
                self.capability_spec
                    .as_ref()
                    .map_or(Json::Null, |s| Json::Str(s.clone())),
            ),
            (
                "must_enable_spec".into(),
                self.must_enable_spec
                    .as_ref()
                    .map_or(Json::Null, |s| Json::Str(s.clone())),
            ),
            (
                "annotation_id".into(),
                self.annotation_id
                    .as_ref()
                    .map_or(Json::Null, |s| Json::Str(s.clone())),
            ),
        ])
    }

    fn to_json(&self) -> Json {
        Json::Object(vec![
            (
                "selected_choice".into(),
                self.selected_choice
                    .as_ref()
                    .map_or(Json::Null, |s| Json::Str(s.clone())),
            ),
            (
                "observation".into(),
                self.observation
                    .as_ref()
                    .map_or(Json::Null, |m| Json::Object(m.clone())),
            ),
            (
                "generalization".into(),
                Json::Str(self.generalization.clone()),
            ),
            (
                "generalize_scope".into(),
                self.generalize_scope
                    .as_ref()
                    .map_or(Json::Null, |s| Json::Str(s.clone())),
            ),
            (
                "spec_expr".into(),
                self.spec_expr
                    .as_ref()
                    .map_or(Json::Null, |s| Json::Str(s.clone())),
            ),
            (
                "spec_expr_kind".into(),
                self.spec_expr_kind
                    .as_ref()
                    .map_or(Json::Null, |s| Json::Str(s.clone())),
            ),
            (
                "capability_spec".into(),
                self.capability_spec
                    .as_ref()
                    .map_or(Json::Null, |s| Json::Str(s.clone())),
            ),
            (
                "must_enable_spec".into(),
                self.must_enable_spec
                    .as_ref()
                    .map_or(Json::Null, |s| Json::Str(s.clone())),
            ),
            (
                "annotation_id".into(),
                self.annotation_id
                    .as_ref()
                    .map_or(Json::Null, |s| Json::Str(s.clone())),
            ),
            (
                "decided_by".into(),
                self.decided_by
                    .as_ref()
                    .map_or(Json::Null, |s| Json::Str(s.clone())),
            ),
            (
                "rationale".into(),
                self.rationale
                    .as_ref()
                    .map_or(Json::Null, |s| Json::Str(s.clone())),
            ),
        ])
    }

    fn from_json(j: &Json, loc: &str) -> Result<Self, CliErr> {
        let obj = as_obj(j, loc)?;
        let selected_choice = opt_str(obj, "selected_choice", loc)?;
        let observation = match obj_get(obj, "observation") {
            Some(Json::Null) | None => None,
            Some(Json::Object(fields)) => Some(fields.clone()),
            Some(_) => {
                return Err(CliErr::spec(format!(
                    "{loc}.decision.observation: expected object or null"
                )))
            }
        };
        let generalization =
            opt_str(obj, "generalization", loc)?.unwrap_or_else(|| "exact".into());
        if !matches!(generalization.as_str(), "exact" | "all_states_matching") {
            return Err(CliErr::spec(format!(
                "{loc}.decision.generalization: invalid value {generalization:?} (expected \"exact\" or \"all_states_matching\")"
            )));
        }
        let generalize_scope = opt_str(obj, "generalize_scope", loc)?;
        let spec_expr = opt_str(obj, "spec_expr", loc)?;
        let spec_expr_kind = opt_str(obj, "spec_expr_kind", loc)?;
        if let Some(k) = &spec_expr_kind {
            if !matches!(k.as_str(), "forbid" | "invariant") {
                return Err(CliErr::spec(format!(
                    "{loc}.decision.spec_expr_kind: invalid value {k:?} (expected \"forbid\" or \"invariant\")"
                )));
            }
        }
        let capability_spec = opt_str(obj, "capability_spec", loc)?;
        let must_enable_spec = opt_str(obj, "must_enable_spec", loc)?;
        let annotation_id = opt_str(obj, "annotation_id", loc)?;
        let decided_by = opt_str(obj, "decided_by", loc)?;
        let rationale = opt_str(obj, "rationale", loc)?;
        Ok(Self {
            selected_choice,
            observation,
            generalization,
            generalize_scope,
            spec_expr,
            spec_expr_kind,
            capability_spec,
            must_enable_spec,
            annotation_id,
            decided_by,
            rationale,
        })
    }
}

#[derive(Debug, Clone, PartialEq)]
struct JudgmentEntry {
    id: String,
    title: String,
    status: String,
    kind: Option<String>,
    provenance: Provenance,
    precondition: Precondition,
    action_sequence: Vec<String>,
    common_inputs: Vec<Json>,
    choices: Vec<ChoiceOption>,
    decision: DecisionSpec,
}

impl JudgmentEntry {
    fn is_confirmed(&self) -> bool {
        self.status == "confirmed"
    }

    fn effective_observation(&self) -> Option<&[(String, Json)]> {
        if let Some(obs) = &self.decision.observation {
            return Some(obs.as_slice());
        }
        if let Some(cid) = &self.decision.selected_choice {
            if let Some(ch) = self.choices.iter().find(|c| &c.choice_id == cid) {
                return ch.observation.as_deref();
            }
        }
        None
    }

    fn effective_action_sequence(&self) -> &[String] {
        if !self.action_sequence.is_empty() {
            return &self.action_sequence;
        }
        if let Some(cid) = &self.decision.selected_choice {
            if let Some(ch) = self.choices.iter().find(|c| &c.choice_id == cid) {
                if !ch.action_sequence.is_empty() {
                    return &ch.action_sequence;
                }
            }
        }
        &self.action_sequence
    }

    fn normative_signature(&self) -> Json {
        let mut obs_vars = self.provenance.observed_vars.clone();
        obs_vars.sort();
        Json::Object(vec![
            ("status".into(), Json::Str(self.status.clone())),
            (
                "kind".into(),
                self.kind
                    .as_ref()
                    .map_or(Json::Null, |k| Json::Str(k.clone())),
            ),
            (
                "precondition".into(),
                Json::Object(vec![
                    (
                        "initial_state".into(),
                        self.precondition
                            .initial_state
                            .as_ref()
                            .map_or(Json::Null, |m| Json::Object(sorted_kv(m))),
                    ),
                    (
                        "when".into(),
                        self.precondition
                            .when
                            .as_ref()
                            .map_or(Json::Null, |s| Json::Str(s.clone())),
                    ),
                ]),
            ),
            (
                "action_sequence".into(),
                Json::Array(
                    self.effective_action_sequence()
                        .iter()
                        .cloned()
                        .map(Json::Str)
                        .collect(),
                ),
            ),
            (
                "effective_observation".into(),
                self.effective_observation()
                    .map_or(Json::Null, |m| Json::Object(sorted_kv(m))),
            ),
            (
                "observed_vars".into(),
                Json::Array(obs_vars.into_iter().map(Json::Str).collect()),
            ),
            ("decision".into(), self.decision.normative_key()),
        ])
    }

    fn to_json(&self) -> Json {
        Json::Object(vec![
            ("id".into(), Json::Str(self.id.clone())),
            ("title".into(), Json::Str(self.title.clone())),
            ("status".into(), Json::Str(self.status.clone())),
            (
                "kind".into(),
                self.kind
                    .as_ref()
                    .map_or(Json::Null, |k| Json::Str(k.clone())),
            ),
            ("provenance".into(), self.provenance.to_json()),
            ("precondition".into(), self.precondition.to_json()),
            (
                "action_sequence".into(),
                Json::Array(
                    self.action_sequence
                        .iter()
                        .cloned()
                        .map(Json::Str)
                        .collect(),
                ),
            ),
            ("common_inputs".into(), Json::Array(self.common_inputs.clone())),
            (
                "choices".into(),
                Json::Array(self.choices.iter().map(ChoiceOption::to_json).collect()),
            ),
            ("decision".into(), self.decision.to_json()),
        ])
    }

    fn from_json(j: &Json, loc: &str) -> Result<Self, CliErr> {
        let obj = as_obj(j, loc)?;
        let id = req_str(obj, "id", loc)?;
        let title = opt_str(obj, "title", loc)?.unwrap_or_else(|| id.clone());
        let status = req_str(obj, "status", loc)?;
        if !matches!(status.as_str(), "undecided" | "confirmed") {
            return Err(CliErr::spec(format!(
                "{loc} ({id}): invalid status {status:?} (expected \"undecided\" or \"confirmed\")"
            )));
        }
        let kind = opt_str(obj, "kind", loc)?;
        if status == "undecided" {
            if kind.is_some() {
                return Err(CliErr::spec(format!(
                    "{loc} ({id}): undecided entry must have kind: null (never auto-confirm guesses)"
                )));
            }
        } else {
            let Some(k) = kind.as_deref() else {
                return Err(CliErr::spec(format!(
                    "{loc} ({id}): confirmed entry requires kind (permitted|forbidden|capability|must_enable)"
                )));
            };
            if !matches!(k, "permitted" | "forbidden" | "capability" | "must_enable") {
                return Err(CliErr::spec(format!(
                    "{loc} ({id}): invalid kind {k:?}"
                )));
            }
        }
        let provenance = match obj_get(obj, "provenance") {
            Some(p) => Provenance::from_json(p, &format!("{loc} ({id})"))?,
            None => Provenance {
                source_tool: "manual".into(),
                source_spec: None,
                source_domain: None,
                source_ref: None,
                comparison_point: None,
                diff_status: None,
                observed_vars: Vec::new(),
            },
        };
        let precondition = match obj_get(obj, "precondition") {
            Some(p) => Precondition::from_json(p, &format!("{loc} ({id})"))?,
            None => Precondition {
                initial_state: None,
                when: None,
            },
        };
        let action_sequence = opt_str_list(obj, "action_sequence", loc)?;
        let common_inputs = match obj_get(obj, "common_inputs") {
            Some(Json::Array(arr)) => arr.clone(),
            Some(Json::Null) | None => Vec::new(),
            Some(_) => {
                return Err(CliErr::spec(format!(
                    "{loc} ({id}): common_inputs must be an array"
                )))
            }
        };
        let choices = match obj_get(obj, "choices") {
            Some(Json::Array(arr)) => arr
                .iter()
                .enumerate()
                .map(|(ci, cj)| ChoiceOption::from_json(cj, &format!("{loc} ({id}).choices[{ci}]")))
                .collect::<Result<Vec<_>, _>>()?,
            Some(Json::Null) | None => Vec::new(),
            Some(_) => {
                return Err(CliErr::spec(format!(
                    "{loc} ({id}): choices must be an array"
                )))
            }
        };
        let decision = match obj_get(obj, "decision") {
            Some(d) => DecisionSpec::from_json(d, &format!("{loc} ({id})"))?,
            None => DecisionSpec::empty(),
        };

        // Enforce explicit generalization scope invariant (Criterion 2).
        if status == "confirmed" && decision.generalization == "all_states_matching" {
            let has_scope = decision
                .generalize_scope
                .as_deref()
                .is_some_and(|s| !s.trim().is_empty())
                || precondition
                    .when
                    .as_deref()
                    .is_some_and(|s| !s.trim().is_empty())
                || decision
                    .spec_expr
                    .as_deref()
                    .is_some_and(|s| !s.trim().is_empty())
                || decision
                    .must_enable_spec
                    .as_deref()
                    .is_some_and(|s| !s.trim().is_empty());
            if !has_scope {
                return Err(CliErr::spec(format!(
                    "{loc} ({id}): generalization=\"all_states_matching\" requires an explicit generalize_scope, precondition.when, spec_expr, or must_enable_spec"
                )));
            }
        }
        if status == "confirmed" {
            if let Some(cid) = &decision.selected_choice {
                if !choices.iter().any(|c| &c.choice_id == cid) {
                    return Err(CliErr::spec(format!(
                        "{loc} ({id}): selected_choice {cid:?} does not match any entry in choices"
                    )));
                }
            }
        }

        let entry = Self {
            id,
            title: title.clone(),
            status,
            kind,
            provenance,
            precondition,
            action_sequence,
            common_inputs,
            choices,
            decision,
        };
        if entry.status == "confirmed" && entry.kind.as_deref() == Some("forbidden") {
            let has_spec_expr = entry
                .decision
                .spec_expr
                .as_deref()
                .is_some_and(|s| !s.trim().is_empty());
            let has_seq = !entry.effective_action_sequence().is_empty();
            let has_obs = entry
                .effective_observation()
                .is_some_and(|obs| !obs.is_empty());
            if !has_spec_expr && !has_seq && !has_obs {
                return Err(CliErr::spec(format!(
                    "{loc} ({}): confirmed forbidden entry must specify decision.spec_expr, a non-empty action_sequence, or a non-empty observation",
                    entry.id
                )));
            }
        }
        Ok(entry)
    }
}

#[derive(Debug, Clone)]
struct JudgmentStore {
    spec: Option<String>,
    domain: Option<String>,
    entries: Vec<JudgmentEntry>,
}

impl JudgmentStore {
    fn empty(spec: Option<String>, domain: Option<String>) -> Self {
        Self {
            spec,
            domain,
            entries: Vec::new(),
        }
    }

    fn next_id(&self) -> String {
        let mut n = 1usize;
        loop {
            let cand = format!("J{n}");
            if !self.entries.iter().any(|e| e.id == cand) {
                return cand;
            }
            n += 1;
        }
    }

    fn to_json(&self) -> Json {
        Json::Object(vec![
            ("schema".into(), Json::Str(STORE_SCHEMA.into())),
            (
                "spec".into(),
                self.spec
                    .as_ref()
                    .map_or(Json::Null, |s| Json::Str(s.clone())),
            ),
            (
                "domain".into(),
                self.domain
                    .as_ref()
                    .map_or(Json::Null, |s| Json::Str(s.clone())),
            ),
            (
                "entries".into(),
                Json::Array(self.entries.iter().map(JudgmentEntry::to_json).collect()),
            ),
        ])
    }

    fn parse_str(text: &str, label: &str) -> Result<Self, CliErr> {
        let j = parse_json(text).map_err(|e| CliErr::spec(format!("{label}: invalid JSON: {e}")))?;
        let obj = as_obj(&j, label)?;
        let schema = req_str(obj, "schema", label)?;
        if schema != STORE_SCHEMA {
            return Err(CliErr::spec(format!(
                "{label}: unsupported schema {schema:?} (expected {STORE_SCHEMA:?})"
            )));
        }
        let spec = opt_str(obj, "spec", label)?;
        let domain = opt_str(obj, "domain", label)?;
        let entries_j = match obj_get(obj, "entries") {
            Some(Json::Array(arr)) => arr,
            _ => return Err(CliErr::spec(format!("{label}: entries must be an array"))),
        };
        let mut entries = Vec::with_capacity(entries_j.len());
        let mut seen_ids = BTreeSet::new();
        for (i, ej) in entries_j.iter().enumerate() {
            let entry = JudgmentEntry::from_json(ej, &format!("{label}.entries[{i}]"))?;
            if !seen_ids.insert(entry.id.clone()) {
                return Err(CliErr::spec(format!(
                    "{label}: duplicate judgment id {:?}",
                    entry.id
                )));
            }
            entries.push(entry);
        }
        Ok(Self {
            spec,
            domain,
            entries,
        })
    }

    fn load_file(path: &Path) -> Result<Self, CliErr> {
        let text = read_utf8_file(path)?;
        Self::parse_str(&text, &py_path_str(path))
    }

    fn load_or_empty(path: &Path, spec: Option<String>, domain: Option<String>) -> Result<Self, CliErr> {
        if path.exists() {
            Self::load_file(path)
        } else {
            Ok(Self::empty(spec, domain))
        }
    }

    fn save_file(&self, path: &Path) -> Result<(), CliErr> {
        if let Some(parent) = path.parent().filter(|p| !p.as_os_str().is_empty()) {
            fs::create_dir_all(parent).map_err(|e| {
                CliErr::msg(format!("failed to create directory {}: {e}", parent.display()))
            })?;
        }
        let content = to_pretty_json(&self.to_json());
        fs::write(path, content)
            .map_err(|e| CliErr::msg(format!("failed to write {}: {e}", path.display())))
    }
}

// ---------------------------------------------------------------------------
// JSON helper accessors
// ---------------------------------------------------------------------------

fn obj_get<'a>(entries: &'a [(String, Json)], key: &str) -> Option<&'a Json> {
    entries.iter().find(|(k, _)| k == key).map(|(_, v)| v)
}

fn as_obj<'a>(j: &'a Json, loc: &str) -> Result<&'a [(String, Json)], CliErr> {
    match j {
        Json::Object(entries) => Ok(entries.as_slice()),
        _ => Err(CliErr::spec(format!("{loc}: expected JSON object"))),
    }
}

fn req_str(entries: &[(String, Json)], key: &str, loc: &str) -> Result<String, CliErr> {
    match obj_get(entries, key) {
        Some(Json::Str(s)) => Ok(s.clone()),
        _ => Err(CliErr::spec(format!("{loc}: missing or non-string {key:?}"))),
    }
}

fn opt_str(entries: &[(String, Json)], key: &str, loc: &str) -> Result<Option<String>, CliErr> {
    match obj_get(entries, key) {
        None | Some(Json::Null) => Ok(None),
        Some(Json::Str(s)) => Ok(Some(s.clone())),
        Some(_) => Err(CliErr::spec(format!("{loc}: {key:?} must be string or null"))),
    }
}

fn opt_str_list(entries: &[(String, Json)], key: &str, loc: &str) -> Result<Vec<String>, CliErr> {
    match obj_get(entries, key) {
        None | Some(Json::Null) => Ok(Vec::new()),
        Some(Json::Array(arr)) => arr
            .iter()
            .map(|v| match v {
                Json::Str(s) => Ok(s.clone()),
                _ => Err(CliErr::spec(format!(
                    "{loc}: {key:?} elements must be strings"
                ))),
            })
            .collect(),
        Some(_) => Err(CliErr::spec(format!("{loc}: {key:?} must be array or null"))),
    }
}

fn sorted_kv(m: &[(String, Json)]) -> Vec<(String, Json)> {
    let mut copy = m.to_vec();
    copy.sort_by(|a, b| a.0.cmp(&b.0));
    copy
}

fn partial_state_compatible(a: &[(String, Json)], b: &[(String, Json)]) -> bool {
    let map_b: HashMap<&str, &Json> = b.iter().map(|(k, v)| (k.as_str(), v)).collect();
    for (k, va) in a {
        if let Some(vb) = map_b.get(k.as_str()) {
            if va != *vb {
                return false;
            }
        }
    }
    true
}

// ---------------------------------------------------------------------------
// Import from `ambiguity` (#162) and `diff` (#159)
// ---------------------------------------------------------------------------

fn extract_actions_from_trace(trace: &[Json], loc: &str) -> Result<Vec<String>, CliErr> {
    let mut actions = Vec::new();
    for (i, step) in trace.iter().enumerate() {
        let obj = as_obj(step, &format!("{loc}[{i}]"))?;
        if i == 0 {
            continue;
        }
        let act = req_str(obj, "action", &format!("{loc}[{i}]"))?;
        actions.push(act);
    }
    Ok(actions)
}

fn last_state_from_trace(trace: &[Json], loc: &str) -> Result<Vec<(String, Json)>, CliErr> {
    let last = trace
        .last()
        .ok_or_else(|| CliErr::spec(format!("{loc}: empty trace")))?;
    let obj = as_obj(last, loc)?;
    match obj_get(obj, "state") {
        Some(Json::Object(fields)) => Ok(fields.clone()),
        _ => Err(CliErr::spec(format!("{loc}: missing terminal state object"))),
    }
}

fn first_state_from_trace(trace: &[Json], loc: &str) -> Result<Vec<(String, Json)>, CliErr> {
    let first = trace
        .first()
        .ok_or_else(|| CliErr::spec(format!("{loc}: empty trace")))?;
    let obj = as_obj(first, loc)?;
    match obj_get(obj, "state") {
        Some(Json::Object(fields)) => Ok(fields.clone()),
        _ => Err(CliErr::spec(format!("{loc}: missing initial state object"))),
    }
}

fn import_from_ambiguity(
    amb_path: &Path,
    store: &mut JudgmentStore,
    spec_override: Option<&str>,
    domain_override: Option<&str>,
    title_override: Option<&str>,
) -> Result<Vec<JudgmentEntry>, CliErr> {
    let raw = read_utf8_file(amb_path)?;
    let label = py_path_str(amb_path);
    let doc = parse_json(&raw).map_err(|e| CliErr::spec(format!("{label}: invalid JSON: {e}")))?;
    let obj = as_obj(&doc, &label)?;
    let schema = req_str(obj, "schema", &label)?;
    if schema != "xiryu-ambiguity/v1" {
        return Err(CliErr::spec(format!(
            "{label}: expected schema \"xiryu-ambiguity/v1\", got {schema:?}"
        )));
    }
    let status = req_str(obj, "status", &label)?;
    if status != "DIVERGENT" {
        return Err(CliErr::msg(format!(
            "{label}: ambiguity status is {status:?}; only DIVERGENT outputs contain diverging choices for human judgment"
        )));
    }
    let observed_vars = opt_str_list(obj, "observed", &label)?;
    let comparison_point = opt_str(obj, "comparison_point", &label)?;

    let items: Vec<(&[(String, Json)], String)> = match obj_get(obj, "findings") {
        Some(Json::Array(arr)) if !arr.is_empty() => {
            let mut out = Vec::with_capacity(arr.len());
            for (idx, it) in arr.iter().enumerate() {
                let loc = format!("{label}.findings[{idx}]");
                out.push((as_obj(it, &loc)?, loc));
            }
            out
        }
        _ => vec![(obj, label.clone())],
    };

    let mut entries = Vec::with_capacity(items.len());
    let multi = items.len() > 1;
    for (idx, (item, loc)) in items.into_iter().enumerate() {
        let initial_state = match obj_get(item, "initial_state") {
            Some(Json::Object(fields)) => fields.clone(),
            _ => return Err(CliErr::spec(format!("{loc}: missing initial_state"))),
        };
        let common_inputs = match obj_get(item, "common_inputs") {
            Some(Json::Array(arr)) => arr.clone(),
            _ => Vec::new(),
        };
        let obs_a = match obj_get(item, "observation_a") {
            Some(Json::Object(fields)) => fields.clone(),
            _ => return Err(CliErr::spec(format!("{loc}: missing observation_a"))),
        };
        let obs_b = match obj_get(item, "observation_b") {
            Some(Json::Object(fields)) => fields.clone(),
            _ => return Err(CliErr::spec(format!("{loc}: missing observation_b"))),
        };
        let trace_a = match obj_get(item, "trace_a") {
            Some(Json::Array(arr)) => arr.clone(),
            _ => return Err(CliErr::spec(format!("{loc}: missing trace_a"))),
        };
        let trace_b = match obj_get(item, "trace_b") {
            Some(Json::Array(arr)) => arr.clone(),
            _ => return Err(CliErr::spec(format!("{loc}: missing trace_b"))),
        };
        let acts_a = extract_actions_from_trace(&trace_a, &format!("{loc}.trace_a"))?;
        let acts_b = extract_actions_from_trace(&trace_b, &format!("{loc}.trace_b"))?;

        let obs_summary_a = Json::Object(obs_a.clone()).to_json_string();
        let obs_summary_b = Json::Object(obs_b.clone()).to_json_string();
        let id = store.next_id();
        let q_title = opt_str(item, "question", &loc)?;
        let title = match title_override {
            Some(t) if multi => format!("{t} ({})", idx + 1),
            Some(t) => t.to_string(),
            None => q_title.unwrap_or_else(|| {
                format!(
                    "Diverging observations on {}: {} vs {}",
                    observed_vars.join(","),
                    obs_summary_a,
                    obs_summary_b
                )
            }),
        };
        let entry = JudgmentEntry {
            id,
            title,
            status: "undecided".into(),
            kind: None,
            provenance: Provenance {
                source_tool: "ambiguity".into(),
                source_spec: spec_override.map(str::to_string).or_else(|| store.spec.clone()),
                source_domain: domain_override
                    .map(str::to_string)
                    .or_else(|| store.domain.clone()),
                source_ref: Some(label.clone()),
                comparison_point: comparison_point.clone(),
                diff_status: None,
                observed_vars: observed_vars.clone(),
            },
            precondition: Precondition {
                initial_state: Some(initial_state),
                when: None,
            },
            action_sequence: Vec::new(),
            common_inputs,
            choices: vec![
                ChoiceOption {
                    choice_id: "A".into(),
                    label: format!("Outcome A ({obs_summary_a})"),
                    observation: Some(obs_a),
                    action_sequence: acts_a,
                    trace: Some(trace_a),
                },
                ChoiceOption {
                    choice_id: "B".into(),
                    label: format!("Outcome B ({obs_summary_b})"),
                    observation: Some(obs_b),
                    action_sequence: acts_b,
                    trace: Some(trace_b),
                },
            ],
            decision: DecisionSpec::empty(),
        };
        if store.spec.is_none() {
            store.spec = entry.provenance.source_spec.clone();
        }
        if store.domain.is_none() {
            store.domain = entry.provenance.source_domain.clone();
        }
        store.entries.push(entry.clone());
        entries.push(entry);
    }
    Ok(entries)
}

fn import_from_diff(
    diff_path: &Path,
    store: &mut JudgmentStore,
    spec_override: Option<&str>,
    domain_override: Option<&str>,
    title_override: Option<&str>,
) -> Result<JudgmentEntry, CliErr> {
    let raw = read_utf8_file(diff_path)?;
    let label = py_path_str(diff_path);
    let doc = parse_json(&raw).map_err(|e| CliErr::spec(format!("{label}: invalid JSON: {e}")))?;
    let obj = as_obj(&doc, &label)?;
    let schema = req_str(obj, "schema", &label)?;
    if schema != "xiryu-diff/v1" {
        return Err(CliErr::spec(format!(
            "{label}: expected schema \"xiryu-diff/v1\", got {schema:?}"
        )));
    }
    let status = req_str(obj, "status", &label)?;
    if !matches!(status.as_str(), "REMOVED" | "ADDED" | "CHANGED") {
        return Err(CliErr::msg(format!(
            "{label}: diff status is {status:?}; only REMOVED, ADDED, or CHANGED outputs have execution examples"
        )));
    }
    let old_trace = match obj_get(obj, "old_trace") {
        Some(Json::Array(arr)) => Some(arr.clone()),
        Some(Json::Null) | None => None,
        _ => return Err(CliErr::spec(format!("{label}: invalid old_trace"))),
    };
    let new_trace = match obj_get(obj, "new_trace") {
        Some(Json::Array(arr)) => Some(arr.clone()),
        Some(Json::Null) | None => None,
        _ => return Err(CliErr::spec(format!("{label}: invalid new_trace"))),
    };
    let init_state = if let Some(tr) = &old_trace {
        first_state_from_trace(tr, &format!("{label}.old_trace"))?
    } else if let Some(tr) = &new_trace {
        first_state_from_trace(tr, &format!("{label}.new_trace"))?
    } else {
        return Err(CliErr::spec(format!(
            "{label}: diff output has neither old_trace nor new_trace"
        )));
    };

    let mut choices = Vec::new();
    let mut default_seq = Vec::new();
    if let Some(tr) = &old_trace {
        let acts = extract_actions_from_trace(tr, &format!("{label}.old_trace"))?;
        let obs = last_state_from_trace(tr, &format!("{label}.old_trace"))?;
        if default_seq.is_empty() {
            default_seq = acts.clone();
        }
        choices.push(ChoiceOption {
            choice_id: "A".into(),
            label: format!("Old spec execution ({status}: {})", acts.join(" -> ")),
            observation: Some(obs),
            action_sequence: acts,
            trace: Some(tr.clone()),
        });
    }
    if let Some(tr) = &new_trace {
        let acts = extract_actions_from_trace(tr, &format!("{label}.new_trace"))?;
        let obs = last_state_from_trace(tr, &format!("{label}.new_trace"))?;
        if default_seq.is_empty() {
            default_seq = acts.clone();
        }
        choices.push(ChoiceOption {
            choice_id: "B".into(),
            label: format!("New spec execution ({status}: {})", acts.join(" -> ")),
            observation: Some(obs),
            action_sequence: acts,
            trace: Some(tr.clone()),
        });
    }

    let id = store.next_id();
    let title = title_override.map(str::to_string).unwrap_or_else(|| {
        format!(
            "Behavioral difference ({status}): {}",
            if default_seq.is_empty() {
                "initial state".to_string()
            } else {
                default_seq.join(" -> ")
            }
        )
    });
    let entry = JudgmentEntry {
        id,
        title,
        status: "undecided".into(),
        kind: None,
        provenance: Provenance {
            source_tool: "diff".into(),
            source_spec: spec_override.map(str::to_string).or_else(|| store.spec.clone()),
            source_domain: domain_override
                .map(str::to_string)
                .or_else(|| store.domain.clone()),
            source_ref: Some(label),
            comparison_point: None,
            diff_status: Some(status),
            observed_vars: Vec::new(),
        },
        precondition: Precondition {
            initial_state: Some(init_state),
            when: None,
        },
        action_sequence: default_seq,
        common_inputs: Vec::new(),
        choices,
        decision: DecisionSpec::empty(),
    };
    if store.spec.is_none() {
        store.spec = entry.provenance.source_spec.clone();
    }
    if store.domain.is_none() {
        store.domain = entry.provenance.source_domain.clone();
    }
    store.entries.push(entry.clone());
    Ok(entry)
}

// ---------------------------------------------------------------------------
// Stakeholder presentation formatting
// ---------------------------------------------------------------------------

fn print_entry_for_stakeholder(e: &JudgmentEntry) {
    let status_banner = if e.status == "undecided" {
        "UNDECIDED (awaiting explicit human decision; never treated as approved)".to_string()
    } else {
        format!(
            "CONFIRMED ({}, generalization={})",
            e.kind.as_deref().unwrap_or("?"),
            e.decision.generalization
        )
    };
    println!("--- [{}] {} ---", e.id, e.title);
    println!("  Decision status : {status_banner}");
    println!(
        "  Provenance      : tool={}{}{}{}{}",
        e.provenance.source_tool,
        e.provenance
            .source_spec
            .as_deref()
            .map_or(String::new(), |s| format!(", spec={s}")),
        e.provenance
            .source_domain
            .as_deref()
            .map_or(String::new(), |d| format!(", domain={d}")),
        e.provenance
            .diff_status
            .as_deref()
            .map_or(String::new(), |s| format!(", diff_status={s}")),
        e.provenance
            .comparison_point
            .as_deref()
            .map_or(String::new(), |c| format!(", comparison_point={c}")),
    );
    if !e.provenance.observed_vars.is_empty() {
        println!(
            "  Observed fields : {}",
            e.provenance.observed_vars.join(", ")
        );
    }
    if let Some(init) = &e.precondition.initial_state {
        println!(
            "  Precondition    : initial_state={}",
            Json::Object(init.clone()).to_json_string()
        );
    }
    if let Some(w) = &e.precondition.when {
        println!("  When condition  : {w}");
    }
    if !e.common_inputs.is_empty() {
        let seq: Vec<String> = e
            .common_inputs
            .iter()
            .map(Json::to_json_string)
            .collect();
        println!("  External inputs : [{}]", seq.join(", "));
    }
    let seq = e.effective_action_sequence();
    if !seq.is_empty() {
        println!("  Action sequence : {}", seq.join(" -> "));
    }
    if !e.choices.is_empty() {
        println!("  Observation choices:");
        for ch in &e.choices {
            let obs_str = ch
                .observation
                .as_ref()
                .map_or_else(|| "null".into(), |m| Json::Object(m.clone()).to_json_string());
            let act_str = if ch.action_sequence.is_empty() {
                "(none)".into()
            } else {
                ch.action_sequence.join(" -> ")
            };
            println!(
                "    Choice {} : {} | observation={} | actions={}",
                ch.choice_id, ch.label, obs_str, act_str
            );
        }
    }
    if e.status == "undecided" {
        println!(
            "  Stakeholder question: Should this scenario (or one of the choices above) be permitted, forbidden, or maintained as a capability/must_enable?"
        );
        println!(
            "  Next step: confirm explicitly with `xiryu judgment --decide {} --outcome <permitted|forbidden|capability|must_enable> ...`",
            e.id
        );
    } else {
        if let Some(c) = &e.decision.selected_choice {
            println!("  Selected choice : {c}");
        }
        if let Some(expr) = &e.decision.spec_expr {
            println!(
                "  Spec expression : {} {}",
                e.decision.spec_expr_kind.as_deref().unwrap_or("forbid"),
                expr
            );
        }
        if let Some(cap) = &e.decision.capability_spec {
            println!("  Capability      : {cap}");
        }
        if let Some(me) = &e.decision.must_enable_spec {
            println!("  Must enable     : {me}");
        }
        if let Some(scope) = &e.decision.generalize_scope {
            println!("  Generalize scope: {scope}");
        }
        if let Some(aid) = &e.decision.annotation_id {
            println!("  Annotation ID   : {aid}");
        }
        if let Some(who) = &e.decision.decided_by {
            println!("  Decided by      : {who}");
        }
        if let Some(why) = &e.decision.rationale {
            println!("  Rationale       : {why}");
        }
    }
}

// ---------------------------------------------------------------------------
// Recording human decisions (`--decide`)
// ---------------------------------------------------------------------------

struct DecideArgs {
    id: String,
    create: bool,
    outcome: String,
    choice: Option<String>,
    expr: Option<String>,
    expr_kind: Option<String>,
    capability_spec: Option<String>,
    must_enable_spec: Option<String>,
    generalize: Option<String>,
    when_expr: Option<String>,
    annotation_id: Option<String>,
    decided_by: Option<String>,
    rationale: Option<String>,
    title: Option<String>,
    spec_path: Option<String>,
    domain: Option<String>,
}

fn apply_decide(store: &mut JudgmentStore, d: &DecideArgs) -> Result<JudgmentEntry, CliErr> {
    let idx = if let Some(pos) = store.entries.iter().position(|e| e.id == d.id) {
        pos
    } else if d.create {
        store.entries.push(JudgmentEntry {
            id: d.id.clone(),
            title: d.title.clone().unwrap_or_else(|| d.id.clone()),
            status: "undecided".into(),
            kind: None,
            provenance: Provenance {
                source_tool: "manual".into(),
                source_spec: d.spec_path.clone().or_else(|| store.spec.clone()),
                source_domain: d.domain.clone().or_else(|| store.domain.clone()),
                source_ref: None,
                comparison_point: None,
                diff_status: None,
                observed_vars: Vec::new(),
            },
            precondition: Precondition {
                initial_state: None,
                when: None,
            },
            action_sequence: Vec::new(),
            common_inputs: Vec::new(),
            choices: Vec::new(),
            decision: DecisionSpec::empty(),
        });
        store.entries.len() - 1
    } else {
        return Err(CliErr::msg(format!(
            "judgment id {:?} not found in store (pass --create to add a new manual entry)",
            d.id
        )));
    };

    let entry = &mut store.entries[idx];
    if let Some(t) = &d.title {
        entry.title = t.clone();
    }
    if let Some(sp) = &d.spec_path {
        entry.provenance.source_spec = Some(sp.clone());
        if store.spec.is_none() {
            store.spec = Some(sp.clone());
        }
    }
    if let Some(dm) = &d.domain {
        entry.provenance.source_domain = Some(dm.clone());
        if store.domain.is_none() {
            store.domain = Some(dm.clone());
        }
    }

    if d.outcome == "undecided" {
        entry.status = "undecided".into();
        entry.kind = None;
        entry.decision = DecisionSpec::empty();
        entry.decision.decided_by = d.decided_by.clone();
        entry.decision.rationale = d.rationale.clone();
        return Ok(entry.clone());
    }

    // Apply choice selection if specified.
    if let Some(cid) = &d.choice {
        let ch = entry
            .choices
            .iter()
            .find(|c| &c.choice_id == cid)
            .ok_or_else(|| {
                CliErr::spec(format!(
                    "choice {cid:?} not found in judgment {:?} (available: {})",
                    entry.id,
                    entry
                        .choices
                        .iter()
                        .map(|c| c.choice_id.as_str())
                        .collect::<Vec<_>>()
                        .join(", ")
                ))
            })?
            .clone();
        entry.decision.selected_choice = Some(cid.clone());
        entry.decision.observation = ch.observation;
        if !ch.action_sequence.is_empty() {
            entry.action_sequence = ch.action_sequence;
        }
    }

    if let Some(w) = &d.when_expr {
        entry.precondition.when = Some(w.clone());
    }

    let gen_mode = match d.generalize.as_deref() {
        Some("all_states") => "all_states_matching",
        Some("exact") | None => {
            if d.outcome == "must_enable" {
                "all_states_matching"
            } else {
                "exact"
            }
        }
        Some(other) => {
            return Err(CliErr::spec(format!(
                "invalid --generalize {other:?} (expected exact or all_states)"
            )))
        }
    };

    entry.decision.generalization = gen_mode.into();
    if gen_mode == "all_states_matching" {
        let scope = d
            .when_expr
            .clone()
            .or_else(|| entry.precondition.when.clone())
            .or_else(|| d.expr.clone())
            .or_else(|| d.must_enable_spec.clone());
        if scope.as_deref().is_none_or(|s| s.trim().is_empty()) {
            return Err(CliErr::spec(
                "--generalize all_states requires an explicit --when <expr> (or --expr / --must-enable)",
            ));
        }
        entry.decision.generalize_scope = scope;
    } else {
        entry.decision.generalize_scope = None;
    }

    match d.outcome.as_str() {
        "permitted" => {
            if entry.effective_action_sequence().is_empty()
                && entry.precondition.initial_state.is_none()
            {
                return Err(CliErr::spec(
                    "permitted judgment requires a --choice or an entry with action_sequence / precondition",
                ));
            }
            entry.decision.capability_spec = None;
            entry.decision.must_enable_spec = None;
        }
        "forbidden" => {
            if let Some(expr) = &d.expr {
                if expr.trim().is_empty() {
                    return Err(CliErr::spec(
                        "forbidden judgment --expr must not be empty",
                    ));
                }
                entry.decision.spec_expr = Some(expr.clone());
                entry.decision.spec_expr_kind =
                    Some(d.expr_kind.clone().unwrap_or_else(|| "forbid".into()));
            } else if entry.effective_action_sequence().is_empty()
                && !entry.effective_observation().is_some_and(|o| !o.is_empty())
            {
                return Err(CliErr::spec(
                    "forbidden judgment requires --choice, --expr, or an existing action_sequence",
                ));
            }
            entry.decision.capability_spec = None;
            entry.decision.must_enable_spec = None;
        }
        "capability" => {
            let cap_spec = d.capability_spec.clone().unwrap_or_else(|| {
                let seq = entry.effective_action_sequence();
                seq.join(" -> ")
            });
            if cap_spec.trim().is_empty() {
                return Err(CliErr::spec(
                    "capability judgment requires --capability \"a1 -> a2 -> ...\" or a selected --choice",
                ));
            }
            let mut cnt = 0usize;
            let _ = capability::parse_capability_body(&cap_spec, "--capability", &mut cnt)?;
            entry.decision.capability_spec = Some(cap_spec);
            entry.decision.must_enable_spec = None;
            entry.decision.spec_expr = None;
            entry.decision.spec_expr_kind = None;
        }
        "must_enable" => {
            let me_spec = d.must_enable_spec.clone().ok_or_else(|| {
                CliErr::spec(
                    "must_enable judgment requires --must-enable \"action when <expr>\"",
                )
            })?;
            let mut cnt = 0usize;
            let parsed = capability::parse_must_enable_body(&me_spec, "--must-enable", &mut cnt)?;
            if let capability::RawReq::MustEnable { cond, .. } = parsed {
                if entry.precondition.when.is_none() {
                    entry.precondition.when = Some(cond.clone());
                }
                if entry.decision.generalize_scope.is_none() {
                    entry.decision.generalize_scope = Some(cond);
                }
            }
            entry.decision.must_enable_spec = Some(me_spec);
            entry.decision.generalization = "all_states_matching".into();
            entry.decision.capability_spec = None;
            entry.decision.spec_expr = None;
            entry.decision.spec_expr_kind = None;
        }
        other => {
            return Err(CliErr::spec(format!(
                "invalid --outcome {other:?} (expected permitted|forbidden|capability|must_enable|undecided)"
            )));
        }
    }

    if d.outcome != "forbidden" {
        if let Some(expr) = &d.expr {
            entry.decision.spec_expr = Some(expr.clone());
            entry.decision.spec_expr_kind =
                Some(d.expr_kind.clone().unwrap_or_else(|| "forbid".into()));
        }
    }
    if let Some(aid) = &d.annotation_id {
        entry.decision.annotation_id = Some(aid.clone());
    }
    if let Some(who) = &d.decided_by {
        entry.decision.decided_by = Some(who.clone());
    }
    if let Some(why) = &d.rationale {
        entry.decision.rationale = Some(why.clone());
    }
    entry.status = "confirmed".into();
    entry.kind = Some(d.outcome.clone());

    Ok(entry.clone())
}

// ---------------------------------------------------------------------------
// Unified Spec Model Wrapper (Declarative DSFL + Core .xry)
// ---------------------------------------------------------------------------

struct ModelEnv {
    spec: Spec,
    domain: Option<(DeclarativeSpec, DeclarativeSchema)>,
    sem: BSemantics,
    var_names: Vec<String>,
    var_by_name: HashMap<String, usize>,
    sem_by_label: BTreeMap<String, usize>,
    spec_by_sem: Vec<usize>,
    trans_by_name: HashMap<String, usize>,
    annotations: SpecAnnotations,
    cap_model: Option<capability::Model>,
}

enum ModelLoadErr {
    Cli(CliErr),
    Rejected(String),
}

impl From<CliErr> for ModelLoadErr {
    fn from(e: CliErr) -> Self {
        Self::Cli(e)
    }
}

impl ModelEnv {
    fn load_from_path(
        cfg: &SolverConfig,
        path: &Path,
        domain_opt: Option<&str>,
    ) -> Result<Self, ModelLoadErr> {
        let raw_text = read_utf8_file(path)?;
        let (base, _) = include_base_for_path(path);
        let (_, source) = refine_source(path);
        Self::load_from_text(cfg, &raw_text, base.as_deref(), source.as_deref(), path, domain_opt)
    }

    fn load_from_text(
        cfg: &SolverConfig,
        raw_text: &str,
        base_dir: Option<&Path>,
        source_name: Option<&str>,
        display_path: &Path,
        domain_opt: Option<&str>,
    ) -> Result<Self, ModelLoadErr> {
        if let Some(domain_name) = domain_opt {
            let schema = xiryu_decl_ir::schema::load_declarative_schema_from_source(
                &resolve_schema_source_arg(domain_name),
                domains_dir_if_present().as_deref(),
                templates_dir_if_present().as_deref(),
            )
            .map_err(|e| {
                CliErr::msg(format!(
                    "judgment requires a declarative domain or core .xry: {}",
                    e.message
                ))
            })?;
            use xiryu_decl_ir::parser::{parse_declarative_spec, ParseOptions};
            let opts = ParseOptions {
                base_dir,
                source_name,
                needs_steps: true,
                ..Default::default()
            };
            let decl = parse_declarative_spec(&schema, raw_text, &opts)
                .map_err(|e| CliErr::spec(e.message))?;
            let xry =
                xiryu_decl_xry::emit_xry_checked(&decl).map_err(|e| CliErr::spec(e.message))?;
            let spec = crate::xry_parser::parse_xry_spec(&xry).map_err(CliErr::spec)?;
            let sem_obj = xiryu_decl_semantics::build_semantics(&decl)
                .map_err(|e| CliErr::spec(e.message))?;
            let (sem, _) = crate::decl::sem_object_to_tv(&sem_obj).map_err(CliErr::msg)?;
            let tv = crate::tv::validate_translation_for(
                cfg,
                &sem,
                &spec,
                crate::tv::TvScope::IncludeTransitions,
            )
            .map_err(|e| CliErr::msg(e.message()))?;
            if tv.status != "PASS" {
                if tv.has_rejected() {
                    return Err(ModelLoadErr::Rejected(format!(
                        "xiryu-kernel rejected 1-step translation validation proof on {} (declarative domain '{}'): {}",
                        display_path.display(),
                        schema.name,
                        tv.reason
                    )));
                }
                return Err(ModelLoadErr::Cli(CliErr::msg(format!(
                    "DOMAIN MISMATCH: 1-step translation validation failed on {} (declarative domain '{}'): {}",
                    display_path.display(),
                    schema.name,
                    tv.reason
                ))));
            }
            let annotations = read_dsl_annotations(raw_text, &schema, base_dir, source_name)
                .map_err(|e| match e {
                    crate::annotations::DslAnnotationError::Spec(se) => CliErr::spec(se.message),
                    crate::annotations::DslAnnotationError::Annotation(ae) => {
                        CliErr::spec(format!("ANNOTATION ERROR: {ae}"))
                    }
                })?;
            let eff_decls = decl.effective_decls();
            let var_names: Vec<String> = eff_decls.iter().map(decl_expr::display_name).collect();
            let mut var_by_name = HashMap::new();
            for (i, d) in eff_decls.iter().enumerate() {
                var_by_name.insert(decl_expr::display_name(d), i);
                var_by_name.insert(d.domain_name.clone(), i);
                var_by_name.insert(d.xry_name.clone(), i);
            }
            let cap_model = capability::Model::from_validated(
                spec.clone(),
                decl.clone(),
                sem.clone(),
                "judgment",
            )?;
            let sem_by_label = cap_model.sem_by_label.clone();
            let spec_by_sem = cap_model.spec_by_sem.clone();
            let trans_by_name = cap_model.trans_by_name.clone();
            Ok(Self {
                spec,
                domain: Some((decl, schema)),
                sem,
                var_names,
                var_by_name,
                sem_by_label,
                spec_by_sem,
                trans_by_name,
                annotations,
                cap_model: Some(cap_model),
            })
        } else {
            let (base_p, src_p) = structure_source(display_path);
            let eff_base = base_dir.or(base_p.as_deref());
            let eff_source = source_name.or(src_p.as_deref());
            let spec = parse_xry_source(&check_json::Source {
                text: raw_text,
                base_dir: eff_base,
                name: eff_source,
            })?;
            let annotations = read_xry_annotations(raw_text, eff_base, eff_source, &spec)
                .map_err(|ae| CliErr::spec(format!("ANNOTATION ERROR: {ae}")))?;
            let (sem, _) = ambiguity::spec_to_bsemantics(&spec)?;
            if sem.transitions.is_empty() {
                return Err(CliErr::msg(
                    "judgment requires a model with named transitions/actions",
                )
                .into());
            }
            let mut sem_by_label = BTreeMap::new();
            let mut trans_by_name = HashMap::with_capacity(sem.transitions.len());
            let mut spec_by_sem = Vec::with_capacity(sem.transitions.len());
            for (i, tr) in sem.transitions.iter().enumerate() {
                if sem_by_label.insert(tr.label.clone(), i).is_some() {
                    return Err(CliErr::msg(format!(
                        "duplicate action label {:?}",
                        tr.label
                    ))
                    .into());
                }
                trans_by_name.insert(tr.name.clone(), i);
                let spec_idx = spec
                    .actions
                    .iter()
                    .position(|a| a.name == tr.name)
                    .ok_or_else(|| {
                        CliErr::msg(format!(
                            "missing action {:?} in parsed .xry",
                            tr.name
                        ))
                    })?;
                spec_by_sem.push(spec_idx);
            }
            let mut var_names = Vec::with_capacity(spec.decls.len());
            let mut var_by_name = HashMap::new();
            for (i, d) in spec.decls.iter().enumerate() {
                let pub_n = spec.public_name(&d.name).to_owned();
                var_by_name.insert(pub_n.clone(), i);
                var_by_name.insert(d.name.clone(), i);
                var_names.push(pub_n);
            }
            Ok(Self {
                spec,
                domain: None,
                sem,
                var_names,
                var_by_name,
                sem_by_label,
                spec_by_sem,
                trans_by_name,
                annotations,
                cap_model: None,
            })
        }
    }

    fn state_to_vals(&self, s: &[usize]) -> Vec<Val> {
        s.iter()
            .enumerate()
            .map(|(j, &v)| self.sem.vars[j].values[v].clone())
            .collect()
    }

    fn vals_to_state(&self, vals: &[Val]) -> Result<State, String> {
        if vals.len() != self.sem.vars.len() {
            return Err("decoded state length mismatch".into());
        }
        vals.iter()
            .enumerate()
            .map(|(i, val)| {
                self.sem.vars[i]
                    .values
                    .iter()
                    .position(|v| v == val)
                    .ok_or_else(|| {
                        format!(
                            "decoded invalid value {val:?} for {}",
                            self.var_names[i]
                        )
                    })
            })
            .collect()
    }

    fn state_json(&self, s: &[usize]) -> Json {
        Json::Object(
            self.var_names
                .iter()
                .enumerate()
                .map(|(i, name)| {
                    let value = match &self.sem.vars[i].values[s[i]] {
                        Val::Bool(b) => Json::Bool(*b),
                        Val::Int(n) => Json::Int(*n),
                        Val::Enum(ev) => {
                            if let Some((decl, _)) = &self.domain {
                                let eff = decl.effective_decls();
                                let VarValues::Strings(labels) = &eff[i].values else {
                                    unreachable!()
                                };
                                Json::Str(labels[s[i]].clone())
                            } else {
                                Json::Str(ev.clone())
                            }
                        }
                    };
                    (name.clone(), value)
                })
                .collect(),
        )
    }

    fn trace_json(&self, steps: &[(Option<usize>, State)]) -> Json {
        Json::Array(
            steps
                .iter()
                .map(|(act, st)| {
                    let mut fields = vec![("state".into(), self.state_json(st))];
                    if let Some(ai) = act {
                        fields.push((
                            "action".into(),
                            Json::Str(self.sem.transitions[*ai].label.clone()),
                        ));
                    }
                    Json::Object(fields)
                })
                .collect(),
        )
    }

    fn replay(&self, steps: &[(Option<usize>, State)]) -> Result<(), String> {
        if let Some(cm) = &self.cap_model {
            return cm.replay(steps);
        }
        if steps.is_empty() || steps[0].0.is_some() {
            return Err("invalid trace shape".into());
        }
        let mut prev_bits: Option<Vec<bool>> = None;
        let mut prev_state: Option<&[usize]> = None;
        for (i, (act, st)) in steps.iter().enumerate() {
            let vals = self.state_to_vals(st);
            let bits = refine_cmd::atoms(&self.spec, &vals)?;
            let legal_a = match (&prev_bits, act) {
                (None, None) => refine_cmd::holds(&self.spec.inits, &bits, None)?,
                (Some(pbits), Some(ai)) => {
                    let name = &self.sem.transitions[*ai].name;
                    refine_cmd::step(&self.spec, pbits, &bits, Some(name))?
                }
                _ => return Err(format!("malformed trace step {i}")),
            };
            if !legal_a || !refine_cmd::holds(&self.spec.rules, &bits, None)? {
                return Err(format!("Path A rejected trace at step {i}"));
            }
            let legal_b = match (prev_state, act) {
                (None, None) => {
                    eval_b(&self.sem.init, st, None, None, &self.sem.transitions)?
                }
                (Some(pst), Some(ai)) => eval_b(
                    &self.sem.transitions[*ai].rel,
                    pst,
                    Some(st),
                    None,
                    &self.sem.transitions,
                )?,
                _ => return Err(format!("malformed trace step {i}")),
            };
            if !legal_b || !eval_b(&self.sem.assume, st, None, None, &self.sem.transitions)? {
                return Err(format!("Path B rejected trace at step {i}"));
            }
            prev_bits = Some(bits);
            prev_state = Some(st.as_slice());
        }
        Ok(())
    }

    fn resolve_var_value(&self, var_idx: usize, jval: &Json, context: &str) -> Result<usize, String> {
        let var = &self.sem.vars[var_idx];
        let vname = &self.var_names[var_idx];
        match (&var.kind, jval) {
            (DeclKind::Bool, Json::Bool(b)) => var
                .values
                .iter()
                .position(|v| *v == Val::Bool(*b))
                .ok_or_else(|| format!("invalid boolean value for {vname} in {context}")),
            (DeclKind::Int, Json::Int(n)) => var
                .values
                .iter()
                .position(|v| *v == Val::Int(*n))
                .ok_or_else(|| {
                    format!("value {n} out of domain for field {vname:?} in {context}")
                }),
            (DeclKind::Enum, Json::Str(s)) => {
                if let Some((decl, _)) = &self.domain {
                    let eff = decl.effective_decls();
                    if let VarValues::Strings(labels) = &eff[var_idx].values {
                        if let Some(pos) = labels.iter().position(|l| l == s) {
                            return Ok(pos);
                        }
                    }
                    if let VarValues::Strings(xnames) = &eff[var_idx].xry_values {
                        if let Some(pos) = xnames.iter().position(|n| n == s) {
                            return Ok(pos);
                        }
                    }
                } else if let Some(pos) = var
                    .values
                    .iter()
                    .position(|v| matches!(v, Val::Enum(ev) if ev == s))
                {
                    return Ok(pos);
                }
                Err(format!(
                    "unknown/removed enum value {s:?} for field {vname:?} in {context}"
                ))
            }
            _ => Err(format!(
                "type mismatch for field {vname:?} in {context}: got {}",
                jval.to_json_string()
            )),
        }
    }

    fn encode_partial_state(
        &self,
        fields: &[(String, Json)],
        context: &str,
    ) -> Result<Vec<(usize, bool)>, String> {
        let mut atoms = Vec::new();
        for (k, jv) in fields {
            let &vi = self.var_by_name.get(k.as_str()).ok_or_else(|| {
                format!("missing or renamed field {k:?} referenced in {context}")
            })?;
            let val_idx = self.resolve_var_value(vi, jv, context)?;
            let decl = &self.spec.decls[vi];
            if decl.kind == DeclKind::Bool {
                let b = matches!(self.sem.vars[vi].values[val_idx], Val::Bool(true));
                atoms.push((decl.atom_slots[0], b));
            } else {
                for (j, &slot) in decl.atom_slots.iter().enumerate() {
                    atoms.push((slot, j == val_idx));
                }
            }
        }
        Ok(atoms)
    }

    fn parse_bool_expr(&self, raw: &str, label: &str) -> Result<(BoolAst, BExpr), CliErr> {
        let s = crate::py_text::py_strip(raw);
        if s.is_empty() {
            return Err(CliErr::spec(format!("{label}: empty expression")));
        }
        let xry_expr = match &self.domain {
            Some((decl, schema)) => {
                decl_expr::to_xry_expr(decl, schema, s, false).map_err(CliErr::spec)?
            }
            None => {
                if !self.spec.public_names.is_empty() {
                    if let Some(name) = crate::cnf::find_internal_name(s) {
                        return Err(CliErr::spec(format!(
                            "{label}: '{name}' is an internal name and cannot be written in an expression"
                        )));
                    }
                }
                s.to_owned()
            }
        };
        let ast = StateExpr::new(&self.spec, label, None)
            .boolean(&xry_expr, 1)
            .map_err(|e| {
                CliErr::spec(if self.domain.is_none() {
                    crate::cnf::publicize_text(&e, &self.spec.public_names)
                } else {
                    e
                })
            })?;
        let mut slots = vec![(0, 0); self.spec.num_atoms];
        for (i, d) in self.spec.decls.iter().enumerate() {
            for (j, &k) in d.atom_slots.iter().enumerate() {
                slots[k] = (i, j);
            }
        }
        let bexpr = fold(&ambiguity::ast_to_bexpr(&ast, &self.sem.vars, &slots, false)?);
        Ok((ast, bexpr))
    }

    fn eval_state_expr_on_partial_obs(
        &self,
        ast: &BoolAst,
        obs: &[(String, Json)],
        context: &str,
    ) -> Result<bool, String> {
        // Construct a full state vector using observation fields plus defaults from first values,
        // only valid if all referenced atoms in `ast` are covered by `obs`.
        let mut covered = vec![false; self.spec.num_atoms];
        let mut bits = vec![false; self.spec.num_atoms];
        for (atom_idx, b) in self.encode_partial_state(obs, context)? {
            covered[atom_idx] = true;
            bits[atom_idx] = b;
        }
        fn ast_covered(e: &BoolAst, covered: &[bool]) -> bool {
            match e {
                BoolAst::Const(_) => true,
                BoolAst::Lit { atom_idx, .. } => covered[*atom_idx],
                BoolAst::Not(sub) => ast_covered(sub, covered),
                BoolAst::And(xs) | BoolAst::Or(xs) => xs.iter().all(|x| ast_covered(x, covered)),
                BoolAst::Imp(a, b) => ast_covered(a, covered) && ast_covered(b, covered),
                BoolAst::Iff { lhs, rhs, .. } => ast_covered(lhs, covered) && ast_covered(rhs, covered),
                BoolAst::ActionTaken { .. } => false,
            }
        }
        if !ast_covered(ast, &covered) {
            return Err("observation does not cover all variables in spec_expr".into());
        }
        eval_ast(ast, &bits, None, None)
    }
}

// ---------------------------------------------------------------------------
// Contradiction Detection within a Judgment Store
// ---------------------------------------------------------------------------

fn detect_contradictions(
    store: &JudgmentStore,
    model: &ModelEnv,
) -> Vec<Json> {
    let mut out = Vec::new();
    let confirmed: Vec<&JudgmentEntry> = store.entries.iter().filter(|e| e.is_confirmed()).collect();

    for i in 0..confirmed.len() {
        for j in (i + 1)..confirmed.len() {
            let a = confirmed[i];
            let b = confirmed[j];
            if let Some(reason) = check_pair_contradiction(a, b, model) {
                out.push(Json::Object(vec![
                    (
                        "entries".into(),
                        Json::Array(vec![Json::Str(a.id.clone()), Json::Str(b.id.clone())]),
                    ),
                    ("reason".into(), Json::Str(reason)),
                ]));
            }
        }
    }
    out
}

fn check_pair_contradiction(a: &JudgmentEntry, b: &JudgmentEntry, model: &ModelEnv) -> Option<String> {
    let (ka, kb) = (a.kind.as_deref()?, b.kind.as_deref()?);
    // 1. Direct permitted vs forbidden on same precondition + action_sequence + compatible observation
    for (perm, forb) in [(a, b), (b, a)] {
        if perm.kind.as_deref() == Some("permitted") && forb.kind.as_deref() == Some("forbidden") {
            let same_seq = perm.effective_action_sequence() == forb.effective_action_sequence()
                && !perm.effective_action_sequence().is_empty();
            let same_init = match (&perm.precondition.initial_state, &forb.precondition.initial_state) {
                (Some(ia), Some(ib)) => partial_state_compatible(ia, ib),
                _ => true,
            };
            let obs_compat = match (perm.effective_observation(), forb.effective_observation()) {
                (Some(oa), Some(ob)) => partial_state_compatible(oa, ob),
                _ => true,
            };
            if same_seq && same_init && obs_compat {
                return Some(format!(
                    "{} permits execution {} that {} explicitly forbids",
                    perm.id,
                    perm.effective_action_sequence().join(" -> "),
                    forb.id
                ));
            }
            // Also check if permitted's observation violates forbidden's spec_expr!
            if let (Some(expr), Some(obs)) = (&forb.decision.spec_expr, perm.effective_observation()) {
                if let Ok((ast, _)) = model.parse_bool_expr(expr, &forb.id) {
                    if let Ok(holds) = model.eval_state_expr_on_partial_obs(&ast, obs, &perm.id) {
                        let violates = match forb.decision.spec_expr_kind.as_deref() {
                            Some("invariant") => !holds,
                            _ => holds,
                        };
                        if violates {
                            return Some(format!(
                                "{} permits observation {} which violates {}'s {} ({})",
                                perm.id,
                                Json::Object(obs.to_vec()).to_json_string(),
                                forb.id,
                                forb.decision.spec_expr_kind.as_deref().unwrap_or("forbid"),
                                expr
                            ));
                        }
                    }
                }
            }
        }
        // 2. capability vs forbidden exact sequence (without narrower observation filter)
        if perm.kind.as_deref() == Some("capability") && forb.kind.as_deref() == Some("forbidden") {
            if let Some(cap_s) = &perm.decision.capability_spec {
                let mut cnt = 0;
                if let Ok(capability::RawReq::Capability { actions, .. }) =
                    capability::parse_capability_body(cap_s, &perm.id, &mut cnt)
                {
                    if actions == forb.effective_action_sequence()
                        && forb.effective_observation().is_none()
                    {
                        return Some(format!(
                            "{} requires capability {} which {} forbids",
                            perm.id, cap_s, forb.id
                        ));
                    }
                }
            }
        }
    }
    let _ = (ka, kb);
    None
}

// ---------------------------------------------------------------------------
// Evaluating Individual Judgments Against a Spec
// ---------------------------------------------------------------------------

struct SingleCheckResult {
    id: String,
    title: String,
    status: &'static str,
    kind: Option<String>,
    generalization: String,
    annotation_id: Option<String>,
    provenance: Provenance,
    detail: String,
    collided_with: Vec<String>,
    witness: Json,
    counterexample: Json,
    ground: Json,
}

impl SingleCheckResult {
    fn to_json(&self) -> Json {
        Json::Object(vec![
            ("id".into(), Json::Str(self.id.clone())),
            ("title".into(), Json::Str(self.title.clone())),
            ("status".into(), Json::Str(self.status.into())),
            (
                "kind".into(),
                self.kind
                    .as_ref()
                    .map_or(Json::Null, |k| Json::Str(k.clone())),
            ),
            (
                "generalization".into(),
                Json::Str(self.generalization.clone()),
            ),
            (
                "annotation_id".into(),
                self.annotation_id
                    .as_ref()
                    .map_or(Json::Null, |a| Json::Str(a.clone())),
            ),
            ("provenance".into(), self.provenance.to_json()),
            ("detail".into(), Json::Str(self.detail.clone())),
            (
                "collided_with".into(),
                Json::Array(self.collided_with.iter().cloned().map(Json::Str).collect()),
            ),
            ("witness".into(), self.witness.clone()),
            ("counterexample".into(), self.counterexample.clone()),
            ("ground".into(), self.ground.clone()),
        ])
    }
}

fn stale_result(entry: &JudgmentEntry, reason: String) -> SingleCheckResult {
    SingleCheckResult {
        id: entry.id.clone(),
        title: entry.title.clone(),
        status: "STALE_REFERENCE",
        kind: entry.kind.clone(),
        generalization: entry.decision.generalization.clone(),
        annotation_id: entry.decision.annotation_id.clone(),
        provenance: entry.provenance.clone(),
        detail: reason.clone(),
        collided_with: vec![reason],
        witness: Json::Null,
        counterexample: Json::Null,
        ground: Json::Object(vec![("kind".into(), Json::Str("stale_reference".into()))]),
    }
}

fn unreachable_result(entry: &JudgmentEntry, reason: String, ground: Json) -> SingleCheckResult {
    SingleCheckResult {
        id: entry.id.clone(),
        title: entry.title.clone(),
        status: "UNREACHABLE",
        kind: entry.kind.clone(),
        generalization: entry.decision.generalization.clone(),
        annotation_id: entry.decision.annotation_id.clone(),
        provenance: entry.provenance.clone(),
        detail: reason.clone(),
        collided_with: vec![reason],
        witness: Json::Null,
        counterexample: Json::Null,
        ground,
    }
}

fn check_concrete_sequence(
    cfg: &SolverConfig,
    model: &ModelEnv,
    include_init: bool,
    init_atoms: &[(usize, bool)],
    sem_actions: &[usize],
    spec_actions: &[usize],
    final_atoms: &[(usize, bool)],
    enforce_safety: bool,
) -> Result<Result<Vec<(Option<usize>, State)>, (bool, String)>, CliErr> {
    let cnf = build_concrete_sequence_cnf(
        &model.spec,
        include_init,
        init_atoms,
        spec_actions,
        final_atoms,
        enforce_safety,
    )
    .map_err(CliErr::msg)?;
    match solve_and_certify(cfg, &cnf).map_err(|e| CliErr::msg(e.message()))? {
        SolveOutcome::Sat(assignment) => {
            let (vals_trace, _) = cnf
                .decode_trace(&model.spec.decls, &assignment)
                .map_err(CliErr::msg)?;
            let mut steps = Vec::with_capacity(vals_trace.len());
            for (i, vals) in vals_trace.iter().enumerate() {
                let st = model.vals_to_state(vals).map_err(CliErr::msg)?;
                let act = if i == 0 { None } else { Some(sem_actions[i - 1]) };
                steps.push((act, st));
            }
            if include_init {
                model.replay(&steps).map_err(CliErr::msg)?;
            }
            Ok(Ok(steps))
        }
        SolveOutcome::Unsat(_) => Ok(Err((false, String::new()))),
        SolveOutcome::Rejected(detail) => Ok(Err((true, detail))),
    }
}

fn evaluate_entry(
    cfg: &SolverConfig,
    model: &ModelEnv,
    entry: &JudgmentEntry,
    depth_limit: Option<usize>,
    cap: usize,
) -> Result<SingleCheckResult, CliErr> {
    if entry.status == "undecided" {
        return Ok(SingleCheckResult {
            id: entry.id.clone(),
            title: entry.title.clone(),
            status: "UNDECIDED",
            kind: None,
            generalization: entry.decision.generalization.clone(),
            annotation_id: entry.decision.annotation_id.clone(),
            provenance: entry.provenance.clone(),
            detail: "awaiting explicit human decision; never treated as approved".into(),
            collided_with: Vec::new(),
            witness: Json::Null,
            counterexample: Json::Null,
            ground: Json::Null,
        });
    }

    // 1. Validate annotation_id if referenced
    if let Some(aid) = &entry.decision.annotation_id {
        if !model.annotations.by_id.contains_key(aid) {
            return Ok(stale_result(
                entry,
                format!("annotation_id {aid:?} is missing from the specification"),
            ));
        }
    }

    // 2. Validate observed_vars in provenance
    for ov in &entry.provenance.observed_vars {
        if !model.var_by_name.contains_key(ov.as_str()) {
            return Ok(stale_result(
                entry,
                format!("observed field {ov:?} is missing or renamed in the specification"),
            ));
        }
    }

    // 3. Validate precondition initial_state fields & observation fields
    let init_atoms = match &entry.precondition.initial_state {
        Some(fields) => match model.encode_partial_state(fields, "precondition.initial_state") {
            Ok(a) => a,
            Err(reason) => return Ok(stale_result(entry, reason)),
        },
        None => Vec::new(),
    };
    let obs_fields = entry.effective_observation();
    let obs_atoms = match obs_fields {
        Some(fields) => match model.encode_partial_state(fields, "observation") {
            Ok(a) => a,
            Err(reason) => return Ok(stale_result(entry, reason)),
        },
        None => Vec::new(),
    };

    let kind = entry.kind.as_deref().unwrap_or("");
    match kind {
        "capability" => {
            let Some(cm) = &model.cap_model else {
                // Core .xry fallback for capability
                return evaluate_capability_xry(cfg, model, entry);
            };
            let cap_spec = entry
                .decision
                .capability_spec
                .as_deref()
                .ok_or_else(|| CliErr::spec(format!("{}: missing capability_spec", entry.id)))?;
            let mut cnt = 0usize;
            let capability::RawReq::Capability { actions, .. } =
                capability::parse_capability_body(cap_spec, &entry.id, &mut cnt)?
            else {
                unreachable!()
            };
            let mut sem_actions = Vec::with_capacity(actions.len());
            let mut spec_actions = Vec::with_capacity(actions.len());
            for act in &actions {
                let Some(&sem_i) = model.sem_by_label.get(act) else {
                    return Ok(stale_result(
                        entry,
                        format!(
                            "action {act:?} is missing or renamed (available: {})",
                            cm.available_actions()
                        ),
                    ));
                };
                sem_actions.push(sem_i);
                spec_actions.push(model.spec_by_sem[sem_i]);
            }
            let sanity = sanity_cnf(&model.spec).map_err(CliErr::msg)?;
            let init_witness = match solve_and_certify(cfg, &sanity)
                .map_err(|e| CliErr::msg(e.message()))?
            {
                SolveOutcome::Sat(assignment) => {
                    let vals = sanity
                        .decode_state(&model.spec.decls, &assignment, 0)
                        .map_err(CliErr::msg)?;
                    model.vals_to_state(&vals).map_err(CliErr::msg)?
                }
                SolveOutcome::Unsat(_) => {
                    return Ok(unreachable_result(
                        entry,
                        "vacuous model: no legal initial state".into(),
                        Json::Object(vec![("kind".into(), Json::Str("vacuous_init".into()))]),
                    ));
                }
                SolveOutcome::Rejected(detail) => {
                    return Ok(SingleCheckResult {
                        id: entry.id.clone(),
                        title: entry.title.clone(),
                        status: "REJECTED",
                        kind: entry.kind.clone(),
                        generalization: entry.decision.generalization.clone(),
                        annotation_id: entry.decision.annotation_id.clone(),
                        provenance: entry.provenance.clone(),
                        detail: format!("xiryu-kernel rejected proof: {}", tools::one_line(&detail)),
                        collided_with: Vec::new(),
                        witness: Json::Null,
                        counterexample: Json::Null,
                        ground: Json::Object(vec![("kind".into(), Json::Str("proof_rejected".into()))]),
                    });
                }
            };
            let compiled = capability::CompiledCapability {
                name: entry.id.clone(),
                spec_text: cap_spec.to_string(),
                sem_actions,
                spec_actions,
            };
            let rep = capability::evaluate_capability(cfg, cm, &init_witness, &compiled)?;
            let mapped_status = match rep.status {
                "SATISFIED" => "SATISFIED",
                "UNSATISFIED" => "COLLISION",
                "REJECTED" => "REJECTED",
                _ => "COLLISION",
            };
            let mut collided_with = Vec::new();
            if mapped_status == "COLLISION" {
                if let (Some(step), Some(act)) = (
                    rep.ground.get("failing_step").and_then(Json::as_i64),
                    rep.ground.get("failing_action").and_then(Json::as_str),
                ) {
                    collided_with.push(format!("step {step} ({act}) blocked"));
                } else {
                    collided_with.push(rep.detail.clone());
                }
            }
            Ok(SingleCheckResult {
                id: entry.id.clone(),
                title: entry.title.clone(),
                status: mapped_status,
                kind: entry.kind.clone(),
                generalization: entry.decision.generalization.clone(),
                annotation_id: entry.decision.annotation_id.clone(),
                provenance: entry.provenance.clone(),
                detail: rep.detail,
                collided_with,
                witness: rep.witness,
                counterexample: rep.counterexample,
                ground: rep.ground,
            })
        }
        "must_enable" => {
            let Some(cm) = &model.cap_model else {
                return Err(CliErr::msg(
                    "must_enable judgments require --domain DOMAIN_OR_TOML",
                ));
            };
            let Some((decl, schema)) = &model.domain else {
                unreachable!()
            };
            let me_spec = entry
                .decision
                .must_enable_spec
                .as_deref()
                .ok_or_else(|| CliErr::spec(format!("{}: missing must_enable_spec", entry.id)))?;
            let mut cnt = 0usize;
            let capability::RawReq::MustEnable { action, cond, .. } =
                capability::parse_must_enable_body(me_spec, &entry.id, &mut cnt)?
            else {
                unreachable!()
            };
            let Some(&action_sem) = model.sem_by_label.get(&action) else {
                return Ok(stale_result(
                    entry,
                    format!(
                        "action {action:?} is missing or renamed (available: {})",
                        cm.available_actions()
                    ),
                ));
            };
            let action_spec = model.spec_by_sem[action_sem];
            let bool_expr = match decl_expr::parse_state_bool_expr(decl, schema, &cond) {
                Ok(e) => e,
                Err(e) => {
                    return Ok(stale_result(
                        entry,
                        format!("must_enable condition {cond:?} invalid in spec: {e}"),
                    ));
                }
            };
            let lowered_decl = decl_expr::with_sequence_pc_decls(decl);
            let xry_expr = xiryu_decl_xry::expr_to_xry(&bool_expr, &lowered_decl);
            let cond_ast = StateExpr::new(&model.spec, &entry.id, None)
                .boolean(&xry_expr, 1)
                .map_err(CliErr::spec)?;
            let sem_expr = xiryu_decl_semantics::expr_to_b(&bool_expr, &lowered_decl)
                .map_err(|e| CliErr::spec(e.message))?;
            let var_refs: HashMap<&str, usize> = model
                .var_by_name
                .iter()
                .map(|(k, &v)| (k.as_str(), v))
                .collect();
            let trans_refs: HashMap<&str, usize> = model
                .trans_by_name
                .iter()
                .map(|(k, &v)| (k.as_str(), v))
                .collect();
            let cond_b =
                crate::decl::sem_expr_to_bexpr(&sem_expr, &var_refs, &model.sem.vars, &trans_refs)
                    .map_err(CliErr::msg)?;
            let compiled = capability::CompiledMustEnable {
                name: entry.id.clone(),
                spec_text: me_spec.to_string(),
                action_sem,
                action_spec,
                cond_ast,
                cond_b,
            };
            let run =
                capability::evaluate_must_enables(cfg, cm, &[compiled], depth_limit, cap, None)?;
            let rep = run.reports.into_iter().next().unwrap();
            let mapped_status = match rep.status {
                "SATISFIED" => "SATISFIED",
                "UNSATISFIED" => "COLLISION",
                "UNREACHABLE" => "UNREACHABLE",
                "INCOMPLETE" => "INCOMPLETE",
                "REJECTED" => "REJECTED",
                _ => "COLLISION",
            };
            let mut collided_with = Vec::new();
            if mapped_status == "COLLISION" {
                let gkind = rep
                    .ground
                    .get("kind")
                    .and_then(Json::as_str)
                    .unwrap_or("disabled");
                collided_with.push(format!("{action} {gkind} under condition ({cond})"));
            } else if mapped_status == "UNREACHABLE" {
                collided_with.push(format!("condition ({cond}) became unreachable"));
            }
            Ok(SingleCheckResult {
                id: entry.id.clone(),
                title: entry.title.clone(),
                status: mapped_status,
                kind: entry.kind.clone(),
                generalization: entry.decision.generalization.clone(),
                annotation_id: entry.decision.annotation_id.clone(),
                provenance: entry.provenance.clone(),
                detail: rep.detail,
                collided_with,
                witness: rep.witness,
                counterexample: rep.counterexample,
                ground: rep.ground,
            })
        }
        "permitted" => {
            let seq = entry.effective_action_sequence();
            let mut sem_actions = Vec::with_capacity(seq.len());
            let mut spec_actions = Vec::with_capacity(seq.len());
            for act in seq {
                let Some(&sem_i) = model.sem_by_label.get(act) else {
                    return Ok(stale_result(
                        entry,
                        format!("action {act:?} is missing or renamed in specification"),
                    ));
                };
                sem_actions.push(sem_i);
                spec_actions.push(model.spec_by_sem[sem_i]);
            }

            // Verify precondition initial_state is still a legal safe initial state.
            if entry.precondition.initial_state.is_some() {
                match check_concrete_sequence(
                    cfg,
                    model,
                    true,
                    &init_atoms,
                    &[],
                    &[],
                    &[],
                    true,
                )? {
                    Ok(_) => {}
                    Err((true, detail)) => {
                        return Ok(SingleCheckResult {
                            id: entry.id.clone(),
                            title: entry.title.clone(),
                            status: "REJECTED",
                            kind: entry.kind.clone(),
                            generalization: entry.decision.generalization.clone(),
                            annotation_id: entry.decision.annotation_id.clone(),
                            provenance: entry.provenance.clone(),
                            detail: format!("xiryu-kernel rejected proof: {detail}"),
                            collided_with: Vec::new(),
                            witness: Json::Null,
                            counterexample: Json::Null,
                            ground: Json::Object(vec![("kind".into(), Json::Str("proof_rejected".into()))]),
                        });
                    }
                    Err((false, _)) => {
                        return Ok(unreachable_result(
                            entry,
                            "precondition initial_state is no longer a legal safety-satisfying initial state".into(),
                            Json::Object(vec![("kind".into(), Json::Str("precondition_unreachable".into()))]),
                        ));
                    }
                }
            }

            if entry.decision.generalization == "all_states_matching" {
                let when_raw = entry
                    .precondition
                    .when
                    .as_deref()
                    .or(entry.decision.generalize_scope.as_deref())
                    .ok_or_else(|| CliErr::spec(format!("{}: missing generalization scope", entry.id)))?;
                return evaluate_generalized_permitted(
                    cfg,
                    model,
                    entry,
                    when_raw,
                    &sem_actions,
                    &spec_actions,
                    &obs_atoms,
                    depth_limit,
                    cap,
                );
            }

            // Exact concrete example check: must exist from initial_state following action_sequence reaching obs_atoms while satisfying ¬bad.
            match check_concrete_sequence(
                cfg,
                model,
                true,
                &init_atoms,
                &sem_actions,
                &spec_actions,
                &obs_atoms,
                true,
            )? {
                Ok(steps) => Ok(SingleCheckResult {
                    id: entry.id.clone(),
                    title: entry.title.clone(),
                    status: "SATISFIED",
                    kind: entry.kind.clone(),
                    generalization: entry.decision.generalization.clone(),
                    annotation_id: entry.decision.annotation_id.clone(),
                    provenance: entry.provenance.clone(),
                    detail: format!(
                        "concrete {}-step permitted execution verified and replayed on Path A and Path B",
                        sem_actions.len()
                    ),
                    collided_with: Vec::new(),
                    witness: model.trace_json(&steps),
                    counterexample: Json::Null,
                    ground: Json::Null,
                }),
                Err((true, detail)) => Ok(SingleCheckResult {
                    id: entry.id.clone(),
                    title: entry.title.clone(),
                    status: "REJECTED",
                    kind: entry.kind.clone(),
                    generalization: entry.decision.generalization.clone(),
                    annotation_id: entry.decision.annotation_id.clone(),
                    provenance: entry.provenance.clone(),
                    detail: format!("xiryu-kernel rejected proof: {detail}"),
                    collided_with: Vec::new(),
                    witness: Json::Null,
                    counterexample: Json::Null,
                    ground: Json::Object(vec![("kind".into(), Json::Str("proof_rejected".into()))]),
                }),
                Err((false, _)) => {
                    // Localize failing step: first check if the full k-step sequence executes safely
                    // without observation constraints (distinguishing observation-only mismatch from blocked actions).
                    let k = sem_actions.len();
                    let mut lo = 0usize;
                    let mut hi = k;
                    let mut best_prefix = Vec::new();
                    let rejected_result = |detail: String| SingleCheckResult {
                        id: entry.id.clone(),
                        title: entry.title.clone(),
                        status: "REJECTED",
                        kind: entry.kind.clone(),
                        generalization: entry.decision.generalization.clone(),
                        annotation_id: entry.decision.annotation_id.clone(),
                        provenance: entry.provenance.clone(),
                        detail: format!("xiryu-kernel rejected proof: {detail}"),
                        collided_with: Vec::new(),
                        witness: Json::Null,
                        counterexample: Json::Null,
                        ground: Json::Object(vec![(
                            "kind".into(),
                            Json::Str("proof_rejected".into()),
                        )]),
                    };
                    if k > 0 && !obs_atoms.is_empty() {
                        match check_concrete_sequence(
                            cfg,
                            model,
                            true,
                            &init_atoms,
                            &sem_actions,
                            &spec_actions,
                            &[],
                            true,
                        )? {
                            Ok(full_tr) => {
                                lo = k;
                                best_prefix = full_tr;
                            }
                            Err((true, detail)) => return Ok(rejected_result(detail)),
                            Err((false, _)) => {}
                        }
                    }
                    if k > 0 && lo < k {
                        match check_concrete_sequence(
                            cfg,
                            model,
                            true,
                            &init_atoms,
                            &[],
                            &[],
                            &[],
                            true,
                        )? {
                            Ok(init_only) => best_prefix = init_only,
                            Err((true, detail)) => return Ok(rejected_result(detail)),
                            Err((false, _)) => {}
                        }
                        while lo + 1 < hi {
                            let mid = lo + (hi - lo) / 2;
                            match check_concrete_sequence(
                                cfg,
                                model,
                                true,
                                &init_atoms,
                                &sem_actions[..mid],
                                &spec_actions[..mid],
                                &[],
                                true,
                            )? {
                                Ok(tr) => {
                                    lo = mid;
                                    best_prefix = tr;
                                }
                                Err((false, _)) => hi = mid,
                                Err((true, detail)) => return Ok(rejected_result(detail)),
                            }
                        }
                    }
                    let obs_only = k == 0 || (lo == k && !obs_atoms.is_empty());
                    let reason = if obs_only {
                        "permitted execution can no longer reach the confirmed observation safely".to_string()
                    } else {
                        let fail_act = seq.get(hi.saturating_sub(1)).cloned().unwrap_or_default();
                        format!("permitted execution blocked at step {hi} ({fail_act}); realizable prefix: {lo}/{k}")
                    };
                    Ok(SingleCheckResult {
                        id: entry.id.clone(),
                        title: entry.title.clone(),
                        status: "COLLISION",
                        kind: entry.kind.clone(),
                        generalization: entry.decision.generalization.clone(),
                        annotation_id: entry.decision.annotation_id.clone(),
                        provenance: entry.provenance.clone(),
                        detail: reason.clone(),
                        collided_with: vec![reason],
                        witness: Json::Null,
                        counterexample: model.trace_json(&best_prefix),
                        ground: Json::Object(vec![
                            ("kind".into(), Json::Str("drat_unsat".into())),
                            (
                                "failing_step".into(),
                                if obs_only {
                                    Json::Null
                                } else {
                                    Json::Int(hi as i64)
                                },
                            ),
                            (
                                "failing_action".into(),
                                if obs_only {
                                    Json::Null
                                } else {
                                    seq.get(hi.saturating_sub(1))
                                        .map_or(Json::Null, |s| Json::Str(s.clone()))
                                },
                            ),
                            ("prefix_witness".into(), model.trace_json(&best_prefix)),
                        ]),
                    })
                }
            }
        }
        "forbidden" => {
            // Check precondition reachability so vacuously unreachable preconditions never pass silently!
            if entry.precondition.initial_state.is_some() {
                match check_concrete_sequence(
                    cfg,
                    model,
                    true,
                    &init_atoms,
                    &[],
                    &[],
                    &[],
                    false,
                )? {
                    Ok(_) => {}
                    Err((true, detail)) => {
                        return Ok(SingleCheckResult {
                            id: entry.id.clone(),
                            title: entry.title.clone(),
                            status: "REJECTED",
                            kind: entry.kind.clone(),
                            generalization: entry.decision.generalization.clone(),
                            annotation_id: entry.decision.annotation_id.clone(),
                            provenance: entry.provenance.clone(),
                            detail: format!("xiryu-kernel rejected proof: {detail}"),
                            collided_with: Vec::new(),
                            witness: Json::Null,
                            counterexample: Json::Null,
                            ground: Json::Object(vec![("kind".into(), Json::Str("proof_rejected".into()))]),
                        });
                    }
                    Err((false, _)) => {
                        return Ok(unreachable_result(
                            entry,
                            "precondition initial_state is unreachable under init/assume; forbidden check cannot pass vacuously".into(),
                            Json::Object(vec![("kind".into(), Json::Str("precondition_unreachable".into()))]),
                        ));
                    }
                }
            }

            let seq = entry.effective_action_sequence();
            let mut sem_actions = Vec::with_capacity(seq.len());
            let mut spec_actions = Vec::with_capacity(seq.len());
            for act in seq {
                let Some(&sem_i) = model.sem_by_label.get(act) else {
                    return Ok(stale_result(
                        entry,
                        format!("action {act:?} is missing or renamed in specification"),
                    ));
                };
                sem_actions.push(sem_i);
                spec_actions.push(model.spec_by_sem[sem_i]);
            }

            let has_spec_expr = entry
                .decision
                .spec_expr
                .as_deref()
                .is_some_and(|s| !s.trim().is_empty());
            if !has_spec_expr && sem_actions.is_empty() && obs_atoms.is_empty() {
                return Err(CliErr::spec(format!(
                    "{}: confirmed forbidden entry has no spec_expr, action_sequence, or observation to check",
                    entry.id
                )));
            }

            // 1. If spec_expr is present, check it universally across reachable states using xiryu-kernel (`verify_spec`).
            if let Some(expr_raw) = entry
                .decision
                .spec_expr
                .as_deref()
                .filter(|s| !s.trim().is_empty())
            {
                let expr_kind = entry.decision.spec_expr_kind.as_deref().unwrap_or("forbid");
                let (ast, _) = match model.parse_bool_expr(expr_raw, &entry.id) {
                    Ok(pair) => pair,
                    Err(e) => return Ok(stale_result(entry, format!("spec_expr invalid in spec: {}", e.line()))),
                };
                let target_forbid = if expr_kind == "invariant" {
                    BoolAst::Not(Box::new(ast))
                } else {
                    ast
                };
                let mut check_spec = model.spec.clone();
                check_spec.forbids = vec![target_forbid];
                check_spec.eventuallies.clear();
                check_spec.always_eventuallies.clear();
                check_spec.justices.clear();
                check_spec.compassions.clear();
                if let Some(d) = depth_limit {
                    check_spec.mode = Mode::Bmc;
                    check_spec.steps = d;
                } else if !matches!(check_spec.mode, Mode::Bmc | Mode::Induction) {
                    check_spec.mode = Mode::Induction;
                }
                let vout = verify_spec(cfg, &check_spec).map_err(|e| CliErr::msg(e.message()))?;
                match vout.status {
                    "VERIFIED" => {}
                    "VIOLATION" => {
                        let w_json = match &vout.trace {
                            Some(tr) => {
                                let steps: Vec<(Option<usize>, State)> = tr
                                    .iter()
                                    .map(|vals| Ok((None, model.vals_to_state(vals)?)))
                                    .collect::<Result<Vec<_>, String>>()
                                    .map_err(CliErr::msg)?;
                                model.trace_json(&steps)
                            }
                            None => Json::Null,
                        };
                        let reason = format!(
                            "spec allows forbidden condition ({expr_kind} {expr_raw})"
                        );
                        return Ok(SingleCheckResult {
                            id: entry.id.clone(),
                            title: entry.title.clone(),
                            status: "COLLISION",
                            kind: entry.kind.clone(),
                            generalization: entry.decision.generalization.clone(),
                            annotation_id: entry.decision.annotation_id.clone(),
                            provenance: entry.provenance.clone(),
                            detail: reason.clone(),
                            collided_with: vec![reason],
                            witness: w_json,
                            counterexample: Json::Null,
                            ground: Json::Object(vec![
                                ("kind".into(), Json::Str("spec_expr_violated".into())),
                                ("spec_expr".into(), Json::Str(expr_raw.to_string())),
                            ]),
                        });
                    }
                    "INCONCLUSIVE" => {
                        return Ok(SingleCheckResult {
                            id: entry.id.clone(),
                            title: entry.title.clone(),
                            status: "INCOMPLETE",
                            kind: entry.kind.clone(),
                            generalization: entry.decision.generalization.clone(),
                            annotation_id: entry.decision.annotation_id.clone(),
                            provenance: entry.provenance.clone(),
                            detail: format!("safety check for ({expr_kind} {expr_raw}) was INCONCLUSIVE: {}", vout.detail),
                            collided_with: Vec::new(),
                            witness: Json::Null,
                            counterexample: Json::Null,
                            ground: Json::Object(vec![("kind".into(), Json::Str("inconclusive".into()))]),
                        });
                    }
                    "VACUOUS" => {
                        return Ok(unreachable_result(
                            entry,
                            format!("model is VACUOUS when checking ({expr_kind} {expr_raw})"),
                            Json::Object(vec![("kind".into(), Json::Str("vacuous".into()))]),
                        ));
                    }
                    _ => {
                        return Ok(SingleCheckResult {
                            id: entry.id.clone(),
                            title: entry.title.clone(),
                            status: "REJECTED",
                            kind: entry.kind.clone(),
                            generalization: entry.decision.generalization.clone(),
                            annotation_id: entry.decision.annotation_id.clone(),
                            provenance: entry.provenance.clone(),
                            detail: vout.detail,
                            collided_with: Vec::new(),
                            witness: Json::Null,
                            counterexample: Json::Null,
                            ground: Json::Object(vec![("kind".into(), Json::Str("proof_rejected".into()))]),
                        });
                    }
                }
            }

            // 2. If concrete action_sequence / observation is present, also verify it cannot execute.
            if !sem_actions.is_empty() || !obs_atoms.is_empty() {
                let gen_when: Option<&str> = entry.precondition.when.as_deref().or_else(|| {
                    if entry.decision.generalization == "all_states_matching" && !has_spec_expr {
                        entry.decision.generalize_scope.as_deref()
                    } else {
                        None
                    }
                });
                if let Some(when_raw) = gen_when {
                    return evaluate_generalized_forbidden(
                        cfg,
                        model,
                        entry,
                        when_raw,
                        seq,
                        &sem_actions,
                        &spec_actions,
                        &obs_atoms,
                        depth_limit,
                        cap,
                    );
                }
                match check_concrete_sequence(
                    cfg,
                    model,
                    true,
                    &init_atoms,
                    &sem_actions,
                    &spec_actions,
                    &obs_atoms,
                    false,
                )? {
                    Ok(steps) => {
                        let reason = format!(
                            "forbidden execution ({}) is still reachable in the specification",
                            seq.join(" -> ")
                        );
                        return Ok(SingleCheckResult {
                            id: entry.id.clone(),
                            title: entry.title.clone(),
                            status: "COLLISION",
                            kind: entry.kind.clone(),
                            generalization: entry.decision.generalization.clone(),
                            annotation_id: entry.decision.annotation_id.clone(),
                            provenance: entry.provenance.clone(),
                            detail: reason.clone(),
                            collided_with: vec![reason],
                            witness: model.trace_json(&steps),
                            counterexample: Json::Null,
                            ground: Json::Object(vec![
                                ("kind".into(), Json::Str("forbidden_reachable".into())),
                            ]),
                        });
                    }
                    Err((true, detail)) => {
                        return Ok(SingleCheckResult {
                            id: entry.id.clone(),
                            title: entry.title.clone(),
                            status: "REJECTED",
                            kind: entry.kind.clone(),
                            generalization: entry.decision.generalization.clone(),
                            annotation_id: entry.decision.annotation_id.clone(),
                            provenance: entry.provenance.clone(),
                            detail: format!("xiryu-kernel rejected proof: {detail}"),
                            collided_with: Vec::new(),
                            witness: Json::Null,
                            counterexample: Json::Null,
                            ground: Json::Object(vec![("kind".into(), Json::Str("proof_rejected".into()))]),
                        });
                    }
                    Err((false, _)) => {}
                }
            }

            Ok(SingleCheckResult {
                id: entry.id.clone(),
                title: entry.title.clone(),
                status: "SATISFIED",
                kind: entry.kind.clone(),
                generalization: entry.decision.generalization.clone(),
                annotation_id: entry.decision.annotation_id.clone(),
                provenance: entry.provenance.clone(),
                detail: "forbidden behavior is DRAT-certified unreachable/enforced".into(),
                collided_with: Vec::new(),
                witness: Json::Null,
                counterexample: Json::Null,
                ground: Json::Object(vec![("kind".into(), Json::Str("drat_unsat".into()))]),
            })
        }
        other => Err(CliErr::spec(format!("{}: unknown kind {other:?}", entry.id))),
    }
}

fn evaluate_capability_xry(
    cfg: &SolverConfig,
    model: &ModelEnv,
    entry: &JudgmentEntry,
) -> Result<SingleCheckResult, CliErr> {
    let cap_spec = entry
        .decision
        .capability_spec
        .as_deref()
        .ok_or_else(|| CliErr::spec(format!("{}: missing capability_spec", entry.id)))?;
    let mut cnt = 0usize;
    let capability::RawReq::Capability { actions, .. } =
        capability::parse_capability_body(cap_spec, &entry.id, &mut cnt)?
    else {
        unreachable!()
    };
    let mut sem_actions = Vec::with_capacity(actions.len());
    let mut spec_actions = Vec::with_capacity(actions.len());
    for act in &actions {
        let Some(&sem_i) = model.sem_by_label.get(act) else {
            return Ok(stale_result(
                entry,
                format!("action {act:?} is missing or renamed in .xry specification"),
            ));
        };
        sem_actions.push(sem_i);
        spec_actions.push(model.spec_by_sem[sem_i]);
    }
    match check_concrete_sequence(cfg, model, true, &[], &sem_actions, &spec_actions, &[], false)? {
        Ok(steps) => Ok(SingleCheckResult {
            id: entry.id.clone(),
            title: entry.title.clone(),
            status: "SATISFIED",
            kind: entry.kind.clone(),
            generalization: entry.decision.generalization.clone(),
            annotation_id: entry.decision.annotation_id.clone(),
            provenance: entry.provenance.clone(),
            detail: format!("capability ({cap_spec}) verified with {}-step witness", steps.len() - 1),
            collided_with: Vec::new(),
            witness: model.trace_json(&steps),
            counterexample: Json::Null,
            ground: Json::Null,
        }),
        Err((true, detail)) => Ok(SingleCheckResult {
            id: entry.id.clone(),
            title: entry.title.clone(),
            status: "REJECTED",
            kind: entry.kind.clone(),
            generalization: entry.decision.generalization.clone(),
            annotation_id: entry.decision.annotation_id.clone(),
            provenance: entry.provenance.clone(),
            detail,
            collided_with: Vec::new(),
            witness: Json::Null,
            counterexample: Json::Null,
            ground: Json::Object(vec![("kind".into(), Json::Str("proof_rejected".into()))]),
        }),
        Err((false, _)) => Ok(SingleCheckResult {
            id: entry.id.clone(),
            title: entry.title.clone(),
            status: "COLLISION",
            kind: entry.kind.clone(),
            generalization: entry.decision.generalization.clone(),
            annotation_id: entry.decision.annotation_id.clone(),
            provenance: entry.provenance.clone(),
            detail: format!("capability ({cap_spec}) is DRAT-certified unreachable"),
            collided_with: vec![format!("capability {cap_spec} blocked")],
            witness: Json::Null,
            counterexample: Json::Null,
            ground: Json::Object(vec![("kind".into(), Json::Str("drat_unsat".into()))]),
        }),
    }
}

fn evaluate_generalized_permitted(
    cfg: &SolverConfig,
    model: &ModelEnv,
    entry: &JudgmentEntry,
    when_raw: &str,
    sem_actions: &[usize],
    spec_actions: &[usize],
    obs_atoms: &[(usize, bool)],
    depth_limit: Option<usize>,
    cap: usize,
) -> Result<SingleCheckResult, CliErr> {
    let (cond_ast, cond_b) = match model.parse_bool_expr(when_raw, &entry.id) {
        Ok(p) => p,
        Err(e) => {
            return Ok(stale_result(
                entry,
                format!("generalization condition {when_raw:?} invalid in spec: {}", e.line()),
            ))
        }
    };

    #[derive(Clone)]
    struct Node {
        state: State,
        parent: Option<usize>,
        action: Option<usize>,
        depth: usize,
    }
    fn path_of(q: &[Node], idx: usize) -> Vec<(Option<usize>, State)> {
        let mut rev = Vec::new();
        let mut cur = Some(idx);
        while let Some(i) = cur {
            rev.push((q[i].action, q[i].state.clone()));
            cur = q[i].parent;
        }
        rev.reverse();
        rev
    }

    let assume_next = capability::shift_cur_to_next(&model.sem.assume).map_err(CliErr::msg)?;
    let rel_with_post: Vec<BExpr> = model
        .sem
        .transitions
        .iter()
        .map(|tr| fold(&BExpr::And(vec![tr.rel.clone(), assume_next.clone()])))
        .collect();
    let init_expr = fold(&BExpr::And(vec![
        model.sem.init.clone(),
        model.sem.assume.clone(),
    ]));
    let mut truncated: Option<String> = None;
    let init_set: BTreeSet<State> = match models(&model.sem, &init_expr, Layer::Cur, cap, None) {
        Ok(list) => list.into_iter().collect(),
        Err(ExploreError::Budget(m)) => {
            truncated = Some(format!("initial-state enumeration exceeded budget: {m}"));
            BTreeSet::new()
        }
        Err(ExploreError::Tool(m)) => return Err(CliErr::msg(m)),
    };

    let mut queue = Vec::new();
    let mut seen = BTreeSet::new();
    for s in init_set {
        seen.insert(s.clone());
        queue.push(Node {
            state: s,
            parent: None,
            action: None,
            depth: 0,
        });
    }

    let mut matched = 0usize;
    let mut first_witness: Option<Vec<(Option<usize>, State)>> = None;
    let mut depth_hit = false;
    let mut qi = 0usize;
    while truncated.is_none() && qi < queue.len() {
        let cur_state = queue[qi].state.clone();
        let cur_depth = queue[qi].depth;
        let cur_vals = model.state_to_vals(&cur_state);
        let cur_bits = refine_cmd::atoms(&model.spec, &cur_vals).map_err(CliErr::msg)?;
        let cond_a = eval_ast(&cond_ast, &cur_bits, None, None).map_err(CliErr::msg)?;
        let cond_b_val = eval_b(&cond_b, &cur_state, None, None, &model.sem.transitions)
            .map_err(CliErr::msg)?;
        if cond_a != cond_b_val {
            return Err(CliErr::msg(format!(
                "DOMAIN MISMATCH: condition {when_raw:?} differed between Path A ({cond_a}) and Path B ({cond_b_val})"
            )));
        }
        if cond_a {
            matched += 1;
            let state_atoms: Vec<(usize, bool)> = cur_bits.iter().copied().enumerate().collect();
            match check_concrete_sequence(
                cfg,
                model,
                false,
                &state_atoms,
                sem_actions,
                spec_actions,
                obs_atoms,
                true,
            )? {
                Ok(mut suffix) => {
                    if first_witness.is_none() {
                        let mut full = path_of(&queue, qi);
                        full.extend(suffix.drain(1..));
                        first_witness = Some(full);
                    }
                }
                Err((true, detail)) => {
                    return Ok(SingleCheckResult {
                        id: entry.id.clone(),
                        title: entry.title.clone(),
                        status: "REJECTED",
                        kind: entry.kind.clone(),
                        generalization: entry.decision.generalization.clone(),
                        annotation_id: entry.decision.annotation_id.clone(),
                        provenance: entry.provenance.clone(),
                        detail,
                        collided_with: Vec::new(),
                        witness: Json::Null,
                        counterexample: Json::Null,
                        ground: Json::Object(vec![("kind".into(), Json::Str("proof_rejected".into()))]),
                    });
                }
                Err((false, _)) => {
                    let cex = path_of(&queue, qi);
                    let reason = format!(
                        "generalized permitted execution blocked from reachable state matching ({when_raw})"
                    );
                    return Ok(SingleCheckResult {
                        id: entry.id.clone(),
                        title: entry.title.clone(),
                        status: "COLLISION",
                        kind: entry.kind.clone(),
                        generalization: entry.decision.generalization.clone(),
                        annotation_id: entry.decision.annotation_id.clone(),
                        provenance: entry.provenance.clone(),
                        detail: reason.clone(),
                        collided_with: vec![reason],
                        witness: Json::Null,
                        counterexample: model.trace_json(&cex),
                        ground: Json::Object(vec![("kind".into(), Json::Str("drat_unsat".into()))]),
                    });
                }
            }
        }
        if depth_limit.is_some_and(|d| cur_depth >= d) {
            depth_hit = true;
            qi += 1;
            continue;
        }
        for (ai, rel) in rel_with_post.iter().enumerate() {
            let rel_s = subst(rel, Some(Layer::Cur), &cur_state);
            match models(&model.sem, &rel_s, Layer::Next, cap, None) {
                Ok(mut succs) => {
                    succs.sort();
                    for ns in succs {
                        if seen.insert(ns.clone()) {
                            if seen.len() > cap {
                                truncated = Some(format!("BFS exceeded --max-states={cap}"));
                                break;
                            }
                            queue.push(Node {
                                state: ns,
                                parent: Some(qi),
                                action: Some(ai),
                                depth: cur_depth + 1,
                            });
                        }
                    }
                }
                Err(ExploreError::Budget(m)) => {
                    truncated = Some(m);
                    break;
                }
                Err(ExploreError::Tool(m)) => return Err(CliErr::msg(m)),
            }
            if truncated.is_some() {
                break;
            }
        }
        qi += 1;
    }

    if truncated.is_none() && depth_hit {
        truncated = Some(format!(
            "BFS reached depth limit {}",
            depth_limit.unwrap()
        ));
    }

    if let Some(reason) = truncated {
        return Ok(SingleCheckResult {
            id: entry.id.clone(),
            title: entry.title.clone(),
            status: "INCOMPLETE",
            kind: entry.kind.clone(),
            generalization: entry.decision.generalization.clone(),
            annotation_id: entry.decision.annotation_id.clone(),
            provenance: entry.provenance.clone(),
            detail: format!("search stopped early ({reason}); matched {matched} state(s)"),
            collided_with: Vec::new(),
            witness: Json::Null,
            counterexample: Json::Null,
            ground: Json::Object(vec![("kind".into(), Json::Str("search_cutoff".into()))]),
        });
    }
    if matched == 0 {
        return Ok(unreachable_result(
            entry,
            format!("generalization condition ({when_raw}) is unreachable"),
            Json::Object(vec![("kind".into(), Json::Str("condition_unreachable".into()))]),
        ));
    }
    let w = first_witness.unwrap_or_default();
    Ok(SingleCheckResult {
        id: entry.id.clone(),
        title: entry.title.clone(),
        status: "SATISFIED",
        kind: entry.kind.clone(),
        generalization: entry.decision.generalization.clone(),
        annotation_id: entry.decision.annotation_id.clone(),
        provenance: entry.provenance.clone(),
        detail: format!("all {matched} reachable state(s) matching ({when_raw}) preserve permitted execution"),
        collided_with: Vec::new(),
        witness: model.trace_json(&w),
        counterexample: Json::Null,
        ground: Json::Null,
    })
}

#[allow(clippy::too_many_arguments)]
fn evaluate_generalized_forbidden(
    cfg: &SolverConfig,
    model: &ModelEnv,
    entry: &JudgmentEntry,
    when_raw: &str,
    seq: &[String],
    sem_actions: &[usize],
    spec_actions: &[usize],
    obs_atoms: &[(usize, bool)],
    depth_limit: Option<usize>,
    cap: usize,
) -> Result<SingleCheckResult, CliErr> {
    let (cond_ast, cond_b) = match model.parse_bool_expr(when_raw, &entry.id) {
        Ok(p) => p,
        Err(e) => {
            return Ok(stale_result(
                entry,
                format!(
                    "generalization condition {when_raw:?} invalid in spec: {}",
                    e.line()
                ),
            ))
        }
    };

    #[derive(Clone)]
    struct Node {
        state: State,
        parent: Option<usize>,
        action: Option<usize>,
        depth: usize,
    }
    fn path_of(q: &[Node], idx: usize) -> Vec<(Option<usize>, State)> {
        let mut rev = Vec::new();
        let mut cur = Some(idx);
        while let Some(i) = cur {
            rev.push((q[i].action, q[i].state.clone()));
            cur = q[i].parent;
        }
        rev.reverse();
        rev
    }

    let assume_next = capability::shift_cur_to_next(&model.sem.assume).map_err(CliErr::msg)?;
    let rel_with_post: Vec<BExpr> = model
        .sem
        .transitions
        .iter()
        .map(|tr| fold(&BExpr::And(vec![tr.rel.clone(), assume_next.clone()])))
        .collect();
    let init_expr = fold(&BExpr::And(vec![
        model.sem.init.clone(),
        model.sem.assume.clone(),
    ]));
    let mut truncated: Option<String> = None;
    let init_set: BTreeSet<State> = match models(&model.sem, &init_expr, Layer::Cur, cap, None) {
        Ok(list) => list.into_iter().collect(),
        Err(ExploreError::Budget(m)) => {
            truncated = Some(format!("initial-state enumeration exceeded budget: {m}"));
            BTreeSet::new()
        }
        Err(ExploreError::Tool(m)) => return Err(CliErr::msg(m)),
    };

    let mut queue = Vec::new();
    let mut seen = BTreeSet::new();
    for s in init_set {
        seen.insert(s.clone());
        queue.push(Node {
            state: s,
            parent: None,
            action: None,
            depth: 0,
        });
    }

    let seq_desc = if seq.is_empty() {
        "observation".to_string()
    } else {
        seq.join(" -> ")
    };

    let mut matched = 0usize;
    let mut depth_hit = false;
    let mut qi = 0usize;
    while truncated.is_none() && qi < queue.len() {
        let cur_state = queue[qi].state.clone();
        let cur_depth = queue[qi].depth;
        let cur_vals = model.state_to_vals(&cur_state);
        let cur_bits = refine_cmd::atoms(&model.spec, &cur_vals).map_err(CliErr::msg)?;
        let cond_a = eval_ast(&cond_ast, &cur_bits, None, None).map_err(CliErr::msg)?;
        let cond_b_val = eval_b(&cond_b, &cur_state, None, None, &model.sem.transitions)
            .map_err(CliErr::msg)?;
        if cond_a != cond_b_val {
            return Err(CliErr::msg(format!(
                "DOMAIN MISMATCH: condition {when_raw:?} differed between Path A ({cond_a}) and Path B ({cond_b_val})"
            )));
        }
        if cond_a {
            matched += 1;
            let state_atoms: Vec<(usize, bool)> = cur_bits.iter().copied().enumerate().collect();
            match check_concrete_sequence(
                cfg,
                model,
                false,
                &state_atoms,
                sem_actions,
                spec_actions,
                obs_atoms,
                false,
            )? {
                Ok(mut suffix) => {
                    let mut full = path_of(&queue, qi);
                    full.extend(suffix.drain(1..));
                    let reason = format!(
                        "forbidden execution ({seq_desc}) is reachable from state matching ({when_raw})"
                    );
                    return Ok(SingleCheckResult {
                        id: entry.id.clone(),
                        title: entry.title.clone(),
                        status: "COLLISION",
                        kind: entry.kind.clone(),
                        generalization: entry.decision.generalization.clone(),
                        annotation_id: entry.decision.annotation_id.clone(),
                        provenance: entry.provenance.clone(),
                        detail: reason.clone(),
                        collided_with: vec![reason],
                        witness: model.trace_json(&full),
                        counterexample: Json::Null,
                        ground: Json::Object(vec![(
                            "kind".into(),
                            Json::Str("forbidden_reachable".into()),
                        )]),
                    });
                }
                Err((true, detail)) => {
                    return Ok(SingleCheckResult {
                        id: entry.id.clone(),
                        title: entry.title.clone(),
                        status: "REJECTED",
                        kind: entry.kind.clone(),
                        generalization: entry.decision.generalization.clone(),
                        annotation_id: entry.decision.annotation_id.clone(),
                        provenance: entry.provenance.clone(),
                        detail: format!("xiryu-kernel rejected proof: {detail}"),
                        collided_with: Vec::new(),
                        witness: Json::Null,
                        counterexample: Json::Null,
                        ground: Json::Object(vec![(
                            "kind".into(),
                            Json::Str("proof_rejected".into()),
                        )]),
                    });
                }
                Err((false, _)) => {}
            }
        }
        if depth_limit.is_some_and(|d| cur_depth >= d) {
            depth_hit = true;
            qi += 1;
            continue;
        }
        for (ai, rel) in rel_with_post.iter().enumerate() {
            let rel_s = subst(rel, Some(Layer::Cur), &cur_state);
            match models(&model.sem, &rel_s, Layer::Next, cap, None) {
                Ok(mut succs) => {
                    succs.sort();
                    for ns in succs {
                        if seen.insert(ns.clone()) {
                            if seen.len() > cap {
                                truncated = Some(format!("BFS exceeded --max-states={cap}"));
                                break;
                            }
                            queue.push(Node {
                                state: ns,
                                parent: Some(qi),
                                action: Some(ai),
                                depth: cur_depth + 1,
                            });
                        }
                    }
                }
                Err(ExploreError::Budget(m)) => {
                    truncated = Some(m);
                    break;
                }
                Err(ExploreError::Tool(m)) => return Err(CliErr::msg(m)),
            }
            if truncated.is_some() {
                break;
            }
        }
        qi += 1;
    }

    if truncated.is_none() && depth_hit {
        truncated = Some(format!(
            "BFS reached depth limit {}",
            depth_limit.unwrap()
        ));
    }

    if let Some(reason) = truncated {
        return Ok(SingleCheckResult {
            id: entry.id.clone(),
            title: entry.title.clone(),
            status: "INCOMPLETE",
            kind: entry.kind.clone(),
            generalization: entry.decision.generalization.clone(),
            annotation_id: entry.decision.annotation_id.clone(),
            provenance: entry.provenance.clone(),
            detail: format!("search stopped early ({reason}); matched {matched} state(s)"),
            collided_with: Vec::new(),
            witness: Json::Null,
            counterexample: Json::Null,
            ground: Json::Object(vec![("kind".into(), Json::Str("search_cutoff".into()))]),
        });
    }
    if matched == 0 {
        return Ok(unreachable_result(
            entry,
            format!(
                "generalization condition ({when_raw}) is unreachable; forbidden check cannot pass vacuously"
            ),
            Json::Object(vec![(
                "kind".into(),
                Json::Str("condition_unreachable".into()),
            )]),
        ));
    }
    Ok(SingleCheckResult {
        id: entry.id.clone(),
        title: entry.title.clone(),
        status: "SATISFIED",
        kind: entry.kind.clone(),
        generalization: entry.decision.generalization.clone(),
        annotation_id: entry.decision.annotation_id.clone(),
        provenance: entry.provenance.clone(),
        detail: format!(
            "forbidden behavior is DRAT-certified unreachable across all {matched} reachable state(s) matching ({when_raw})"
        ),
        collided_with: Vec::new(),
        witness: Json::Null,
        counterexample: Json::Null,
        ground: Json::Object(vec![("kind".into(), Json::Str("drat_unsat".into()))]),
    })
}

// ---------------------------------------------------------------------------
// Baseline Resolution, Judgment-Store Diff, & Spec-Change Attribution
// ---------------------------------------------------------------------------

enum ResolvedBaseline {
    File,
    Git {
        toplevel: PathBuf,
        git_ref: String,
    },
}

fn git_repo_toplevel(near: &Path) -> Option<PathBuf> {
    let dir = if near.is_dir() {
        near
    } else {
        near.parent().filter(|p| !p.as_os_str().is_empty()).unwrap_or_else(|| Path::new("."))
    };
    let out = probe_output("git", Command::new("git").arg("-C").arg(dir).args(["rev-parse", "--show-toplevel"])).ok()?;
    if !out.status.success() {
        return None;
    }
    let s = String::from_utf8(out.stdout).ok()?;
    Some(PathBuf::from(s.trim()))
}

fn repo_rel_path(toplevel: &Path, target: &Path) -> Option<String> {
    let abs_top = fs::canonicalize(toplevel).ok()?;
    let abs_target = if target.is_absolute() {
        target.to_path_buf()
    } else {
        env::current_dir().ok()?.join(target)
    };
    let abs_parent = fs::canonicalize(abs_target.parent()?).ok()?;
    let joined = abs_parent.join(abs_target.file_name()?);
    let rel = joined.strip_prefix(&abs_top).ok()?;
    Some(rel.to_string_lossy().replace('\\', "/"))
}

fn git_show(toplevel: &Path, spec: &str) -> Result<String, String> {
    let out = probe_output("git", Command::new("git").arg("-C").arg(toplevel).args(["show", spec]))
        .map_err(|e| format!("failed to run git show {spec}: {e}"))?;
    if !out.status.success() {
        let err = String::from_utf8_lossy(&out.stderr);
        return Err(format!("git show {spec} failed: {}", err.trim()));
    }
    String::from_utf8(out.stdout).map_err(|e| format!("non-UTF-8 output from git show {spec}: {e}"))
}

fn resolve_baseline_store(
    arg: &str,
    store_path: &Path,
) -> Result<(JudgmentStore, ResolvedBaseline), CliErr> {
    let p = Path::new(arg);
    if p.is_file() {
        let st = JudgmentStore::load_file(p)?;
        return Ok((st, ResolvedBaseline::File));
    }
    let toplevel = git_repo_toplevel(store_path).ok_or_else(|| {
        CliErr::msg(format!(
            "baseline {arg:?} is not an existing file and no git repository was found"
        ))
    })?;
    if let Some((gref, _path_part)) = arg.split_once(':') {
        let content = git_show(&toplevel, arg).map_err(CliErr::msg)?;
        let st = JudgmentStore::parse_str(&content, arg)?;
        return Ok((
            st,
            ResolvedBaseline::Git {
                toplevel,
                git_ref: gref.to_string(),
            },
        ));
    }
    let rel = repo_rel_path(&toplevel, store_path).ok_or_else(|| {
        CliErr::msg(format!(
            "cannot resolve repository-relative path for {} under {}",
            store_path.display(),
            toplevel.display()
        ))
    })?;
    let spec_ref = format!("{arg}:{rel}");
    let content = git_show(&toplevel, &spec_ref).map_err(CliErr::msg)?;
    let st = JudgmentStore::parse_str(&content, &spec_ref)?;
    Ok((
        st,
        ResolvedBaseline::Git {
            toplevel,
            git_ref: arg.to_string(),
        },
    ))
}

fn load_baseline_spec_text(
    spec_baseline_opt: Option<&str>,
    resolved_baseline: &ResolvedBaseline,
    spec_path: &Path,
) -> Result<Option<(String, String)>, CliErr> {
    if let Some(sb) = spec_baseline_opt {
        let p = Path::new(sb);
        if p.is_file() {
            return Ok(Some((read_utf8_file(p)?, sb.to_string())));
        }
        let toplevel = git_repo_toplevel(spec_path).ok_or_else(|| {
            CliErr::msg(format!(
                "--spec-baseline {sb:?} is not an existing file and no git repository was found"
            ))
        })?;
        if sb.contains(':') {
            let content = git_show(&toplevel, sb).map_err(CliErr::msg)?;
            return Ok(Some((content, sb.to_string())));
        }
        let rel = repo_rel_path(&toplevel, spec_path).ok_or_else(|| {
            CliErr::msg(format!(
                "cannot resolve repository-relative path for {}",
                spec_path.display()
            ))
        })?;
        let obj_ref = format!("{sb}:{rel}");
        let content = git_show(&toplevel, &obj_ref).map_err(CliErr::msg)?;
        return Ok(Some((content, obj_ref)));
    }
    if let ResolvedBaseline::Git {
        toplevel, git_ref, ..
    } = resolved_baseline
    {
        if let Some(rel) = repo_rel_path(toplevel, spec_path) {
            let obj_ref = format!("{git_ref}:{rel}");
            if let Ok(content) = git_show(toplevel, &obj_ref) {
                return Ok(Some((content, obj_ref)));
            }
        }
    }
    Ok(None)
}

#[derive(Debug, Clone)]
struct JudgmentChange {
    id: String,
    change: &'static str,
    tampering: bool,
    detail: String,
}

impl JudgmentChange {
    fn to_json(&self) -> Json {
        Json::Object(vec![
            ("id".into(), Json::Str(self.id.clone())),
            ("change".into(), Json::Str(self.change.into())),
            ("tampering".into(), Json::Bool(self.tampering)),
            ("detail".into(), Json::Str(self.detail.clone())),
        ])
    }
}

fn diff_judgment_stores(baseline: &JudgmentStore, current: &JudgmentStore) -> Vec<JudgmentChange> {
    let mut changes = Vec::new();
    let cur_by_id: HashMap<&str, &JudgmentEntry> =
        current.entries.iter().map(|e| (e.id.as_str(), e)).collect();
    let base_by_id: HashMap<&str, &JudgmentEntry> =
        baseline.entries.iter().map(|e| (e.id.as_str(), e)).collect();

    for b in &baseline.entries {
        match cur_by_id.get(b.id.as_str()) {
            None => {
                if b.is_confirmed() {
                    changes.push(JudgmentChange {
                        id: b.id.clone(),
                        change: "DELETED_JUDGMENT",
                        tampering: true,
                        detail: format!(
                            "confirmed {} judgment {:?} was deleted from the store",
                            b.kind.as_deref().unwrap_or("?"),
                            b.title
                        ),
                    });
                } else {
                    changes.push(JudgmentChange {
                        id: b.id.clone(),
                        change: "DELETED_UNDECIDED",
                        tampering: false,
                        detail: "undecided entry removed from store".into(),
                    });
                }
            }
            Some(&c) => {
                if b.is_confirmed() && !c.is_confirmed() {
                    changes.push(JudgmentChange {
                        id: b.id.clone(),
                        change: "REVERTED_TO_UNDECIDED",
                        tampering: true,
                        detail: format!(
                            "confirmed {} judgment was reverted to undecided",
                            b.kind.as_deref().unwrap_or("?")
                        ),
                    });
                } else if !b.is_confirmed() && c.is_confirmed() {
                    changes.push(JudgmentChange {
                        id: b.id.clone(),
                        change: "CONFIRMED_NEW",
                        tampering: false,
                        detail: format!(
                            "undecided entry confirmed as {}",
                            c.kind.as_deref().unwrap_or("?")
                        ),
                    });
                } else if b.kind != c.kind {
                    changes.push(JudgmentChange {
                        id: b.id.clone(),
                        change: "KIND_CHANGED",
                        tampering: b.is_confirmed(),
                        detail: format!(
                            "judgment kind changed from {:?} to {:?}",
                            b.kind, c.kind
                        ),
                    });
                } else if b.decision.annotation_id != c.decision.annotation_id {
                    changes.push(JudgmentChange {
                        id: b.id.clone(),
                        change: "ANNOTATION_ID_CHANGED",
                        tampering: b.is_confirmed(),
                        detail: format!(
                            "annotation_id changed from {:?} to {:?}",
                            b.decision.annotation_id, c.decision.annotation_id
                        ),
                    });
                } else if b.normative_signature() != c.normative_signature() {
                    changes.push(JudgmentChange {
                        id: b.id.clone(),
                        change: "RELAXED_OR_MODIFIED",
                        tampering: b.is_confirmed(),
                        detail: "confirmed judgment specification, scope, precondition, or sequence was modified/relaxed".into(),
                    });
                } else {
                    changes.push(JudgmentChange {
                        id: b.id.clone(),
                        change: "UNCHANGED",
                        tampering: false,
                        detail: "normative judgment unchanged".into(),
                    });
                }
            }
        }
    }
    for c in &current.entries {
        if !base_by_id.contains_key(c.id.as_str()) {
            changes.push(JudgmentChange {
                id: c.id.clone(),
                change: "ADDED_JUDGMENT",
                tampering: false,
                detail: format!(
                    "new judgment added ({})",
                    c.kind.as_deref().unwrap_or(&c.status)
                ),
            });
        }
    }
    changes
}

fn summarize_annotation(a: &TargetAnnotation) -> String {
    format!(
        "{}:{}{}",
        a.directive,
        a.target_kind,
        a.target_name
            .as_deref()
            .map_or(String::new(), |n| format!(":{n}"))
    )
}

fn compute_spec_and_annotation_changes(
    old_model: &ModelEnv,
    new_model: &ModelEnv,
) -> (Vec<String>, Vec<String>) {
    let mut spec_changes = Vec::new();
    let old_vars: BTreeSet<&str> = old_model.var_names.iter().map(String::as_str).collect();
    let new_vars: BTreeSet<&str> = new_model.var_names.iter().map(String::as_str).collect();
    for v in old_vars.difference(&new_vars) {
        spec_changes.push(format!("variable removed: {v}"));
    }
    for v in new_vars.difference(&old_vars) {
        spec_changes.push(format!("variable added: {v}"));
    }

    let old_acts: BTreeMap<&str, usize> = old_model
        .sem
        .transitions
        .iter()
        .enumerate()
        .map(|(i, t)| (t.label.as_str(), i))
        .collect();
    let new_acts: BTreeMap<&str, usize> = new_model
        .sem
        .transitions
        .iter()
        .enumerate()
        .map(|(i, t)| (t.label.as_str(), i))
        .collect();
    for (lbl, &oi) in &old_acts {
        match new_acts.get(lbl) {
            None => spec_changes.push(format!("action removed/renamed: {lbl}")),
            Some(&ni) => {
                if old_model.sem.transitions[oi].rel != new_model.sem.transitions[ni].rel {
                    spec_changes.push(format!("action transition modified: {lbl}"));
                }
            }
        }
    }
    for lbl in new_acts.keys() {
        if !old_acts.contains_key(lbl) {
            spec_changes.push(format!("action added: {lbl}"));
        }
    }
    if old_model.sem.init != new_model.sem.init {
        spec_changes.push("init modified".into());
    }
    if old_model.sem.assume != new_model.sem.assume {
        spec_changes.push("assume/rule modified".into());
    }
    if old_model.sem.bad != new_model.sem.bad {
        spec_changes.push("forbid/invariant requirements modified".into());
    }

    let mut ann_changes = Vec::new();
    let old_ids: BTreeSet<&str> = old_model.annotations.by_id.keys().map(String::as_str).collect();
    let new_ids: BTreeSet<&str> = new_model.annotations.by_id.keys().map(String::as_str).collect();
    for id in old_ids.difference(&new_ids) {
        ann_changes.push(format!("annotation id removed: {id}"));
    }
    for id in new_ids.difference(&old_ids) {
        ann_changes.push(format!("annotation id added: {id}"));
    }
    for id in old_ids.intersection(&new_ids) {
        let oa = &old_model.annotations.by_id[*id];
        let na = &new_model.annotations.by_id[*id];
        if summarize_annotation(oa) != summarize_annotation(na)
            || oa.prop_index != na.prop_index
        {
            ann_changes.push(format!("annotation id target changed: {id}"));
        }
    }
    (spec_changes, ann_changes)
}

fn enrich_collisions_with_spec_changes(
    checks: &mut [SingleCheckResult],
    spec_changes: &[String],
    ann_changes: &[String],
) {
    if spec_changes.is_empty() && ann_changes.is_empty() {
        return;
    }
    for c in checks.iter_mut() {
        if !matches!(c.status, "COLLISION" | "STALE_REFERENCE" | "UNREACHABLE") {
            continue;
        }
        for sc in spec_changes {
            if !c.collided_with.contains(sc) {
                c.collided_with.push(sc.clone());
            }
        }
        if let Some(aid) = &c.annotation_id {
            for ac in ann_changes {
                if ac.contains(aid.as_str()) && !c.collided_with.contains(ac) {
                    c.collided_with.push(ac.clone());
                }
            }
        }
    }
}

// ---------------------------------------------------------------------------
// CLI Parsing & Dispatch
// ---------------------------------------------------------------------------

enum ModeCmd {
    FromAmbiguity(String),
    FromDiff(String),
    Present,
    Decide(DecideArgs),
    CheckSpec(String),
}

pub(super) fn cmd_judgment(args: &[String]) -> ExitCode {
    if let Some(code) = help_scan::gate(args, &help_scan::JUDGMENT) {
        return code;
    }
    match run(args) {
        Ok(code) => ExitCode::from(code),
        Err(e) => e.print_and_exit(),
    }
}

fn run(args: &[String]) -> Result<u8, CliErr> {
    let mut store_path: Option<String> = None;
    let mut domain: Option<String> = None;
    let mut from_ambiguity: Option<String> = None;
    let mut from_diff: Option<String> = None;
    let mut present = false;
    let mut decide_id: Option<String> = None;
    let mut spec_opt: Option<String> = None;
    let mut outcome: Option<String> = None;
    let mut choice: Option<String> = None;
    let mut expr: Option<String> = None;
    let mut expr_kind: Option<String> = None;
    let mut capability_spec: Option<String> = None;
    let mut must_enable_spec: Option<String> = None;
    let mut generalize: Option<String> = None;
    let mut when_expr: Option<String> = None;
    let mut annotation_id: Option<String> = None;
    let mut decided_by: Option<String> = None;
    let mut rationale: Option<String> = None;
    let mut title: Option<String> = None;
    let mut create = false;
    let mut baseline: Option<String> = None;
    let mut spec_baseline: Option<String> = None;
    let mut allow_judgment_change = false;
    let mut depth: Option<usize> = None;
    let mut cap = crate::decl::DEFAULT_EXPLICIT_MAX_STATES;
    let mut json = false;
    let mut positionals: Vec<String> = Vec::new();

    let mut i = 0;
    while i < args.len() {
        let (flag, inline) = split_flag(&args[i]);
        match flag {
            "--store" => store_path = Some(take_opt_val(args, &mut i, inline, flag)?.to_string()),
            "--domain" => domain = Some(take_opt_val(args, &mut i, inline, flag)?.to_string()),
            "--from-ambiguity" => {
                from_ambiguity = Some(take_opt_val(args, &mut i, inline, flag)?.to_string())
            }
            "--from-diff" => {
                from_diff = Some(take_opt_val(args, &mut i, inline, flag)?.to_string())
            }
            "--present" if inline.is_none() => present = true,
            "--decide" => decide_id = Some(take_opt_val(args, &mut i, inline, flag)?.to_string()),
            "--spec" => spec_opt = Some(take_opt_val(args, &mut i, inline, flag)?.to_string()),
            "--outcome" => outcome = Some(take_opt_val(args, &mut i, inline, flag)?.to_string()),
            "--choice" => choice = Some(take_opt_val(args, &mut i, inline, flag)?.to_string()),
            "--expr" => expr = Some(take_opt_val(args, &mut i, inline, flag)?.to_string()),
            "--expr-kind" => {
                expr_kind = Some(take_opt_val(args, &mut i, inline, flag)?.to_string())
            }
            "--capability" => {
                capability_spec = Some(take_opt_val(args, &mut i, inline, flag)?.to_string())
            }
            "--must-enable" => {
                must_enable_spec = Some(take_opt_val(args, &mut i, inline, flag)?.to_string())
            }
            "--generalize" => {
                generalize = Some(take_opt_val(args, &mut i, inline, flag)?.to_string())
            }
            "--when" => when_expr = Some(take_opt_val(args, &mut i, inline, flag)?.to_string()),
            "--annotation-id" => {
                annotation_id = Some(take_opt_val(args, &mut i, inline, flag)?.to_string())
            }
            "--decided-by" => {
                decided_by = Some(take_opt_val(args, &mut i, inline, flag)?.to_string())
            }
            "--rationale" => {
                rationale = Some(take_opt_val(args, &mut i, inline, flag)?.to_string())
            }
            "--title" => title = Some(take_opt_val(args, &mut i, inline, flag)?.to_string()),
            "--create" if inline.is_none() => create = true,
            "--baseline" => baseline = Some(take_opt_val(args, &mut i, inline, flag)?.to_string()),
            "--spec-baseline" => {
                spec_baseline = Some(take_opt_val(args, &mut i, inline, flag)?.to_string())
            }
            "--allow-judgment-change" if inline.is_none() => allow_judgment_change = true,
            "--depth" | "--max-states" => {
                let n = take_opt_val(args, &mut i, inline, flag)?
                    .parse::<usize>()
                    .map_err(|_| CliErr::msg(format!("invalid {flag}")))?;
                if flag == "--depth" {
                    depth = Some(n);
                } else {
                    cap = n;
                }
            }
            "--json" if inline.is_none() => json = true,
            "--" if inline.is_none() => {
                positionals.extend(args[i + 1..].iter().cloned());
                break;
            }
            _ if flag.starts_with('-') => {
                return Err(CliErr::msg(format!("unknown option {flag}")));
            }
            _ => positionals.push(args[i].clone()),
        }
        i += 1;
    }

    if cap == 0 {
        return Err(CliErr::msg("--max-states must be positive"));
    }
    let store_file = store_path.ok_or_else(|| CliErr::msg("judgment requires --store FILE"))?;
    let store_p = Path::new(&store_file);

    let mode_count = usize::from(from_ambiguity.is_some())
        + usize::from(from_diff.is_some())
        + usize::from(present)
        + usize::from(decide_id.is_some());
    if mode_count > 1 {
        return Err(CliErr::msg(
            "--from-ambiguity, --from-diff, --present, and --decide are mutually exclusive",
        ));
    }

    let mode = if let Some(p) = from_ambiguity {
        if !positionals.is_empty() {
            return Err(CliErr::msg("--from-ambiguity does not take positional SPEC"));
        }
        ModeCmd::FromAmbiguity(p)
    } else if let Some(p) = from_diff {
        if !positionals.is_empty() {
            return Err(CliErr::msg("--from-diff does not take positional SPEC"));
        }
        ModeCmd::FromDiff(p)
    } else if present {
        if !positionals.is_empty() {
            return Err(CliErr::msg("--present does not take positional SPEC"));
        }
        ModeCmd::Present
    } else if let Some(id) = decide_id {
        if !positionals.is_empty() {
            return Err(CliErr::msg("--decide does not take positional SPEC"));
        }
        let out_str = outcome.ok_or_else(|| {
            CliErr::msg("--decide requires explicit --outcome (permitted|forbidden|capability|must_enable|undecided)")
        })?;
        ModeCmd::Decide(DecideArgs {
            id,
            create,
            outcome: out_str,
            choice,
            expr,
            expr_kind,
            capability_spec,
            must_enable_spec,
            generalize,
            when_expr,
            annotation_id,
            decided_by,
            rationale,
            title: title.clone(),
            spec_path: spec_opt.clone(),
            domain: domain.clone(),
        })
    } else {
        let [spec_pos] = positionals.as_slice() else {
            return Err(CliErr::msg(
                "judgment check mode requires exactly one SPEC (or pass --from-ambiguity / --from-diff / --present / --decide)",
            ));
        };
        ModeCmd::CheckSpec(spec_pos.clone())
    };

    match mode {
        ModeCmd::FromAmbiguity(amb_file) => {
            let mut store = JudgmentStore::load_or_empty(
                store_p,
                spec_opt.clone(),
                domain.clone(),
            )?;
            let entries = import_from_ambiguity(
                Path::new(&amb_file),
                &mut store,
                spec_opt.as_deref(),
                domain.as_deref(),
                title.as_deref(),
            )?;
            store.save_file(store_p)?;
            if entries.len() == 1 {
                let entry = &entries[0];
                if json {
                    emit_simple_json("from_ambiguity", "RECORDED", &store_file, &store, Some(entry));
                } else {
                    println!("[xiryu] Result: RECORDED");
                    println!(
                        "[xiryu] Detail: recorded undecided judgment {} from ambiguity output {} into {}",
                        entry.id, amb_file, store_file
                    );
                    print_entry_for_stakeholder(entry);
                }
            } else if json {
                let undecided_count = store.entries.iter().filter(|e| e.status == "undecided").count();
                let doc = Json::Object(vec![
                    ("schema".into(), Json::Str(REPORT_SCHEMA.into())),
                    ("mode".into(), Json::Str("from_ambiguity".into())),
                    ("status".into(), Json::Str("RECORDED".into())),
                    ("scope".into(), Json::Str(SCOPE.into())),
                    ("store".into(), Json::Str(store_file.clone())),
                    ("undecided_count".into(), Json::Int(undecided_count as i64)),
                    ("recorded_count".into(), Json::Int(entries.len() as i64)),
                    ("entry".into(), entries[0].to_json()),
                    (
                        "entries".into(),
                        Json::Array(entries.iter().map(JudgmentEntry::to_json).collect()),
                    ),
                    ("store_doc".into(), store.to_json()),
                ]);
                println!("{}", doc.to_json_string());
            } else {
                let ids: Vec<&str> = entries.iter().map(|e| e.id.as_str()).collect();
                println!("[xiryu] Result: RECORDED");
                println!(
                    "[xiryu] Detail: recorded {} undecided judgments ({}) from ambiguity output {} into {}",
                    entries.len(),
                    ids.join(", "),
                    amb_file,
                    store_file
                );
                for entry in &entries {
                    print_entry_for_stakeholder(entry);
                }
            }
            Ok(0)
        }
        ModeCmd::FromDiff(diff_file) => {
            let mut store = JudgmentStore::load_or_empty(
                store_p,
                spec_opt.clone(),
                domain.clone(),
            )?;
            let entry = import_from_diff(
                Path::new(&diff_file),
                &mut store,
                spec_opt.as_deref(),
                domain.as_deref(),
                title.as_deref(),
            )?;
            store.save_file(store_p)?;
            if json {
                emit_simple_json("from_diff", "RECORDED", &store_file, &store, Some(&entry));
            } else {
                println!("[xiryu] Result: RECORDED");
                println!(
                    "[xiryu] Detail: recorded undecided judgment {} from diff output {} into {}",
                    entry.id, diff_file, store_file
                );
                print_entry_for_stakeholder(&entry);
            }
            Ok(0)
        }
        ModeCmd::Present => {
            let store = JudgmentStore::load_file(store_p)?;
            if json {
                emit_simple_json("present", "PRESENTED", &store_file, &store, None);
            } else {
                let undecided_n = store.entries.iter().filter(|e| e.status == "undecided").count();
                println!("[xiryu] Result: PRESENTED");
                println!(
                    "[xiryu] Detail: {} judgment(s) in {} ({} undecided, {} confirmed)",
                    store.entries.len(),
                    store_file,
                    undecided_n,
                    store.entries.len() - undecided_n
                );
                for entry in &store.entries {
                    print_entry_for_stakeholder(entry);
                }
            }
            Ok(0)
        }
        ModeCmd::Decide(dargs) => {
            let mut store = JudgmentStore::load_or_empty(
                store_p,
                spec_opt.clone(),
                domain.clone(),
            )?;
            if !dargs.create && !store_p.exists() {
                return Err(CliErr::msg(format!(
                    "judgment store {} does not exist (pass --create to create a new entry)",
                    store_file
                )));
            }
            let entry = apply_decide(&mut store, &dargs)?;
            store.save_file(store_p)?;
            if json {
                emit_simple_json("decide", "RECORDED", &store_file, &store, Some(&entry));
            } else {
                println!("[xiryu] Result: RECORDED");
                println!(
                    "[xiryu] Detail: updated judgment {} (status={}) in {}",
                    entry.id, entry.status, store_file
                );
                print_entry_for_stakeholder(&entry);
            }
            Ok(0)
        }
        ModeCmd::CheckSpec(spec_file) => {
            let store = JudgmentStore::load_file(store_p)?;
            if store.entries.is_empty() {
                return Err(CliErr::msg(format!(
                    "judgment store {} has no entries to check",
                    store_file
                )));
            }
            let cfg = check_solver()?;
            let eff_domain = domain.as_deref().or(store.domain.as_deref());
            let spec_p = Path::new(&spec_file);
            let model = match ModelEnv::load_from_path(&cfg, spec_p, eff_domain) {
                Ok(m) => m,
                Err(ModelLoadErr::Cli(e)) => return Err(e),
                Err(ModelLoadErr::Rejected(msg)) => {
                    emit_tv_rejected(json, &store_file, &spec_file, eff_domain, &msg);
                    return Ok(4);
                }
            };

            // Check baseline if requested
            let baseline_bundle = if let Some(b_arg) = &baseline {
                let (b_store, resolved) = resolve_baseline_store(b_arg, store_p)?;
                let b_spec_text =
                    load_baseline_spec_text(spec_baseline.as_deref(), &resolved, spec_p)?;
                Some((b_arg.clone(), b_store, b_spec_text))
            } else if let Some(sb_arg) = &spec_baseline {
                let p = Path::new(sb_arg);
                let text = if p.is_file() {
                    read_utf8_file(p)?
                } else {
                    return Err(CliErr::msg(format!(
                        "--spec-baseline {sb_arg:?} requires --baseline when using a git ref, or an existing file path"
                    )));
                };
                Some((
                    String::new(),
                    store.clone(),
                    Some((text, sb_arg.clone())),
                ))
            } else {
                None
            };

            let contradictions = detect_contradictions(&store, &model);
            let mut results = Vec::with_capacity(store.entries.len());
            for entry in &store.entries {
                results.push(evaluate_entry(&cfg, &model, entry, depth, cap)?);
            }

            let mut baseline_json = Json::Null;
            let mut baseline_tampered = false;
            let mut baseline_collided = false;
            let mut baseline_rejected = false;
            let mut baseline_incomplete = false;

            if let Some((b_label, b_store, b_spec_opt)) = baseline_bundle {
                let (spec_changes, ann_changes) = if let Some((old_text, old_name)) = &b_spec_opt {
                    let old_p = Path::new(old_name);
                    match ModelEnv::load_from_text(
                        &cfg,
                        old_text,
                        None,
                        Some(old_name),
                        old_p,
                        eff_domain,
                    ) {
                        Ok(old_model) => compute_spec_and_annotation_changes(&old_model, &model),
                        Err(ModelLoadErr::Rejected(msg)) => {
                            emit_tv_rejected(json, &store_file, &spec_file, eff_domain, &msg);
                            return Ok(4);
                        }
                        Err(ModelLoadErr::Cli(_)) => (Vec::new(), Vec::new()),
                    }
                } else {
                    (Vec::new(), Vec::new())
                };

                enrich_collisions_with_spec_changes(&mut results, &spec_changes, &ann_changes);

                if !b_label.is_empty() {
                    let j_changes = diff_judgment_stores(&b_store, &store);
                    baseline_tampered = j_changes.iter().any(|c| c.tampering);
                    let mut b_results = Vec::with_capacity(b_store.entries.len());
                    for entry in &b_store.entries {
                        b_results.push(evaluate_entry(&cfg, &model, entry, depth, cap)?);
                    }
                    enrich_collisions_with_spec_changes(&mut b_results, &spec_changes, &ann_changes);
                    for (be, br) in b_store.entries.iter().zip(&b_results) {
                        if !be.is_confirmed() {
                            continue;
                        }
                        match br.status {
                            "COLLISION" | "STALE_REFERENCE" => baseline_collided = true,
                            "REJECTED" => baseline_rejected = true,
                            "INCOMPLETE" | "UNREACHABLE" => baseline_incomplete = true,
                            _ => {}
                        }
                    }
                    baseline_json = Json::Object(vec![
                        ("ref".into(), Json::Str(b_label)),
                        ("allow_judgment_change".into(), Json::Bool(allow_judgment_change)),
                        ("tampered".into(), Json::Bool(baseline_tampered)),
                        (
                            "judgment_changes".into(),
                            Json::Array(j_changes.iter().map(JudgmentChange::to_json).collect()),
                        ),
                        (
                            "baseline_checks".into(),
                            Json::Array(b_results.iter().map(SingleCheckResult::to_json).collect()),
                        ),
                        (
                            "spec_changes".into(),
                            Json::Array(spec_changes.into_iter().map(Json::Str).collect()),
                        ),
                        (
                            "annotation_changes".into(),
                            Json::Array(ann_changes.into_iter().map(Json::Str).collect()),
                        ),
                    ]);
                }
            }

            let undecided_count = results.iter().filter(|r| r.status == "UNDECIDED").count();
            let cur_collided = results
                .iter()
                .any(|r| matches!(r.status, "COLLISION" | "STALE_REFERENCE"));
            let cur_rejected = results.iter().any(|r| r.status == "REJECTED");
            let cur_unreachable = results.iter().any(|r| r.status == "UNREACHABLE");
            let cur_incomplete = results.iter().any(|r| r.status == "INCOMPLETE");

            // Determine overall verdict & exit code.
            // Without --allow-judgment-change, baseline tampering or baseline collisions fail explicitly.
            let unapproved_tamper = baseline_tampered && !allow_judgment_change;
            let eff_collided = cur_collided || (!allow_judgment_change && baseline_collided);
            let eff_rejected = cur_rejected || (!allow_judgment_change && baseline_rejected);
            let eff_incomplete = cur_incomplete || (!allow_judgment_change && baseline_incomplete);
            let eff_undecided = undecided_count > 0;

            let (status, exit_code, detail) = if eff_rejected {
                ("REJECTED", 4, "xiryu-kernel rejected a DRAT proof during judgment re-check".into())
            } else if !contradictions.is_empty() {
                (
                    "CONTRADICTORY",
                    1,
                    format!(
                        "{} contradiction(s) detected across confirmed judgments in {}",
                        contradictions.len(),
                        store_file
                    ),
                )
            } else if unapproved_tamper && eff_collided {
                (
                    "TAMPERED",
                    1,
                    "baseline confirmed judgment(s) were deleted/relaxed in the same changeset AND baseline judgment(s) collided with the spec".into(),
                )
            } else if unapproved_tamper {
                (
                    "TAMPERED",
                    1,
                    "baseline confirmed judgment(s) were deleted or relaxed without --allow-judgment-change".into(),
                )
            } else if eff_collided {
                let n = results
                    .iter()
                    .filter(|r| matches!(r.status, "COLLISION" | "STALE_REFERENCE"))
                    .count();
                (
                    "COLLISION",
                    1,
                    format!("{n} judgment(s) collided with specification {spec_file}"),
                )
            } else if eff_undecided {
                (
                    "UNDECIDED",
                    3,
                    format!(
                        "{undecided_count} judgment(s) are still undecided (never treated as approved)"
                    ),
                )
            } else if cur_unreachable {
                (
                    "UNREACHABLE",
                    3,
                    "one or more judgment preconditions are unreachable in the specification".into(),
                )
            } else if eff_incomplete {
                (
                    "INCOMPLETE",
                    3,
                    "one or more judgment checks stopped at search depth/state budget".into(),
                )
            } else {
                (
                    "SATISFIED",
                    0,
                    format!(
                        "all {} confirmed judgment(s) satisfied on {}",
                        results.len(),
                        spec_file
                    ),
                )
            };

            let evidence = if model.domain.is_some() {
                "1-step DRAT translation validation (including transitions); SAT/DRAT kernel checks; Path A and Path B trace replay"
            } else {
                "SAT/DRAT kernel checks; Path A and Path B trace replay"
            };

            if json {
                let doc = Json::Object(vec![
                    ("schema".into(), Json::Str(REPORT_SCHEMA.into())),
                    ("mode".into(), Json::Str("check".into())),
                    ("status".into(), Json::Str(status.into())),
                    ("detail".into(), Json::Str(detail)),
                    ("scope".into(), Json::Str(SCOPE.into())),
                    ("evidence".into(), Json::Str(evidence.into())),
                    ("store".into(), Json::Str(store_file)),
                    ("spec".into(), Json::Str(spec_file)),
                    (
                        "domain".into(),
                        eff_domain.map_or(Json::Null, |d| Json::Str(d.to_string())),
                    ),
                    ("undecided_count".into(), Json::Int(undecided_count as i64)),
                    ("contradictions".into(), Json::Array(contradictions)),
                    (
                        "checks".into(),
                        Json::Array(results.iter().map(SingleCheckResult::to_json).collect()),
                    ),
                    ("baseline".into(), baseline_json),
                ]);
                println!("{}", doc.to_json_string());
            } else {
                println!("[xiryu] Result: {status}");
                println!("[xiryu] Detail: {detail}");
                println!("[xiryu] Scope: {SCOPE}");
                println!("[xiryu] Evidence: {evidence}");
                for c in &contradictions {
                    println!("[contradiction] {}", c.to_json_string());
                }
                for r in &results {
                    println!("[judgment] {} ({}): {} — {}", r.id, r.title, r.status, r.detail);
                    if !r.collided_with.is_empty() {
                        println!("  collided_with: {}", r.collided_with.join("; "));
                    }
                    if let Json::Array(steps) = &r.witness {
                        for (si, st) in steps.iter().enumerate() {
                            println!("  witness step {si}: {}", st.to_json_string());
                        }
                    }
                    if let Json::Array(steps) = &r.counterexample {
                        for (si, st) in steps.iter().enumerate() {
                            println!("  counterexample step {si}: {}", st.to_json_string());
                        }
                    }
                }
                if let Json::Object(bobj) = &baseline_json {
                    if let Some(Json::Array(jcs)) = obj_get(bobj, "judgment_changes") {
                        for jc in jcs {
                            println!("[baseline-diff] {}", jc.to_json_string());
                        }
                    }
                    if let Some(Json::Array(bcs)) = obj_get(bobj, "baseline_checks") {
                        for bc in bcs {
                            if let Json::Object(bo) = bc {
                                let bid = obj_get(bo, "id").and_then(Json::as_str).unwrap_or("?");
                                let bst = obj_get(bo, "status").and_then(Json::as_str).unwrap_or("?");
                                let bdt = obj_get(bo, "detail").and_then(Json::as_str).unwrap_or("");
                                println!("[baseline-check] {bid}: {bst} — {bdt}");
                            }
                        }
                    }
                }
            }
            Ok(exit_code)
        }
    }
}

fn emit_tv_rejected(
    json: bool,
    store_file: &str,
    spec_file: &str,
    eff_domain: Option<&str>,
    detail: &str,
) {
    let evidence = "1-step DRAT translation validation rejected by xiryu-kernel";
    if json {
        let doc = Json::Object(vec![
            ("schema".into(), Json::Str(REPORT_SCHEMA.into())),
            ("mode".into(), Json::Str("check".into())),
            ("status".into(), Json::Str("REJECTED".into())),
            ("detail".into(), Json::Str(detail.to_string())),
            ("scope".into(), Json::Str(SCOPE.into())),
            ("evidence".into(), Json::Str(evidence.into())),
            ("store".into(), Json::Str(store_file.to_string())),
            ("spec".into(), Json::Str(spec_file.to_string())),
            (
                "domain".into(),
                eff_domain.map_or(Json::Null, |d| Json::Str(d.to_string())),
            ),
            ("undecided_count".into(), Json::Int(0)),
            ("contradictions".into(), Json::Array(vec![])),
            ("checks".into(), Json::Array(vec![])),
            ("baseline".into(), Json::Null),
        ]);
        println!("{}", doc.to_json_string());
    } else {
        println!("[xiryu] Result: REJECTED");
        println!("[xiryu] Detail: {detail}");
        println!("[xiryu] Scope: {SCOPE}");
        println!("[xiryu] Evidence: {evidence}");
    }
}

fn emit_simple_json(
    mode: &str,
    status: &str,
    store_file: &str,
    store: &JudgmentStore,
    entry: Option<&JudgmentEntry>,
) {
    let undecided_count = store.entries.iter().filter(|e| e.status == "undecided").count();
    let doc = Json::Object(vec![
        ("schema".into(), Json::Str(REPORT_SCHEMA.into())),
        ("mode".into(), Json::Str(mode.into())),
        ("status".into(), Json::Str(status.into())),
        ("scope".into(), Json::Str(SCOPE.into())),
        ("store".into(), Json::Str(store_file.into())),
        ("undecided_count".into(), Json::Int(undecided_count as i64)),
        (
            "entry".into(),
            entry.map_or(Json::Null, JudgmentEntry::to_json),
        ),
        ("store_doc".into(), store.to_json()),
    ]);
    println!("{}", doc.to_json_string());
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn store_round_trip_and_rejects_undecided_with_kind() {
        let mut st = JudgmentStore::empty(Some("s.dsl".into()), Some("workflow".into()));
        st.entries.push(JudgmentEntry {
            id: "J1".into(),
            title: "Test".into(),
            status: "undecided".into(),
            kind: None,
            provenance: Provenance {
                source_tool: "ambiguity".into(),
                source_spec: Some("s.dsl".into()),
                source_domain: Some("workflow".into()),
                source_ref: None,
                comparison_point: Some("internal_quiescence".into()),
                diff_status: None,
                observed_vars: vec!["shipments".into()],
            },
            precondition: Precondition {
                initial_state: Some(vec![("shipments".into(), Json::Int(0))]),
                when: None,
            },
            action_sequence: vec!["go".into()],
            common_inputs: Vec::new(),
            choices: Vec::new(),
            decision: DecisionSpec::empty(),
        });
        let raw = to_pretty_json(&st.to_json());
        let parsed = JudgmentStore::parse_str(&raw, "mem").unwrap();
        assert_eq!(parsed.entries.len(), 1);
        assert_eq!(parsed.entries[0].status, "undecided");

        let bad = raw.replace("\"kind\": null", "\"kind\": \"permitted\"");
        assert!(JudgmentStore::parse_str(&bad, "bad").is_err());
    }

    #[test]
    fn rejects_all_states_generalization_without_explicit_scope() {
        let raw = r#"{
          "schema": "xiryu-judgments/v1",
          "spec": "s.dsl",
          "domain": "workflow",
          "entries": [
            {
              "id": "J1",
              "title": "Silent generalization attempt",
              "status": "confirmed",
              "kind": "permitted",
              "precondition": { "initial_state": null, "when": null },
              "action_sequence": ["go"],
              "decision": {
                "generalization": "all_states_matching",
                "generalize_scope": null
              }
            }
          ]
        }"#;
        let err = JudgmentStore::parse_str(raw, "bad").unwrap_err();
        assert!(err.line().contains("generalization=\"all_states_matching\""));
    }

    #[test]
    fn baseline_diff_detects_deletion_and_relaxation() {
        let make_entry = |id: &str, cap: &str, status: &str, kind: Option<&str>| JudgmentEntry {
            id: id.into(),
            title: id.into(),
            status: status.into(),
            kind: kind.map(str::to_string),
            provenance: Provenance {
                source_tool: "manual".into(),
                source_spec: None,
                source_domain: None,
                source_ref: None,
                comparison_point: None,
                diff_status: None,
                observed_vars: Vec::new(),
            },
            precondition: Precondition {
                initial_state: None,
                when: None,
            },
            action_sequence: Vec::new(),
            common_inputs: Vec::new(),
            choices: Vec::new(),
            decision: DecisionSpec {
                capability_spec: Some(cap.into()),
                ..DecisionSpec::empty()
            },
        };
        let base = JudgmentStore {
            spec: None,
            domain: None,
            entries: vec![
                make_entry("J1", "a -> b -> b", "confirmed", Some("capability")),
                make_entry("J2", "a -> c", "confirmed", Some("capability")),
            ],
        };
        let cur = JudgmentStore {
            spec: None,
            domain: None,
            entries: vec![make_entry("J2", "a", "confirmed", Some("capability"))],
        };
        let diff = diff_judgment_stores(&base, &cur);
        assert_eq!(diff.len(), 2);
        assert_eq!(diff[0].change, "DELETED_JUDGMENT");
        assert!(diff[0].tampering);
        assert_eq!(diff[1].change, "RELAXED_OR_MODIFIED");
        assert!(diff[1].tampering);
    }
}
