//! Disposable BoDD Phase B implementation of [`PathBSequenceLowerer`] (Issue #422).
//!
//! Physically isolated from Path A (`xiryu-decl-xry`): depends ONLY on `xiryu-decl-ir`.

use std::collections::{HashMap, HashSet};

use xiryu_decl_ir::sequence_spec::{SequenceDef, SequenceStepDef};
use xiryu_decl_ir::{
    BoolExpr, DeclError, DeclarativeSpec, EnumOperand, FairImpItem, FairItem, IntExpr,
    SymWriteTarget, VarDecl, VarKind, VarValues,
};

use crate::sequence_spec::PathBSequenceLowerer;
use crate::sym_write_impl::DefaultPathBSymWriteLowerer;
use crate::sym_write_spec::PathBSymWriteLowerer;
use crate::{
    expr_to_b, sem_and, sem_not, sem_or, unchanged_decl_b, SemExpr, SemObject, SemTransition,
    SemVal, SemVar,
};

pub struct DefaultPathBSequenceLowerer;

const PC_SUFFIX: &str = ".pc";

fn valid_identifier(name: &str) -> bool {
    let mut it = name.chars();
    match it.next() {
        Some(first) if first.is_ascii_alphabetic() || first == '_' => {
            it.all(|ch| ch.is_ascii_alphanumeric() || ch == '_')
        }
        _ => false,
    }
}

struct SequencePcIndex<'a> {
    enum_values: HashMap<&'a str, HashSet<String>>,
    domains: HashSet<String>,
    xry_vars: HashSet<String>,
}

impl<'a> SequencePcIndex<'a> {
    fn from_sequences(sequences: &'a [SequenceDef]) -> Result<Self, DeclError> {
        let mut enum_values: HashMap<&'a str, HashSet<String>> =
            HashMap::with_capacity(sequences.len());
        let mut domains: HashSet<String> = HashSet::with_capacity(sequences.len());
        let mut xry_vars: HashSet<String> = HashSet::with_capacity(sequences.len());
        let mut step_actions: HashSet<String> = HashSet::new();

        for seq in sequences {
            check_sequence_shape(seq)?;
            if enum_values.contains_key(seq.name.as_str()) {
                return Err(DeclError::spec(format!(
                    "duplicate sequence `{}`",
                    seq.name
                )));
            }
            for step in &seq.steps {
                let xname = seq.step_action_xry_name(&step.label);
                if !step_actions.insert(xname.clone()) {
                    return Err(DeclError::spec(format!(
                        "duplicate step action `{xname}`"
                    )));
                }
            }
            enum_values.insert(
                seq.name.as_str(),
                seq.pc_enum_values().into_iter().collect(),
            );
            domains.insert(seq.pc_domain_name());
            xry_vars.insert(seq.pc_xry_name());
        }

        Ok(Self {
            enum_values,
            domains,
            xry_vars,
        })
    }

    fn mentions_pc(&self, name: &str) -> bool {
        name.ends_with(PC_SUFFIX) || self.domains.contains(name)
    }

    fn mentions_pc_modified(&self, name: &str) -> bool {
        self.mentions_pc(name) || self.xry_vars.contains(name)
    }
}

fn check_sequence_shape(seq: &SequenceDef) -> Result<(), DeclError> {
    if !valid_identifier(&seq.name) {
        return Err(DeclError::spec(format!(
            "invalid sequence name `{}`",
            seq.name
        )));
    }
    if seq.steps.is_empty() {
        return Err(DeclError::spec(format!(
            "sequence `{}` has no steps",
            seq.name
        )));
    }
    let mut labels: HashSet<&str> = HashSet::with_capacity(seq.steps.len());
    for step in &seq.steps {
        if !valid_identifier(&step.label) {
            return Err(DeclError::spec(format!(
                "invalid step label `{}` in sequence `{}`",
                step.label, seq.name
            )));
        }
        if !labels.insert(step.label.as_str()) {
            return Err(DeclError::spec(format!(
                "duplicate step label `{}` in sequence `{}`",
                step.label, seq.name
            )));
        }
    }
    Ok(())
}

fn materialize_pc_decls(
    base_spec: &DeclarativeSpec,
    sequences: &[SequenceDef],
    pc_index: &SequencePcIndex<'_>,
) -> Result<DeclarativeSpec, DeclError> {
    for decl in &base_spec.decls {
        if pc_index.domains.contains(&decl.domain_name) {
            return Err(DeclError::spec(format!(
                "declaration `{}` collides with sequence PC domain",
                decl.domain_name
            )));
        }
        if pc_index.xry_vars.contains(&decl.xry_name) {
            return Err(DeclError::spec(format!(
                "declaration `{}` collides with sequence PC xry name",
                decl.xry_name
            )));
        }
    }
    let base_actions: HashSet<&str> = base_spec
        .actions
        .iter()
        .map(|a| a.xry_name.as_str())
        .collect();
    for seq in sequences {
        for step in &seq.steps {
            let act_xry = seq.step_action_xry_name(&step.label);
            if base_actions.contains(act_xry.as_str()) {
                return Err(DeclError::spec(format!(
                    "step action `{act_xry}` collides with base action"
                )));
            }
        }
    }

    let mut extended = base_spec.clone();
    for seq in sequences {
        let decl = seq.pc_var_decl();
        let pos = extended.decls.len();
        extended
            .decl_idx_by_domain
            .insert(decl.domain_name.clone(), pos);
        extended.decls.push(decl);
    }
    Ok(extended)
}

fn check_pc_operand(
    name: &str,
    expected_val: Option<&str>,
    is_next: bool,
    permit_pc_read: bool,
    context: &str,
    pc_index: &SequencePcIndex<'_>,
    extended: &DeclarativeSpec,
) -> Result<(), DeclError> {
    if pc_index.mentions_pc(name) {
        if !permit_pc_read {
            return Err(DeclError::spec(format!(
                "sequence PC `{name}` is disallowed in {context}"
            )));
        }
        if is_next {
            return Err(DeclError::spec(format!(
                "next-state write to sequence PC `{name}` is forbidden in {context}"
            )));
        }
        let seq_name = name.strip_suffix(PC_SUFFIX).ok_or_else(|| {
            DeclError::spec(format!(
                "sequence PC `{name}` must use `<name>.pc` syntax in {context}"
            ))
        })?;
        let allowed = pc_index.enum_values.get(seq_name).ok_or_else(|| {
            DeclError::spec(format!("unknown sequence PC `{name}` in {context}"))
        })?;
        if let Some(v) = expected_val {
            if !allowed.contains(v) {
                return Err(DeclError::spec(format!(
                    "unknown value `{v}` for sequence PC `{name}` in {context}"
                )));
            }
        }
        return Ok(());
    }
    if !extended.decl_idx_by_domain.contains_key(name) {
        return Err(DeclError::spec(format!(
            "undeclared variable `{name}` in {context}"
        )));
    }
    Ok(())
}

fn check_int_refs(
    expr: &IntExpr,
    context: &str,
    pc_index: &SequencePcIndex<'_>,
    extended: &DeclarativeSpec,
) -> Result<(), DeclError> {
    match expr {
        IntExpr::Const(_) => Ok(()),
        IntExpr::Var { name, .. } => {
            if pc_index.mentions_pc(name) {
                return Err(DeclError::spec(format!(
                    "sequence PC `{name}` cannot be used as integer in {context}"
                )));
            }
            let Some(&idx) = extended.decl_idx_by_domain.get(name) else {
                return Err(DeclError::spec(format!(
                    "undeclared integer variable `{name}` in {context}"
                )));
            };
            if !matches!(
                extended.decls[idx].kind,
                VarKind::Int | VarKind::Counter
            ) {
                return Err(DeclError::spec(format!(
                    "variable `{name}` is not an integer in {context}"
                )));
            }
            Ok(())
        }
        IntExpr::SymLookup(lk) => {
            for ax in &lk.axes {
                if !extended.decl_idx_by_domain.contains_key(&ax.var) {
                    return Err(DeclError::spec(format!(
                        "undeclared index `{}` in {context}",
                        ax.var
                    )));
                }
            }
            for cell in &lk.cells {
                if pc_index.mentions_pc(cell) {
                    return Err(DeclError::spec(format!(
                        "sequence PC `{cell}` cannot be used as integer cell in {context}"
                    )));
                }
                let Some(&idx) = extended.decl_idx_by_domain.get(cell) else {
                    return Err(DeclError::spec(format!(
                        "undeclared cell `{cell}` in {context}"
                    )));
                };
                if !matches!(
                    extended.decls[idx].kind,
                    VarKind::Int | VarKind::Counter
                ) {
                    return Err(DeclError::spec(format!(
                        "cell `{cell}` is not an integer in {context}"
                    )));
                }
            }
            Ok(())
        }
        IntExpr::Neg(sub) => check_int_refs(sub, context, pc_index, extended),
        IntExpr::Bin { lhs, rhs, .. } => {
            check_int_refs(lhs, context, pc_index, extended)?;
            check_int_refs(rhs, context, pc_index, extended)
        }
    }
}

fn check_bool_refs(
    expr: &BoolExpr,
    permit_pc_read: bool,
    context: &str,
    pc_index: &SequencePcIndex<'_>,
    extended: &DeclarativeSpec,
) -> Result<(), DeclError> {
    match expr {
        BoolExpr::Const(_) | BoolExpr::ActorEqSlot { .. } => Ok(()),
        BoolExpr::StateEq { .. } => {
            if !extended.decl_idx_by_domain.contains_key("state") {
                return Err(DeclError::spec(format!(
                    "undeclared `state` in {context}"
                )));
            }
            Ok(())
        }
        BoolExpr::BoolRef { name, .. } => {
            if pc_index.mentions_pc(name) {
                return Err(DeclError::spec(format!(
                    "sequence PC `{name}` is not a boolean in {context}"
                )));
            }
            if !extended.decl_idx_by_domain.contains_key(name) {
                return Err(DeclError::spec(format!(
                    "undeclared variable `{name}` in {context}"
                )));
            }
            Ok(())
        }
        BoolExpr::SymBoolRef { lookup } | BoolExpr::SymEnumEq { lookup, .. } => {
            for ax in &lookup.axes {
                if !extended.decl_idx_by_domain.contains_key(&ax.var) {
                    return Err(DeclError::spec(format!(
                        "undeclared index `{}` in {context}",
                        ax.var
                    )));
                }
            }
            for cell in &lookup.cells {
                if pc_index.mentions_pc(cell) {
                    return Err(DeclError::spec(format!(
                        "sequence PC `{cell}` disallowed in symbolic lookup in {context}"
                    )));
                }
                if !extended.decl_idx_by_domain.contains_key(cell) {
                    return Err(DeclError::spec(format!(
                        "undeclared cell `{cell}` in {context}"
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
        } => check_pc_operand(
            var,
            Some(value),
            *is_next,
            permit_pc_read,
            context,
            pc_index,
            extended,
        ),
        BoolExpr::EnumEqEnum {
            var1,
            var2,
            is_next1,
            is_next2,
            ..
        } => {
            check_pc_operand(
                var1,
                None,
                *is_next1,
                permit_pc_read,
                context,
                pc_index,
                extended,
            )?;
            check_pc_operand(
                var2,
                None,
                *is_next2,
                permit_pc_read,
                context,
                pc_index,
                extended,
            )
        }
        BoolExpr::SymEnumEqOp { lhs, rhs, .. } => {
            for op in [lhs, rhs] {
                match op {
                    EnumOperand::Var { name, is_next } => {
                        check_pc_operand(
                            name,
                            None,
                            *is_next,
                            permit_pc_read,
                            context,
                            pc_index,
                            extended,
                        )?;
                    }
                    EnumOperand::Sym(lk) => {
                        for ax in &lk.axes {
                            if !extended.decl_idx_by_domain.contains_key(&ax.var) {
                                return Err(DeclError::spec(format!(
                                    "undeclared index `{}` in {context}",
                                    ax.var
                                )));
                            }
                        }
                        for cell in &lk.cells {
                            if pc_index.mentions_pc(cell) {
                                return Err(DeclError::spec(format!(
                                    "sequence PC `{cell}` disallowed in symbolic lookup in {context}"
                                )));
                            }
                            if !extended.decl_idx_by_domain.contains_key(cell) {
                                return Err(DeclError::spec(format!(
                                    "undeclared cell `{cell}` in {context}"
                                )));
                            }
                        }
                    }
                }
            }
            Ok(())
        }
        BoolExpr::RecEqUser { slot, .. } | BoolExpr::RecHasRole { slot, .. } => {
            if !extended.decl_idx_by_domain.contains_key(slot) {
                return Err(DeclError::spec(format!(
                    "undeclared slot `{slot}` in {context}"
                )));
            }
            Ok(())
        }
        BoolExpr::RecEqRec { slot1, slot2, .. } => {
            for slot in [slot1, slot2] {
                if !extended.decl_idx_by_domain.contains_key(slot) {
                    return Err(DeclError::spec(format!(
                        "undeclared slot `{slot}` in {context}"
                    )));
                }
            }
            Ok(())
        }
        BoolExpr::IntCmp { lhs, rhs, .. } => {
            check_int_refs(lhs, context, pc_index, extended)?;
            check_int_refs(rhs, context, pc_index, extended)
        }
        BoolExpr::Unchanged(names) => {
            for name in names {
                if pc_index.mentions_pc(name) {
                    return Err(DeclError::spec(format!(
                        "sequence PC `{name}` cannot appear in unchanged(...) in {context}"
                    )));
                }
                if !extended.decl_idx_by_domain.contains_key(name) {
                    return Err(DeclError::spec(format!(
                        "undeclared variable `{name}` in unchanged(...) in {context}"
                    )));
                }
            }
            Ok(())
        }
        BoolExpr::Not(sub) => check_bool_refs(sub, permit_pc_read, context, pc_index, extended),
        BoolExpr::And(items) | BoolExpr::Or(items) => {
            for item in items {
                check_bool_refs(item, permit_pc_read, context, pc_index, extended)?;
            }
            Ok(())
        }
        BoolExpr::Imp(lhs, rhs) | BoolExpr::Iff(lhs, rhs) => {
            check_bool_refs(lhs, permit_pc_read, context, pc_index, extended)?;
            check_bool_refs(rhs, permit_pc_read, context, pc_index, extended)
        }
    }
}

fn check_modified_vars(
    modified: &[String],
    sym_writes: &[SymWriteTarget],
    context: &str,
    pc_index: &SequencePcIndex<'_>,
    base_spec: &DeclarativeSpec,
    strict_step: bool,
) -> Result<(), DeclError> {
    let base_xry: HashSet<&str> = base_spec.decls.iter().map(|d| d.xry_name.as_str()).collect();
    let sym_cells: HashSet<&str> = sym_writes
        .iter()
        .flat_map(|sw| sw.cells.iter().map(String::as_str))
        .collect();
    let mut seen: HashSet<&str> = HashSet::with_capacity(modified.len());
    for name in modified {
        if pc_index.mentions_pc_modified(name) {
            return Err(DeclError::spec(format!(
                "direct modification of sequence PC `{name}` forbidden in {context}"
            )));
        }
        if strict_step {
            if !seen.insert(name.as_str()) {
                return Err(DeclError::spec(format!(
                    "duplicate modified variable `{name}` in {context}"
                )));
            }
            if !base_xry.contains(name.as_str()) {
                return Err(DeclError::spec(format!(
                    "undeclared modified variable `{name}` in {context}"
                )));
            }
            if sym_cells.contains(name.as_str()) {
                return Err(DeclError::spec(format!(
                    "variable `{name}` overlaps concrete and symbolic writes in {context}"
                )));
            }
        }
    }
    Ok(())
}

fn decl_to_sem_var(d: &VarDecl) -> Result<SemVar, DeclError> {
    let label = d
        .display_name
        .clone()
        .unwrap_or_else(|| d.domain_name.clone());
    match d.kind {
        VarKind::Flag | VarKind::Var => Ok(SemVar {
            name: d.xry_name.clone(),
            kind: "bool".to_string(),
            values: Vec::new(),
            label,
            value_labels: Vec::new(),
        }),
        VarKind::Counter | VarKind::Int => {
            let VarValues::Ints(ref ivals) = d.values else {
                return Err(DeclError::spec(format!(
                    "integer declaration `{}` missing int values",
                    d.xry_name
                )));
            };
            Ok(SemVar {
                name: d.xry_name.clone(),
                kind: "int".to_string(),
                values: ivals.iter().map(|&n| SemVal::Int(n)).collect(),
                label,
                value_labels: Vec::new(),
            })
        }
        VarKind::State | VarKind::Enum | VarKind::Record => {
            let VarValues::Strings(ref xvals) = d.xry_values else {
                return Err(DeclError::spec(format!(
                    "enum declaration `{}` missing xry_values",
                    d.xry_name
                )));
            };
            let VarValues::Strings(ref labels) = d.values else {
                return Err(DeclError::spec(format!(
                    "enum declaration `{}` missing labels",
                    d.xry_name
                )));
            };
            Ok(SemVar {
                name: d.xry_name.clone(),
                kind: "enum".to_string(),
                values: xvals.iter().cloned().map(SemVal::Str).collect(),
                label,
                value_labels: labels.clone(),
            })
        }
    }
}

fn build_step_transition(
    base_spec: &DeclarativeSpec,
    extended: &DeclarativeSpec,
    pc_index: &SequencePcIndex<'_>,
    trans_b: &SemExpr,
    seq: &SequenceDef,
    idx: usize,
    step: &SequenceStepDef,
) -> Result<(SemTransition, SemExpr), DeclError> {
    let g_ctx = format!("sequence `{}` step `{}` guard", seq.name, step.label);
    let e_ctx = format!("sequence `{}` step `{}` effect", seq.name, step.label);
    check_bool_refs(&step.guard, true, &g_ctx, pc_index, extended)?;
    check_bool_refs(&step.effect, true, &e_ctx, pc_index, extended)?;
    check_modified_vars(&step.modified, &step.sym_writes, &e_ctx, pc_index, base_spec, true)?;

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
    let pc_xry = seq.pc_xry_name();
    let pre_atom = SemExpr::Cur(pc_xry.clone(), SemVal::Str(format!("ev_{pre_val}")));
    let post_atom = SemExpr::Next(pc_xry.clone(), SemVal::Str(format!("ev_{post_val}")));
    let step_guard_b = expr_to_b(&step.guard, extended)?;
    let full_guard_b = sem_and(vec![pre_atom.clone(), step_guard_b.clone()]);

    let mod_set: HashSet<&str> = step.modified.iter().map(String::as_str).collect();
    let mut conjuncts: Vec<SemExpr> =
        Vec::with_capacity(5 + extended.decls.len() + step.sym_writes.len());
    conjuncts.push(trans_b.clone());
    conjuncts.push(pre_atom);
    conjuncts.push(step_guard_b);
    conjuncts.push(post_atom);
    conjuncts.push(expr_to_b(&step.effect, extended)?);
    if !step.sym_writes.is_empty() {
        let sym_lowerer = DefaultPathBSymWriteLowerer;
        conjuncts.extend(sym_lowerer.lower_action_sym_frames(extended, &step.sym_writes)?);
    }
    for decl in &extended.decls {
        if decl.xry_name == pc_xry {
            continue;
        }
        if !mod_set.contains(decl.xry_name.as_str()) {
            conjuncts.push(unchanged_decl_b(decl));
        }
    }

    let tr = SemTransition {
        name: seq.step_action_xry_name(&step.label),
        label: seq.step_action_label(&step.label),
        rel: sem_and(conjuncts),
    };
    Ok((tr, full_guard_b))
}

impl PathBSequenceLowerer for DefaultPathBSequenceLowerer {
    fn lower_sequence_pc_var(&self, seq: &SequenceDef) -> Result<SemVar, DeclError> {
        check_sequence_shape(seq)?;
        Ok(SemVar {
            name: seq.pc_xry_name(),
            kind: "enum".to_string(),
            values: seq.pc_xry_values().into_iter().map(SemVal::Str).collect(),
            label: seq.pc_display_name(),
            value_labels: seq.pc_enum_values(),
        })
    }

    fn lower_sequence_init(&self, seq: &SequenceDef) -> Result<SemExpr, DeclError> {
        check_sequence_shape(seq)?;
        let init_xry = seq.initial_pc_xry_value().ok_or_else(|| {
            DeclError::spec(format!("sequence `{}` has no initial step", seq.name))
        })?;
        Ok(SemExpr::Cur(seq.pc_xry_name(), SemVal::Str(init_xry)))
    }

    fn lower_sequence_transitions(
        &self,
        spec: &DeclarativeSpec,
        seq: &SequenceDef,
        all_sequences: &[SequenceDef],
    ) -> Result<Vec<SemTransition>, DeclError> {
        check_sequence_shape(seq)?;
        let combined: Vec<SequenceDef> = if all_sequences.iter().any(|s| s.name == seq.name) {
            all_sequences.to_vec()
        } else {
            let mut tmp = Vec::with_capacity(all_sequences.len() + 1);
            tmp.extend_from_slice(all_sequences);
            tmp.push(seq.clone());
            tmp
        };
        let pc_index = SequencePcIndex::from_sequences(&combined)?;
        let extended = materialize_pc_decls(spec, &combined, &pc_index)?;

        let mut trans_conjuncts = Vec::with_capacity(spec.raw_trans.len());
        for expr in &spec.raw_trans {
            check_bool_refs(expr, true, "raw_trans", &pc_index, &extended)?;
            trans_conjuncts.push(expr_to_b(expr, &extended)?);
        }
        let trans_b = sem_and(trans_conjuncts);

        let mut out = Vec::with_capacity(seq.steps.len());
        for (idx, step) in seq.steps.iter().enumerate() {
            let (tr, _) =
                build_step_transition(spec, &extended, &pc_index, &trans_b, seq, idx, step)?;
            out.push(tr);
        }
        Ok(out)
    }

    fn build_semantics_with_sequences(
        &self,
        spec: &DeclarativeSpec,
        sequences: &[SequenceDef],
    ) -> Result<SemObject, DeclError> {
        let pc_index = SequencePcIndex::from_sequences(sequences)?;
        let extended = materialize_pc_decls(spec, sequences, &pc_index)?;

        let mut vars: Vec<SemVar> = Vec::with_capacity(extended.decls.len());
        for decl in &extended.decls {
            vars.push(decl_to_sem_var(decl)?);
        }

        let mut init_conjuncts = Vec::with_capacity(spec.inits.len() + sequences.len());
        for expr in &spec.inits {
            check_bool_refs(expr, true, "init", &pc_index, &extended)?;
            init_conjuncts.push(expr_to_b(expr, &extended)?);
        }
        for seq in sequences {
            init_conjuncts.push(self.lower_sequence_init(seq)?);
        }
        let init = sem_and(init_conjuncts);

        let mut assume_conjuncts = Vec::with_capacity(spec.assumes.len());
        for expr in &spec.assumes {
            check_bool_refs(expr, true, "assume", &pc_index, &extended)?;
            assume_conjuncts.push(expr_to_b(expr, &extended)?);
        }
        let assume = sem_and(assume_conjuncts);

        let mut trans_conjuncts = Vec::with_capacity(spec.raw_trans.len());
        for expr in &spec.raw_trans {
            check_bool_refs(expr, true, "raw_trans", &pc_index, &extended)?;
            trans_conjuncts.push(expr_to_b(expr, &extended)?);
        }
        let trans_b = sem_and(trans_conjuncts);

        let total_step_count: usize = sequences.iter().map(|s| s.steps.len()).sum();
        let mut transitions: Vec<SemTransition> =
            Vec::with_capacity(spec.actions.len() + total_step_count);
        let mut action_guards: HashMap<String, SemExpr> =
            HashMap::with_capacity(spec.actions.len() + total_step_count);

        for act in &spec.actions {
            let g_ctx = format!("action `{}` guard", act.label);
            let e_ctx = format!("action `{}` effect", act.label);
            check_bool_refs(&act.guard, true, &g_ctx, &pc_index, &extended)?;
            check_bool_refs(&act.effect, false, &e_ctx, &pc_index, &extended)?;
            check_modified_vars(&act.modified, &act.sym_writes, &e_ctx, &pc_index, spec, false)?;

            let guard_b = expr_to_b(&act.guard, &extended)?;
            let mod_set: HashSet<&str> = act.modified.iter().map(String::as_str).collect();
            let mut rel_parts: Vec<SemExpr> =
                Vec::with_capacity(3 + extended.decls.len() + act.sym_writes.len());
            rel_parts.push(trans_b.clone());
            rel_parts.push(guard_b.clone());
            rel_parts.push(expr_to_b(&act.effect, &extended)?);
            if !act.sym_writes.is_empty() {
                let sym_lowerer = DefaultPathBSymWriteLowerer;
                rel_parts.extend(sym_lowerer.lower_action_sym_frames(&extended, &act.sym_writes)?);
            }
            for decl in &extended.decls {
                if !mod_set.contains(decl.xry_name.as_str()) {
                    rel_parts.push(unchanged_decl_b(decl));
                }
            }
            action_guards.insert(act.xry_name.clone(), guard_b);
            transitions.push(SemTransition {
                name: act.xry_name.clone(),
                label: act.label.clone(),
                rel: sem_and(rel_parts),
            });
        }

        for seq in sequences {
            for (idx, step) in seq.steps.iter().enumerate() {
                let (tr, guard_b) =
                    build_step_transition(spec, &extended, &pc_index, &trans_b, seq, idx, step)?;
                action_guards.insert(tr.name.clone(), guard_b);
                transitions.push(tr);
            }
        }

        if spec.mode == "bmc" || spec.mode == "induction" {
            let mut bad_items = Vec::with_capacity(spec.forbids.len());
            for expr in &spec.forbids {
                check_bool_refs(expr, true, "forbid", &pc_index, &extended)?;
                bad_items.push(expr_to_b(expr, &extended)?);
            }
            return Ok(SemObject {
                mode: spec.mode.clone(),
                horizon: spec.steps,
                vars,
                init,
                assume,
                transitions,
                bad: sem_or(bad_items),
                eventuallies: Vec::new(),
                always_eventuallies: Vec::new(),
                justices: Vec::new(),
                compassions: Vec::new(),
            });
        }

        let mut justices: Vec<SemExpr> = Vec::new();
        for f in &spec.fairs {
            match f {
                FairItem::Action(name) => {
                    if !action_guards.contains_key(name) {
                        return Err(DeclError::spec(format!(
                            "fair references unknown action `{name}`"
                        )));
                    }
                    justices.push(SemExpr::Action(name.clone()));
                }
                FairItem::Expr(expr) => {
                    check_bool_refs(expr, true, "fair", &pc_index, &extended)?;
                    justices.push(expr_to_b(expr, &extended)?);
                }
            }
        }
        for wf in &spec.weak_fairs {
            match wf {
                FairImpItem::Action(name) => {
                    let guard_b = action_guards.get(name).ok_or_else(|| {
                        DeclError::spec(format!("weak_fair references unknown action `{name}`"))
                    })?;
                    justices.push(sem_or(vec![
                        sem_not(guard_b.clone()),
                        SemExpr::Action(name.clone()),
                    ]));
                }
                FairImpItem::Imp(en, tk) => {
                    check_bool_refs(en, true, "weak_fair enable", &pc_index, &extended)?;
                    check_bool_refs(tk, true, "weak_fair taken", &pc_index, &extended)?;
                    justices.push(sem_or(vec![
                        sem_not(expr_to_b(en, &extended)?),
                        expr_to_b(tk, &extended)?,
                    ]));
                }
            }
        }

        let mut compassions: Vec<(SemExpr, SemExpr)> = Vec::new();
        for sf in &spec.strong_fairs {
            match sf {
                FairImpItem::Action(name) => {
                    let guard_b = action_guards.get(name).ok_or_else(|| {
                        DeclError::spec(format!("strong_fair references unknown action `{name}`"))
                    })?;
                    compassions.push((guard_b.clone(), SemExpr::Action(name.clone())));
                }
                FairImpItem::Imp(en, tk) => {
                    check_bool_refs(en, true, "strong_fair enable", &pc_index, &extended)?;
                    check_bool_refs(tk, true, "strong_fair taken", &pc_index, &extended)?;
                    compassions.push((expr_to_b(en, &extended)?, expr_to_b(tk, &extended)?));
                }
            }
        }

        let mut eventuallies = Vec::with_capacity(spec.eventuallies.len());
        for expr in &spec.eventuallies {
            check_bool_refs(expr, true, "eventually", &pc_index, &extended)?;
            eventuallies.push(expr_to_b(expr, &extended)?);
        }
        let mut always_eventuallies = Vec::with_capacity(spec.always_eventuallies.len());
        for (tr, gl) in &spec.always_eventuallies {
            check_bool_refs(tr, true, "always_eventually trigger", &pc_index, &extended)?;
            check_bool_refs(gl, true, "always_eventually goal", &pc_index, &extended)?;
            always_eventuallies.push((
                expr_to_b(tr, &extended)?,
                expr_to_b(gl, &extended)?,
            ));
        }

        Ok(SemObject {
            mode: spec.mode.clone(),
            horizon: spec.steps,
            vars,
            init,
            assume,
            transitions,
            bad: SemExpr::Const(false),
            eventuallies,
            always_eventuallies,
            justices,
            compassions,
        })
    }
}
