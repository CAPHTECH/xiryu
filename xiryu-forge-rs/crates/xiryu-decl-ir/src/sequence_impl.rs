//! Disposable BoDD Phase B implementation of [`SequencePlanner`] (Issue #422).

use std::collections::{HashMap, HashSet};

use crate::ast::{BoolExpr, DeclError, EnumOperand};
use crate::schema::MAX_DOMAIN_VALUES;
use crate::sequence_spec::{
    SequenceDef, SequenceForbiddenConstruct, SequencePcPlan, SequencePcRef, SequencePcRefSite,
    SequencePlan, SequencePlanner, SequenceStepActionPlan, SequenceValidationInput,
};

pub struct DefaultSequencePlanner;

const PC_SUFFIX: &str = ".pc";

fn is_ident(s: &str) -> bool {
    let mut chars = s.chars();
    match chars.next() {
        Some(c) if c.is_ascii_alphabetic() || c == '_' => {
            chars.all(|ch| ch.is_ascii_alphanumeric() || ch == '_')
        }
        _ => false,
    }
}

fn build_pc_value_map(sequences: &[SequenceDef]) -> HashMap<&str, HashSet<String>> {
    let mut map: HashMap<&str, HashSet<String>> = HashMap::with_capacity(sequences.len());
    for seq in sequences {
        let vals: HashSet<String> = seq.pc_enum_values().into_iter().collect();
        map.insert(seq.name.as_str(), vals);
    }
    map
}

fn validate_pc_var_name(
    var: &str,
    value: Option<&str>,
    is_next: bool,
    site: SequencePcRefSite,
    seq_map: &HashMap<&str, HashSet<String>>,
) -> Result<Option<SequencePcRef>, DeclError> {
    let Some(seq_name) = var.strip_suffix(PC_SUFFIX) else {
        return Ok(None);
    };
    let Some(valid_vals) = seq_map.get(seq_name) else {
        return Err(DeclError::spec(format!(
            "unknown sequence PC `{var}` at {site:?}"
        )));
    };
    if is_next {
        return Err(DeclError::spec(format!(
            "write/next reference to sequence PC `{var}` is forbidden at {site:?}"
        )));
    }
    if let Some(v) = value {
        if !valid_vals.contains(v) {
            return Err(DeclError::spec(format!(
                "invalid value `{v}` for sequence PC `{var}` at {site:?}"
            )));
        }
        return Ok(Some(SequencePcRef {
            sequence_name: seq_name.to_string(),
            value: v.to_string(),
            is_next: false,
        }));
    }
    Ok(None)
}

fn walk_pc_refs(
    expr: &BoolExpr,
    site: SequencePcRefSite,
    seq_map: &HashMap<&str, HashSet<String>>,
    out: &mut Vec<SequencePcRef>,
) -> Result<(), DeclError> {
    match expr {
        BoolExpr::Const(_)
        | BoolExpr::StateEq { .. }
        | BoolExpr::RecEqUser { .. }
        | BoolExpr::RecEqRec { .. }
        | BoolExpr::RecHasRole { .. }
        | BoolExpr::ActorEqSlot { .. }
        | BoolExpr::IntCmp { .. }
        | BoolExpr::SymBoolRef { .. }
        | BoolExpr::SymEnumEq { .. } => {}
        BoolExpr::BoolRef { name, .. } => {
            if name.ends_with(PC_SUFFIX) {
                return Err(DeclError::spec(format!(
                    "sequence PC `{name}` must be compared against an enum step value at {site:?}"
                )));
            }
        }
        BoolExpr::EnumEq {
            var,
            value,
            is_next,
            ..
        } => {
            if let Some(pc_ref) = validate_pc_var_name(var, Some(value), *is_next, site, seq_map)? {
                out.push(pc_ref);
            }
        }
        BoolExpr::EnumEqEnum {
            var1,
            var2,
            is_next1,
            is_next2,
            ..
        } => {
            let _ = validate_pc_var_name(var1, None, *is_next1, site, seq_map)?;
            let _ = validate_pc_var_name(var2, None, *is_next2, site, seq_map)?;
        }
        BoolExpr::SymEnumEqOp { lhs, rhs, .. } => {
            for op in [lhs, rhs] {
                if let EnumOperand::Var { name, is_next } = op {
                    let _ = validate_pc_var_name(name, None, *is_next, site, seq_map)?;
                }
            }
        }
        BoolExpr::Unchanged(names) => {
            for name in names {
                if name.ends_with(PC_SUFFIX) {
                    return Err(DeclError::spec(format!(
                        "sequence PC `{name}` cannot appear in unchanged(...) at {site:?}"
                    )));
                }
            }
        }
        BoolExpr::Not(sub) => walk_pc_refs(sub, site, seq_map, out)?,
        BoolExpr::And(items) | BoolExpr::Or(items) => {
            for item in items {
                walk_pc_refs(item, site, seq_map, out)?;
            }
        }
        BoolExpr::Imp(lhs, rhs) | BoolExpr::Iff(lhs, rhs) => {
            walk_pc_refs(lhs, site, seq_map, out)?;
            walk_pc_refs(rhs, site, seq_map, out)?;
        }
    }
    Ok(())
}

fn forbidden_construct_message(fc: &SequenceForbiddenConstruct) -> String {
    match fc {
        SequenceForbiddenConstruct::NestedSequence { parent, detail } => {
            format!("nested sequence inside `{parent}` is forbidden: {detail}")
        }
        SequenceForbiddenConstruct::DynamicLoop {
            sequence,
            step,
            keyword,
        } => match step {
            Some(s) => format!(
                "dynamic loop `{keyword}` inside sequence `{sequence}` step `{s}` is forbidden"
            ),
            None => format!("dynamic loop `{keyword}` inside sequence `{sequence}` is forbidden"),
        },
        SequenceForbiddenConstruct::ConflictingClause {
            sequence,
            step,
            detail,
        } => format!("conflicting clause in sequence `{sequence}` step `{step}`: {detail}"),
    }
}

impl SequencePlanner for DefaultSequencePlanner {
    fn validate_and_plan(&self, input: &SequenceValidationInput) -> Result<SequencePlan, DeclError> {
        if input.sequences.is_empty()
            && input.forbidden_constructs.is_empty()
            && input.pc_refs.is_empty()
            && input.modified_pc_refs.is_empty()
        {
            return Ok(SequencePlan {
                pc_plans: Vec::new(),
                step_actions: Vec::new(),
            });
        }

        if !input.features.sequences {
            return Err(DeclError::spec(
                "named sequences require `features.sequences = true`",
            ));
        }

        if let Some(fc) = input.forbidden_constructs.first() {
            return Err(DeclError::spec(forbidden_construct_message(fc)));
        }

        if input.sequences.len() > input.limits.max_sequences {
            return Err(DeclError::limit(format!(
                "sequence count ({}) exceeds limit ({})",
                input.sequences.len(),
                input.limits.max_sequences
            )));
        }

        let effective_max_enum = input.limits.max_enum_values.min(MAX_DOMAIN_VALUES);
        let mut seen_seq_names: HashSet<&str> = HashSet::with_capacity(input.sequences.len());
        let mut seen_pc_domains: HashSet<String> = HashSet::with_capacity(input.sequences.len());
        let mut seen_pc_xry_names: HashSet<String> = HashSet::with_capacity(input.sequences.len());
        let mut seen_action_xry_names: HashSet<String> = HashSet::new();
        let mut total_steps: usize = 0;

        let mut pc_plans: Vec<SequencePcPlan> = Vec::with_capacity(input.sequences.len());
        let mut step_actions: Vec<SequenceStepActionPlan> = Vec::new();

        for seq in &input.sequences {
            if !is_ident(&seq.name) {
                return Err(DeclError::spec(format!(
                    "invalid sequence identifier `{}`",
                    seq.name
                )));
            }
            if !seen_seq_names.insert(seq.name.as_str()) {
                return Err(DeclError::spec(format!(
                    "duplicate sequence name `{}`",
                    seq.name
                )));
            }
            if seq.steps.is_empty() {
                return Err(DeclError::spec(format!(
                    "sequence `{}` must contain at least one step",
                    seq.name
                )));
            }
            if seq.steps.len() > input.limits.max_sequence_steps {
                return Err(DeclError::limit(format!(
                    "sequence `{}` has {} steps, exceeding limit ({})",
                    seq.name,
                    seq.steps.len(),
                    input.limits.max_sequence_steps
                )));
            }
            let pc_width = seq
                .steps
                .len()
                .checked_add(1)
                .ok_or_else(|| DeclError::limit("sequence PC enum width overflow"))?;
            if pc_width > effective_max_enum {
                return Err(DeclError::limit(format!(
                    "sequence `{}` PC enum width ({pc_width}) exceeds limit ({effective_max_enum})",
                    seq.name
                )));
            }
            total_steps = total_steps
                .checked_add(seq.steps.len())
                .ok_or_else(|| DeclError::limit("total sequence step count overflow"))?;

            let pc_domain = seq.pc_domain_name();
            let pc_xry = seq.pc_xry_name();
            if input.existing_decl_domains.contains(&pc_domain)
                || !seen_pc_domains.insert(pc_domain.clone())
            {
                return Err(DeclError::spec(format!(
                    "sequence PC domain name `{pc_domain}` collides with an existing declaration"
                )));
            }
            if input.existing_decl_xry_names.contains(&pc_xry)
                || !seen_pc_xry_names.insert(pc_xry.clone())
            {
                return Err(DeclError::spec(format!(
                    "sequence PC variable `{pc_xry}` collides with an existing declaration"
                )));
            }

            let initial_value = seq.initial_pc_value().ok_or_else(|| {
                DeclError::spec(format!("sequence `{}` has no initial step", seq.name))
            })?;
            let group_id = seq.effective_group_id();
            pc_plans.push(SequencePcPlan {
                sequence_name: seq.name.clone(),
                pc_var_decl: seq.pc_var_decl(),
                initial_value,
                group_id: group_id.clone(),
            });

            let mut seen_step_labels: HashSet<&str> = HashSet::with_capacity(seq.steps.len());
            for (idx, step) in seq.steps.iter().enumerate() {
                if !is_ident(&step.label) {
                    return Err(DeclError::spec(format!(
                        "invalid step identifier `{}` in sequence `{}`",
                        step.label, seq.name
                    )));
                }
                if !seen_step_labels.insert(step.label.as_str()) {
                    return Err(DeclError::spec(format!(
                        "duplicate step label `{}` in sequence `{}`",
                        step.label, seq.name
                    )));
                }

                let action_xry = seq.step_action_xry_name(&step.label);
                if input.existing_action_xry_names.contains(&action_xry)
                    || !seen_action_xry_names.insert(action_xry.clone())
                {
                    return Err(DeclError::spec(format!(
                        "sequence step action `{action_xry}` collides with an existing action"
                    )));
                }

                let sym_cells: HashSet<&str> = step
                    .sym_writes
                    .iter()
                    .flat_map(|sw| sw.cells.iter().map(String::as_str))
                    .collect();
                let mut seen_mod: HashSet<&str> = HashSet::with_capacity(step.modified.len());
                for mod_var in &step.modified {
                    if !seen_mod.insert(mod_var.as_str()) {
                        return Err(DeclError::spec(format!(
                            "duplicate modified variable `{mod_var}` in sequence `{}` step `{}`",
                            seq.name, step.label
                        )));
                    }
                    if !input.known_var_xry_names.contains(mod_var) {
                        return Err(DeclError::spec(format!(
                            "unknown modified variable `{mod_var}` in sequence `{}` step `{}`",
                            seq.name, step.label
                        )));
                    }
                    if sym_cells.contains(mod_var.as_str()) {
                        return Err(DeclError::spec(format!(
                            "variable `{mod_var}` cannot be both concretely and symbolically written in sequence `{}` step `{}`",
                            seq.name, step.label
                        )));
                    }
                }

                let pre_pc_value = seq.step_pre_pc_value(idx).ok_or_else(|| {
                    DeclError::spec(format!(
                        "missing pre-PC value for sequence `{}` step `{}`",
                        seq.name, step.label
                    ))
                })?;
                let post_pc_value = seq.step_post_pc_value(idx).ok_or_else(|| {
                    DeclError::spec(format!(
                        "missing post-PC value for sequence `{}` step `{}`",
                        seq.name, step.label
                    ))
                })?;
                step_actions.push(SequenceStepActionPlan {
                    sequence_name: seq.name.clone(),
                    step_label: step.label.clone(),
                    action_xry_name: action_xry,
                    action_label: seq.step_action_label(&step.label),
                    pre_pc_value,
                    post_pc_value,
                    group_id: group_id.clone(),
                    origin: step.origin.clone(),
                });
            }
        }

        if let Some(max_tr) = input.limits.max_total_transitions {
            let total = input
                .existing_action_count
                .checked_add(total_steps)
                .ok_or_else(|| DeclError::limit("total transition count overflow"))?;
            if total > max_tr {
                return Err(DeclError::limit(format!(
                    "total transitions ({total}) exceed limit ({max_tr})"
                )));
            }
        }

        if let Some(mod_pc) = input.modified_pc_refs.first() {
            return Err(DeclError::spec(format!(
                "direct modification of sequence PC `{mod_pc}` is forbidden"
            )));
        }

        // Reject any step modified entry that matches a declared sequence PC.
        for seq in &input.sequences {
            for step in &seq.steps {
                for mod_var in &step.modified {
                    if seen_pc_domains.contains(mod_var) || seen_pc_xry_names.contains(mod_var) {
                        return Err(DeclError::spec(format!(
                            "direct modification of sequence PC `{mod_var}` in sequence `{}` step `{}` is forbidden",
                            seq.name, step.label
                        )));
                    }
                }
            }
        }

        let seq_map = build_pc_value_map(&input.sequences);
        for (site, pc_ref) in &input.pc_refs {
            if pc_ref.is_next {
                return Err(DeclError::spec(format!(
                    "write/next reference to sequence PC `{}.pc` is forbidden at {site:?}",
                    pc_ref.sequence_name
                )));
            }
            let Some(valid_vals) = seq_map.get(pc_ref.sequence_name.as_str()) else {
                return Err(DeclError::spec(format!(
                    "unknown sequence `{}` referenced via PC at {site:?}",
                    pc_ref.sequence_name
                )));
            };
            if !valid_vals.contains(&pc_ref.value) {
                return Err(DeclError::spec(format!(
                    "invalid PC value `{}` for sequence `{}` at {site:?}",
                    pc_ref.value, pc_ref.sequence_name
                )));
            }
        }

        Ok(SequencePlan {
            pc_plans,
            step_actions,
        })
    }

    fn collect_and_validate_pc_refs(
        &self,
        sequences: &[SequenceDef],
        site: SequencePcRefSite,
        expr: &BoolExpr,
    ) -> Result<Vec<SequencePcRef>, DeclError> {
        let seq_map = build_pc_value_map(sequences);
        let mut out = Vec::new();
        walk_pc_refs(expr, site, &seq_map, &mut out)?;
        Ok(out)
    }
}
