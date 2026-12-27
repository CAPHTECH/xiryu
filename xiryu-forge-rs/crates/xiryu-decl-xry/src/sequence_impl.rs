//! Disposable BoDD Phase B implementation of [`PathASequenceLowerer`] (Issue #422).
//!
//! Physically isolated from Path B (`xiryu-decl-semantics`): depends ONLY on `xiryu-decl-ir`.

use std::collections::{HashMap, HashSet};

use xiryu_decl_ir::sequence_spec::{SequenceDef, SequenceStepDef};
use xiryu_decl_ir::{
    BoolExpr, DeclError, DeclarativeSpec, EnumOperand, FairImpItem, FairItem, IntExpr,
    SymWriteTarget, VarDecl, VarKind, VarValues,
};

use crate::sequence_spec::PathASequenceLowerer;
use crate::sym_write_impl::DefaultPathASymWriteLowerer;
use crate::sym_write_spec::PathASymWriteLowerer;
use crate::{
    contains_next_var_ref, contains_unchanged_var_ref, decl_xry_line, expr_to_xry,
};

pub struct DefaultPathASequenceLowerer;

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

struct PcRegistry<'a> {
    by_name: HashMap<&'a str, HashSet<String>>,
    domain_names: HashSet<String>,
    xry_names: HashSet<String>,
}

impl<'a> PcRegistry<'a> {
    fn build(sequences: &'a [SequenceDef]) -> Result<Self, DeclError> {
        let mut by_name: HashMap<&'a str, HashSet<String>> =
            HashMap::with_capacity(sequences.len());
        let mut domain_names: HashSet<String> = HashSet::with_capacity(sequences.len());
        let mut xry_names: HashSet<String> = HashSet::with_capacity(sequences.len());
        let mut seen_actions: HashSet<String> = HashSet::new();

        for seq in sequences {
            if !is_ident(&seq.name) {
                return Err(DeclError::spec(format!(
                    "invalid sequence identifier `{}`",
                    seq.name
                )));
            }
            if by_name.contains_key(seq.name.as_str()) {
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
            let mut seen_steps: HashSet<&str> = HashSet::with_capacity(seq.steps.len());
            for step in &seq.steps {
                if !is_ident(&step.label) {
                    return Err(DeclError::spec(format!(
                        "invalid step identifier `{}` in sequence `{}`",
                        step.label, seq.name
                    )));
                }
                if !seen_steps.insert(step.label.as_str()) {
                    return Err(DeclError::spec(format!(
                        "duplicate step label `{}` in sequence `{}`",
                        step.label, seq.name
                    )));
                }
                let act_xry = seq.step_action_xry_name(&step.label);
                if !seen_actions.insert(act_xry.clone()) {
                    return Err(DeclError::spec(format!(
                        "duplicate sequence step action `{act_xry}`"
                    )));
                }
            }
            let vals: HashSet<String> = seq.pc_enum_values().into_iter().collect();
            by_name.insert(seq.name.as_str(), vals);
            domain_names.insert(seq.pc_domain_name());
            xry_names.insert(seq.pc_xry_name());
        }

        Ok(Self {
            by_name,
            domain_names,
            xry_names,
        })
    }

    fn is_pc_var(&self, name: &str) -> bool {
        name.ends_with(PC_SUFFIX) || self.domain_names.contains(name)
    }

    fn is_pc_modified_var(&self, name: &str) -> bool {
        self.is_pc_var(name) || self.xry_names.contains(name)
    }
}

fn validate_single_sequence(seq: &SequenceDef) -> Result<(), DeclError> {
    if !is_ident(&seq.name) {
        return Err(DeclError::spec(format!(
            "invalid sequence identifier `{}`",
            seq.name
        )));
    }
    if seq.steps.is_empty() {
        return Err(DeclError::spec(format!(
            "sequence `{}` must contain at least one step",
            seq.name
        )));
    }
    let mut seen_steps: HashSet<&str> = HashSet::with_capacity(seq.steps.len());
    for step in &seq.steps {
        if !is_ident(&step.label) {
            return Err(DeclError::spec(format!(
                "invalid step identifier `{}` in sequence `{}`",
                step.label, seq.name
            )));
        }
        if !seen_steps.insert(step.label.as_str()) {
            return Err(DeclError::spec(format!(
                "duplicate step label `{}` in sequence `{}`",
                step.label, seq.name
            )));
        }
    }
    Ok(())
}

fn build_augmented_spec(
    spec: &DeclarativeSpec,
    sequences: &[SequenceDef],
    registry: &PcRegistry<'_>,
) -> Result<DeclarativeSpec, DeclError> {
    for d in &spec.decls {
        if registry.domain_names.contains(&d.domain_name) {
            return Err(DeclError::spec(format!(
                "base declaration `{}` collides with sequence PC domain name",
                d.domain_name
            )));
        }
        if registry.xry_names.contains(&d.xry_name) {
            return Err(DeclError::spec(format!(
                "base declaration `{}` collides with sequence PC xry name",
                d.xry_name
            )));
        }
    }
    let existing_actions: HashSet<&str> = spec.actions.iter().map(|a| a.xry_name.as_str()).collect();
    for seq in sequences {
        for step in &seq.steps {
            let act_xry = seq.step_action_xry_name(&step.label);
            if existing_actions.contains(act_xry.as_str()) {
                return Err(DeclError::spec(format!(
                    "sequence step action `{act_xry}` collides with existing action"
                )));
            }
        }
    }

    let mut aug = spec.clone();
    for seq in sequences {
        let pc_decl = seq.pc_var_decl();
        let idx = aug.decls.len();
        aug.decl_idx_by_domain
            .insert(pc_decl.domain_name.clone(), idx);
        aug.decls.push(pc_decl);
    }
    Ok(aug)
}

fn validate_pc_access(
    var: &str,
    value: Option<&str>,
    is_next: bool,
    allow_pc_read: bool,
    site: &str,
    registry: &PcRegistry<'_>,
    aug: &DeclarativeSpec,
) -> Result<(), DeclError> {
    if registry.is_pc_var(var) {
        if !allow_pc_read {
            return Err(DeclError::spec(format!(
                "sequence PC `{var}` cannot be referenced at {site}"
            )));
        }
        if is_next {
            return Err(DeclError::spec(format!(
                "write/next reference to sequence PC `{var}` is forbidden at {site}"
            )));
        }
        let seq_name = var.strip_suffix(PC_SUFFIX).ok_or_else(|| {
            DeclError::spec(format!(
                "sequence PC must be referenced as `<name>.pc`, got `{var}` at {site}"
            ))
        })?;
        let valid_vals = registry.by_name.get(seq_name).ok_or_else(|| {
            DeclError::spec(format!("unknown sequence PC `{var}` at {site}"))
        })?;
        if let Some(v) = value {
            if !valid_vals.contains(v) {
                return Err(DeclError::spec(format!(
                    "invalid value `{v}` for sequence PC `{var}` at {site}"
                )));
            }
        }
        return Ok(());
    }
    if !aug.decl_idx_by_domain.contains_key(var) {
        return Err(DeclError::spec(format!(
            "unknown variable `{var}` referenced at {site}"
        )));
    }
    Ok(())
}

fn validate_int_expr(
    e: &IntExpr,
    allow_pc_read: bool,
    site: &str,
    registry: &PcRegistry<'_>,
    aug: &DeclarativeSpec,
) -> Result<(), DeclError> {
    match e {
        IntExpr::Const(_) => Ok(()),
        IntExpr::Var { name, is_next } => {
            if registry.is_pc_var(name) {
                return Err(DeclError::spec(format!(
                    "sequence PC `{name}` cannot be used as an integer at {site}"
                )));
            }
            if !aug.decl_idx_by_domain.contains_key(name) {
                return Err(DeclError::spec(format!(
                    "unknown integer variable `{name}` at {site}"
                )));
            }
            let _ = (allow_pc_read, is_next);
            Ok(())
        }
        IntExpr::SymLookup(lk) => {
            for ax in &lk.axes {
                if registry.is_pc_var(&ax.var) {
                    return Err(DeclError::spec(format!(
                        "sequence PC `{}` cannot be used as a symbolic index at {site}",
                        ax.var
                    )));
                }
                if !aug.decl_idx_by_domain.contains_key(&ax.var) {
                    return Err(DeclError::spec(format!(
                        "unknown symbolic index `{}` at {site}",
                        ax.var
                    )));
                }
            }
            for c in &lk.cells {
                if !aug.decl_idx_by_domain.contains_key(c) {
                    return Err(DeclError::spec(format!(
                        "unknown symbolic cell `{c}` at {site}"
                    )));
                }
            }
            Ok(())
        }
        IntExpr::Neg(sub) => validate_int_expr(sub, allow_pc_read, site, registry, aug),
        IntExpr::Bin { lhs, rhs, .. } => {
            validate_int_expr(lhs, allow_pc_read, site, registry, aug)?;
            validate_int_expr(rhs, allow_pc_read, site, registry, aug)
        }
    }
}

fn validate_bool_expr(
    e: &BoolExpr,
    allow_pc_read: bool,
    site: &str,
    registry: &PcRegistry<'_>,
    aug: &DeclarativeSpec,
) -> Result<(), DeclError> {
    match e {
        BoolExpr::Const(_) | BoolExpr::ActorEqSlot { .. } => Ok(()),
        BoolExpr::StateEq { .. } => {
            if !aug.decl_idx_by_domain.contains_key("state") {
                return Err(DeclError::spec(format!(
                    "undeclared `state` referenced at {site}"
                )));
            }
            Ok(())
        }
        BoolExpr::BoolRef { name, .. } => {
            if registry.is_pc_var(name) {
                return Err(DeclError::spec(format!(
                    "sequence PC `{name}` is an enum, not a boolean, at {site}"
                )));
            }
            if !aug.decl_idx_by_domain.contains_key(name) {
                return Err(DeclError::spec(format!(
                    "unknown boolean variable `{name}` at {site}"
                )));
            }
            Ok(())
        }
        BoolExpr::SymBoolRef { lookup } | BoolExpr::SymEnumEq { lookup, .. } => {
            for ax in &lookup.axes {
                if !aug.decl_idx_by_domain.contains_key(&ax.var) {
                    return Err(DeclError::spec(format!(
                        "unknown symbolic index `{}` at {site}",
                        ax.var
                    )));
                }
            }
            for c in &lookup.cells {
                if registry.is_pc_var(c) {
                    return Err(DeclError::spec(format!(
                        "sequence PC `{c}` cannot appear in symbolic lookup at {site}"
                    )));
                }
                if !aug.decl_idx_by_domain.contains_key(c) {
                    return Err(DeclError::spec(format!(
                        "unknown symbolic cell `{c}` at {site}"
                    )));
                }
            }
            Ok(())
        }
        BoolExpr::EnumEq {
            var,
            value,
            is_next,
            ..
        } => validate_pc_access(var, Some(value), *is_next, allow_pc_read, site, registry, aug),
        BoolExpr::EnumEqEnum {
            var1,
            var2,
            is_next1,
            is_next2,
            ..
        } => {
            validate_pc_access(var1, None, *is_next1, allow_pc_read, site, registry, aug)?;
            validate_pc_access(var2, None, *is_next2, allow_pc_read, site, registry, aug)
        }
        BoolExpr::SymEnumEqOp { lhs, rhs, .. } => {
            for op in [lhs, rhs] {
                match op {
                    EnumOperand::Var { name, is_next } => {
                        validate_pc_access(
                            name,
                            None,
                            *is_next,
                            allow_pc_read,
                            site,
                            registry,
                            aug,
                        )?;
                    }
                    EnumOperand::Sym(lk) => {
                        for ax in &lk.axes {
                            if !aug.decl_idx_by_domain.contains_key(&ax.var) {
                                return Err(DeclError::spec(format!(
                                    "unknown symbolic index `{}` at {site}",
                                    ax.var
                                )));
                            }
                        }
                        for c in &lk.cells {
                            if registry.is_pc_var(c) {
                                return Err(DeclError::spec(format!(
                                    "sequence PC `{c}` cannot appear in symbolic lookup at {site}"
                                )));
                            }
                            if !aug.decl_idx_by_domain.contains_key(c) {
                                return Err(DeclError::spec(format!(
                                    "unknown symbolic cell `{c}` at {site}"
                                )));
                            }
                        }
                    }
                }
            }
            Ok(())
        }
        BoolExpr::RecEqUser { slot, .. } | BoolExpr::RecHasRole { slot, .. } => {
            if !aug.decl_idx_by_domain.contains_key(slot) {
                return Err(DeclError::spec(format!(
                    "unknown record slot `{slot}` at {site}"
                )));
            }
            Ok(())
        }
        BoolExpr::RecEqRec { slot1, slot2, .. } => {
            for slot in [slot1, slot2] {
                if !aug.decl_idx_by_domain.contains_key(slot) {
                    return Err(DeclError::spec(format!(
                        "unknown record slot `{slot}` at {site}"
                    )));
                }
            }
            Ok(())
        }
        BoolExpr::IntCmp { lhs, rhs, .. } => {
            validate_int_expr(lhs, allow_pc_read, site, registry, aug)?;
            validate_int_expr(rhs, allow_pc_read, site, registry, aug)
        }
        BoolExpr::Unchanged(names) => {
            for name in names {
                if registry.is_pc_var(name) {
                    return Err(DeclError::spec(format!(
                        "sequence PC `{name}` cannot appear in unchanged(...) at {site}"
                    )));
                }
                if !aug.decl_idx_by_domain.contains_key(name) {
                    return Err(DeclError::spec(format!(
                        "unknown variable `{name}` in unchanged(...) at {site}"
                    )));
                }
            }
            Ok(())
        }
        BoolExpr::Not(sub) => validate_bool_expr(sub, allow_pc_read, site, registry, aug),
        BoolExpr::And(items) | BoolExpr::Or(items) => {
            for item in items {
                validate_bool_expr(item, allow_pc_read, site, registry, aug)?;
            }
            Ok(())
        }
        BoolExpr::Imp(lhs, rhs) | BoolExpr::Iff(lhs, rhs) => {
            validate_bool_expr(lhs, allow_pc_read, site, registry, aug)?;
            validate_bool_expr(rhs, allow_pc_read, site, registry, aug)
        }
    }
}

fn validate_modified_list(
    modified: &[String],
    sym_writes: &[SymWriteTarget],
    site: &str,
    registry: &PcRegistry<'_>,
    base_spec: &DeclarativeSpec,
    check_conflicts: bool,
) -> Result<(), DeclError> {
    let known_xry: HashSet<&str> = base_spec.decls.iter().map(|d| d.xry_name.as_str()).collect();
    let sym_cells: HashSet<&str> = sym_writes
        .iter()
        .flat_map(|sw| sw.cells.iter().map(String::as_str))
        .collect();
    let mut seen: HashSet<&str> = HashSet::with_capacity(modified.len());
    for mod_var in modified {
        if registry.is_pc_modified_var(mod_var) {
            return Err(DeclError::spec(format!(
                "direct modification of sequence PC `{mod_var}` is forbidden at {site}"
            )));
        }
        if check_conflicts {
            if !seen.insert(mod_var.as_str()) {
                return Err(DeclError::spec(format!(
                    "duplicate modified variable `{mod_var}` at {site}"
                )));
            }
            if !known_xry.contains(mod_var.as_str()) {
                return Err(DeclError::spec(format!(
                    "unknown modified variable `{mod_var}` at {site}"
                )));
            }
            if sym_cells.contains(mod_var.as_str()) {
                return Err(DeclError::spec(format!(
                    "variable `{mod_var}` cannot be both concretely and symbolically written at {site}"
                )));
            }
        }
    }
    Ok(())
}

fn append_action_frames_and_havocs(
    aug: &DeclarativeSpec,
    modified: &[String],
    sym_writes: &[SymWriteTarget],
    mut ef: String,
) -> Result<String, DeclError> {
    if !sym_writes.is_empty() {
        let lowerer = DefaultPathASymWriteLowerer;
        for frame in lowerer.lower_action_sym_frames(aug, sym_writes) {
            ef = if ef == "true" {
                frame
            } else {
                format!("({ef} and {frame})")
            };
        }
    }
    let mod_set: HashSet<&str> = modified.iter().map(String::as_str).collect();
    let unframed_container: Vec<&str> = aug
        .decls
        .iter()
        .filter(|d| {
            d.is_container_internal
                && !mod_set.contains(d.xry_name.as_str())
                && contains_next_var_ref(&ef, &d.xry_name)
        })
        .map(|d| d.xry_name.as_str())
        .collect();
    if !unframed_container.is_empty() {
        ef = format!("({ef} and unchanged({}))", unframed_container.join(", "));
    }
    let mut havoc_tauts: Vec<String> = Vec::new();
    for d in &aug.decls {
        if d.is_container_internal || !mod_set.contains(d.xry_name.as_str()) {
            continue;
        }
        if contains_next_var_ref(&ef, &d.xry_name) || contains_unchanged_var_ref(&ef, &d.xry_name) {
            continue;
        }
        match d.kind {
            VarKind::Flag | VarKind::Var => {
                havoc_tauts.push(format!("(next.{} or not next.{})", d.xry_name, d.xry_name));
            }
            VarKind::Counter | VarKind::Int => {
                let VarValues::Ints(ref vals) = d.values else {
                    return Err(DeclError::spec(format!(
                        "integer declaration `{}` missing values",
                        d.xry_name
                    )));
                };
                let lo = vals.first().ok_or_else(|| {
                    DeclError::spec(format!(
                        "integer declaration `{}` has empty domain",
                        d.xry_name
                    ))
                })?;
                havoc_tauts.push(format!(
                    "(next.{} == {lo} or next.{} != {lo})",
                    d.xry_name, d.xry_name
                ));
            }
            VarKind::State | VarKind::Enum | VarKind::Record => {
                let VarValues::Strings(ref xvals) = d.xry_values else {
                    return Err(DeclError::spec(format!(
                        "enum declaration `{}` missing values",
                        d.xry_name
                    )));
                };
                let xv0 = xvals.first().ok_or_else(|| {
                    DeclError::spec(format!(
                        "enum declaration `{}` has empty domain",
                        d.xry_name
                    ))
                })?;
                havoc_tauts.push(format!(
                    "(next.{}=={xv0} or next.{}!={xv0})",
                    d.xry_name, d.xry_name
                ));
            }
        }
    }
    if !havoc_tauts.is_empty() {
        let taut_str = havoc_tauts.join(" and ");
        ef = if ef == "true" {
            taut_str
        } else {
            format!("({ef} and {taut_str})")
        };
    }
    Ok(ef)
}

fn emit_step_action_line(
    aug: &DeclarativeSpec,
    base_spec: &DeclarativeSpec,
    registry: &PcRegistry<'_>,
    seq: &SequenceDef,
    idx: usize,
    step: &SequenceStepDef,
) -> Result<String, DeclError> {
    let g_site = format!("sequence `{}` step `{}` guard", seq.name, step.label);
    let e_site = format!("sequence `{}` step `{}` effect", seq.name, step.label);
    validate_bool_expr(&step.guard, true, &g_site, registry, aug)?;
    validate_bool_expr(&step.effect, true, &e_site, registry, aug)?;
    validate_modified_list(&step.modified, &step.sym_writes, &e_site, registry, base_spec, true)?;

    let pre_val = seq.step_pre_pc_value(idx).ok_or_else(|| {
        DeclError::spec(format!(
            "missing pre-PC value for sequence `{}` step `{}`",
            seq.name, step.label
        ))
    })?;
    let post_val = seq.step_post_pc_value(idx).ok_or_else(|| {
        DeclError::spec(format!(
            "missing post-PC value for sequence `{}` step `{}`",
            seq.name, step.label
        ))
    })?;

    let pre_pc_expr = BoolExpr::EnumEq {
        var: seq.pc_domain_name(),
        value: pre_val,
        positive: true,
        is_next: false,
    };
    let post_pc_expr = BoolExpr::EnumEq {
        var: seq.pc_domain_name(),
        value: post_val,
        positive: true,
        is_next: true,
    };

    let pre_xry = expr_to_xry(&pre_pc_expr, aug);
    let guard_xry = if step.guard == BoolExpr::Const(true) {
        pre_xry
    } else {
        format!("({pre_xry} and {})", expr_to_xry(&step.guard, aug))
    };

    let post_xry = expr_to_xry(&post_pc_expr, aug);
    let body_xry = expr_to_xry(&step.effect, aug);
    let raw_effect = if body_xry == "true" {
        post_xry
    } else {
        format!("({post_xry} and {body_xry})")
    };
    let effect_xry = append_action_frames_and_havocs(aug, &step.modified, &step.sym_writes, raw_effect)?;
    Ok(format!(
        "action {}: {guard_xry} => {effect_xry}",
        seq.step_action_xry_name(&step.label)
    ))
}

fn decl_xry_line_checked(d: &VarDecl) -> Result<String, DeclError> {
    match d.kind {
        VarKind::Counter | VarKind::Int => {
            let VarValues::Ints(ref vals) = d.values else {
                return Err(DeclError::spec(format!(
                    "integer declaration `{}` missing int domain",
                    d.xry_name
                )));
            };
            if vals.is_empty() {
                return Err(DeclError::spec(format!(
                    "integer declaration `{}` has empty domain",
                    d.xry_name
                )));
            }
        }
        VarKind::State | VarKind::Enum | VarKind::Record => {
            let VarValues::Strings(ref xvals) = d.xry_values else {
                return Err(DeclError::spec(format!(
                    "enum declaration `{}` missing enum values",
                    d.xry_name
                )));
            };
            if xvals.is_empty() {
                return Err(DeclError::spec(format!(
                    "enum declaration `{}` has empty domain",
                    d.xry_name
                )));
            }
        }
        VarKind::Flag | VarKind::Var => {}
    }
    Ok(decl_xry_line(d))
}

impl PathASequenceLowerer for DefaultPathASequenceLowerer {
    fn lower_sequence_pc_decl(&self, seq: &SequenceDef) -> Result<String, DeclError> {
        validate_single_sequence(seq)?;
        Ok(format!(
            "enum {} = {}",
            seq.pc_xry_name(),
            seq.pc_xry_values().join(" | ")
        ))
    }

    fn lower_sequence_init(&self, seq: &SequenceDef) -> Result<String, DeclError> {
        validate_single_sequence(seq)?;
        let init_val = seq.initial_pc_xry_value().ok_or_else(|| {
            DeclError::spec(format!("sequence `{}` has no initial step", seq.name))
        })?;
        Ok(format!("init {}=={init_val}", seq.pc_xry_name()))
    }

    fn lower_sequence_actions(
        &self,
        spec: &DeclarativeSpec,
        seq: &SequenceDef,
    ) -> Result<Vec<String>, DeclError> {
        let single = std::slice::from_ref(seq);
        let registry = PcRegistry::build(single)?;
        let aug = build_augmented_spec(spec, single, &registry)?;
        let mut out = Vec::with_capacity(seq.steps.len());
        for (idx, step) in seq.steps.iter().enumerate() {
            out.push(emit_step_action_line(
                &aug, spec, &registry, seq, idx, step,
            )?);
        }
        Ok(out)
    }

    fn emit_xry_with_sequences(
        &self,
        spec: &DeclarativeSpec,
        sequences: &[SequenceDef],
    ) -> Result<String, DeclError> {
        let registry = PcRegistry::build(sequences)?;
        let aug = build_augmented_spec(spec, sequences, &registry)?;

        for e in &spec.inits {
            validate_bool_expr(e, true, "init", &registry, &aug)?;
        }
        for e in &spec.assumes {
            validate_bool_expr(e, true, "assume", &registry, &aug)?;
        }
        for e in &spec.raw_trans {
            validate_bool_expr(e, true, "raw_trans", &registry, &aug)?;
        }
        for act in &spec.actions {
            let g_site = format!("action `{}` guard", act.label);
            let e_site = format!("action `{}` effect", act.label);
            validate_bool_expr(&act.guard, true, &g_site, &registry, &aug)?;
            validate_bool_expr(&act.effect, false, &e_site, &registry, &aug)?;
            validate_modified_list(&act.modified, &act.sym_writes, &e_site, &registry, spec, false)?;
        }
        for e in &spec.forbids {
            validate_bool_expr(e, true, "forbid", &registry, &aug)?;
        }
        for e in &spec.eventuallies {
            validate_bool_expr(e, true, "eventually", &registry, &aug)?;
        }
        for (tr, gl) in &spec.always_eventuallies {
            validate_bool_expr(tr, true, "always_eventually trigger", &registry, &aug)?;
            validate_bool_expr(gl, true, "always_eventually goal", &registry, &aug)?;
        }
        for f in &spec.fairs {
            if let FairItem::Expr(e) = f {
                validate_bool_expr(e, true, "fair", &registry, &aug)?;
            }
        }
        for wf in &spec.weak_fairs {
            if let FairImpItem::Imp(en, tk) = wf {
                validate_bool_expr(en, true, "weak_fair enable", &registry, &aug)?;
                validate_bool_expr(tk, true, "weak_fair taken", &registry, &aug)?;
            }
        }
        for sf in &spec.strong_fairs {
            if let FairImpItem::Imp(en, tk) = sf {
                validate_bool_expr(en, true, "strong_fair enable", &registry, &aug)?;
                validate_bool_expr(tk, true, "strong_fair taken", &registry, &aug)?;
            }
        }

        let mut lines: Vec<String> = vec![
            format!("mode {}", spec.mode),
            format!("steps {}", spec.steps),
        ];
        for d in &aug.decls {
            lines.push(decl_xry_line_checked(d)?);
        }

        for e in &spec.inits {
            lines.push(format!("init {}", expr_to_xry(e, &aug)));
        }
        for seq in sequences {
            lines.push(self.lower_sequence_init(seq)?);
        }
        for e in &spec.assumes {
            lines.push(format!("rule {}", expr_to_xry(e, &aug)));
        }
        for e in &spec.raw_trans {
            lines.push(format!("trans {}", expr_to_xry(e, &aug)));
        }

        if spec.actions.is_empty() && sequences.is_empty() {
            if spec.raw_trans.is_empty() {
                lines.push("trans false".to_string());
            }
        } else {
            for act in &spec.actions {
                let g = expr_to_xry(&act.guard, &aug);
                let ef = append_action_frames_and_havocs(
                    &aug,
                    &act.modified,
                    &act.sym_writes,
                    expr_to_xry(&act.effect, &aug),
                )?;
                lines.push(format!("action {}: {g} => {ef}", act.xry_name));
            }
            for seq in sequences {
                for (idx, step) in seq.steps.iter().enumerate() {
                    lines.push(emit_step_action_line(
                        &aug, spec, &registry, seq, idx, step,
                    )?);
                }
            }
        }

        for e in &spec.forbids {
            lines.push(format!("forbid {}", expr_to_xry(e, &aug)));
        }
        for e in &spec.eventuallies {
            lines.push(format!("eventually {}", expr_to_xry(e, &aug)));
        }
        for (tr, gl) in &spec.always_eventuallies {
            lines.push(format!(
                "always_eventually {} -> {}",
                expr_to_xry(tr, &aug),
                expr_to_xry(gl, &aug)
            ));
        }
        for f in &spec.fairs {
            match f {
                FairItem::Action(name) => lines.push(format!("fair {name}")),
                FairItem::Expr(e) => lines.push(format!("fair {}", expr_to_xry(e, &aug))),
            }
        }
        for wf in &spec.weak_fairs {
            match wf {
                FairImpItem::Action(name) => lines.push(format!("weak_fair {name}")),
                FairImpItem::Imp(en, tk) => lines.push(format!(
                    "weak_fair {} -> {}",
                    expr_to_xry(en, &aug),
                    expr_to_xry(tk, &aug)
                )),
            }
        }
        for sf in &spec.strong_fairs {
            match sf {
                FairImpItem::Action(name) => lines.push(format!("strong_fair {name}")),
                FairImpItem::Imp(en, tk) => lines.push(format!(
                    "strong_fair {} -> {}",
                    expr_to_xry(en, &aug),
                    expr_to_xry(tk, &aug)
                )),
            }
        }

        let mut out = lines.join("\n");
        out.push('\n');
        Ok(out)
    }
}
