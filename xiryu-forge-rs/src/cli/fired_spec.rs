//! Loading a spec with its observation contract, for the commands that fire its actions.
use std::path::Path;

use xiryu_decl_ir::expr::resolve_includes;
use xiryu_decl_ir::{DeclarativeSchema, DeclarativeSpec, SourceLine};

use super::read_utf8_file;
use super::tools::{domains_dir_if_present, find_cadical, find_kernel, resolve_schema_source_arg, templates_dir_if_present, CliErr};
use crate::annotations::{read_dsl_annotations, read_xry_annotations, DslAnnotationError, SpecAnnotations, TargetAnnotation};
use crate::cnf::Spec;
use crate::conformance::{ConfErr, Domain, Model, Names, Obs};
use crate::sha256::sha256_hex;
use crate::solver::SolverConfig;
use crate::trace_domain::TracedSpec;
use crate::xry_parser::{parse_with_metadata, ActionMetadata, XryLine, MAX_CLAUSES_PER_TRANSITION};

const ROLE_KEY: &str = "x.conformance.role";
const ROLES: [&str; 3] = ["input", "internal", "env"];

/// The role an annotation gives an action.
fn role(ann: Option<&TargetAnnotation>, shown: &str) -> Result<String, ConfErr> {
    let given = ann.and_then(|a| a.ext.iter().find(|(k, _)| k == ROLE_KEY)).map_or("input", |(_, v)| v.as_str());
    if ROLES.contains(&given) {
        return Ok(given.to_owned());
    }
    ConfErr::fail(format!("action `{shown}`: `#: {ROLE_KEY}: {given}` must be one of {}", ROLES.join(", ")))
}

fn without_role_suffix(label: &str) -> &str {
    label.rsplit_once(" by ").map_or(label, |(b, _)| b)
}

/// `close__0_1` or `close__k0_1` without the generated suffix.
fn stem(label: &str) -> Option<&str> {
    let digits = |s: &str| !s.is_empty() && s.bytes().all(|b| b.is_ascii_digit());
    // The shortest stem: the first `__` from which everything is a generated suffix.
    label.match_indices("__").filter(|(i, _)| *i > 0).find_map(|(i, _)| {
        let tail = &label[i + 2..];
        let generated = match tail.strip_prefix('k') {
            Some(k) => k.split('_').all(digits),
            None => tail.split("__").all(digits),
        };
        generated.then_some(&label[..i])
    })
}

/// The annotation of the transition or action an expanded label comes from.
fn source_annotation<'a>(anns: &'a SpecAnnotations, label: &str, labels: &[&str]) -> Option<&'a TargetAnnotation> {
    let base = without_role_suffix(label);
    let head = base.split_once('(').map(|(h, _)| h);
    let found = [Some(label), Some(base), head].into_iter().flatten().find_map(|n| anns.by_action.get(n));
    found.or_else(|| stem(base).filter(|s| !labels.contains(s)).and_then(|s| anns.by_action.get(s)))
}

/// The text of a spec, with the folder and the file name `include` lines and messages refer to.
#[derive(Clone, Copy)]
pub(super) struct Source<'a> {
    pub text: &'a str,
    pub base: Option<&'a Path>,
    pub name: Option<&'a str>,
}

/// What the translation of a declarative spec adds.
pub(super) struct Translated {
    pub xry: String,
    pub obligations: usize,
    /// Shown and emitted name per action.
    pub mapping: Vec<(String, String)>,
}

pub(super) struct Loaded {
    pub model: Model,
    pub obs: Obs,
    pub translated: Option<Translated>,
}

/// A parsed spec with its lines and what the parser found out about each action.
pub(super) struct Parsed {
    pub spec: Spec,
    pub actions: Vec<ActionMetadata>,
    pub lines: Vec<SourceLine>,
}

impl Parsed {
    /// Per action, the variables it leaves unchanged automatically.
    pub fn frames(&self) -> Vec<Vec<String>> {
        self.actions.iter().map(|m| m.frame.clone()).collect()
    }
    /// Names and roles of the actions of a core spec.
    pub fn xry(&self, Source { text, base, name }: Source<'_>) -> Result<(Names, Vec<String>), ConfErr> {
        let anns = read_xry_annotations(text, base, name, &self.spec).map_err(|e| ConfErr::Annotation(e.to_string()))?;
        let names = Names::xry(&self.spec);
        let each = self.spec.actions.iter().zip(&names.actions);
        let roles = each.map(|(a, shown)| role(anns.by_action.get(&a.name), shown)).collect::<Result<_, _>>()?;
        Ok((names, roles))
    }
}

pub(super) fn parse_spec(Source { text, base, name }: Source<'_>) -> Result<Parsed, ConfErr> {
    let resolved = resolve_includes(text, "include", true, base, name).map_err(|e| CliErr::spec(e.message))?;
    let shown: Vec<XryLine<'_>> =
        resolved.iter().map(|l| XryLine { text: &l.text, file: l.file.as_deref(), line_no: l.line_no }).collect();
    let mut actions = vec![];
    let spec = parse_with_metadata(&shown, MAX_CLAUSES_PER_TRANSITION, Some(&mut actions)).map_err(CliErr::spec)?;
    Ok(Parsed { spec, actions, lines: resolved })
}

/// The declarative domain `name` of `command`.
pub(super) fn schema(command: &str, name: &str) -> Result<DeclarativeSchema, ConfErr> {
    xiryu_decl_ir::schema::load_declarative_schema_from_source(
        &resolve_schema_source_arg(name),
        domains_dir_if_present().as_deref(),
        templates_dir_if_present().as_deref(),
    )
    .map_err(|e| ConfErr::msg(format!("{command} --domain supports declarative .toml DSFLs: {}", e.message)))
}

pub(super) fn translate(schema: &DeclarativeSchema, Source { text, base, name }: Source<'_>)
    -> Result<(DeclarativeSpec, String), ConfErr> {
    use xiryu_decl_ir::parser::{parse_declarative_spec, ParseOptions};
    let opts = ParseOptions { base_dir: base, source_name: name, ..Default::default() };
    let decl = parse_declarative_spec(schema, text, &opts).map_err(|e| CliErr::spec(e.message))?;
    let xry = xiryu_decl_xry::emit_xry(&decl);
    Ok((decl, xry))
}

/// Compile a declarative spec and validate its translation, transitions included (1-step DRAT).
fn compile(schema: &DeclarativeSchema, source: Source<'_>)
    -> Result<(DeclarativeSpec, String, usize), ConfErr> {
    use crate::tv::{validate_translation_for, TvScope};
    let (decl, xry) = translate(schema, source)?;
    let spec = crate::xry_parser::parse_xry_spec(&xry).map_err(CliErr::spec)?;
    let sem = xiryu_decl_semantics::build_semantics(&decl).map_err(|e| CliErr::spec(e.message))?;
    let (sem, _) = crate::decl::sem_object_to_tv(&sem).map_err(CliErr::msg)?;
    let cfg = SolverConfig {
        cadical: find_cadical()?,
        kernel: find_kernel("XIRYU_KERNEL", "xiryu-kernel")?,
        threads: std::thread::available_parallelism().map_or(1, |v| v.get().min(16)),
        skip_protocol_check: false,
        cancel: None,
        parent_cancel: None,
    };
    let tv = validate_translation_for(&cfg, &sem, &spec, TvScope::IncludeTransitions).map_err(|e| CliErr::msg(e.message()))?;
    let source = source.name.unwrap_or("<spec>");
    match tv.failure(source, &schema.name) {
        None => Ok((decl, xry, tv.obligations_checked())),
        Some(why) => ConfErr::fail(why),
    }
}

fn dsl_annotations(schema: &DeclarativeSchema, Source { text, base, name }: Source<'_>) -> Result<SpecAnnotations, ConfErr> {
    read_dsl_annotations(text, schema, base, name).map_err(|e| match e {
        DslAnnotationError::Spec(e) => CliErr::spec(e.message).into(),
        DslAnnotationError::Annotation(e) => ConfErr::Annotation(e.to_string()),
    })
}

/// A declarative spec for traces of its full states, with its translation validated.
pub(super) fn traced(domain: &str, source: Source<'_>) -> Result<TracedSpec, ConfErr> {
    let schema = schema("trace check", domain)?;
    let name = source.name.unwrap_or("<spec>");
    let (decl, xry, obligations) = compile(&schema, source)?;
    if decl.mode == "bmc" && decl.steps == 0 {
        return ConfErr::fail(format!(
            "trace check --domain: {name} has `steps 0`, so it is a check of single states without the steps that a \
             trace takes; use `steps >= 1` (no verdict)"
        ));
    }
    let spec = crate::xry_parser::parse_xry_spec(&xry).map_err(CliErr::spec)?;
    let names = Names::domain(&decl, &spec)?;
    let annotations = dsl_annotations(&schema, source)?;
    TracedSpec::new(domain, obligations, spec, names, annotations, &schema.defaults_forbids)
}

/// Load a spec, as a declarative one of `schema` if given, with its observation contract. `what`: who needs it.
pub(super) fn load(what: &str, source: Source<'_>, schema: Option<&DeclarativeSchema>, (obs_text, obs_name): (&str, &str))
    -> Result<Loaded, ConfErr> {
    let name = source.name;
    let (parsed, names, roles, translated) = if let Some(schema) = schema {
        let (decl, xry, obligations) = compile(schema, source)?;
        let parsed = parse_spec(Source { text: &xry, base: None, name })?;
        let names = Names::domain(&decl, &parsed.spec)?;
        let anns = dsl_annotations(schema, source)?;
        let labels: Vec<&str> = names.actions.iter().map(|l| without_role_suffix(l)).collect();
        let roles = names.actions.iter().map(|l| role(source_annotation(&anns, l, &labels), l)).collect::<Result<_, _>>()?;
        let mapping = names.actions.iter().cloned().zip(parsed.spec.actions.iter().map(|a| a.name.clone())).collect();
        (parsed, names, roles, Some(Translated { xry, obligations, mapping }))
    } else {
        let parsed = parse_spec(source)?;
        let (names, roles) = parsed.xry(source)?;
        (parsed, names, roles, None)
    };
    if parsed.spec.actions.is_empty() {
        return Err(ConfErr::Unsupported(format!("{what} needs a spec with named `action` declarations (it fires actions)")));
    }
    let obs = Obs::load(obs_text, obs_name, &names)?;
    let model = Model::new(&parsed.spec, names, roles, &parsed.frames(), obs.order(), obs.hidden.clone())?;
    Ok(Loaded { model, obs, translated })
}

/// The text of the domain file, or of the template built into this binary.
pub(super) fn schema_text(schema: &DeclarativeSchema) -> Result<String, ConfErr> {
    let path = schema.path.to_string_lossy();
    let builtin = path.strip_prefix("<builtin:").and_then(|p| p.strip_suffix(".toml>"));
    match builtin.and_then(xiryu_decl_ir::templates::builtin_template) {
        Some(t) => Ok(t.to_owned()),
        None => Ok(read_utf8_file(&schema.path)?),
    }
}

/// The digests that tie a plan to its inputs.
pub(super) fn identity(domain: &str, spec: &str, obs: &str, xry: &str) -> Vec<(&'static str, String)> {
    let texts = [("domain", domain), ("spec", spec), ("obs", obs), ("model", xry)];
    texts.map(|(k, v)| (k, sha256_hex(v.as_bytes()))).to_vec()
}

/// The domain part of a report.
pub(super) fn describe(name: &str, schema: &DeclarativeSchema, spec: &str, obs: &str, t: Translated) -> Result<Domain, ConfErr> {
    let identity = identity(&schema_text(schema)?, spec, obs, &t.xry);
    Ok(Domain { name: name.to_owned(), identity, obligations: t.obligations, mapping: t.mapping })
}

/// A declarative spec ready for plans.
pub(super) struct Planned {
    pub model: Model,
    pub obs: Obs,
    pub domain: Domain,
}

/// Load the texts of a declarative spec and its observation contract.
pub(super) fn planned(domain: &str, source: Source<'_>, obs: (&str, &str)) -> Result<Planned, ConfErr> {
    let schema = schema("test plan", domain)?;
    let Loaded { model, obs: contract, translated } = load("test plan", source, Some(&schema), obs)?;
    let Some(t) = translated else { return ConfErr::fail("internal error: a declarative spec without a translation") };
    Ok(Planned { model, obs: contract, domain: describe(domain, &schema, source.text, obs.0, t)? })
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn generated_suffixes() {
        for (label, want) in [("step__0", Some("step")), ("a__k0_1", Some("a")), ("a__0__1", Some("a")), ("a__b", None), ("a", None), ("a__0_1", None)] {
            assert_eq!(stem(label), want, "{label}");
        }
    }

    #[test]
    fn repeated_enabledness_costs_the_same_again() -> Result<(), String> {
        let text = "mode bmc\nsteps 1\nvar x\nvar y\ninit not x and not y\nassume not y\n\
                    action copy: true => next.y == x\naction clear: true => not next.y\nforbid y\n";
        let obs = "schema = \"xiryu-obs/v1\"\n[map]\nx = \"$.x\"\ny = \"$.y\"\n";
        let loaded = load("test", Source { text, base: None, name: None }, None, (obs, "obs"));
        let mut m = loaded.map_err(|_| "the spec does not load")?.model;
        for (x, action, expected) in [(0, 0, true), (1, 0, false), (1, 1, true)] {
            let start = m.left();
            let ask = |m: &mut Model| m.can_fire(action, &vec![x, 0]).map_err(|_| "no answer");
            assert_eq!(ask(&mut m)?, expected);
            let cost = start - m.left();
            assert!(cost > 0);
            assert_eq!((ask(&mut m)?, start - m.left()), (expected, 2 * cost));
        }
        // Running out is no answer, also for a question asked before.
        assert!(m.aside(&mut 0, |m| m.can_fire(0, &vec![1, 0])).is_err());
        Ok(())
    }
}
