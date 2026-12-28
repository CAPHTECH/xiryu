//! Disposable BoDD Phase B implementation of [`StepMacroPlanner`] (Issue #424).

use std::collections::{HashMap, HashSet};

use crate::ast::{DeclError, PropertyParam};
use crate::schema::{alpha_rename_template, is_ident, tokenize_expr, Tok, TokKind};
use crate::sequence_spec::SequenceOriginMeta;
use crate::step_macro_spec::{
    ExpandedStepEntry, StepMacroCallRequest, StepMacroDef, StepMacroDefValidationInput,
    StepMacroExpansion, StepMacroGateFailure, StepMacroGateFailureKind, StepMacroGateReport,
    StepMacroLimits, StepMacroObservabilityInput, StepMacroPlanner, StepMacroRole,
    StepMacroStepBody, MAX_STEP_MACRO_EXPANDED_BYTES, STEP_MACRO_GROUP_PREFIX,
    STEP_MACRO_VALID_PARAM_TYPES,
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

/// Returns `true` iff `s` is enclosed by a single balanced outer `(...)` pair spanning the
/// entire string (so `"(a or b)"` is `true`, while `"(a) or (b)"` and `"a or b"` are `false`).
fn is_fully_parenthesized(s: &str) -> bool {
    let bytes = s.as_bytes();
    if bytes.len() < 2 || bytes[0] != b'(' || bytes[bytes.len() - 1] != b')' {
        return false;
    }
    let mut depth = 0usize;
    for (idx, &b) in bytes.iter().enumerate() {
        match b {
            b'(' => depth += 1,
            b')' => {
                if depth == 0 {
                    return false;
                }
                depth -= 1;
                if depth == 0 && idx + 1 < bytes.len() {
                    return false;
                }
            }
            _ => {}
        }
    }
    depth == 0
}

fn wrap_expr_if_needed(val: &str) -> String {
    if is_fully_parenthesized(val) {
        val.to_string()
    } else {
        format!("({val})")
    }
}

/// Validates a slot/field reference of shape `ident(.ident)*` with optional balanced `[...]`
/// subscripts on each segment. Rejects empty segments, leading/trailing dots, unbalanced
/// brackets, empty bracket bodies, ASCII control chars, whitespace outside `[...]`, and `"__"`
/// outside `[...]`.
fn is_valid_slot_ref(s: &str) -> bool {
    if s.is_empty() || s.bytes().any(|b| b.is_ascii_control()) {
        return false;
    }

    let bytes = s.as_bytes();
    let len = bytes.len();
    let mut i = 0usize;

    loop {
        let seg_start = i;
        while i < len && bytes[i] != b'.' && bytes[i] != b'[' {
            let b = bytes[i];
            if b.is_ascii_whitespace() || b == b']' {
                return false;
            }
            i += 1;
        }
        let seg = &s[seg_start..i];
        if !is_valid_step_macro_ident(seg) {
            return false;
        }

        while i < len && bytes[i] == b'[' {
            let inner_start = i + 1;
            let mut depth = 1usize;
            i += 1;
            while i < len && depth > 0 {
                match bytes[i] {
                    b'[' => depth += 1,
                    b']' => depth -= 1,
                    _ => {}
                }
                i += 1;
            }
            if depth != 0 {
                return false;
            }
            if s[inner_start..i - 1].trim().is_empty() {
                return false;
            }
        }

        if i == len {
            return true;
        }
        if bytes[i] != b'.' {
            return false;
        }
        i += 1;
        if i == len {
            return false;
        }
    }
}

/// Applies built-in fail-closed syntactic hygiene by `param.kind` (`[Q5b]`) to a trimmed arg.
fn validate_arg_syntax(
    macro_name: &str,
    param: &PropertyParam,
    trimmed: &str,
) -> Result<(), DeclError> {
    if trimmed.is_empty() {
        return Err(DeclError::spec(format!(
            "step macro `{macro_name}` parameter `{}` argument must not be empty",
            param.name
        )));
    }

    let ok = match param.kind.as_str() {
        "state" | "record" | "role" | "user" | "map" | "set" | "struct" | "queue" | "bag" => {
            is_ident(trimmed)
        }
        "enum_value" => is_valid_step_macro_ident(trimmed),
        "flag" | "int" | "enum" | "pool" => is_valid_slot_ref(trimmed),
        "state_or_flag" => {
            if let Some(rest) = trimmed
                .strip_prefix("state:")
                .or_else(|| trimmed.strip_prefix("flag:"))
            {
                is_ident(rest)
            } else {
                is_valid_slot_ref(trimmed)
            }
        }
        "expr" => !trimmed.bytes().any(|b| b.is_ascii_control()),
        _ => {
            return Err(DeclError::spec(format!(
                "step macro `{macro_name}` parameter `{}` has unsupported type `{}`",
                param.name, param.kind
            )));
        }
    };

    if !ok {
        return Err(DeclError::spec(format!(
            "step macro `{macro_name}` parameter `{}` ({}) rejects invalid argument {trimmed:?}",
            param.name, param.kind
        )));
    }

    Ok(())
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

fn push_checked(
    out: &mut String,
    slice: &str,
    max_bytes: usize,
    context: &str,
) -> Result<(), DeclError> {
    let next_len = out.len().checked_add(slice.len()).ok_or_else(|| {
        DeclError::limit(format!(
            "{context}: expanded step macro text overflows MAX_STEP_MACRO_EXPANDED_BYTES ({MAX_STEP_MACRO_EXPANDED_BYTES})"
        ))
    })?;
    if next_len > max_bytes {
        let detail = if max_bytes == MAX_STEP_MACRO_EXPANDED_BYTES {
            format!(
                "{context}: expanded step macro text ({next_len}) exceeds MAX_STEP_MACRO_EXPANDED_BYTES ({MAX_STEP_MACRO_EXPANDED_BYTES})"
            )
        } else {
            format!(
                "{context}: expanded step macro text ({next_len}) exceeds remaining byte budget ({max_bytes}) of MAX_STEP_MACRO_EXPANDED_BYTES ({MAX_STEP_MACRO_EXPANDED_BYTES})"
            )
        };
        return Err(DeclError::limit(detail));
    }
    out.push_str(slice);
    Ok(())
}

/// Replaces `{placeholder}` tokens in a single left-to-right pass without re-scanning
/// substituted values, enforcing `max_bytes` (capped by [`MAX_STEP_MACRO_EXPANDED_BYTES`])
/// before appending each literal segment or substituted value (`[Q8]`).
fn substitute_placeholders(
    tmpl: &str,
    subs: &HashMap<&str, &str>,
    max_bytes: usize,
    context: &str,
) -> Result<String, DeclError> {
    let mut out = String::with_capacity(tmpl.len().min(max_bytes));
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
                push_checked(&mut out, value, max_bytes, context)?;
                i += 1;
            }
            b'}' => {
                return Err(DeclError::schema(format!(
                    "{context}: unmatched `}}` in template {tmpl:?}"
                )));
            }
            _ => {
                let start = i;
                while i < len && bytes[i] != b'{' && bytes[i] != b'}' {
                    i += 1;
                }
                push_checked(&mut out, &tmpl[start..i], max_bytes, context)?;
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
    total_emitted_bytes: &mut usize,
    alloc_fresh: &mut dyn FnMut() -> String,
    validate_arg: &mut dyn FnMut(&str, &PropertyParam, &str) -> Result<String, DeclError>,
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

    let mut leaf_args: Vec<String> = Vec::with_capacity(def.params.len());
    let mut forward_args: Vec<String> = Vec::with_capacity(def.params.len());
    for (param, raw_arg) in def.params.iter().zip(args.iter()) {
        let trimmed = raw_arg.trim();
        validate_arg_syntax(&def.name, param, trimmed)?;
        let validated = validate_arg(&def.name, param, trimmed)?;
        let leaf_val = if param.kind == "expr" {
            wrap_expr_if_needed(&validated)
        } else {
            validated
        };
        let forward_val = if param.kind == "state_or_flag" {
            trimmed.to_string()
        } else {
            leaf_val.clone()
        };
        leaf_args.push(leaf_val);
        forward_args.push(forward_val);
    }

    let mut leaf_subs: HashMap<&str, &str> = HashMap::with_capacity(def.params.len());
    let mut forward_subs: HashMap<&str, &str> = HashMap::with_capacity(def.params.len());
    for ((param, leaf_arg), forward_arg) in def
        .params
        .iter()
        .zip(leaf_args.iter())
        .zip(forward_args.iter())
    {
        leaf_subs.insert(param.name.as_str(), leaf_arg.as_str());
        forward_subs.insert(param.name.as_str(), forward_arg.as_str());
    }

    for (p1, p2) in &def.distinct_params {
        let Some(a1) = leaf_subs.get(p1.as_str()) else {
            return Err(DeclError::schema(format!(
                "step macro `{}` distinct_params references unknown param `{p1}`",
                def.name
            )));
        };
        let Some(a2) = leaf_subs.get(p2.as_str()) else {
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
            if !is_valid_step_macro_ident(&step_label) {
                return Err(DeclError::spec(format!(
                    "{step_ctx}: expanded step label `{step_label}` must be a valid identifier without `__`"
                )));
            }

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
                    let remaining_bytes =
                        MAX_STEP_MACRO_EXPANDED_BYTES.saturating_sub(*total_emitted_bytes);
                    let expanded_clauses =
                        substitute_placeholders(&renamed, &leaf_subs, remaining_bytes, &step_ctx)?;
                    let next_total_bytes = total_emitted_bytes
                        .checked_add(expanded_clauses.len())
                        .ok_or_else(|| {
                            DeclError::limit(format!(
                                "{step_ctx}: cumulative expanded step macro bytes overflow MAX_STEP_MACRO_EXPANDED_BYTES ({MAX_STEP_MACRO_EXPANDED_BYTES})"
                            ))
                        })?;
                    if next_total_bytes > MAX_STEP_MACRO_EXPANDED_BYTES {
                        return Err(DeclError::limit(format!(
                            "{step_ctx}: cumulative expanded step macro bytes ({next_total_bytes}) exceed MAX_STEP_MACRO_EXPANDED_BYTES ({MAX_STEP_MACRO_EXPANDED_BYTES})"
                        )));
                    }
                    *total_emitted_bytes = next_total_bytes;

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
                    for (arg_idx, raw_arg) in call_args.iter().enumerate() {
                        let subs = if target_def
                            .params
                            .get(arg_idx)
                            .is_some_and(|p| p.kind == "state_or_flag")
                        {
                            &forward_subs
                        } else {
                            &leaf_subs
                        };
                        let renamed_arg = alpha_rename_template(raw_arg, alloc_fresh)?;
                        sub_args.push(substitute_placeholders(
                            &renamed_arg,
                            subs,
                            MAX_STEP_MACRO_EXPANDED_BYTES,
                            &step_ctx,
                        )?);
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
                        total_emitted_bytes,
                        alloc_fresh,
                        validate_arg,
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

#[allow(clippy::too_many_arguments)]
fn plan_labels_into<'a>(
    ctx: &ExpandCtx<'a>,
    def: &'a StepMacroDef,
    args_len: usize,
    label_prefix: &str,
    depth: usize,
    active_set: &mut HashSet<&'a str>,
    macro_chain: &mut Vec<String>,
    seen_labels: &mut HashSet<String>,
    out_labels: &mut Vec<(String, Vec<String>)>,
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
    if args_len != def.params.len() {
        return Err(DeclError::spec(format!(
            "step macro `{}` requires {} argument(s), got {}",
            def.name,
            def.params.len(),
            args_len
        )));
    }

    active_set.insert(def.name.as_str());
    macro_chain.push(def.name.clone());

    let result = (|| -> Result<(), DeclError> {
        for step in &def.steps {
            let step_label = format!("{label_prefix}_{}", step.suffix);
            let step_ctx = format!("step macro `{}` step `{}`", def.name, step.suffix);
            if !is_valid_step_macro_ident(&step_label) {
                return Err(DeclError::spec(format!(
                    "{step_ctx}: expanded step label `{step_label}` must be a valid identifier without `__`"
                )));
            }

            match &step.body {
                StepMacroStepBody::Leaf { .. } => {
                    if ctx.request.existing_step_labels.contains(&step_label)
                        || !seen_labels.insert(step_label.clone())
                    {
                        return Err(DeclError::spec(format!(
                            "{step_ctx}: expanded step label `{step_label}` collides with an existing step"
                        )));
                    }

                    let next_expanded = out_labels.len().checked_add(1).ok_or_else(|| {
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

                    out_labels.push((step_label, macro_chain.clone()));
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
                    let next_depth = depth.checked_add(1).ok_or_else(|| {
                        DeclError::limit("step macro nesting depth overflow")
                    })?;
                    plan_labels_into(
                        ctx,
                        target_def,
                        call_args.len(),
                        &step_label,
                        next_depth,
                        active_set,
                        macro_chain,
                        seen_labels,
                        out_labels,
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

fn prepare_expand_ctx<'a>(
    definitions: &'a [StepMacroDef],
    request: &'a StepMacroCallRequest,
    limits: &'a StepMacroLimits,
) -> Result<(ExpandCtx<'a>, &'a StepMacroDef), DeclError> {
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

    let mut def_map: HashMap<&'a str, &'a StepMacroDef> =
        HashMap::with_capacity(definitions.len());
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

    Ok((ctx, root_def))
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
        definitions: &[StepMacroDef],
        request: &StepMacroCallRequest,
        limits: &StepMacroLimits,
        alloc_fresh: &mut dyn FnMut() -> String,
        validate_arg: &mut dyn FnMut(&str, &PropertyParam, &str) -> Result<String, DeclError>,
    ) -> Result<StepMacroExpansion, DeclError> {
        let (ctx, root_def) = prepare_expand_ctx(definitions, request, limits)?;

        let mut active_set: HashSet<&str> = HashSet::new();
        let mut macro_chain: Vec<String> = Vec::new();
        let mut used_macros: Vec<String> = Vec::new();
        let mut used_macro_set: HashSet<String> = HashSet::new();
        let mut seen_labels: HashSet<String> = HashSet::new();
        let mut steps: Vec<ExpandedStepEntry> = Vec::new();
        let mut total_emitted_bytes = 0usize;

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
            &mut total_emitted_bytes,
            alloc_fresh,
            validate_arg,
        )?;

        Ok(StepMacroExpansion { steps, used_macros })
    }

    fn expand_call(
        &self,
        definitions: &[StepMacroDef],
        request: &StepMacroCallRequest,
        limits: &StepMacroLimits,
        alloc_fresh: &mut dyn FnMut() -> String,
    ) -> Result<StepMacroExpansion, DeclError> {
        let mut pass_through = |_macro: &str, _param: &PropertyParam, raw: &str| Ok(raw.to_string());
        self.expand_call_validated(definitions, request, limits, alloc_fresh, &mut pass_through)
    }

    fn plan_call_labels(
        &self,
        definitions: &[StepMacroDef],
        request: &StepMacroCallRequest,
        limits: &StepMacroLimits,
    ) -> Result<Vec<(String, Vec<String>)>, DeclError> {
        let (ctx, root_def) = prepare_expand_ctx(definitions, request, limits)?;

        let mut active_set: HashSet<&str> = HashSet::new();
        let mut macro_chain: Vec<String> = Vec::new();
        let mut seen_labels: HashSet<String> = HashSet::new();
        let mut out_labels: Vec<(String, Vec<String>)> = Vec::new();

        plan_labels_into(
            &ctx,
            root_def,
            request.args.len(),
            &request.call_label,
            0,
            &mut active_set,
            &mut macro_chain,
            &mut seen_labels,
            &mut out_labels,
        )?;

        Ok(out_labels)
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
