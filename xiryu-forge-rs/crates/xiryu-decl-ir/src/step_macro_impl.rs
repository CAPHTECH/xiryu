//! Disposable BoDD Phase B implementation of [`StepMacroPlanner`] (Issue #424).

use std::collections::{HashMap, HashSet};

use crate::ast::{DeclError, PropertyParam};
use crate::schema::{alpha_rename_template, is_ident, tokenize_expr, Tok, TokKind};
use crate::sequence_spec::SequenceOriginMeta;
use crate::step_macro_spec::{
    ExpandedStepEntry, StepMacroCallRequest, StepMacroDef, StepMacroDefValidationInput,
    StepMacroExpansion, StepMacroGateFailure, StepMacroGateFailureKind, StepMacroGateReport,
    StepMacroLimits, StepMacroObservabilityInput, StepMacroPlanner, StepMacroRole,
    StepMacroStepBody, STEP_MACRO_GROUP_PREFIX, STEP_MACRO_VALID_PARAM_TYPES,
};

pub struct DefaultStepMacroPlanner;

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
enum VisitState {
    Visiting,
    Done(usize),
}

struct ExpandCtx<'a> {
    def_map: HashMap<&'a str, &'a StepMacroDef>,
    request: &'a StepMacroCallRequest,
    limits: &'a StepMacroLimits,
    group_id: String,
}

fn is_valid_step_macro_ident(name: &str) -> bool {
    is_ident(name) && !name.contains("__")
}

/// Validates `{placeholder}` syntax and balanced `()` / `[]` delimiters in a template string,
/// returning all referenced placeholder names.
fn scan_template_placeholders(
    tmpl: &str,
    param_names: &HashSet<&str>,
    context: &str,
    used_params: &mut HashSet<String>,
) -> Result<(), DeclError> {
    let mut delim_stack: Vec<u8> = Vec::new();
    let mut i = 0usize;
    let bytes = tmpl.as_bytes();
    let len = bytes.len();

    while i < len {
        match bytes[i] {
            b'{' => {
                i += 1;
                let start = i;
                while i < len && bytes[i] != b'{' && bytes[i] != b'}' {
                    if let Some(ch) = tmpl[i..].chars().next() {
                        i += ch.len_utf8();
                    } else {
                        break;
                    }
                }
                if i >= len || bytes[i] != b'}' {
                    return Err(DeclError::schema(format!(
                        "{context}: malformed placeholder in template {tmpl:?}"
                    )));
                }
                let inner = &tmpl[start..i];
                if inner.is_empty() {
                    return Err(DeclError::schema(format!(
                        "{context}: empty placeholder `{{}}` in template {tmpl:?}"
                    )));
                }
                if !param_names.contains(inner) {
                    return Err(DeclError::schema(format!(
                        "{context}: undeclared placeholder `{{{inner}}}` in template {tmpl:?}"
                    )));
                }
                used_params.insert(inner.to_string());
                i += 1;
            }
            b'}' => {
                return Err(DeclError::schema(format!(
                    "{context}: unmatched `}}` in template {tmpl:?}"
                )));
            }
            b'(' => {
                delim_stack.push(b'(');
                i += 1;
            }
            b')' => {
                if delim_stack.pop() != Some(b'(') {
                    return Err(DeclError::schema(format!(
                        "{context}: unmatched `)` in template {tmpl:?}"
                    )));
                }
                i += 1;
            }
            b'[' => {
                delim_stack.push(b'[');
                i += 1;
            }
            b']' => {
                if delim_stack.pop() != Some(b'[') {
                    return Err(DeclError::schema(format!(
                        "{context}: unmatched `]` in template {tmpl:?}"
                    )));
                }
                i += 1;
            }
            _ => {
                if let Some(ch) = tmpl[i..].chars().next() {
                    i += ch.len_utf8();
                } else {
                    break;
                }
            }
        }
    }

    if let Some(unclosed) = delim_stack.pop() {
        let ch = if unclosed == b'(' { '(' } else { '[' };
        return Err(DeclError::schema(format!(
            "{context}: unclosed `{ch}` in template {tmpl:?}"
        )));
    }

    Ok(())
}

/// Replaces `{placeholder}` tokens in a single left-to-right pass without re-scanning
/// substituted values.
fn substitute_placeholders(
    tmpl: &str,
    subs: &HashMap<&str, &str>,
    context: &str,
) -> Result<String, DeclError> {
    let mut out = String::with_capacity(tmpl.len());
    let mut i = 0usize;
    let bytes = tmpl.as_bytes();
    let len = bytes.len();

    while i < len {
        match bytes[i] {
            b'{' => {
                i += 1;
                let start = i;
                while i < len && bytes[i] != b'{' && bytes[i] != b'}' {
                    if let Some(ch) = tmpl[i..].chars().next() {
                        i += ch.len_utf8();
                    } else {
                        break;
                    }
                }
                if i >= len || bytes[i] != b'}' {
                    return Err(DeclError::schema(format!(
                        "{context}: malformed placeholder in template {tmpl:?}"
                    )));
                }
                let inner = &tmpl[start..i];
                let Some(value) = subs.get(inner) else {
                    return Err(DeclError::schema(format!(
                        "{context}: undeclared placeholder `{{{inner}}}` in template {tmpl:?}"
                    )));
                };
                out.push_str(value);
                i += 1;
            }
            b'}' => {
                return Err(DeclError::schema(format!(
                    "{context}: unmatched `}}` in template {tmpl:?}"
                )));
            }
            _ => {
                if let Some(ch) = tmpl[i..].chars().next() {
                    out.push(ch);
                    i += ch.len_utf8();
                } else {
                    break;
                }
            }
        }
    }

    Ok(out)
}

fn canonicalize_distinct_arg(
    arg: &str,
    line: Option<usize>,
    file: Option<&str>,
) -> Result<Vec<(TokKind, String)>, DeclError> {
    let toks = tokenize_expr(arg, line, file).map_err(|e| DeclError::spec(e.message))?;
    let mut slice: &[Tok] = &toks;

    // Repeatedly strip balanced outer `(...)` enclosing the entire token stream.
    while slice.len() >= 2
        && matches!(
            (slice.first(), slice.last()),
            (Some(first), Some(last))
                if first.kind == TokKind::LParen && last.kind == TokKind::RParen
        )
    {
        let mut depth = 0usize;
        let mut wraps_all = true;
        for (idx, tok) in slice.iter().enumerate() {
            match tok.kind {
                TokKind::LParen => depth += 1,
                TokKind::RParen => {
                    if depth == 0 {
                        wraps_all = false;
                        break;
                    }
                    depth -= 1;
                    if depth == 0 && idx + 1 < slice.len() {
                        wraps_all = false;
                        break;
                    }
                }
                _ => {}
            }
        }
        if wraps_all && depth == 0 {
            slice = &slice[1..slice.len() - 1];
        } else {
            break;
        }
    }

    Ok(slice
        .iter()
        .map(|tok| {
            let text = if tok.kind == TokKind::Int {
                tok.text
                    .parse::<i64>()
                    .map(|n| n.to_string())
                    .unwrap_or_else(|_| tok.text.clone())
            } else {
                tok.text.clone()
            };
            (tok.kind.clone(), text)
        })
        .collect())
}

fn compute_static_depth<'a>(
    name: &'a str,
    def_map: &HashMap<&'a str, &'a StepMacroDef>,
    states: &mut HashMap<&'a str, VisitState>,
) -> Result<usize, DeclError> {
    if let Some(state) = states.get(name) {
        return match *state {
            VisitState::Visiting => Err(DeclError::schema(format!(
                "cyclic step macro reference involving `{name}`"
            ))),
            VisitState::Done(depth) => Ok(depth),
        };
    }

    states.insert(name, VisitState::Visiting);
    let Some(def) = def_map.get(name) else {
        return Err(DeclError::schema(format!(
            "unknown step macro target `{name}`"
        )));
    };

    let mut max_depth = 0usize;
    for step in &def.steps {
        if let StepMacroStepBody::MacroCall { target, .. } = &step.body {
            let child_depth = compute_static_depth(target.as_str(), def_map, states)?;
            let depth_via_child = child_depth.checked_add(1).ok_or_else(|| {
                DeclError::limit(format!(
                    "step macro `{name}` nesting depth overflows limit"
                ))
            })?;
            if depth_via_child > max_depth {
                max_depth = depth_via_child;
            }
        }
    }

    states.insert(name, VisitState::Done(max_depth));
    Ok(max_depth)
}

#[allow(clippy::too_many_arguments)]
fn expand_into<'a>(
    ctx: &ExpandCtx<'a>,
    def: &'a StepMacroDef,
    args: &[String],
    label_prefix: &str,
    depth: usize,
    force_synthetic: bool,
    active_set: &mut HashSet<&'a str>,
    macro_chain: &mut Vec<String>,
    used_macros: &mut Vec<String>,
    used_macro_set: &mut HashSet<String>,
    seen_labels: &mut HashSet<String>,
    out_steps: &mut Vec<ExpandedStepEntry>,
    alloc_fresh: &mut dyn FnMut() -> String,
) -> Result<(), DeclError> {
    if active_set.contains(def.name.as_str()) {
        return Err(DeclError::schema(format!(
            "cyclic step macro reference involving `{}`",
            def.name
        )));
    }
    if depth > ctx.limits.max_step_macro_depth {
        return Err(DeclError::limit(format!(
            "step macro `{}` exceeds max_step_macro_depth ({})",
            def.name, ctx.limits.max_step_macro_depth
        )));
    }
    if args.len() != def.params.len() {
        return Err(DeclError::spec(format!(
            "step macro `{}` requires {} argument(s), got {}",
            def.name,
            def.params.len(),
            args.len()
        )));
    }

    let mut subs: HashMap<&str, &str> = HashMap::with_capacity(def.params.len());
    for (param, arg) in def.params.iter().zip(args.iter()) {
        subs.insert(param.name.as_str(), arg.as_str());
    }

    for (p1, p2) in &def.distinct_params {
        let Some(a1) = subs.get(p1.as_str()) else {
            return Err(DeclError::schema(format!(
                "step macro `{}` distinct_params references unknown param `{p1}`",
                def.name
            )));
        };
        let Some(a2) = subs.get(p2.as_str()) else {
            return Err(DeclError::schema(format!(
                "step macro `{}` distinct_params references unknown param `{p2}`",
                def.name
            )));
        };
        let c1 = canonicalize_distinct_arg(
            a1,
            ctx.request.source_line,
            ctx.request.source_file.as_deref(),
        )?;
        let c2 = canonicalize_distinct_arg(
            a2,
            ctx.request.source_line,
            ctx.request.source_file.as_deref(),
        )?;
        if c1 == c2 {
            return Err(DeclError::spec(format!(
                "step macro `{}` requires distinct `{p1}` and `{p2}`, got equivalent arguments {a1:?} and {a2:?}",
                def.name
            )));
        }
    }

    active_set.insert(def.name.as_str());
    macro_chain.push(def.name.clone());
    if used_macro_set.insert(def.name.clone()) {
        used_macros.push(def.name.clone());
    }

    let result = (|| -> Result<(), DeclError> {
        for step in &def.steps {
            let step_label = format!("{label_prefix}_{}", step.suffix);
            let effective_synthetic = force_synthetic || step.role == StepMacroRole::Synthetic;
            let step_ctx = format!("step macro `{}` step `{}`", def.name, step.suffix);

            match &step.body {
                StepMacroStepBody::Leaf { clauses } => {
                    if ctx.request.existing_step_labels.contains(&step_label)
                        || !seen_labels.insert(step_label.clone())
                    {
                        return Err(DeclError::spec(format!(
                            "{step_ctx}: expanded step label `{step_label}` collides with an existing step"
                        )));
                    }

                    let next_expanded = out_steps.len().checked_add(1).ok_or_else(|| {
                        DeclError::limit("expanded step count overflow")
                    })?;
                    let total_steps = ctx
                        .request
                        .existing_step_labels
                        .len()
                        .checked_add(next_expanded)
                        .ok_or_else(|| DeclError::limit("expanded step count overflow"))?;
                    if total_steps > ctx.limits.max_expanded_steps_per_sequence {
                        return Err(DeclError::limit(format!(
                            "sequence `{}` expanded step count ({total_steps}) exceeds max_expanded_steps_per_sequence ({})",
                            ctx.request.sequence_name, ctx.limits.max_expanded_steps_per_sequence
                        )));
                    }

                    // Capture-avoiding order: alpha-rename bound variables BEFORE substitution.
                    let renamed = alpha_rename_template(clauses, alloc_fresh)?;
                    let expanded_clauses = substitute_placeholders(&renamed, &subs, &step_ctx)?;

                    let role = if effective_synthetic {
                        StepMacroRole::Synthetic
                    } else {
                        StepMacroRole::User
                    };
                    let origin = SequenceOriginMeta {
                        source_file: ctx.request.source_file.clone(),
                        source_line: ctx.request.source_line,
                        group_id: Some(ctx.group_id.clone()),
                        synthetic_role: Some(role.as_str().to_string()),
                        frontend_origin: ctx.request.frontend_origin.clone(),
                    };

                    out_steps.push(ExpandedStepEntry {
                        label: step_label,
                        clauses: expanded_clauses,
                        group_id: ctx.group_id.clone(),
                        role,
                        origin,
                        source_macros: macro_chain.clone(),
                    });
                }
                StepMacroStepBody::MacroCall {
                    target,
                    args: call_args,
                } => {
                    let Some(target_def) = ctx.def_map.get(target.as_str()).copied() else {
                        return Err(DeclError::schema(format!(
                            "{step_ctx}: unknown nested step macro target `{target}`"
                        )));
                    };
                    if active_set.contains(target_def.name.as_str()) {
                        return Err(DeclError::schema(format!(
                            "cyclic step macro reference involving `{}` -> `{}`",
                            def.name, target_def.name
                        )));
                    }
                    let mut sub_args = Vec::with_capacity(call_args.len());
                    for raw_arg in call_args {
                        sub_args.push(substitute_placeholders(raw_arg, &subs, &step_ctx)?);
                    }
                    let next_depth = depth.checked_add(1).ok_or_else(|| {
                        DeclError::limit("step macro nesting depth overflow")
                    })?;
                    expand_into(
                        ctx,
                        target_def,
                        &sub_args,
                        &step_label,
                        next_depth,
                        effective_synthetic,
                        active_set,
                        macro_chain,
                        used_macros,
                        used_macro_set,
                        seen_labels,
                        out_steps,
                        alloc_fresh,
                    )?;
                }
            }
        }
        Ok(())
    })();

    macro_chain.pop();
    active_set.remove(def.name.as_str());
    result
}

fn is_verified_violation_flip(original_expect: &str, mutated_status: &str) -> bool {
    (original_expect == "VERIFIED" && mutated_status == "VIOLATION")
        || (original_expect == "VIOLATION" && mutated_status == "VERIFIED")
}

impl StepMacroPlanner for DefaultStepMacroPlanner {
    fn validate_definitions(
        &self,
        input: &StepMacroDefValidationInput,
    ) -> Result<(), DeclError> {
        if input.definitions.len() > input.limits.max_step_macros {
            return Err(DeclError::limit(format!(
                "step macro count ({}) exceeds max_step_macros ({})",
                input.definitions.len(),
                input.limits.max_step_macros
            )));
        }

        let mut def_map: HashMap<&str, &StepMacroDef> =
            HashMap::with_capacity(input.definitions.len());

        // Pass 1: per-macro structural, parameter, and template hygiene checks.
        for def in &input.definitions {
            if !is_valid_step_macro_ident(&def.name) {
                return Err(DeclError::schema(format!(
                    "invalid step macro name `{}` (must be an identifier without `__`)",
                    def.name
                )));
            }
            if input.forbidden_names.contains(&def.name) {
                return Err(DeclError::schema(format!(
                    "step macro name `{}` collides with a reserved or existing name",
                    def.name
                )));
            }
            if def_map.insert(def.name.as_str(), def).is_some() {
                return Err(DeclError::schema(format!(
                    "duplicate step macro definition `{}`",
                    def.name
                )));
            }

            let mut param_names: HashSet<&str> = HashSet::with_capacity(def.params.len());
            for param in &def.params {
                if !is_ident(&param.name) {
                    return Err(DeclError::schema(format!(
                        "step macro `{}` has invalid parameter name `{}`",
                        def.name, param.name
                    )));
                }
                if !param_names.insert(param.name.as_str()) {
                    return Err(DeclError::schema(format!(
                        "step macro `{}` has duplicate parameter `{}`",
                        def.name, param.name
                    )));
                }
                if !STEP_MACRO_VALID_PARAM_TYPES.contains(&param.kind.as_str()) {
                    return Err(DeclError::schema(format!(
                        "step macro `{}` parameter `{}` has invalid type `{}`",
                        def.name, param.name, param.kind
                    )));
                }
            }

            for (p1, p2) in &def.distinct_params {
                if !param_names.contains(p1.as_str()) || !param_names.contains(p2.as_str()) {
                    return Err(DeclError::schema(format!(
                        "step macro `{}` distinct_params (`{p1}`, `{p2}`) references an unknown parameter",
                        def.name
                    )));
                }
            }

            if def.steps.is_empty() {
                return Err(DeclError::schema(format!(
                    "step macro `{}` must declare at least one step",
                    def.name
                )));
            }
            if def.steps.len() > input.limits.max_steps_per_macro {
                return Err(DeclError::limit(format!(
                    "step macro `{}` has {} steps, exceeding max_steps_per_macro ({})",
                    def.name,
                    def.steps.len(),
                    input.limits.max_steps_per_macro
                )));
            }

            let mut suffixes: HashSet<&str> = HashSet::with_capacity(def.steps.len());
            let mut used_params: HashSet<String> = HashSet::new();

            for step in &def.steps {
                if !is_valid_step_macro_ident(&step.suffix) {
                    return Err(DeclError::schema(format!(
                        "step macro `{}` has invalid step suffix `{}` (must be an identifier without `__`)",
                        def.name, step.suffix
                    )));
                }
                if !suffixes.insert(step.suffix.as_str()) {
                    return Err(DeclError::schema(format!(
                        "step macro `{}` has duplicate step suffix `{}`",
                        def.name, step.suffix
                    )));
                }

                let step_ctx = format!("step macro `{}` step `{}`", def.name, step.suffix);
                match &step.body {
                    StepMacroStepBody::Leaf { clauses } => {
                        if clauses.trim().is_empty() {
                            return Err(DeclError::schema(format!(
                                "{step_ctx}: leaf clauses template must not be empty"
                            )));
                        }
                        scan_template_placeholders(clauses, &param_names, &step_ctx, &mut used_params)?;
                    }
                    StepMacroStepBody::MacroCall { args, .. } => {
                        for arg in args {
                            scan_template_placeholders(arg, &param_names, &step_ctx, &mut used_params)?;
                        }
                    }
                }
            }

            for param in &def.params {
                if !used_params.contains(&param.name) {
                    return Err(DeclError::schema(format!(
                        "step macro `{}` parameter `{}` is never referenced in any step template",
                        def.name, param.name
                    )));
                }
            }
        }

        // Pass 2: validate nested MacroCall targets and static arity.
        for def in &input.definitions {
            for step in &def.steps {
                if let StepMacroStepBody::MacroCall { target, args } = &step.body {
                    let Some(target_def) = def_map.get(target.as_str()) else {
                        return Err(DeclError::schema(format!(
                            "step macro `{}` step `{}` calls unknown step macro `{target}`",
                            def.name, step.suffix
                        )));
                    };
                    if args.len() != target_def.params.len() {
                        return Err(DeclError::schema(format!(
                            "step macro `{}` step `{}` calls `{target}` with {} argument(s), expected {}",
                            def.name,
                            step.suffix,
                            args.len(),
                            target_def.params.len()
                        )));
                    }
                }
            }
        }

        // Pass 3: cycle detection and static nesting depth limit check.
        let mut states: HashMap<&str, VisitState> = HashMap::with_capacity(input.definitions.len());
        for def in &input.definitions {
            let depth = compute_static_depth(def.name.as_str(), &def_map, &mut states)?;
            if depth > input.limits.max_step_macro_depth {
                return Err(DeclError::limit(format!(
                    "step macro `{}` static nesting depth ({depth}) exceeds max_step_macro_depth ({})",
                    def.name, input.limits.max_step_macro_depth
                )));
            }
        }

        Ok(())
    }

    fn expand_call_validated(
        &self,
        _definitions: &[StepMacroDef],
        _request: &StepMacroCallRequest,
        _limits: &StepMacroLimits,
        _alloc_fresh: &mut dyn FnMut() -> String,
        _validate_arg: &mut dyn FnMut(&str, &PropertyParam, &str) -> Result<String, DeclError>,
    ) -> Result<StepMacroExpansion, DeclError> {
        todo!("ASSUMPTION_NEEDED: [Q5b] Phase B implementation of expand_call_validated")
    }

    fn expand_call(
        &self,
        definitions: &[StepMacroDef],
        request: &StepMacroCallRequest,
        limits: &StepMacroLimits,
        alloc_fresh: &mut dyn FnMut() -> String,
    ) -> Result<StepMacroExpansion, DeclError> {
        if !request.sequence_enabled {
            return Err(DeclError::spec(
                "step macro expansion requires `features.sequences = true`",
            ));
        }
        if !is_valid_step_macro_ident(&request.call_label) {
            return Err(DeclError::spec(format!(
                "invalid step macro call label `{}` (must be an identifier without `__`)",
                request.call_label
            )));
        }

        let mut def_map: HashMap<&str, &StepMacroDef> = HashMap::with_capacity(definitions.len());
        for def in definitions {
            if def_map.insert(def.name.as_str(), def).is_some() {
                return Err(DeclError::schema(format!(
                    "duplicate step macro definition `{}`",
                    def.name
                )));
            }
        }

        let Some(root_def) = def_map.get(request.macro_name.as_str()).copied() else {
            return Err(DeclError::spec(format!(
                "unknown step macro `{}`",
                request.macro_name
            )));
        };

        let ctx = ExpandCtx {
            def_map,
            request,
            limits,
            group_id: format!(
                "{STEP_MACRO_GROUP_PREFIX}:{}:{}",
                request.sequence_name, request.call_label
            ),
        };

        let mut active_set: HashSet<&str> = HashSet::new();
        let mut macro_chain: Vec<String> = Vec::new();
        let mut used_macros: Vec<String> = Vec::new();
        let mut used_macro_set: HashSet<String> = HashSet::new();
        let mut seen_labels: HashSet<String> = HashSet::new();
        let mut steps: Vec<ExpandedStepEntry> = Vec::new();

        expand_into(
            &ctx,
            root_def,
            &request.args,
            &request.call_label,
            0,
            false,
            &mut active_set,
            &mut macro_chain,
            &mut used_macros,
            &mut used_macro_set,
            &mut seen_labels,
            &mut steps,
            alloc_fresh,
        )?;

        Ok(StepMacroExpansion { steps, used_macros })
    }

    fn plan_call_labels(
        &self,
        _definitions: &[StepMacroDef],
        _request: &StepMacroCallRequest,
        _limits: &StepMacroLimits,
    ) -> Result<Vec<(String, Vec<String>)>, DeclError> {
        todo!("ASSUMPTION_NEEDED: [Q5c] Phase B implementation of plan_call_labels")
    }

    fn evaluate_observability(
        &self,
        input: &StepMacroObservabilityInput,
    ) -> StepMacroGateReport {
        let mut checked_macros: Vec<String> = Vec::new();
        let mut seen: HashSet<&str> = HashSet::new();
        for name in &input.own_step_macros {
            if seen.insert(name.as_str()) {
                checked_macros.push(name.clone());
            }
        }

        if checked_macros.is_empty() {
            return StepMacroGateReport {
                passed: true,
                checked_macros,
                failures: Vec::new(),
            };
        }

        let mut failures: Vec<StepMacroGateFailure> = Vec::new();

        for macro_name in &checked_macros {
            let exercising: HashSet<(&str, &str)> = input
                .examples
                .iter()
                .filter(|ex| {
                    ex.passed
                        && ex.expect != "SPEC ERROR"
                        && ex.used_step_macros.iter().any(|u| u == macro_name)
                })
                .map(|ex| (ex.name.as_str(), ex.expect.as_str()))
                .collect();

            if exercising.is_empty() {
                failures.push(StepMacroGateFailure {
                    macro_name: macro_name.clone(),
                    kind: StepMacroGateFailureKind::Unexercised,
                    detail: format!(
                        "step macro `{macro_name}` is not exercised by any passing non-SPEC ERROR example"
                    ),
                });
                continue;
            }

            let observed = input.probes.iter().any(|probe| {
                probe.macro_name == *macro_name
                    && exercising.contains(&(
                        probe.example_name.as_str(),
                        probe.original_expect.as_str(),
                    ))
                    && is_verified_violation_flip(&probe.original_expect, &probe.mutated_status)
            });

            if !observed {
                failures.push(StepMacroGateFailure {
                    macro_name: macro_name.clone(),
                    kind: StepMacroGateFailureKind::Unobservable,
                    detail: format!(
                        "step macro `{macro_name}` did not flip any VERIFIED <-> VIOLATION verdict under Drop/Mutate probe"
                    ),
                });
            }
        }

        StepMacroGateReport {
            passed: failures.is_empty(),
            checked_macros,
            failures,
        }
    }
}
