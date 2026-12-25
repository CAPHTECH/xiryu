//! `xiryu trace check --domain`: a trace of the full states of a declarative spec, in the names of its domain.
//!
//! The emitted `.xry` is renamed to the domain's names once, so that the check and its messages use them.
//! A trace may also use the emitted names, as in `trace refine --domain`.
use std::collections::{HashMap, HashSet};

use crate::annotations::SpecAnnotations;
use crate::cli::agent::{DOMAIN_DIFF_LEGEND, NO_CHANGE, TV_ONLY};
use crate::cnf::{BoolAst, DeclKind, Mode, Spec, Val};
use crate::conformance::{ConfErr, Names, Target};
use crate::py_text::py_strip;
use crate::trace_check::{check_states, CheckOptions, Fmt, PropMeta, TraceError};
use crate::trace_input::{
    int_digit_limit, int_literal, msg, parse_cex, parse_json_trace, parse_jsonl_trace, CexForm, ParsedTrace, RawStep, R,
};
use crate::trace_json::{encode_text, jrepr, Out, PyVal};

const CEX: CexForm = CexForm {
    titles: &["Counterexample (confirmed in domain terms):", "Counterexample lasso (confirmed in domain terms):"],
    legend: DOMAIN_DIFF_LEGEND,
    notes: &[TV_ONLY],
    after_result: &["[xiryu] Assurance:"],
};
/// How many full names an error about a shortened one lists.
const MAX_SUGGESTIONS: usize = 6;

/// A declarative spec whose translation passed validation.
pub struct TracedSpec {
    domain: String,
    obligations: usize,
    spec: Spec,
    names: Names,
    annotations: SpecAnnotations,
    props: Vec<PropMeta>,
}

fn rename_actions(node: &mut BoolAst, names: &HashMap<String, String>) {
    match node {
        BoolAst::ActionTaken { name, .. } => {
            if let Some(shown) = names.get(name) {
                name.clone_from(shown);
            }
        }
        BoolAst::Const(_) | BoolAst::Lit { .. } => {}
        BoolAst::Not(a) => rename_actions(a, names),
        BoolAst::And(xs) | BoolAst::Or(xs) => xs.iter_mut().for_each(|x| rename_actions(x, names)),
        BoolAst::Imp(a, b) | BoolAst::Iff { lhs: a, rhs: b, .. } => {
            rename_actions(a, names);
            rename_actions(b, names);
        }
    }
}

/// The spec with the names that users see.
fn renamed(mut spec: Spec, names: &Names) -> Spec {
    for (i, d) in spec.decls.iter_mut().enumerate() {
        d.name.clone_from(&names.vars[i]);
        if let Target::Enum { shown, .. } = &names.targets[i] {
            d.values = shown.iter().cloned().map(Val::Enum).collect();
        }
    }
    let actions: HashMap<String, String> =
        spec.actions.iter().map(|a| a.name.clone()).zip(names.actions.iter().cloned()).collect();
    for (a, shown) in spec.actions.iter_mut().zip(&names.actions) {
        a.name.clone_from(shown);
        rename_actions(&mut a.guard, &actions);
        rename_actions(&mut a.effect, &actions);
    }
    let pairs = spec.always_eventuallies.iter_mut().chain(&mut spec.compassions).flat_map(|(a, b)| [a, b]);
    let single = [
        &mut spec.inits,
        &mut spec.rules,
        &mut spec.transitions,
        &mut spec.forbids,
        &mut spec.eventuallies,
        &mut spec.justices,
    ];
    single.into_iter().flatten().chain(pairs).for_each(|n| rename_actions(n, &actions));
    spec
}

/// The declared properties, in the order of the emitted spec. The first `forbid`s can be the domain's defaults.
fn properties(spec: &Spec, annotations: &SpecAnnotations, defaults: &[String]) -> Result<Vec<PropMeta>, ConfErr> {
    let groups = [
        ("forbid", "F", spec.forbids.len()),
        ("eventually", "E", spec.eventuallies.len()),
        ("always_eventually", "AE", spec.always_eventuallies.len()),
    ];
    let mut out = vec![];
    for (kind, prefix, n) in groups {
        if annotations.property_lines.keys().any(|(g, i)| g == kind && *i >= n) {
            return ConfErr::fail(format!("declared `{kind}` properties do not match the emitted `.xry` (no verdict)"));
        }
        for index in 0..n {
            let (file, line, body) = match annotations.property_lines.get(&(kind.to_owned(), index)) {
                Some(at) => (at.file.clone(), Some(at.line), at.text.clone()),
                None => match defaults.get(index).filter(|_| kind == "forbid") {
                    Some(text) => (None, None, text.clone()),
                    None => {
                        return ConfErr::fail(format!(
                            "declared `{kind}` properties do not match the emitted `.xry` (no verdict)"
                        ))
                    }
                },
            };
            let positional_id = format!("{prefix}{}", index + 1);
            out.push(PropMeta { file, line, positional_id, kind, index, body, is_inv: false });
        }
    }
    Ok(out)
}

/// The longest of `names` that `text` starts with, if one of `ends` or the end of the text follows it.
fn longest<'a>(text: &str, names: impl Iterator<Item = &'a str>, ends: &[&str]) -> Option<&'a str> {
    names
        .filter(|n| text.strip_prefix(n).is_some_and(|r| r.is_empty() || ends.iter().any(|e| r.starts_with(e))))
        .max_by_key(|n| n.len())
}

impl TracedSpec {
    pub fn new(
        domain: &str,
        obligations: usize,
        spec: Spec,
        names: Names,
        annotations: SpecAnnotations,
        default_forbids: &[String],
    ) -> Result<Self, ConfErr> {
        let props = properties(&spec, &annotations, default_forbids)?;
        let spec = renamed(spec, &names);
        Ok(Self { domain: domain.to_owned(), obligations, spec, names, annotations, props })
    }

    /// The report (without `scope` / `unmodeled`) for a trace.
    pub fn check(&self, trace_text: &str, opts: CheckOptions) -> Result<Out, TraceError> {
        let run = || -> R<Out> {
            let parsed = match opts.fmt {
                Fmt::Json => parse_json_trace(trace_text)?,
                Fmt::Jsonl => parse_jsonl_trace(trace_text)?,
                Fmt::Cex => {
                    parse_cex(&encode_text(trace_text), &CEX, |prev, diff, body, ln| self.cex_step(prev, diff, body, ln))?
                }
            };
            self.steps_covered(&parsed)?;
            check_states(&self.spec, &self.props, &self.annotations, &self.shown(parsed)?, false, opts)
        };
        let mut report = run().map_err(TraceError::from)?;
        if let Out::Obj(items) = &mut report {
            items.push(("spec_domain", Out::Str(self.domain.clone())));
            items.push(("tv_obligations_checked", Out::Int(self.obligations as i64)));
        }
        Ok(report)
    }

    /// Check a structured JSON / JSONL log projected through a `xiryu-trace-map/v1` TOML file.
    pub fn check_mapped(
        &self,
        trace_text: &str,
        map_text: &str,
        map_source: &str,
        cli_require_actions: &[String],
        opts: CheckOptions,
    ) -> Result<Out, TraceError> {
        let map = crate::trace_map::TraceMap::load(map_text, map_source, &self.names, cli_require_actions)?;
        let ltl = crate::trace_input::is_ltl(self.spec.mode);
        let mut report = map.check_with(trace_text, &self.names, ltl, opts, |parsed, run_opts| {
            self.steps_covered(parsed)?;
            let copied = ParsedTrace {
                steps: parsed
                    .steps
                    .iter()
                    .map(|s| RawStep { state: s.state.clone(), action: s.action.clone() })
                    .collect(),
                loop_start: parsed.loop_start.clone(),
            };
            check_states(&self.spec, &self.props, &self.annotations, &self.shown(copied)?, false, run_opts)
        })?;
        if let Out::Obj(items) = &mut report {
            items.push(("spec_domain", Out::Str(self.domain.clone())));
            items.push(("tv_obligations_checked", Out::Int(self.obligations as i64)));
        }
        Ok(report)
    }

    /// A spec with `steps 0` is about single states. Its translation is validated without the transitions.
    fn steps_covered(&self, parsed: &ParsedTrace) -> R<()> {
        if self.spec.mode == Mode::Bmc && self.spec.steps == 0 && parsed.steps.len() > 1 {
            return msg(format!(
                "the spec has `steps 0`, so only a trace of one state can be checked, and this one has {}; use `steps >= 1`",
                parsed.steps.len()
            ));
        }
        Ok(())
    }

    /// The trace with every known name as users see it. The check reports the unknown ones.
    fn shown(&self, parsed: ParsedTrace) -> R<ParsedTrace> {
        let mut steps = Vec::with_capacity(parsed.steps.len());
        for (t, step) in parsed.steps.into_iter().enumerate() {
            let mut seen: HashMap<usize, String> = HashMap::new();
            let mut state = Vec::with_capacity(step.state.len());
            for (given, value) in step.state {
                let Some(&i) = self.names.var_in.get(&given) else {
                    state.push((given, value));
                    continue;
                };
                if let Some(first) = seen.insert(i, given.clone()) {
                    return msg(format!("step {t}: {} and {} name the same variable", jrepr(&first), jrepr(&given)));
                }
                let target = &self.names.targets[i];
                let known = match (target, &value) {
                    (Target::Enum { shown, .. }, PyVal::Str(s)) => target.lookup(s).map(|k| shown[k].clone()),
                    _ => None,
                };
                let value = known.map_or(value, PyVal::Str);
                state.push((self.names.vars[i].clone(), value));
            }
            let action = step.action.map(|a| self.action(&a, &format!("step {t}"))).transpose()?;
            steps.push(RawStep { state, action });
        }
        Ok(ParsedTrace { steps, loop_start: parsed.loop_start })
    }

    fn action(&self, given: &str, at: &str) -> R<String> {
        if let Some(&i) = self.names.action_in.get(given) {
            return Ok(self.names.actions[i].clone());
        }
        // The actor or the slot is missing, or given to an action that has none.
        let bare = |s: &str| [" by ", "__", "("].iter().filter_map(|sep| s.find(sep)).min().unwrap_or(s.len());
        let close: Vec<&String> =
            self.names.actions.iter().filter(|name| name[..bare(name)] == given[..bare(given)]).collect();
        let hint = match close.len() {
            0 => String::new(),
            n => {
                let some: Vec<String> = close.iter().take(MAX_SUGGESTIONS).map(|f| jrepr(f)).collect();
                let more = if n > some.len() { format!(" and {} more", n - some.len()) } else { String::new() };
                format!("; the spec has {}{more}", some.join(", "))
            }
        };
        msg(format!("{at}: undeclared action {}{hint}", jrepr(given)))
    }

    /// One `Step N:` line of a counterexample, after the number.
    fn cex_step(&self, prev: Option<&RawStep>, diff: bool, body: &str, ln: usize) -> R<RawStep> {
        let at = format!("--from-cex line {ln}");
        let mut rest = py_strip(body);
        let mut action = None;
        if let Some((label, tail)) = rest.strip_prefix("--").and_then(|r| r.split_once("-->")) {
            if prev.is_none() {
                return msg(format!("{at}: step 0 must not name a transition"));
            }
            rest = py_strip(tail);
            action = match label.split(" | ").collect::<Vec<_>>()[..] {
                [one] => Some(self.action(one, &at)?),
                // `check` lists every transition that fits. The check of the trace looks for one again.
                ref several => {
                    for one in several {
                        self.action(one, &at)?;
                    }
                    None
                }
            };
        } else if prev.is_some() {
            return msg(format!("{at}: expected `--transition-->`, got {}", jrepr(rest)));
        }
        let changed = if diff && prev.is_some() && rest == NO_CHANGE { vec![] } else { self.cex_fields(rest, &at)? };
        let mut state = match prev.filter(|_| diff) {
            Some(p) => p.state.clone(),
            None => vec![],
        };
        for (i, value) in changed {
            let name = &self.names.vars[i];
            match state.iter_mut().find(|(k, _)| k == name) {
                Some(slot) => slot.1 = value,
                None => state.push((name.clone(), value)),
            }
        }
        // The check would also report this, without the line.
        if let Some(d) = self.spec.decls.iter().find(|d| !state.iter().any(|(k, _)| *k == d.name)) {
            return msg(format!("{at}: missing variable {}", jrepr(&d.name)));
        }
        Ok(RawStep { state, action })
    }

    /// `name=value` fields. `true={...}` holds the flags that are true and stands for all of them.
    fn cex_fields(&self, body: &str, at: &str) -> R<Vec<(usize, PyVal)>> {
        let known = || self.names.var_in.keys().map(String::as_str);
        let mut out: Vec<(usize, PyVal)> = vec![];
        let mut seen: HashSet<usize> = HashSet::new();
        let mut rest = body;
        if rest.is_empty() {
            return msg(format!("{at}: empty step state"));
        }
        while !rest.is_empty() {
            if let Some(mut flags) = rest.strip_prefix("true={") {
                let mut on: HashSet<usize> = HashSet::new();
                while let Some(name) = longest(flags, known(), &[", ", "}"]) {
                    let i = self.names.var_in[name];
                    if self.spec.decls[i].kind != DeclKind::Bool || !on.insert(i) {
                        return msg(format!("{at}: invalid true flag {}", jrepr(name)));
                    }
                    flags = &flags[name.len()..];
                    flags = flags.strip_prefix(", ").unwrap_or(flags);
                }
                let Some(tail) = flags.strip_prefix('}') else {
                    return msg(format!("{at}: undeclared flag at {}", jrepr(flags)));
                };
                for (i, d) in self.spec.decls.iter().enumerate().filter(|(_, d)| d.kind == DeclKind::Bool) {
                    if !seen.insert(i) {
                        return msg(format!("{at}: variable {} listed twice", jrepr(&d.name)));
                    }
                    out.push((i, PyVal::Bool(on.contains(&i))));
                }
                rest = tail;
            } else {
                let Some(name) = longest(rest, known(), &["="]).filter(|n| rest.len() > n.len()) else {
                    return msg(format!("{at}: undeclared variable at {}", jrepr(rest)));
                };
                let i = self.names.var_in[name];
                if !seen.insert(i) {
                    return msg(format!("{at}: variable {} listed twice", jrepr(name)));
                }
                rest = &rest[name.len() + 1..];
                let end = rest.find(' ').unwrap_or(rest.len());
                let raw = &rest[..end];
                let value = match self.spec.decls[i].kind {
                    DeclKind::Bool => return msg(format!("{at}: flag {} must be listed in `true={{...}}`", jrepr(name))),
                    // The check compares the value with the declared ones.
                    DeclKind::Enum => PyVal::Str(raw.to_owned()),
                    DeclKind::Int => {
                        let Some(n) = int_literal(raw) else {
                            return msg(format!("{at}: invalid integer {} for {}", jrepr(raw), jrepr(name)));
                        };
                        int_digit_limit(n.digits.len())?;
                        PyVal::Int(n)
                    }
                };
                out.push((i, value));
                rest = &rest[end..];
            }
            rest = match rest.strip_prefix(' ') {
                Some(r) if !r.is_empty() => r,
                None if rest.is_empty() => rest,
                _ => return msg(format!("{at}: malformed step at {}", jrepr(rest))),
            };
        }
        Ok(out)
    }
}
