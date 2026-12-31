//! `xiryu conformance`: drive an implementation (`--cmd`) or write the action contracts of a spec (`--export-contracts`).
use std::path::Path;
use std::process::ExitCode;

use super::fired_spec::{describe, identity, load, parse_spec, schema, schema_text, translate, Loaded, Source};
use super::options::{command, domain_file, emit, finish, keep_inputs, number, split, Kinds};
use super::tools::VERSION;
use super::{help_scan, include_base_for_path, py_path_str, read_utf8_file, trace_cmd};
use crate::tv::TvScope;
use crate::conformance::{contracts, drive_with_policy, pbt, ConfErr, Context, Input, Model, Plan, Settings, Strategy, Unit};
use crate::json::Json;
use crate::meta_common::printable;
use crate::py_text::py_repr;

const KINDS: Kinds = Kinds {
    flags: &["--check-properties", "--continue-on-violation", "--require-enabled", "--no-check-init", "--require-action-coverage", "--json"],
    valued: &[
        "--domain", "--cmd", "--export-contracts", "--plan", "--pbt", "--pbt-strategy", "--mutation-action", "--reference-cmd",
        "--json-out", "--shrink-budget", "--episodes", "--depth", "--seed", "--timeout", "--parallel-rate",
    ],
};

/// A command line. `test triage` fills one in for each run.
#[derive(Default)]
pub(super) struct Args {
    pub files: Vec<String>,
    pub domain: Option<String>,
    pub cmd: Option<String>,
    /// Pre-split argv (bypasses shell-style command splitting; used by `contract check`).
    pub cmd_argv: Option<Vec<String>>,
    pub export: Option<String>,
    pub plan: Option<String>,
    pub pbt: Option<String>,
    pub strategy: Option<String>,
    pub mutation_action: Option<String>,
    pub reference: Option<String>,
    pub shrink_budget: Option<i64>,
    pub episodes: Option<i64>,
    pub depth: Option<i64>,
    pub seed: Option<i64>,
    pub timeout: Option<f64>,
    pub parallel_rate: Option<f64>,
    pub check_properties: bool,
    pub continue_on_violation: bool,
    pub require_enabled: bool,
    pub no_check_init: bool,
    pub coverage: bool,
    pub json_out: Option<String>,
    pub json: bool,
    /// Gaps of unit tests to prefer; set by `test triage` only.
    pub unit: Option<Unit>,
}

fn parse(argv: &[String]) -> Result<Args, ConfErr> {
    let (files, options) = split(argv, &KINDS)?;
    let mut a = Args { files, ..Default::default() };
    for (name, value) in options {
        match name {
            "--check-properties" => a.check_properties = true,
            "--continue-on-violation" => a.continue_on_violation = true,
            "--require-enabled" => a.require_enabled = true,
            "--no-check-init" => a.no_check_init = true,
            "--require-action-coverage" => a.coverage = true,
            "--json" => a.json = true,
            "--domain" => a.domain = Some(value),
            "--cmd" => a.cmd = Some(value),
            "--export-contracts" => a.export = Some(value),
            "--plan" => a.plan = Some(value),
            "--pbt" => a.pbt = Some(value),
            "--mutation-action" => a.mutation_action = Some(value),
            "--reference-cmd" => a.reference = Some(value),
            "--json-out" => a.json_out = Some(value),
            "--shrink-budget" => a.shrink_budget = Some(number(name, &value)?),
            "--episodes" => a.episodes = Some(number(name, &value)?),
            "--depth" => a.depth = Some(number(name, &value)?),
            "--seed" => a.seed = Some(number(name, &value)?),
            "--timeout" => a.timeout = Some(number(name, &value)?),
            "--parallel-rate" => a.parallel_rate = Some(number(name, &value)?),
            _ if ["random", "coverage", "mutation"].contains(&value.as_str()) => a.strategy = Some(value),
            _ => {
                return ConfErr::fail(format!(
                    "argument --pbt-strategy: invalid choice: {} (choose from random, coverage, mutation)", py_repr(&value)
                ));
            }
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
    let domain = a.domain.as_deref().map(domain_file);
    let inputs: Vec<&str> = a.files.iter().chain(&a.plan).chain(&domain).map(String::as_str).collect();
    keep_inputs(&[("--json-out", a.json_out.as_deref()), ("--export-contracts", a.export.as_deref())], &inputs)?;
    if a.continue_on_violation && a.plan.is_none() {
        return ConfErr::fail("--continue-on-violation requires --plan");
    }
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

/// The digests of the inputs as they are on disk now, files named by `include` and `extends` included.
fn identity_now(domain: &str, spec: &Path, obs: &Path) -> Result<Vec<(&'static str, String)>, ConfErr> {
    let (base, name) = include_base_for_path(spec);
    let (schema, text) = (schema("conformance", domain)?, read_utf8_file(spec)?);
    let (_, xry) = translate(&schema, Source { text: &text, base: base.as_deref(), name: name.as_deref() }, TvScope::IncludeTransitions)?;
    Ok(identity(&schema_text(&schema)?, &text, &read_utf8_file(obs)?, &xry))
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
    let source = Source { text: &text, base: base.as_deref(), name: name.as_deref() };
    let parsed = parse_spec(source)?;
    let (names, roles) = parsed.xry(source)?;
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

pub(super) fn run(a: &Args) -> Result<(u8, String), ConfErr> {
    run_with_registry(
        a,
        &crate::verified_domain_registry::default_verified_domain_registry(),
    )
}

pub(super) fn run_with_registry(
    a: &Args,
    registry: &crate::verified_domain_impl::DefaultVerifiedDomainRegistry,
) -> Result<(u8, String), ConfErr> {
    check(a)?;
    if let Some(target) = &a.export {
        return Ok((0, export(a, target)?));
    }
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
    let argv = match &a.cmd_argv {
        Some(v) => v.clone(),
        None => command(a.cmd.as_deref().unwrap_or(""), "--cmd")?,
    };
    let reference = a.reference.as_deref().map(|r| command(r, "--reference-cmd")).transpose()?;
    let obs_text = read_utf8_file(Path::new(obs_arg))?;
    if let Some(dir) = &a.pbt {
        pbt::prepare(Path::new(dir), a.json_out.as_deref())?;
    }
    let vdom = crate::verified_domain_registry::resolve_verified_domain(
        registry,
        a.domain.as_deref(),
        Some(spec_path),
    );
    let (base, name) = include_base_for_path(spec_path);
    let source = Source { text: &spec_text, base: base.as_deref(), name: name.as_deref() };
    let (schema, mut model, obs, domain, tier2_domain) = if let Some(dom) = vdom {
        let cfg = crate::solver::SolverConfig {
            cadical: super::tools::find_cadical()?,
            kernel: super::tools::find_kernel("XIRYU_KERNEL", "xiryu-kernel")?,
            threads: std::thread::available_parallelism().map_or(1, |v| v.get().min(16)),
            skip_protocol_check: false,
            cancel: None,
            parent_cancel: None,
        };
        let loaded = crate::verified_domain_registry::load_verified_domain_model(
            registry,
            crate::verified_domain_spec::VerifiedDomainCommand::Conformance,
            dom.name(),
            &spec_text,
            spec_arg,
            &cfg,
        )
        .map_err(|e| ConfErr::Msg(e.to_string()))?;
        let parsed = parse_spec(Source { text: &loaded.xry_text, base: None, name: Some(spec_arg) })?;
        let names = crate::conformance::Names::domain(&loaded.bundle.decl, &parsed.spec)?;
        let roles = vec!["input".to_owned(); names.actions.len()];
        let mapping = names
            .actions
            .iter()
            .cloned()
            .zip(parsed.spec.actions.iter().map(|act| act.name.clone()))
            .collect();
        let obs = crate::conformance::Obs::load(&obs_text, obs_arg, &names)?;
        let model = Model::new(&parsed.spec, names, roles, &parsed.frames(), obs.order(), obs.hidden.clone())?;
        let ident = identity(&loaded.domain_name, &spec_text, &obs_text, &loaded.xry_text);
        let d = crate::conformance::Domain {
            name: loaded.domain_name.clone(),
            identity: ident,
            obligations: loaded.tv_obligations,
            mapping,
        };
        (None, model, obs, Some(d), Some(loaded.domain_name))
    } else {
        let schema = a.domain.as_deref().map(|d| schema("conformance", d)).transpose()?;
        let Loaded { model, obs, translated } = load("conformance", source, schema.as_ref(), (&obs_text, obs_arg))?;
        let domain = match (&a.domain, &schema, translated) {
            (Some(name), Some(schema), Some(t)) => Some(describe(name, schema, &spec_text, &obs_text, t)?),
            _ => None,
        };
        (schema, model, obs, domain, None)
    };
    if let (Some(hints), Some(d)) = (&a.unit, &domain) {
        let same = matches!(&hints.inputs, Json::Object(given) if given.len() == d.identity.len())
            && d.identity.iter().all(|(k, v)| hints.inputs.get(k).and_then(Json::as_str) == Some(v));
        if !same {
            return ConfErr::fail("unit review does not match PBT domain, model, spec or observations");
        }
    }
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
        unit: a.unit.clone(),
    };
    let input = Input { obs: &obs, argv: &argv };
    let report = drive_with_policy(&mut model, &input, plan.as_ref(), set, a.continue_on_violation)?;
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
        _ => (report.json_with_policy(&model, &cx, a.continue_on_violation), vec![]),
    };
    let _ = schema;
    let mut text = report.text_with_policy(&model, &cx, &lines, a.continue_on_violation);
    if let Some(ref dname) = tier2_domain {
        text.push_str(&format!(
            "[xiryu] Assurance: {}\n",
            crate::verified_domain_registry::tier2_assurance_line(
                dname,
                crate::verified_domain_spec::Tier2Assurance::NativeDomainTv
            )
        ));
        text.push_str(&format!(
            "[xiryu] Scope: Tier 2 native domain conformance run (1-step DRAT TV); unmodeled: {}\n",
            crate::verified_domain_registry::tier2_unmodeled_line(
                "unexplored executions and unmapped implementation behavior",
                dname
            )
        ));
    }
    let out = emit(&json, text, a.json_out.as_deref(), a.json)?;
    Ok((report.code(), out))
}

/// `argv`: the words after `conformance`.
pub(super) fn cmd_conformance_with_registry(
    argv: &[String],
    registry: &crate::verified_domain_impl::DefaultVerifiedDomainRegistry,
) -> ExitCode {
    if let Some(code) = help_scan::gate(argv, &help_scan::CONFORMANCE) {
        return code;
    }
    finish(parse(argv).and_then(|a| run_with_registry(&a, registry)))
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
}
