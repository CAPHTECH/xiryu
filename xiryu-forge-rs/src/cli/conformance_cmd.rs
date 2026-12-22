//! `xiryu conformance`: drive an implementation (`--cmd`) or write the action contracts of a spec (`--export-contracts`).
use std::path::Path;
use std::process::ExitCode;

use xiryu_decl_ir::expr::resolve_includes;
use xiryu_decl_ir::{DeclarativeSchema, DeclarativeSpec, SourceLine};

use super::tools::{domains_dir_if_present, find_cadical, find_kernel, resolve_schema_source_arg,
                   split_llm_cmd, templates_dir_if_present, CliErr, VERSION};
use super::{help_scan, include_base_for_path, parse_int_text, py_path_str, read_utf8_file, trace_cmd};
use crate::annotations::{read_dsl_annotations, read_xry_annotations, DslAnnotationError, SpecAnnotations, TargetAnnotation};
use crate::cnf::Spec;
use crate::meta_common::printable;
use crate::conformance::{contracts, drive, pbt, ConfErr, Context, Domain, Input, Model, Names, Obs, Plan, Settings, Strategy};
use crate::py_text::py_repr;
use crate::sha256::sha256_hex;
use crate::solver::SolverConfig;
use crate::xry_parser::{parse_with_metadata, ActionMetadata, XryLine, MAX_CLAUSES_PER_TRANSITION};

const ROLE_KEY: &str = "x.conformance.role";
const ROLES: [&str; 3] = ["input", "internal", "env"];

#[derive(Default)]
struct Args {
    files: Vec<String>,
    domain: Option<String>,
    cmd: Option<String>,
    export: Option<String>,
    plan: Option<String>,
    pbt: Option<String>,
    strategy: Option<String>,
    mutation_action: Option<String>,
    reference: Option<String>,
    shrink_budget: Option<i64>,
    episodes: Option<i64>,
    depth: Option<i64>,
    seed: Option<i64>,
    timeout: Option<f64>,
    parallel_rate: Option<f64>,
    check_properties: bool,
    require_enabled: bool,
    no_check_init: bool,
    coverage: bool,
    json_out: Option<String>,
    json: bool,
    /// The text of the last numeric option.
    number: Option<String>,
}

/// The value looks like an option, not like a negative number or a text with spaces.
fn optionlike(v: &str) -> bool {
    v.len() > 1 && v.starts_with('-') && !v.contains(' ') && !help_scan::is_negative_number(v)
}

fn parse(argv: &[String]) -> Result<Args, ConfErr> {
    let mut a = Args::default();
    let mut it = argv.iter();
    let mut only_files = false;
    while let Some(arg) = it.next() {
        if only_files || !optionlike(arg) {
            a.files.push(arg.clone());
            continue;
        }
        if arg == "--" {
            only_files = true;
            continue;
        }
        let (name, inline) = arg.split_once('=').map_or((arg.as_str(), None), |(n, v)| (n, Some(v.to_owned())));
        let flag = match name {
            "--check-properties" => Some(&mut a.check_properties),
            "--require-enabled" => Some(&mut a.require_enabled),
            "--no-check-init" => Some(&mut a.no_check_init),
            "--require-action-coverage" => Some(&mut a.coverage),
            "--json" => Some(&mut a.json),
            _ => None,
        };
        if let Some(f) = flag {
            if let Some(v) = inline {
                return ConfErr::fail(format!("argument {name}: ignored explicit argument {}", py_repr(&v)));
            }
            *f = true;
            continue;
        }
        let text = match name {
            "--domain" => &mut a.domain,
            "--cmd" => &mut a.cmd,
            "--export-contracts" => &mut a.export,
            "--plan" => &mut a.plan,
            "--pbt" => &mut a.pbt,
            "--pbt-strategy" => &mut a.strategy,
            "--mutation-action" => &mut a.mutation_action,
            "--reference-cmd" => &mut a.reference,
            "--json-out" => &mut a.json_out,
            "--shrink-budget" | "--episodes" | "--depth" | "--seed" | "--timeout" | "--parallel-rate" => &mut a.number,
            _ => return ConfErr::fail(format!("unrecognized arguments: {arg}")),
        };
        let Some(value) = inline.or_else(|| it.next().filter(|v| !optionlike(v)).cloned()) else {
            return ConfErr::fail(format!("argument {name}: expected one argument"));
        };
        *text = Some(value.clone());
        let whole = || parse_int_text(&value).ok_or_else(|| ConfErr::msg(format!("argument {name}: invalid int value: {}", py_repr(&value))));
        let real = || help_scan::py_float(&value).ok_or_else(|| ConfErr::msg(format!("argument {name}: invalid float value: {}", py_repr(&value))));
        match name {
            "--shrink-budget" => a.shrink_budget = Some(whole()?),
            "--episodes" => a.episodes = Some(whole()?),
            "--depth" => a.depth = Some(whole()?),
            "--seed" => a.seed = Some(whole()?),
            "--timeout" => a.timeout = Some(real()?),
            "--parallel-rate" => a.parallel_rate = Some(real()?),
            "--pbt-strategy" if !["random", "coverage", "mutation"].contains(&value.as_str()) => {
                return ConfErr::fail(format!(
                    "argument --pbt-strategy: invalid choice: {} (choose from random, coverage, mutation)", py_repr(&value)
                ));
            }
            _ => {}
        }
    }
    match (&a.cmd, &a.export, a.files.len()) {
        (_, _, 0) => ConfErr::fail("the following arguments are required: SPEC"),
        (_, _, 3..) => ConfErr::fail(format!("unrecognized arguments: {}", a.files[2..].join(" "))),
        (None, None, _) => ConfErr::fail("one of the arguments --cmd --export-contracts is required"),
        (Some(_), Some(_), _) => ConfErr::fail("argument --export-contracts: not allowed with argument --cmd"),
        _ => Ok(a),
    }
}

/// Option combinations that have no meaning.
fn check(a: &Args) -> Result<(), ConfErr> {
    let blank = |v: &Option<String>| v.as_ref().is_none_or(|s| s.trim().is_empty());
    let parallel = a.parallel_rate.is_some_and(|r| r != 0.0);
    if a.strategy.is_some() && a.pbt.is_none() {
        return ConfErr::fail("--pbt-strategy requires --pbt");
    }
    if a.strategy.as_deref() == Some("mutation") {
        if a.mutation_action.as_ref().is_none_or(String::is_empty) || blank(&a.reference) {
            return ConfErr::fail("mutation requires --mutation-action and --reference-cmd");
        }
    } else if a.mutation_action.is_some() {
        return ConfErr::fail("--mutation-action requires --pbt-strategy mutation");
    }
    if a.reference.is_some() && (a.pbt.is_none() || blank(&a.reference)) {
        return ConfErr::fail("--reference-cmd requires --pbt and a nonempty command");
    }
    if a.plan.is_some() && (a.export.is_some() || a.episodes.is_some() || a.depth.is_some() || a.seed.is_some()) {
        return ConfErr::fail("--plan conflicts with --episodes, --depth, --seed and --export-contracts");
    }
    if a.pbt.is_some() {
        if a.export.is_some() || a.domain.is_none() || a.plan.is_some() || a.no_check_init || parallel {
            return ConfErr::fail("--pbt requires --cmd, --domain, reset checks, serial execution and no --plan");
        }
        if a.shrink_budget.is_some_and(|b| b != 0 && b < 2) {
            return ConfErr::fail("--shrink-budget must be 0 or at least 2");
        }
    } else if a.shrink_budget.is_some() {
        return ConfErr::fail("--shrink-budget requires --pbt");
    } else if a.plan.is_some() {
        if a.domain.is_none() || a.no_check_init || parallel || a.require_enabled {
            return ConfErr::fail("--plan requires --domain, reset checks, serial execution and case-specific policies");
        }
    } else if a.check_properties {
        return ConfErr::fail("--check-properties requires --plan or --pbt");
    } else if a.require_enabled && parallel {
        return ConfErr::fail("--require-enabled needs serial execution (--parallel-rate 0)");
    }
    Ok(())
}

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

struct Loaded {
    model: Model,
    obs: Obs,
    domain: Option<Domain>,
}

/// A parsed spec with its lines and what the parser found out about each action.
struct Parsed {
    spec: Spec,
    actions: Vec<ActionMetadata>,
    lines: Vec<SourceLine>,
}

impl Parsed {
    /// Per action, the variables it leaves unchanged automatically.
    fn frames(&self) -> Vec<Vec<String>> {
        self.actions.iter().map(|m| m.frame.clone()).collect()
    }
    /// Names and roles of the actions of a core spec.
    fn xry(&self, text: &str, base: Option<&Path>, name: Option<&str>) -> Result<(Names, Vec<String>), ConfErr> {
        let anns = read_xry_annotations(text, base, name, &self.spec).map_err(|e| ConfErr::Annotation(e.to_string()))?;
        let names = Names::xry(&self.spec);
        let each = self.spec.actions.iter().zip(&names.actions);
        let roles = each.map(|(a, shown)| role(anns.by_action.get(&a.name), shown)).collect::<Result<_, _>>()?;
        Ok((names, roles))
    }
}

fn parse_spec(text: &str, base: Option<&Path>, name: Option<&str>) -> Result<Parsed, ConfErr> {
    let resolved = resolve_includes(text, "include", true, base, name).map_err(|e| CliErr::spec(e.message))?;
    let shown: Vec<XryLine<'_>> =
        resolved.iter().map(|l| XryLine { text: &l.text, file: l.file.as_deref(), line_no: l.line_no }).collect();
    let mut actions = vec![];
    let spec = parse_with_metadata(&shown, MAX_CLAUSES_PER_TRANSITION, Some(&mut actions)).map_err(CliErr::spec)?;
    Ok(Parsed { spec, actions, lines: resolved })
}

fn schema(name: &str) -> Result<DeclarativeSchema, ConfErr> {
    xiryu_decl_ir::schema::load_declarative_schema_from_source(
        &resolve_schema_source_arg(name),
        domains_dir_if_present().as_deref(),
        templates_dir_if_present().as_deref(),
    )
    .map_err(|e| ConfErr::msg(format!("conformance --domain supports declarative .toml DSFLs: {}", e.message)))
}

/// The text of the domain file, or of the template built into this binary.
fn schema_text(schema: &DeclarativeSchema) -> Result<String, ConfErr> {
    let path = schema.path.to_string_lossy();
    let builtin = path.strip_prefix("<builtin:").and_then(|p| p.strip_suffix(".toml>"));
    match builtin.and_then(xiryu_decl_ir::templates::builtin_template) {
        Some(t) => Ok(t.to_owned()),
        None => Ok(read_utf8_file(&schema.path)?),
    }
}

fn translate(schema: &DeclarativeSchema, text: &str, base: Option<&Path>, name: Option<&str>)
    -> Result<(DeclarativeSpec, String), ConfErr> {
    use xiryu_decl_ir::parser::{parse_declarative_spec, ParseOptions};
    let opts = ParseOptions { base_dir: base, source_name: name, ..Default::default() };
    let decl = parse_declarative_spec(schema, text, &opts).map_err(|e| CliErr::spec(e.message))?;
    let xry = xiryu_decl_xry::emit_xry(&decl);
    Ok((decl, xry))
}

fn identity(domain: &str, spec: &str, obs: &str, xry: &str) -> Vec<(&'static str, String)> {
    let texts = [("domain", domain), ("spec", spec), ("obs", obs), ("model", xry)];
    texts.map(|(k, v)| (k, sha256_hex(v.as_bytes()))).to_vec()
}

/// The digests of the inputs as they are on disk now, files named by `include` and `extends` included.
fn identity_now(domain: &str, spec: &Path, obs: &Path) -> Result<Vec<(&'static str, String)>, ConfErr> {
    let (base, name) = include_base_for_path(spec);
    let (schema, text) = (schema(domain)?, read_utf8_file(spec)?);
    let (_, xry) = translate(&schema, &text, base.as_deref(), name.as_deref())?;
    Ok(identity(&schema_text(&schema)?, &text, &read_utf8_file(obs)?, &xry))
}

/// Compile a declarative spec and validate its translation, transitions included (1-step DRAT).
fn compile(schema: &DeclarativeSchema, text: &str, base: Option<&Path>, name: Option<&str>)
    -> Result<(DeclarativeSpec, String, usize), ConfErr> {
    use crate::tv::{validate_translation_for, TvScope};
    let (decl, xry) = translate(schema, text, base, name)?;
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
    let source = name.unwrap_or("<spec>");
    match tv.status {
        "PASS" => Ok((decl, xry, tv.obligations_checked())),
        "FAIL" => ConfErr::fail(format!(
            "DOMAIN MISMATCH: 1-step translation validation failed on {source} (declarative domain '{}'): {}", schema.name, tv.reason
        )),
        _ => ConfErr::fail(format!("translation validation did not complete on {source}: {}", tv.reason)),
    }
}

fn load(spec_path: &Path, spec_text: &str, obs_text: &str, obs_name: &str, domain: Option<(&str, &DeclarativeSchema, &str)>)
    -> Result<Loaded, ConfErr> {
    let (base, name) = include_base_for_path(spec_path);
    let (base, name) = (base.as_deref(), name.as_deref());
    let (parsed, names, roles, domain) = if let Some((shown, schema, domain_text)) = domain {
        let (decl, xry, obligations) = compile(schema, spec_text, base, name)?;
        let parsed = parse_spec(&xry, None, name)?;
        let names = Names::domain(&decl, &parsed.spec)?;
        let anns = read_dsl_annotations(spec_text, schema, base, name).map_err(|e| match e {
            DslAnnotationError::Spec(e) => CliErr::spec(e.message).into(),
            DslAnnotationError::Annotation(e) => ConfErr::Annotation(e.to_string()),
        })?;
        let labels: Vec<&str> = names.actions.iter().map(|l| without_role_suffix(l)).collect();
        let roles = names.actions.iter().map(|l| role(source_annotation(&anns, l, &labels), l)).collect::<Result<_, _>>()?;
        let domain = Domain {
            name: shown.to_owned(),
            obligations,
            mapping: names.actions.iter().cloned().zip(parsed.spec.actions.iter().map(|a| a.name.clone())).collect(),
            identity: identity(domain_text, spec_text, obs_text, &xry),
        };
        (parsed, names, roles, Some(domain))
    } else {
        let parsed = parse_spec(spec_text, base, name)?;
        let (names, roles) = parsed.xry(spec_text, base, name)?;
        (parsed, names, roles, None)
    };
    if parsed.spec.actions.is_empty() {
        return ConfErr::fail("conformance needs a spec with `action` declarations (the driver fires actions)");
    }
    let obs = Obs::load(obs_text, obs_name, &names)?;
    let model = Model::new(&parsed.spec, names, roles, &parsed.frames(), obs.order(), obs.hidden.clone())?;
    Ok(Loaded { model, obs, domain })
}

fn size(v: Option<i64>, default: usize) -> usize {
    // Out of range values are refused by the driver, which names the limits.
    v.map_or(default, |n| usize::try_from(n).unwrap_or(0))
}

/// `--export-contracts`: nothing is run or verified.
fn export(a: &Args, target: &str) -> Result<String, ConfErr> {
    if a.require_enabled {
        return ConfErr::fail("--require-enabled requires --cmd");
    }
    if a.domain.is_some() {
        return ConfErr::fail(
            "conformance --export-contracts does not support --domain \
             (emit the validated `.xry` via `xiryu check --domain D --emit-xry out.xry SPEC` first)",
        );
    }
    let label = a.files[0].as_str();
    if trace_cmd::is_stdin_target(label) {
        return ConfErr::fail("SPEC must be a file");
    }
    let text = read_utf8_file(Path::new(label))?;
    if a.files.len() > 1 {
        return ConfErr::fail("--export-contracts takes only SPEC (no OBS)");
    }
    if a.json || a.json_out.is_some() {
        return ConfErr::fail("--json / --json-out do not apply to --export-contracts (it writes JSON itself)");
    }
    let (base, name) = include_base_for_path(Path::new(label));
    let (base, name) = (base.as_deref(), name.as_deref());
    let parsed = parse_spec(&text, base, name)?;
    let (names, roles) = parsed.xry(&text, base, name)?;
    let order = (0..parsed.spec.decls.len()).collect();
    let model = Model::new(&parsed.spec, names, roles, &parsed.frames(), order, vec![])?;
    let doc = contracts::export(&parsed.spec, &parsed.lines, &parsed.actions, &model, label)?;
    let json = super::judgment::to_pretty_json(&doc);
    if target == "-" {
        return Ok(json);
    }
    trace_cmd::write_json_out(target, &json)?;
    let scope = super::agent::scope_line(
        "the spec's action pre/post-conditions as written, not verified by this command, not a proof",
        "whether the spec itself holds (run `xiryu check`), whether any code meets the contracts",
    );
    Ok(format!(
        "[conformance] Result: EXPORTED ({} action contract(s), {}) -> {}\n{scope}\n",
        model.len(), contracts::SCHEMA, printable(target)
    ))
}

fn run(a: &Args) -> Result<(u8, String), ConfErr> {
    check(a)?;
    if let Some(target) = &a.export {
        return Ok((0, export(a, target)?));
    }
    let command = |raw: &str, flag: &str| {
        split_llm_cmd(raw).map_err(|e| ConfErr::msg(format!("{flag} cannot be split into a command line ({e}): {}", py_repr(raw))))
    };
    let spec_arg = a.files[0].as_str();
    if trace_cmd::is_stdin_target(spec_arg) {
        return ConfErr::fail("SPEC must be a file");
    }
    let spec_path = Path::new(spec_arg);
    let spec_text = read_utf8_file(spec_path)?;
    let Some(obs_arg) = a.files.get(1) else {
        return ConfErr::fail("conformance --cmd needs OBS (the obs.toml projection)");
    };
    if trace_cmd::is_stdin_target(obs_arg) {
        return ConfErr::fail("OBS must be a file (stdin belongs to the protocol with the implementation)");
    }
    let argv = command(a.cmd.as_deref().unwrap_or(""), "--cmd")?;
    let reference = a.reference.as_deref().map(|r| command(r, "--reference-cmd")).transpose()?;
    let obs_text = read_utf8_file(Path::new(obs_arg))?;
    if let Some(dir) = &a.pbt {
        pbt::prepare(Path::new(dir), a.json_out.as_deref())?;
    }
    let schema = a.domain.as_deref().map(schema).transpose()?;
    let domain_text = schema.as_ref().map(schema_text).transpose()?;
    let domain = a.domain.as_deref().zip(schema.as_ref()).zip(domain_text.as_deref()).map(|((n, s), t)| (n, s, t));
    let Loaded { mut model, obs, domain } = load(spec_path, &spec_text, &obs_text, obs_arg, domain)?;
    let plan = match (&a.plan, &domain) {
        (Some(p), Some(d)) => Some(Plan::read(&read_utf8_file(Path::new(p))?, p, &d.name, &d.identity, &model)?),
        _ => None,
    };
    let strategy = match a.strategy.as_deref() {
        Some("coverage") => Strategy::Coverage,
        Some("mutation") => {
            let wanted = a.mutation_action.as_deref().unwrap_or("");
            let Some(i) = model.names.actions.iter().position(|n| n == wanted) else {
                return ConfErr::fail("--mutation-action must be a drivable public action");
            };
            Strategy::Mutation(i)
        }
        _ => Strategy::Random,
    };
    let set = Settings {
        episodes: size(a.episodes, 20),
        depth: size(a.depth, 8),
        seed: Some(a.seed.unwrap_or(0)),
        timeout: a.timeout.unwrap_or(10.0),
        check_init: !a.no_check_init,
        require_action_coverage: a.coverage,
        require_enabled: a.require_enabled || a.pbt.is_some(),
        parallel_rate: a.parallel_rate.unwrap_or(if a.require_enabled || a.pbt.is_some() || a.plan.is_some() { 0.0 } else { 0.25 }),
        check_properties: a.check_properties || a.pbt.is_some() || plan.as_ref().is_some_and(|p| p.check_properties),
        pbt: a.pbt.as_ref().map(|_| strategy),
    };
    let input = Input { obs: &obs, argv: &argv };
    let report = drive(&mut model, &input, plan.as_ref(), set)?;
    let cx = Context { domain: domain.as_ref(), version: VERSION };
    let (json, lines) = match (&a.pbt, &domain) {
        (Some(dir), Some(d)) => {
            let unchanged = || {
                let same = identity_now(&d.name, spec_path, Path::new(obs_arg))? == d.identity;
                if same { Ok(()) } else { ConfErr::fail("PBT inputs changed during reduction, regenerate the plan") }
            };
            let absolute = |p: &str| {
                std::path::absolute(py_path_str(Path::new(p))).map(|p| p.display().to_string())
                    .map_err(|e| ConfErr::msg(format!("cannot resolve {p}: {}", crate::py_text::py_strerror(&e))))
            };
            let (spec, obs_path) = (absolute(spec_arg)?, absolute(obs_arg)?);
            let mut session = pbt::Session {
                dir: dir.into(),
                model: &mut model,
                input,
                reference: reference.as_deref(),
                domain: d,
                cx: Context { domain: domain.as_ref(), version: VERSION },
                budget: size(a.shrink_budget, 30),
                unchanged: &unchanged,
            };
            let saved = session.save(&report, &spec, &obs_path)?;
            (saved.json, saved.lines)
        }
        _ => (report.json(&model, &cx), vec![]),
    };
    let pretty = || super::judgment::to_pretty_json(&json);
    if let Some(path) = a.json_out.as_deref().filter(|p| *p != "-") {
        trace_cmd::write_json_out(path, &pretty())?;
    }
    let out = if a.json {
        json.to_json_string() + "\n"
    } else if a.json_out.as_deref() == Some("-") {
        pretty()
    } else {
        report.text(&model, &cx, &lines)
    };
    Ok((report.code(), out))
}

/// `argv`: the words after `conformance`.
pub(super) fn cmd_conformance(argv: &[String]) -> ExitCode {
    if let Some(code) = help_scan::gate(argv, &help_scan::CONFORMANCE) {
        return code;
    }
    let result = parse(argv).and_then(|a| run(&a));
    crate::conformance::end_if_caught();
    match result {
        Ok((code, text)) => trace_cmd::write_stdout(&text).map_or_else(|e| e, |()| ExitCode::from(code)),
        Err(ConfErr::Msg(m)) => trace_cmd::fail("ERROR", &m),
        Err(ConfErr::Annotation(m)) => trace_cmd::fail("ANNOTATION ERROR", &m),
        Err(ConfErr::Cli(e)) => e.print_and_exit(),
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn parsed(line: &str) -> Result<Args, String> {
        parse(&line.split(' ').map(str::to_owned).collect::<Vec<_>>()).map_err(|e| match e {
            ConfErr::Msg(m) => m,
            e => format!("{e:?}"),
        })
    }

    #[test]
    fn command_lines() {
        for line in ["s o --cmd x --plan p", "s o --cmd=x --seed -3", "--export-contracts - s", "--cmd x -- s o", "s --cmd x --parallel-rate .5"] {
            assert!(parsed(line).is_ok(), "{line}");
        }
        for (line, want) in [
            ("--cmd x", "required: SPEC"), ("s o", "one of the arguments"), ("s --cmd x --export-contracts -", "not allowed with"),
            ("s o e --cmd x", "unrecognized arguments: e"), ("s o --cmd x --pla p", "unrecognized arguments: --pla"),
            ("s o --cmd x --plan", "--plan: expected one argument"), ("s o --cmd --json", "--cmd: expected one argument"),
            ("s o --cmd x --seed x", "invalid int value: 'x'"), ("s o --cmd x --timeout y", "invalid float value: 'y'"),
            ("s o --cmd x --pbt d --pbt-strategy z", "invalid choice: 'z'"), ("s o --cmd x --json=1", "ignored explicit argument '1'"),
        ] {
            let message = parsed(line).err().unwrap_or_default();
            assert!(message.contains(want), "{line}: {message}");
        }
    }

    #[test]
    fn generated_suffixes() {
        for (label, want) in [("step__0", Some("step")), ("a__k0_1", Some("a")), ("a__0__1", Some("a")), ("a__b", None), ("a", None), ("a__0_1", None)] {
            assert_eq!(stem(label), want, "{label}");
        }
    }
}
