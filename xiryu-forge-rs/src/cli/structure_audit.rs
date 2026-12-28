//! Native counterpart of structure_audit.py. Every negative symbolic result requires
//! kernel acceptance, and witnesses are replayed before any report is printed.
use super::{
    decl_expr::{display_name, to_xry_expr_opt},
    tools::{self, printable_str as printable, CliErr},
};
use crate::sql_extract::py_repr;
use crate::{
    cnf::{
        self, eval_ast, make_and, make_or, ActionSpec, BoolAst as Ast, CnfEmitter, CompiledCnf,
        DeclKind, EmitterEnv, Mode, Spec, Val,
    },
    decl::sem_object_to_tv,
    explore::fold,
    meta_common::vals_to_atoms,
    solver::{solve_and_certify, verify_kernel_protocol, SolveError, SolveOutcome, SolverConfig},
    structure::{run_structure_bfs, StructureBfsOutput, StructureBfsRequest},
    tv::{validate_translation, BExpr, BSemantics, BTransition, BVar},
    xry_parser::{parse_xry_spec, IntAst, StateExpr},
};
use std::{
    collections::{BTreeMap, HashMap, HashSet},
    path::Path,
    process::ExitCode,
};
use xiryu_decl_ir::{
    parser::{parse_declarative_spec, ParseOptions},
    schema::load_declarative_schema_from_source,
    DeclarativeSchema, DeclarativeSpec, VarValues,
};

const CHECKS: [&str; 5] = [
    "coverage",
    "determinism",
    "idempotence",
    "commutativity",
    "scc",
];
const MAX_PAIRS_AUTO: usize = 16;
type State = Vec<Val>;
type Witness = Vec<State>;
enum Error {
    Cli(CliErr),
    Rejected(String),
}
impl From<String> for Error {
    fn from(s: String) -> Self {
        Self::Cli(CliErr::msg(s))
    }
}
impl From<&str> for Error {
    fn from(s: &str) -> Self {
        Self::Cli(CliErr::msg(s))
    }
}
impl From<CliErr> for Error {
    fn from(e: CliErr) -> Self {
        Self::Cli(e)
    }
}
impl From<SolveError> for Error {
    fn from(e: SolveError) -> Self {
        Self::Cli(CliErr::msg(e.message()))
    }
}
type Result<T> = std::result::Result<T, Error>;

fn replay(ok: bool) -> Result<()> {
    if ok {
        Ok(())
    } else {
        Err("structure: internal error: SAT witness did not replay".into())
    }
}

#[derive(Default)]
struct Options {
    path: String,
    domain: Option<String>,
    frontend_plugin: Option<String>,
    checks: Vec<String>,
    actions: Vec<String>,
    terminals: Vec<String>,
    conserves: Vec<String>,
    monotones: Vec<String>,
    symmetries: Vec<String>,
    max: usize,
    strict: bool,
}

fn parse(args: &[String]) -> Result<Options> {
    let mut opt = Options {
        max: 50000,
        ..Default::default()
    };
    let mut max = 50000;
    let mut checks = None;
    // argparse reports surplus arguments after processing help and option values.
    let mut leftover = None;
    let mut pos = false;
    let mut i = 0;
    let mut path = None;
    while i < args.len() {
        let (k, v) = super::split_flag(&args[i]);
        if pos || !k.starts_with('-') || k == "-" {
            if path.replace(&args[i]).is_some() {
                leftover = Some("structure expects one spec".to_owned());
            }
        } else {
            match k {
                "--" if v.is_none() => pos = true,
                "--strict" if v.is_some() => {
                    return Err(format!("argument {k}: ignored explicit argument").into());
                }
                "--strict" => opt.strict = true,
                "--max-states" => max = super::take_state_i64(args, &mut i, v, k)?,
                "--domain" | "--frontend-plugin" | "--checks" | "--terminal" | "--actions" | "--conserve"
                | "--monotone" | "--symmetry" => {
                    let val = super::take_opt_val(args, &mut i, v, k)?;
                    if v.is_none()
                        && val.starts_with('-')
                        && val != "-"
                        && val.parse::<f64>().is_err()
                    {
                        return Err(format!("argument {k}: expected one argument").into());
                    }
                    match k {
                        "--domain" => opt.domain = Some(val.to_owned()),
                        "--frontend-plugin" => opt.frontend_plugin = Some(val.to_owned()),
                        "--checks" => checks = Some(val),
                        "--terminal" => opt.terminals.push(val.to_owned()),
                        // Checked after the spec loads, entry by entry (`_resolve_action_filter`).
                        "--actions" => opt.actions.push(val.to_owned()),
                        "--conserve" => opt.conserves.push(val.to_owned()),
                        "--monotone" => opt.monotones.push(val.to_owned()),
                        _ => opt.symmetries.push(val.to_owned()),
                    }
                }
                _ => leftover = Some(format!("unrecognized arguments: {}", args[i])),
            }
        }
        i += 1;
    }

    if let Some(message) = leftover {
        return Err(message.into());
    }
    let file = path.ok_or("the following arguments are required: spec")?;
    opt.path = super::py_path_str(Path::new(file)); // `Path(args.spec)`
    if max < 1 {
        return Err(format!("--max-states must be >= 1, got {max}").into());
    }
    opt.max = max as usize;
    match checks.map(crate::py_text::py_strip) {
        None => opt.checks = CHECKS.map(str::to_owned).into(),
        Some("none") => {}
        Some(raw) => {
            for name in raw.split(',').map(crate::py_text::py_strip) {
                if !CHECKS.contains(&name) {
                    return Err(format!(
                        "unknown check '{name}' in --checks (expected subset of: {}, or `none`)",
                        CHECKS.join(", ")
                    )
                    .into());
                }
                if !opt.checks.iter().any(|s| s == name) {
                    opt.checks.push(name.to_owned())
                }
            }
        }
    }
    Ok(opt)
}

/// `structure_audit._split_top_level`: split on the commas outside `(...)` / `[...]`, so `lock(alice)`
/// and `m[k]` stay whole (Issue #119). Without brackets this is `raw.split(',')`. None when the
/// brackets are unbalanced.
fn split_top_level(raw: &str) -> Option<Vec<&str>> {
    let mut parts = vec![];
    let mut open = vec![];
    let mut start = 0;
    for (i, ch) in raw.char_indices() {
        match ch {
            '(' => open.push(')'),
            '[' => open.push(']'),
            ')' | ']' => {
                if open.pop() != Some(ch) {
                    return None;
                }
            }
            ',' if open.is_empty() => {
                parts.push(&raw[start..i]);
                start = i + 1
            }
            _ => {}
        }
    }
    if !open.is_empty() {
        return None;
    }
    parts.push(&raw[start..]);
    Some(parts)
}

/// `structure_audit._canonical_ref_key`: `re.sub(r"\[\s*(-?\d+)\s*\]", r"[\1]", text.strip())`.
fn canonical_ref_key(text: &str) -> String {
    let s = crate::py_text::py_strip(text);
    let mut out = String::with_capacity(s.len());
    let mut rest = s;
    while let Some(i) = rest.find('[') {
        out.push_str(&rest[..=i]);
        rest = &rest[i + 1..];
        let t = rest.trim_start_matches(crate::py_text::py_isspace);
        let digits = t.strip_prefix('-').unwrap_or(t);
        let n = digits
            .find(|c: char| crate::py_text::py_decimal(c).is_none())
            .unwrap_or(digits.len());
        if n == 0 {
            continue;
        }
        let number = &t[..t.len() - digits.len() + n];
        if let Some(after) = digits[n..].trim_start_matches(crate::py_text::py_isspace).strip_prefix(']') {
            out.push_str(number);
            out.push(']');
            rest = after;
        }
    }
    out.push_str(rest);
    out
}

pub(super) fn cmd_structure_with_registry(
    args: &[String],
    registry: &crate::verified_domain_impl::DefaultVerifiedDomainRegistry,
) -> ExitCode {
    if let Some(code) = super::help_scan::gate(args, &super::help_scan::STRUCTURE) {
        return code;
    }
    let options = match parse(args) {
        Ok(o) => o,
        Err(Error::Cli(e)) => return e.print_and_exit(),
        Err(_) => unreachable!(),
    };
    if options.domain.is_some() && options.frontend_plugin.is_some() {
        return CliErr::msg("--domain and --frontend-plugin cannot be used together")
            .print_and_exit();
    }
    let is_verified = crate::verified_domain_registry::resolve_verified_domain(
        registry,
        options.domain.as_deref(),
        Some(Path::new(&options.path)),
    )
    .is_some();
    if let Some(domain) = &options.domain {
        if !is_verified {
            // A bare name means the checkout's Python DSFL first, as in native `check`, so a local `./NAME/domain.toml`
            // cannot shadow it; a qualified path (`./NAME`, `x.toml`) still selects that schema.
            if !tools::looks_like_schema_path(domain) && tools::is_python_domain_dir(domain) {
                // Issue #137 P2c: the Python structure auditor is gone. Audit the .xry that `check --domain`
                // lowers (gated and translation-validated there) instead.
                return CliErr::msg(format!(
                    "domain {domain:?} is a Python DSFL; `xiryu structure --domain` supports declarative .toml DSFLs only. \
                     Emit the translated .xry and audit it: `xiryu check --domain {domain} --emit-xry out.xry SPEC`, then `xiryu structure out.xry`"
                ))
                .print_and_exit();
            }
            if !tools::is_declarative_domain_arg(domain) {
                return tools::unknown_domain_err(domain).print_and_exit();
            }
        }
    }
    let res = audit_with_registry(options, &validate_translation, registry);
    if crate::solver::is_interrupted() {
        return ExitCode::from(130);
    }
    let (code, stdout, stderr) = render(res);
    print!("{stdout}");
    eprint!("{stderr}");
    ExitCode::from(code)
}

/// What `structure` writes for an audit result: (exit code, stdout, stderr). Each stream is built whole before it
/// is written (see `tools::print_check_result_opts`).
fn render(res: Result<(u8, Vec<String>)>) -> (u8, String, String) {
    match res {
        Ok((code, lines)) => (code, lines.iter().map(|l| format!("{l}\n")).collect(), String::new()),
        Err(Error::Cli(e)) => (2, String::new(), format!("{}\n", e.line())),
        Err(Error::Rejected(msg)) => {
            let mut text = String::from("[structure] Result: REJECTED\n");
            if !msg.is_empty() {
                text.push_str(&format!("[structure] Detail: {}\n", tools::one_line(&msg)));
            }
            (4, text, String::new())
        }
    }
}

/// Translation validation precedes the audit. Only a rejected audit proof is exit 4.
fn tv_gate(tv: crate::tv::TvOutput, path: &str, domain: &str) -> Result<()> {
    tv.failure(path, domain).map_or(Ok(()), |why| Err(why.into()))
}

struct Model {
    spec: Spec,
    cfg: SolverConfig,
    domain: Option<(DeclarativeSpec, Option<DeclarativeSchema>)>,
    verified_domain: Option<String>,
    tier1_origin: Option<String>,
    names: Vec<String>,
    labels: Vec<String>,
    rule_start: usize,
}
impl Model {
    fn load(
        o: &Options,
        tv: &TvFn<'_>,
        registry: &crate::verified_domain_impl::DefaultVerifiedDomainRegistry,
    ) -> Result<Self> {
        let path = Path::new(&o.path);
        let cfg = SolverConfig {
            cadical: tools::find_cadical()?,
            kernel: tools::find_kernel("XIRYU_KERNEL", "xiryu-kernel")?,
            threads: 1,
            skip_protocol_check: true,
            cancel: None,
            parent_cancel: None,
        };
        verify_kernel_protocol(&cfg.kernel)?;
        let mut verified_domain = None;
        let mut tier1_origin = None;
        let (spec, domain, labels, names) = if let Some(ref mp) = o.frontend_plugin {
            let manifest = crate::frontend_plugin_stdio::load_manifest(Path::new(mp))
                .map_err(|e| Error::Cli(CliErr::msg(e.to_string())))?;
            let (_, file) = super::structure_source(path);
            let src_name = file.unwrap_or_else(|| o.path.clone());
            let plugin_source_name = super::tools::printable_str(&o.path);
            let src_text = super::read_utf8_file(path)?;
            match manifest {
                crate::frontend_plugin_stdio::PluginManifest::Tier1 { .. } => {
                    let compiled = crate::frontend_plugin_stdio::compile_tier1_manifest(
                        &manifest, &src_text, &plugin_source_name,
                    )
                    .map_err(|e| Error::Cli(CliErr::msg(e.to_string())))?;
                    let schema = load_declarative_schema_from_source(
                        &compiled.schema_path.to_string_lossy(),
                        None,
                        None,
                    )
                    .map_err(|e| CliErr::spec(e.message))?;
                    let decl = parse_declarative_spec(
                        &schema,
                        &compiled.result.dsl_text,
                        &ParseOptions {
                            base_dir: None,
                            source_name: Some(&src_name),
                            ..Default::default()
                        },
                    )
                    .map_err(|e| CliErr::spec(e.message))?;
                    let xry = xiryu_decl_xry::emit_xry_checked(&decl)
                        .map_err(|e| CliErr::spec(e.message))?;
                    let mut spec = parse_xry_spec(&xry).map_err(CliErr::spec)?;
                    let sem = xiryu_decl_semantics::build_semantics(&decl)
                        .map_err(|e| CliErr::spec(e.message))?;
                    tv_gate(tv(&cfg, &sem_object_to_tv(&sem)?.0, &spec)?, &o.path, &schema.name)?;
                    let mut labels = Vec::new();
                    let mut actions = Vec::new();
                    for (axry, alabel, is_st) in decl.effective_action_entries() {
                        if is_st {
                            continue;
                        }
                        actions.push(
                            spec.actions
                                .iter()
                                .find(|x| x.name == axry)
                                .ok_or("missing translated action")?
                                .clone(),
                        );
                        labels.push(alabel);
                    }
                    spec.actions = actions;
                    if spec.actions.is_empty() && spec.transitions.is_empty() {
                        spec.transitions.push(Ast::Const(false))
                    }
                    let names = spec
                        .decls
                        .iter()
                        .map(|v| {
                            decl.find_decl_by_xry_name(&v.name)
                                .map(|x| display_name(&x))
                                .ok_or("missing translated variable")
                        })
                        .collect::<std::result::Result<Vec<_>, _>>()?;
                    let mut origins = vec![compiled.result.origin];
                    origins.extend(tools::extract_dsl_frontend_origins(
                        &compiled.result.dsl_text,
                        &schema,
                        None,
                        Some(&src_name),
                    )?);
                    origins.sort();
                    origins.dedup();
                    tier1_origin = Some(origins.join(", "));
                    (spec, Some((decl, Some(schema))), labels, names)
                }
                crate::frontend_plugin_stdio::PluginManifest::Tier2 { .. } => {
                    let loaded = crate::frontend_plugin_stdio::compile_tier2_manifest(
                        &manifest,
                        &src_text,
                        &plugin_source_name,
                        crate::tv::TvScope::IncludeTransitions,
                        &cfg,
                    )
                    .map_err(|e| match e {
                        crate::frontend_plugin_spec::FrontendPluginError::KernelRejected { .. } => {
                            Error::Rejected(e.to_string())
                        }
                        other => Error::Cli(CliErr::msg(other.to_string())),
                    })?;
                    let mut spec = loaded.spec;
                    let decl = loaded.decl;
                    let mut labels = Vec::new();
                    let mut actions = Vec::new();
                    for (axry, alabel, is_st) in decl.effective_action_entries() {
                        if is_st {
                            continue;
                        }
                        actions.push(
                            spec.actions
                                .iter()
                                .find(|x| x.name == axry)
                                .ok_or("missing translated action")?
                                .clone(),
                        );
                        labels.push(alabel);
                    }
                    spec.actions = actions;
                    if spec.actions.is_empty() && spec.transitions.is_empty() {
                        spec.transitions.push(Ast::Const(false))
                    }
                    let names = spec
                        .decls
                        .iter()
                        .map(|v| {
                            decl.find_decl_by_xry_name(&v.name)
                                .map(|x| display_name(&x))
                                .ok_or("missing translated variable")
                        })
                        .collect::<std::result::Result<Vec<_>, _>>()?;
                    let schema =
                        crate::frontend_plugin_stdio::load_schema_from_toml(&loaded.schema_toml)
                            .map_err(|e| Error::Cli(CliErr::msg(e.to_string())))?;
                    verified_domain = Some(loaded.domain_name);
                    (spec, Some((decl, Some(schema))), labels, names)
                }
            }
        } else if let Some(vdom) =
            crate::verified_domain_registry::resolve_verified_domain(
                registry,
                o.domain.as_deref(),
                Some(path),
            )
        {
            let (_, file) = super::structure_source(path);
            let src_name = file.unwrap_or_else(|| o.path.clone());
            let loaded = crate::verified_domain_registry::load_verified_domain_model(
                registry,
                crate::verified_domain_spec::VerifiedDomainCommand::Structure,
                vdom.name(),
                &super::read_utf8_file(path)?,
                &src_name,
                &cfg,
            )
            .map_err(|e| match e {
                crate::verified_domain_spec::VerifiedDomainError::KernelRejected { .. } => {
                    Error::Rejected(e.to_string())
                }
                other => Error::Cli(CliErr::msg(other.to_string())),
            })?;
            let mut spec = loaded.spec;
            let decl = loaded.bundle.decl;
            let mut labels = Vec::new();
            let mut actions = Vec::new();
            for (axry, alabel, is_st) in decl.effective_action_entries() {
                if is_st {
                    continue;
                }
                actions.push(
                    spec.actions
                        .iter()
                        .find(|x| x.name == axry)
                        .ok_or("missing translated action")?
                        .clone(),
                );
                labels.push(alabel);
            }
            spec.actions = actions;
            if spec.actions.is_empty() && spec.transitions.is_empty() {
                spec.transitions.push(Ast::Const(false))
            }
            let names = spec
                .decls
                .iter()
                .map(|v| {
                    decl.find_decl_by_xry_name(&v.name)
                        .map(|x| display_name(&x))
                        .ok_or("missing translated variable")
                })
                .collect::<std::result::Result<Vec<_>, _>>()?;
            verified_domain = Some(loaded.domain_name);
            (spec, Some((decl, None)), labels, names)
        } else if let Some(d) = &o.domain {
            let schema = load_declarative_schema_from_source(
                &tools::resolve_schema_source_arg(d),
                None,
                tools::templates_dir_if_present().as_deref(),
            )
            .map_err(|e| CliErr::spec(e.message))?;
            let (base, file) = super::structure_source(path);
            let text = super::read_utf8_file(path)?;
            let decl = parse_declarative_spec(
                &schema,
                &text,
                &ParseOptions {
                    base_dir: base.as_deref(),
                    source_name: file.as_deref(),
                    ..Default::default()
                },
            )
            .map_err(|e| CliErr::spec(e.message))?;
            let xry =
                xiryu_decl_xry::emit_xry_checked(&decl).map_err(|e| CliErr::spec(e.message))?;
            let mut spec = parse_xry_spec(&xry).map_err(CliErr::spec)?;
            let sem = xiryu_decl_semantics::build_semantics(&decl)
                .map_err(|e| CliErr::spec(e.message))?;
            tv_gate(tv(&cfg, &sem_object_to_tv(&sem)?.0, &spec)?, &o.path, &schema.name)?;
            let origins = tools::extract_dsl_frontend_origins(
                &text,
                &schema,
                base.as_deref(),
                file.as_deref(),
            )?;
            if !origins.is_empty() {
                tier1_origin = Some(origins.join(", "));
            }
            // Exclude the implicit stutter only after TV. A stutter-only domain has no user transitions.
            let mut labels = Vec::new();
            let mut actions = Vec::new();
            for (axry, alabel, is_st) in decl.effective_action_entries() {
                if is_st {
                    continue;
                }
                actions.push(
                    spec.actions
                        .iter()
                        .find(|x| x.name == axry)
                        .ok_or("missing translated action")?
                        .clone(),
                );
                labels.push(alabel);
            }
            spec.actions = actions;
            if spec.actions.is_empty() && spec.transitions.is_empty() {
                spec.transitions.push(Ast::Const(false))
            }
            let names = spec
                .decls
                .iter()
                .map(|v| {
                    decl.find_decl_by_xry_name(&v.name)
                        .map(|x| display_name(&x))
                        .ok_or("missing translated variable")
                })
                .collect::<std::result::Result<Vec<_>, _>>()?;
            (spec, Some((decl, Some(schema))), labels, names)
        } else {
            let spec = super::parse_xry_file_as(path, super::structure_source(path))?;
            // Exit (Issue #119): actions and witness states name instances and map cells publicly.
            let labels = spec
                .actions
                .iter()
                .map(|a| spec.public_name(&a.name).to_owned())
                .collect();
            let names = spec
                .decls
                .iter()
                .map(|d| spec.public_name(&d.name).to_owned())
                .collect();
            (spec, None, labels, names)
        };
        // The XRY parser prepends one-hot constraints. Builder inserts these once per layer.
        let rule_start = spec
            .decls
            .iter()
            .filter(|d| d.kind != DeclKind::Bool)
            .map(|d| {
                let n = d.values.len();
                1 + n * (n - 1) / 2
            })
            .sum();
        if rule_start > spec.rules.len() {
            return Err("structure: invalid domain rules".into());
        }
        Ok(Self {
            spec,
            cfg,
            domain,
            verified_domain,
            tier1_origin,
            labels,
            names,
            rule_start,
        })
    }
    fn rules(&self) -> &[Ast] {
        &self.spec.rules[self.rule_start..]
    }
    fn fmt(&self, s: &[Val]) -> String {
        let mut fields = BTreeMap::new();
        for (i, v) in s.iter().enumerate() {
            let mut val = v.to_json();
            if let (Some((d, _)), Val::Enum(raw)) = (&self.domain, v) {
                let var = d
                    .find_decl_by_xry_name(&self.spec.decls[i].name)
                    .unwrap();
                if let (VarValues::Strings(xs), VarValues::Strings(ds)) =
                    (&var.xry_values, &var.values)
                {
                    if let Some(k) = xs.iter().position(|x| x == raw) {
                        val = crate::json::Json::Str(ds[k].clone())
                    }
                }
            }
            fields.insert(&self.names[i], val.to_json_string());
        }
        format!(
            "{{{}}}",
            fields
                .into_iter()
                .map(|(k, v)| format!("\"{k}\": {v}"))
                .collect::<Vec<_>>()
                .join(", ")
        )
    }
    fn action(&self, i: usize) -> Option<&ActionSpec> {
        self.spec.actions.get(i)
    }
    fn label(&self, i: usize) -> &str {
        self.labels.get(i).map_or("trans", String::as_str)
    }
    fn select(&self, o: &Options) -> Result<Vec<usize>> {
        if o.actions.is_empty() {
            return Ok((0..self.spec.actions.len().max(1)).collect());
        }
        // `structure_audit._resolve_action_filter`: the first malformed entry is reported.
        let mut requested = Vec::new();
        for entry in &o.actions {
            let parts = split_top_level(entry).ok_or_else(|| {
                format!("invalid --actions entry {}: unbalanced brackets", py_repr(entry))
            })?;
            let parts: Vec<String> = parts.into_iter().map(|p| crate::py_text::py_strip(p).to_owned()).collect();
            if parts.iter().any(String::is_empty) {
                return Err(format!(
                    "invalid --actions entry {}: action names must be non-empty",
                    py_repr(entry)
                )
                .into());
            }
            requested.extend(parts);
        }
        if self.spec.actions.is_empty() {
            return Err(format!(
                "unknown action {} in --actions (spec has no named actions)",
                py_repr(&requested[0])
            )
            .into());
        }
        // Entry (Issue #119): an indexed-action instance is named `lock(alice)`, converted here once
        // to its internal name; the internal name itself (`@a0.0`) is not a name of the spec.
        let pub_names = &self.spec.public_names;
        let to_internal: HashMap<&str, &str> = pub_names
            .iter()
            .map(|(k, v)| (v.as_str(), k.as_str()))
            .collect();
        let mut out = Vec::new();
        for r in &requested {
            let name = (!pub_names.contains_key(r))
                .then(|| *to_internal.get(r.as_str()).unwrap_or(&r.as_str()));
            let mut found = false;
            for (i, a) in self.spec.actions.iter().enumerate() {
                let l = self.label(i);
                let hit = if self.domain.is_none() {
                    name == Some(a.name.as_str())
                } else {
                    a.name == *r
                        || l == r
                        || l.starts_with(&format!("{r} by "))
                        || l.starts_with(&format!("{r}__"))
                };
                if hit {
                    found = true;
                    if !out.contains(&i) {
                        out.push(i)
                    }
                }
            }
            if !found {
                let declared = (0..self.spec.actions.len().min(12))
                    .map(|i| self.label(i))
                    .collect::<Vec<_>>()
                    .join(", ");
                return Err(format!(
                    "unknown action {} in --actions (declared: {declared})",
                    py_repr(r)
                )
                .into());
            }
        }
        Ok(out)
    }
    fn expr(&self, s: &str, int: bool, k: &str) -> Result<String> {
        match &self.domain {
            Some((d, schema)) => Ok(to_xry_expr_opt(d, schema.as_ref(), crate::py_text::py_strip(s), int).map_err(CliErr::spec)?),
            None => {
                // `structure_audit._xry_cli_expr` (Issue #119): an internal name is refused as written.
                if !self.spec.public_names.is_empty() {
                    if let Some(name) = cnf::find_internal_name(crate::py_text::py_strip(s)) {
                        return Err(CliErr::spec(format!("{k}: '{name}' is an internal name and cannot be written in an expression; write a map cell as `m[key]`")).into());
                    }
                }
                Ok(crate::py_text::py_strip(s).into())
            }
        }
    }
    /// The tokens of `s` on a `.xry` spec (`structure_audit._cli_tokens`); None on a `--domain` spec.
    fn cli_tokens(&self, s: &str) -> Option<Vec<String>> {
        self.domain
            .is_none()
            .then(|| crate::xry_parser::tokenize_cli_expr(crate::py_text::py_strip(s)).unwrap_or_default())
    }
    /// Parser messages name map cells publicly (`structure_audit._xry_cli_expr`).
    fn public_err(&self, e: String) -> CliErr {
        CliErr::spec(if self.domain.is_none() {
            cnf::publicize_text(&e, &self.spec.public_names)
        } else {
            e
        })
    }
    fn boolean(&self, s: &str, k: &str, parser: &StateExpr) -> Result<Ast> {
        // `structure_audit._parse_bool_cli_expr`.
        if crate::py_text::py_strip(s).is_empty() {
            return Err(CliErr::spec(format!("{k}: empty expression")).into());
        }
        Ok(parser
            .boolean(&self.expr(s, false, k)?, 1)
            .map_err(|e| self.public_err(e))?)
    }
    fn integer(&self, s: &str, k: &str) -> Result<IntAst> {
        // `structure_audit._parse_int_cli_expr`.
        if crate::py_text::py_strip(s).is_empty() {
            return Err(CliErr::spec(format!("{k}: empty integer expression")).into());
        }
        let x = self.expr(s, true, k)?;
        let p = StateExpr::new(&self.spec, k, None);
        if self.domain.is_some() {
            return Ok(p.integer(&x, 1).map_err(|e| self.public_err(e))?);
        }
        if crate::xry_parser::tokenize_cli_expr(&x).is_ok_and(|t| t.is_empty()) {
            return Err(CliErr::spec(format!("{k}: empty integer expression")).into());
        }
        match p.integer_prefix(&x, 1).map_err(|e| self.public_err(e))? {
            (e, None) => Ok(e),
            (_, Some(t)) => Err(self
                .public_err(format!(
                    "{k}: unexpected trailing token {} in integer expression {}",
                    py_repr(&t),
                    py_repr(s)
                ))
                .into()),
        }
    }
    fn action_expr(&self, i: usize) -> Ast {
        let mut terms = self.spec.transitions.clone();
        if let Some(a) = self.action(i) {
            terms.extend([a.guard.clone(), a.effect.clone()])
        }
        make_and(terms)
    }
    fn disjunction(&self) -> Option<Ast> {
        (!self.spec.actions.is_empty()).then(|| {
            make_or(
                self.spec
                    .actions
                    .iter()
                    .map(|a| Ast::And(vec![a.guard.clone(), a.effect.clone()]))
                    .collect(),
            )
        })
    }
    fn holds(&self, ast: &Ast, s: &State, t: Option<&State>) -> Result<bool> {
        Ok(eval_ast(
            ast,
            &vals_to_atoms(&self.spec, s),
            t.map(|t| vals_to_atoms(&self.spec, t)).as_deref(),
            None,
        )?)
    }
    fn solve(&self, cnf: &CompiledCnf) -> Result<Option<Witness>> {
        match solve_and_certify(&self.cfg, cnf)? {
            SolveOutcome::Rejected(d) => Err(Error::Rejected(if d.is_empty() {
                "xiryu-kernel rejected DRAT proof".into()
            } else {
                d
            })),
            SolveOutcome::Unsat(_) => Ok(None),
            SolveOutcome::Sat(row) => Ok(Some(
                (0..=cnf.steps)
                    .map(|t| cnf.decode_state(&self.spec.decls, &row, t))
                    .collect::<std::result::Result<_, _>>()?,
            )),
        }
    }
}

// Each row contains signed DIMACS literals. Rows beyond the physical state layers
// represent the output of a candidate function or a permuted state.
struct Layers<'a> {
    cur: &'a [i32],
    next: Option<&'a [i32]>,
}
impl EmitterEnv for Layers<'_> {
    fn lit_id(&self, _: usize, p: bool, n: bool, i: usize) -> std::result::Result<i32, String> {
        let l = if n {
            self.next.ok_or("unexpected next-state literal")?
        } else {
            self.cur
        };
        Ok(if p { l[i] } else { -l[i] })
    }
    fn act_id(&self, _: usize, _: bool, _: usize) -> std::result::Result<i32, String> {
        Err("unexpected action-taken in structure obligation".into())
    }
}
struct Builder<'a> {
    m: &'a Model,
    cnf: CompiledCnf,
    rows: Vec<Vec<i32>>,
    assume: bool,
    steps: Vec<(usize, usize, usize)>,
    neq: Option<(usize, usize)>,
}
impl<'a> Builder<'a> {
    fn new(m: &'a Model, n: usize, assume: bool) -> Result<Self> {
        let w = m.spec.num_atoms;
        cnf::checked_vid(n * w + 1)?;
        let mut b = Self {
            m,
            cnf: CompiledCnf {
                steps: n - 1,
                num_atoms: w,
                num_vars: n * w,
                clauses: vec![],
                loop_vars: vec![],
            },
            rows: (0..n)
                .map(|t| (0..w).map(|i| (t * w + i + 1) as i32).collect())
                .collect(),
            assume,
            steps: vec![],
            neq: None,
        };
        for t in 0..n {
            for d in m.spec.decls.iter().filter(|d| d.kind != DeclKind::Bool) {
                let ids = b.ids(t, &d.atom_slots);
                b.clause(ids.clone());
                for (i, x) in ids.iter().enumerate() {
                    for y in &ids[i + 1..] {
                        b.clause(vec![-x, -y])
                    }
                }
            }
        }
        if assume {
            for t in 0..n {
                for ast in m.rules() {
                    b.require(ast, t, None, false)?
                }
            }
        }
        Ok(b)
    }
    fn path(m: &'a Model, n: usize, steps: &[(usize, usize, usize)]) -> Result<Self> {
        let mut b = Self::new(m, n, true)?;
        for &(a, t, u) in steps {
            for tr in &m.spec.transitions {
                b.require(tr, t, Some(u), false)?
            }
            if let Some(act) = m.action(a) {
                b.require(&act.guard, t, None, false)?;
                b.require(&act.effect, t, Some(u), false)?
            }
        }
        b.steps.extend_from_slice(steps);
        Ok(b)
    }
    fn ids(&self, t: usize, slots: &[usize]) -> Vec<i32> {
        slots.iter().map(|&i| self.rows[t][i]).collect()
    }
    fn fresh(&mut self) -> i32 {
        self.cnf.num_vars += 1;
        self.cnf.num_vars as i32
    }
    fn clause(&mut self, c: Vec<i32>) {
        self.cnf.clauses.push(c)
    }
    fn encode(
        &mut self,
        ast: &Ast,
        t: usize,
        u: Option<usize>,
        require: Option<bool>,
    ) -> Result<i32> {
        let env = Layers {
            cur: &self.rows[t],
            next: u.map(|j| self.rows[j].as_slice()),
        };
        let mut em = CnfEmitter::new(cnf::checked_vid(self.cnf.num_vars + 1)?, &env);
        em.clauses = std::mem::take(&mut self.cnf.clauses);
        let lit = if let Some(neg) = require {
            em.emit_implies(&[], &cnf::to_nnf(ast, neg), 0)?;
            0
        } else {
            em.tseitin_bool(ast, 0)?
        };
        self.cnf.num_vars = (em.next_id - 1) as usize;
        self.cnf.clauses = em.clauses;
        Ok(lit)
    }
    fn require(&mut self, ast: &Ast, t: usize, u: Option<usize>, neg: bool) -> Result<()> {
        self.encode(ast, t, u, Some(neg))?;
        Ok(())
    }
    fn tseitin(&mut self, ast: &Ast, t: usize, u: Option<usize>) -> Result<i32> {
        self.encode(ast, t, u, None)
    }
    fn diff(&mut self, x: i32, y: i32) -> i32 {
        let v = self.fresh();
        self.clause(vec![-v, x, y]);
        self.clause(vec![-v, -x, -y]);
        v
    }
    fn different(&mut self, a: usize, b: usize) {
        let mut diff = vec![];
        for d in &self.m.spec.decls {
            if d.kind == DeclKind::Bool {
                let i = d.atom_slots[0];
                diff.push(self.diff(self.rows[a][i], self.rows[b][i]));
            } else {
                let v = self.fresh();
                diff.push(v);
                for &i in &d.atom_slots {
                    self.clause(vec![-v, -self.rows[a][i], -self.rows[b][i]])
                }
            }
        }
        self.clause(diff);
        self.neq = Some((a, b));
    }
    fn solve(self) -> Result<Option<Witness>> {
        let Some(w) = self.m.solve(&self.cnf)? else {
            return Ok(None);
        };
        if self.assume {
            for s in &w {
                for r in &self.m.spec.rules {
                    replay(self.m.holds(r, s, None)?)?
                }
            }
        }
        for (a, t, u) in self.steps {
            replay(self.m.holds(&self.m.action_expr(a), &w[t], Some(&w[u]))?)?
        }
        if let Some((a, b)) = self.neq {
            replay(w[a] != w[b])?
        }
        Ok(Some(w))
    }
}

struct Graph {
    bfs: StructureBfsOutput,
    vars: Vec<BVar>,
    max: usize,
}
impl Graph {
    fn state(&self, s: &[usize]) -> State {
        s.iter()
            .zip(&self.vars)
            .map(|(&i, d)| d.values[i].clone())
            .collect()
    }
    fn tag(&self, s: &State) -> &'static str {
        let idx = indices(&self.vars, s);
        if self
            .bfs
            .reachable_flat
            .as_ref()
            .is_some_and(|r| r.chunks(self.vars.len().max(1)).any(|x| x == idx))
        {
            "reachable"
        } else if self.bfs.truncated {
            "reachability unknown (BFS truncated)"
        } else {
            "unreachable from init"
        }
    }
}
fn indices(vars: &[BVar], s: &State) -> Vec<usize> {
    vars.iter()
        .zip(s)
        .map(|(v, x)| v.values.iter().position(|y| y == x).unwrap())
        .collect()
}

impl Model {
    fn graph(
        &self,
        o: &Options,
        terminal: &Ast,
        initial: &State,
        pairs: &[(usize, usize)],
    ) -> Result<Graph> {
        let spec = &self.spec;
        let mut slots = vec![(0, 0); spec.num_atoms];
        let vars: Vec<BVar> = spec
            .decls
            .iter()
            .enumerate()
            .map(|(i, d)| {
                for (j, &k) in d.atom_slots.iter().enumerate() {
                    slots[k] = (i, j)
                }
                BVar {
                    name: d.name.clone(),
                    kind: d.kind,
                    values: if d.kind == DeclKind::Bool {
                        vec![Val::Bool(true), Val::Bool(false)]
                    } else {
                        d.values.clone()
                    },
                }
            })
            .collect();
        fn convert(e: &Ast, vars: &[BVar], slots: &[(usize, usize)], shift: bool) -> Result<BExpr> {
            let rec = |a| convert(a, vars, slots, shift);
            let not = |a| BExpr::Not(Box::new(a));
            Ok(match e {
                Ast::Const(v) => BExpr::Const(*v),
                Ast::Lit {
                    positive,
                    is_next,
                    atom_idx,
                } => {
                    let (i, j) = slots[*atom_idx];
                    let boolean = vars[i].kind == DeclKind::Bool;
                    let k = if boolean { usize::from(!positive) } else { j };
                    let v = if shift || *is_next {
                        BExpr::Next(i, k)
                    } else {
                        BExpr::Cur(i, k)
                    };
                    if boolean || *positive {
                        v
                    } else {
                        not(v)
                    }
                }
                Ast::Not(x) => not(rec(x)?),
                Ast::And(xs) => BExpr::And(xs.iter().map(rec).collect::<Result<_>>()?),
                Ast::Or(xs) => BExpr::Or(xs.iter().map(rec).collect::<Result<_>>()?),
                Ast::Imp(x, y) => BExpr::Or(vec![not(rec(x)?), rec(y)?]),
                Ast::Iff { lhs, rhs, negated } => {
                    let (x, y) = (rec(lhs)?, rec(rhs)?);
                    let eq = BExpr::Or(vec![
                        BExpr::And(vec![x.clone(), y.clone()]),
                        BExpr::And(vec![not(x), not(y)]),
                    ]);
                    if *negated {
                        not(eq)
                    } else {
                        eq
                    }
                }
                Ast::ActionTaken { .. } => return Err("unexpected action in BFS".into()),
            })
        }
        let cv = |x: &Ast| convert(x, &vars, &slots, false);
        let rules = make_and(self.rules().to_vec());
        let next = fold(&convert(&rules, &vars, &slots, true)?);
        let base = cv(&make_and(spec.transitions.clone()))?;
        let mut transitions = vec![];
        for (i, act) in spec.actions.iter().enumerate() {
            transitions.push(BTransition {
                name: act.name.clone(),
                label: self.label(i).to_owned(),
                rel: fold(&BExpr::And(vec![
                    base.clone(),
                    cv(&act.guard)?,
                    cv(&act.effect)?,
                    next.clone(),
                ])),
            })
        }
        if transitions.is_empty() {
            transitions.push(BTransition {
                name: "__trans".into(),
                label: "trans".into(),
                rel: fold(&BExpr::And(vec![base, next])),
            })
        }
        let init = fold(&cv(&make_and(spec.inits.clone()))?);
        let assume = fold(&cv(&rules)?);
        let terminal_bexpr = fold(&cv(terminal)?);
        let req = StructureBfsRequest {
            fallback_init_state: indices(&vars, initial),
            max_states: o.max,
            terminal_bexpr,
            has_explicit_terminal: !o.terminals.is_empty(),
            has_declared_actions: !spec.actions.is_empty(),
            comm_pairs: pairs.to_vec(),
            need_reachability: o.checks.iter().any(|s| s != "scc"),
            sem: BSemantics {
                mode: spec.mode,
                horizon: 0,
                vars,
                init,
                assume,
                bad: BExpr::Const(false),
                transitions,
                eventuallies: vec![],
                always_eventuallies: vec![],
                justices: vec![],
                compassions: vec![],
            },
        };
        let bfs = run_structure_bfs(&req, None).map_err(|e| e.message().to_owned())?;
        Ok(Graph {
            bfs,
            vars: req.sem.vars,
            max: o.max,
        })
    }
    fn coverage(&self, g: &Graph, terminal: &Ast, out: &mut Vec<String>) -> Result<bool> {
        if self.spec.actions.is_empty() {
            out.push("[structure] coverage: N/A (no named actions; see scc deadlock check)".into());
            return Ok(false);
        }
        let mut b = Builder::new(self, 1, true)?;
        b.require(terminal, 0, None, true)?;
        for a in &self.spec.actions {
            b.require(&a.guard, 0, None, true)?
        }
        let mut defect = false;
        let coverage = if let Some(w) = b.solve()? {
            replay(!self.holds(terminal, &w[0], None)?)?;
            for a in &self.spec.actions {
                replay(!self.holds(&a.guard, &w[0], None)?)?
            }
            defect = true;
            format!("HOLE (witness s0 [{}] = {})", g.tag(&w[0]), self.fmt(&w[0]))
        } else {
            "COVERED (1-state DRAT-certified)".into()
        };
        let bfs = &g.bfs;
        let dl = if let Some(sample) = bfs.deadlock_samples.first() {
            let s = g.state(sample);
            let mut guards = vec![];
            for (i, a) in self.spec.actions.iter().enumerate() {
                if self.holds(&a.guard, &s, None)? {
                    guards.push(self.label(i))
                }
            }
            let note = if guards.is_empty() {
                String::new()
            } else {
                format!(
                    "; guard(s) {} hold syntactically but have 0 valid post-states",
                    guards.join(", ")
                )
            };
            defect = true;
            format!(
                "REACHABLE DEADLOCK ({} state(s); first witness = {}{note})",
                bfs.deadlock_count,
                self.fmt(&s)
            )
        } else if bfs.truncated {
            defect = true;
            format!("deadlock search TRUNCATED at --max-states={} (0 deadlocks in explored prefix; incomplete)",g.max)
        } else {
            format!(
                "0 reachable deadlocks ({} state(s) explored)",
                bfs.num_states
            )
        };
        out.push(format!("[structure] coverage: {coverage}; {dl}"));
        Ok(defect)
    }
    fn scc(&self, g: &Graph, out: &mut Vec<String>) -> bool {
        let bfs = &g.bfs;
        let show = |s: &Vec<usize>| self.fmt(&g.state(s));
        if bfs.truncated {
            out.push(format!("[structure] scc: reachable_states={} (TRUNCATED at --max-states={}), partial_scc_count={}, deadlocks_in_prefix={} (incomplete)",bfs.num_states,g.max,bfs.scc_count,bfs.deadlock_count));
            if let Some(s) = bfs.deadlock_samples.first() {
                out.push(format!(
                    "  deadlock witness (in explored prefix): {}",
                    show(s)
                ))
            }
            return true;
        }
        out.push(format!("[structure] scc: reachable_states={}, scc_count={}, bottom_sccs={}, deadlocks={}, trap_sccs={}",bfs.num_states,bfs.scc_count,bfs.bottom_scc_count,bfs.deadlock_count,bfs.trap_scc_count));
        for s in &bfs.deadlock_samples {
            out.push(format!("  DEADLOCK state: {}", show(s)))
        }
        for trap in &bfs.trap_samples {
            let mut sample = trap.states.iter().map(show).collect::<Vec<_>>().join(", ");
            if trap.total_len > 3 {
                sample += &format!(", ... (+{} more)", trap.total_len - 3)
            }
            out.push(format!("  TRAP SCC ({}): [{sample}]", trap.kind))
        }
        for n in &bfs.info_absorbing_sizes {
            out.push(format!(
                "  absorbing ergodic bottom SCC ({n} states, contains initial states)"
            ))
        }
        bfs.deadlock_count > 0 || bfs.trap_scc_count > 0
    }
}

type DetCache = HashMap<usize, Option<Witness>>;
fn pairs(actions: &[usize]) -> impl Iterator<Item = (usize, usize)> + '_ {
    actions
        .iter()
        .enumerate()
        .flat_map(|(i, &a)| actions[i + 1..].iter().map(move |&b| (a, b)))
}
impl Model {
    fn conflict(&self, a: usize, b: usize) -> Result<Option<Witness>> {
        let mut q = Builder::path(self, 3, &[(a, 0, 1), (b, 0, 2)])?;
        q.different(1, 2);
        q.solve()
    }
    fn ensure_det(&self, actions: &[usize], cache: &mut DetCache) -> Result<()> {
        for &a in actions {
            if let std::collections::hash_map::Entry::Vacant(slot) = cache.entry(a) {
                slot.insert(self.conflict(a, a)?);
            }
        }
        Ok(())
    }
    fn determinism(
        &self,
        g: &Graph,
        actions: &[usize],
        cache: &mut DetCache,
        out: &mut Vec<String>,
    ) -> Result<bool> {
        self.ensure_det(actions, cache)?;
        let sample = |w: &Witness| {
            format!(
                "witness s0 [{}] = {} -> s1 = {} vs s2 = {}",
                g.tag(&w[0]),
                self.fmt(&w[0]),
                self.fmt(&w[1]),
                self.fmt(&w[2])
            )
        };
        if self.spec.actions.is_empty() {
            out.push(match &cache[&0] {
                None => {
                    "[structure] determinism: DETERMINISTIC (raw `trans`, 3-state DRAT-certified)"
                        .into()
                }
                Some(w) => format!(
                    "[structure] determinism: NON-DETERMINISTIC (raw `trans`: {})",
                    sample(w)
                ),
            });
            return Ok(cache[&0].is_some());
        }
        let (mut nd, mut conflict, mut overlap, mut disjoint) = (0, 0, 0, 0);
        let mut detail = vec![];
        for &a in actions {
            let name = self.label(a);
            detail.push(if let Some(w) = &cache[&a] {
                nd += 1;
                format!("  action {name}: NON-DETERMINISTIC ({})", sample(w))
            } else {
                format!("  action {name}: DETERMINISTIC (DRAT-certified)")
            });
        }
        for (a, b) in pairs(actions) {
            let (x, y) = (self.label(a), self.label(b));
            let status = if let Some(w) = self.conflict(a, b)? {
                conflict += 1;
                format!(
                    "CONFLICT (witness s0 [{}] = {}: {x} -> {}, {y} -> {})",
                    g.tag(&w[0]),
                    self.fmt(&w[0]),
                    self.fmt(&w[1]),
                    self.fmt(&w[2])
                )
            } else if let Some(w) = Builder::path(self, 2, &[(a, 0, 1), (b, 0, 1)])?.solve()? {
                overlap += 1;
                format!(
                    "CONFLUENT OVERLAP (witness s0 [{}] = {} -> s1 = {})",
                    g.tag(&w[0]),
                    self.fmt(&w[0]),
                    self.fmt(&w[1])
                )
            } else {
                disjoint += 1;
                "DISJOINT (DRAT-certified)".into()
            };
            detail.push(format!("  pair ({x}, {y}): {status}"))
        }
        let defect = nd + conflict > 0;
        let head = if defect {
            format!(
                "CONFLICTS/NON-DETERMINISM FOUND ({nd} non-deterministic, {conflict} conflict(s))"
            )
        } else {
            "DETERMINISTIC & CONFLICT-FREE".into()
        };
        out.push(format!("[structure] determinism: {head} (actions={}, disjoint={disjoint}, confluent_overlap={overlap}, conflicts={conflict})",actions.len()));
        out.extend(detail);
        Ok(defect)
    }
    fn idempotence(&self, g: &Graph, actions: &[usize], out: &mut Vec<String>) -> Result<bool> {
        let (mut stutter, mut dedup, mut mixed, mut failed) = (0, 0, 0, 0);
        let mut detail = vec![];
        for &a in actions {
            let name = self.label(a);
            let mut b = Builder::path(self, 3, &[(a, 0, 1), (a, 1, 2)])?;
            b.different(1, 2);
            let status = if let Some(w) = b.solve()? {
                failed += 1;
                format!(
                    "NON-IDEMPOTENT (witness s0 [{}] = {} -> s1 = {} -> s2 = {})",
                    g.tag(&w[0]),
                    self.fmt(&w[0]),
                    self.fmt(&w[1]),
                    self.fmt(&w[2])
                )
            } else {
                let mut b = Builder::path(self, 2, &[(a, 0, 1)])?;
                let step = self.action_expr(a);
                b.require(&step, 1, Some(1), true)?;
                if let Some(w) = b.solve()? {
                    replay(!self.holds(&step, &w[1], Some(&w[1]))?)?;
                    if Builder::path(self, 2, &[(a, 0, 1), (a, 1, 1)])?
                        .solve()?
                        .is_some()
                    {
                        mixed += 1;
                        "IDEMPOTENT (mixed stutter/dedup-guarded: stutters when re-enabled, otherwise disabled, DRAT-certified)".into()
                    } else {
                        dedup += 1;
                        "IDEMPOTENT (dedup-guarded: repeat disabled after first apply, DRAT-certified)".into()
                    }
                } else {
                    stutter += 1;
                    format!("IDEMPOTENT (stutter: {name}({name}(s)) == {name}(s), DRAT-certified)")
                }
            };
            detail.push(format!("  action {name}: {status}"))
        }
        let head = if failed == 0 {
            "ALL IDEMPOTENT".into()
        } else {
            format!("{failed} NON-IDEMPOTENT")
        };
        let more = if mixed == 0 {
            String::new()
        } else {
            format!(", mixed={mixed}")
        };
        out.push(format!("[structure] idempotence: {head} (stutter={stutter}, dedup_guarded={dedup}{more}, non_idempotent={failed})"));
        out.extend(detail);
        Ok(failed > 0)
    }
}

// Functional candidates are only a shortcut for checking enablement. They never
// replace the relation until a separate DRAT proof has ruled out a mismatch.
fn has_next(x: &Ast) -> bool {
    match x {
        Ast::Lit { is_next, .. } => *is_next,
        Ast::Not(y) => has_next(y),
        Ast::And(v) | Ast::Or(v) => v.iter().any(has_next),
        Ast::Imp(a, b) | Ast::Iff { lhs: a, rhs: b, .. } => has_next(a) || has_next(b),
        _ => false,
    }
}
fn neg(x: Ast) -> Ast {
    match x {
        Ast::Const(v) => Ast::Const(!v),
        Ast::Lit {
            positive,
            atom_idx,
            is_next,
        } => Ast::Lit {
            positive: !positive,
            atom_idx,
            is_next,
        },
        Ast::Not(y) => *y,
        _ => Ast::Not(Box::new(x)),
    }
}
struct Candidates {
    owner: Vec<Option<usize>>,
    pos: Vec<Vec<Ast>>,
    neg: Vec<Vec<Ast>>,
}
impl Candidates {
    fn collect(&mut self, e: &Ast, c: &Ast) -> bool {
        if !has_next(e) {
            return true;
        }
        match e {
            Ast::And(v) => v.iter().all(|x| self.collect(x, c)),
            Ast::Imp(x, y) if !has_next(x) => {
                self.collect(y, &make_and(vec![c.clone(), *x.clone()]))
            }
            Ast::Lit {
                positive, atom_idx, ..
            } => {
                let dest = if *positive {
                    &mut self.pos
                } else {
                    &mut self.neg
                };
                dest[*atom_idx].push(c.clone());
                true
            }
            Ast::Not(x) if matches!(**x, Ast::Iff { .. }) => self.iff(x, c, true),
            Ast::Iff { .. } => self.iff(e, c, false),
            Ast::Or(items) => {
                if let Some(pairs) = self.enum_cases(items) {
                    for (i, cond) in pairs {
                        self.pos[i].push(make_and(vec![c.clone(), cond]))
                    }
                    return true;
                }
                let mut next = items.iter().filter(|x| has_next(x));
                if let (Some(x), None) = (next.next(), next.next()) {
                    let extra = make_and(
                        items
                            .iter()
                            .filter(|x| !has_next(x))
                            .cloned()
                            .map(neg)
                            .collect(),
                    );
                    return self.collect(x, &make_and(vec![c.clone(), extra]));
                }
                false
            }
            _ => false,
        }
    }
    fn iff(&mut self, e: &Ast, c: &Ast, invert: bool) -> bool {
        let Ast::Iff { lhs, rhs, negated } = e else {
            return false;
        };
        for (x, y) in [(lhs, rhs), (rhs, lhs)] {
            if let Ast::Lit {
                positive,
                atom_idx: i,
                is_next: true,
            } = **x
            {
                if self.owner[i].is_none() && !has_next(y) {
                    let mut expr = *y.clone();
                    if *negated ^ invert ^ !positive {
                        expr = neg(expr)
                    }
                    self.pos[i].push(make_and(vec![c.clone(), expr.clone()]));
                    self.neg[i].push(make_and(vec![c.clone(), neg(expr)]));
                    return true;
                }
            }
        }
        false
    }
    fn enum_cases(&self, items: &[Ast]) -> Option<Vec<(usize, Ast)>> {
        let mut result = vec![];
        let mut var = None;
        for item in items {
            let Ast::And(parts) = item else { return None };
            let mut atom = None;
            let mut cond = vec![];
            for p in parts {
                if let Ast::Lit {
                    is_next: true,
                    positive: true,
                    atom_idx: i,
                } = *p
                {
                    let v = self.owner[i]?;
                    if atom.replace(i).is_some() || var.replace(v).is_some_and(|k| k != v) {
                        return None;
                    }
                } else if has_next(p) {
                    return None;
                } else {
                    cond.push(p.clone())
                }
            }
            result.push((atom?, make_and(cond)));
        }
        Some(result)
    }
}
impl Builder<'_> {
    fn conjunction(&mut self, xs: &[i32]) -> i32 {
        if xs.len() == 1 {
            return xs[0];
        }
        let z = self.fresh();
        for &x in xs {
            self.clause(vec![-z, x])
        }
        self.clause(std::iter::once(z).chain(xs.iter().map(|x| -x)).collect());
        z
    }
    fn one_hot(&mut self, xs: &[i32]) -> i32 {
        let mut seen = xs[0];
        let mut terms = vec![];
        for &v in &xs[1..] {
            let y = self.fresh();
            self.clause(vec![-seen, y]);
            self.clause(vec![-v, y]);
            self.clause(vec![-y, seen, v]);
            terms.push(-self.conjunction(&[seen, v]));
            seen = y;
        }
        terms.insert(0, seen);
        self.conjunction(&terms)
    }
    fn functional_step(&mut self, a: usize, f: &[Ast], t: usize) -> Result<(usize, i32)> {
        let mut row = vec![];
        for e in f {
            row.push(match e {
                Ast::Lit {
                    positive,
                    atom_idx,
                    is_next: false,
                } => {
                    let x = self.rows[t][*atom_idx];
                    if *positive {
                        x
                    } else {
                        -x
                    }
                }
                _ => self.tseitin(e, t, None)?,
            });
        }
        let u = self.rows.len();
        self.rows.push(row);
        let mut ok = vec![];
        for d in &self.m.spec.decls {
            if d.kind != DeclKind::Bool {
                ok.push(self.one_hot(&self.ids(u, &d.atom_slots)))
            }
        }
        if !self.m.rules().is_empty() {
            ok.push(self.tseitin(&make_and(self.m.rules().to_vec()), u, None)?)
        }
        ok.push(self.tseitin(&self.m.action_expr(a), t, Some(u))?);
        Ok((u, self.conjunction(&ok)))
    }
}
impl Model {
    fn function(&self, a: usize) -> Result<Option<Vec<Ast>>> {
        let n = self.spec.num_atoms;
        let mut c = Candidates {
            owner: vec![None; n],
            pos: vec![vec![]; n],
            neg: vec![vec![]; n],
        };
        for (j, d) in self.spec.decls.iter().enumerate() {
            if d.kind != DeclKind::Bool {
                for &i in &d.atom_slots {
                    c.owner[i] = Some(j)
                }
            }
        }
        for e in self
            .spec
            .transitions
            .iter()
            .chain([&self.spec.actions[a].effect])
        {
            if !c.collect(e, &Ast::Const(true)) {
                return Ok(None);
            }
        }
        let mut f = vec![Ast::Const(false); n];
        for d in &self.spec.decls {
            let pos = d.atom_slots.iter().any(|&i| !c.pos[i].is_empty());
            let negative = d.atom_slots.iter().any(|&i| !c.neg[i].is_empty());
            for &i in &d.atom_slots {
                f[i] = if d.values.len() == 1 && d.kind != DeclKind::Bool {
                    Ast::Const(true)
                } else if !pos && !negative {
                    return Ok(None);
                } else if pos && (!negative || d.kind == DeclKind::Bool) {
                    make_or(c.pos[i].clone())
                } else if !pos {
                    neg(make_or(c.neg[i].clone()))
                } else {
                    make_and(vec![
                        make_or(c.pos[i].clone()),
                        neg(make_or(c.neg[i].clone())),
                    ])
                };
            }
        }
        let mut b = Builder::path(self, 2, &[(a, 0, 1)])?;
        let mut mismatch = vec![];
        for (i, e) in f.iter().enumerate() {
            let lit = b.tseitin(e, 0, None)?;
            mismatch.push(b.diff(b.rows[1][i], lit));
        }
        b.clause(mismatch);
        Ok(b.solve()?.is_none().then_some(f))
    }
    fn evaluate_step(&self, a: usize, f: &[Ast], s: &State) -> Result<Option<State>> {
        let atoms = vals_to_atoms(&self.spec, s);
        let out = f
            .iter()
            .map(|e| eval_ast(e, &atoms, None, None))
            .collect::<std::result::Result<Vec<_>, _>>()?;
        let mut state = vec![];
        for d in &self.spec.decls {
            if d.kind == DeclKind::Bool {
                state.push(Val::Bool(out[d.atom_slots[0]]))
            } else {
                let mut on = d.atom_slots.iter().enumerate().filter(|(_, i)| out[**i]);
                let Some((j, _)) = on.next() else {
                    return Ok(None);
                };
                if on.next().is_some() {
                    return Ok(None);
                }
                state.push(d.values[j].clone())
            }
        }
        if self.holds(&make_and(self.rules().to_vec()), &state, None)?
            && self.holds(&self.action_expr(a), s, Some(&state))?
        {
            Ok(Some(state))
        } else {
            Ok(None)
        }
    }
    fn sequence(&self, a: usize, b: usize) -> Result<Builder<'_>> {
        Builder::path(self, 3, &[(a, 0, 1), (b, 1, 2)])
    }
    fn asymmetric(&self, a: usize, b: usize, fa: &[Ast], fb: &[Ast]) -> Result<Option<State>> {
        let mut q = self.sequence(a, b)?;
        let (mid, ok1) = q.functional_step(b, fb, 0)?;
        let (_, ok2) = q.functional_step(a, fa, mid)?;
        q.clause(vec![-ok1, -ok2]);
        if let Some(w) = q.solve()? {
            if let Some(s) = self.evaluate_step(b, fb, &w[0])? {
                replay(self.evaluate_step(a, fa, &s)?.is_none())?
            }
            return Ok(Some(w[0].clone()));
        }
        Ok(None)
    }
    fn guard_block(&self, a: usize, b: usize) -> Result<Option<State>> {
        let mut q = self.sequence(a, b)?;
        let guard = &self.spec.actions[b].guard;
        q.require(guard, 0, None, true)?;
        if let Some(w) = q.solve()? {
            replay(!self.holds(guard, &w[0], None)?)?;
            return Ok(Some(w[0].clone()));
        }
        let mut q = Builder::path(self, 4, &[(a, 0, 1), (b, 1, 2), (b, 0, 3)])?;
        let guard = &self.spec.actions[a].guard;
        q.require(guard, 3, None, true)?;
        if let Some(w) = q.solve()? {
            replay(!self.holds(guard, &w[3], None)?)?;
            return Ok(Some(w[0].clone()));
        }
        Ok(None)
    }
    fn commutativity(
        &self,
        g: &Graph,
        actions: &[usize],
        explicit: bool,
        cache: &mut DetCache,
        out: &mut Vec<String>,
    ) -> Result<bool> {
        if actions.len() < 2 {
            out.push("[structure] commutativity: N/A (fewer than 2 named actions)".into());
            return Ok(false);
        }
        if actions.len() > MAX_PAIRS_AUTO && !explicit {
            out.push(format!("[structure] commutativity: SKIPPED (spec has {} > {MAX_PAIRS_AUTO} actions; pass `--actions ACT1,ACT2,...` to audit specific pairs)",actions.len()));
            return Ok(true);
        }
        self.ensure_det(actions, cache)?;
        let mut detail = vec![];
        let (mut commutes, mut order, mut trunc, mut failed) = (0, 0, 0, 0);
        let mut funcs = HashMap::new();
        for (i, (a, b)) in pairs(actions).enumerate() {
            let (x, y) = (self.label(a), self.label(b));
            let pair = &g.bfs.pair_results[i];
            let prefix = format!("  pair ({x}, {y}): ");
            let nd = [a, b]
                .into_iter()
                .filter(|j| cache[j].is_some())
                .map(|j| self.label(j))
                .collect::<Vec<_>>();
            if !nd.is_empty() {
                failed += 1;
                let note = if g.bfs.truncated {
                    ""
                } else if pair.rel_eq == Some(true) {
                    "; reachable relational composition R_a o R_b == R_b o R_a holds"
                } else {
                    "; reachable relational composition R_a o R_b != R_b o R_a"
                };
                detail.push(format!(
                    "{prefix}NON-COMMUTATIVE (non-deterministic action: {}{note})",
                    nd.join(", ")
                ));
                continue;
            }
            let mut q = Builder::path(self, 5, &[(a, 0, 1), (b, 1, 2), (b, 0, 3), (a, 3, 4)])?;
            q.different(2, 4);
            if let Some(w) = q.solve()? {
                failed += 1;
                detail.push(format!("{prefix}NON-COMMUTATIVE (divergent state: witness s0 [{}] = {}: {x};{y} -> {} -> {} vs {y};{x} -> {} -> {})",g.tag(&w[0]),self.fmt(&w[0]),self.fmt(&w[1]),self.fmt(&w[2]),self.fmt(&w[3]),self.fmt(&w[4])));
                continue;
            }
            for j in [a, b] {
                if let std::collections::hash_map::Entry::Vacant(slot) = funcs.entry(j) {
                    slot.insert(self.function(j)?);
                }
            }
            let mut universal = false;
            let mut vacuous = false;
            let asym = if let Some((s, ab)) = &pair.asym_state {
                Some((g.state(s), *ab))
            } else if let (Some(fa), Some(fb)) = (&funcs[&a], &funcs[&b]) {
                let ab = self.asymmetric(a, b, fa, fb)?;
                let ba = self.asymmetric(b, a, fb, fa)?;
                universal = ab.is_none() && ba.is_none();
                ab.map(|s| (s, true)).or_else(|| ba.map(|s| (s, false)))
            } else {
                let ab = self.sequence(a, b)?.solve()?;
                let ba = self.sequence(b, a)?.solve()?;
                if ab.is_none() && ba.is_none() {
                    universal = true;
                    vacuous = true;
                    None
                } else {
                    self.guard_block(a, b)?
                        .map(|s| (s, true))
                        .or(self.guard_block(b, a)?.map(|s| (s, false)))
                }
            };
            let status = if let Some((s, ab)) = asym {
                order += 1;
                let (first, second) = if ab { (x, y) } else { (y, x) };
                format!("DIAMOND-SAFE (order-dependent enablement: {first};{second} enabled while {second};{first} blocked at witness s0 [{}] = {}; never diverges when both run, DRAT-certified)",g.tag(&s),self.fmt(&s))
            } else if universal {
                commutes += 1;
                if !vacuous && !pair.has_reachable_2step {
                    vacuous = self.sequence(a, b)?.solve()?.is_none()
                }
                let note = if vacuous {
                    "; vacuously empty 2-step composition"
                } else {
                    ""
                };
                format!("COMMUTES (diamond + universal enablement{note}, DRAT-certified)")
            } else if !g.bfs.truncated {
                commutes += 1;
                "COMMUTES (DRAT diamond + reachable enablement)".into()
            } else {
                trunc += 1;
                format!(
                    "DIAMOND-SAFE (enablement unverified: BFS truncated at --max-states={})",
                    g.max
                )
            };
            detail.push(prefix + &status)
        }
        let safe = order + trunc;
        let head = if failed > 0 {
            format!("{failed} NON-COMMUTATIVE")
        } else if safe == 0 {
            "ALL COMMUTE".into()
        } else if trunc == 0 {
            "DIAMOND-SAFE (order-dependent enablement)".into()
        } else if order == 0 {
            format!(
                "DIAMOND-SAFE (enablement unverified: BFS truncated at --max-states={})",
                g.max
            )
        } else {
            "DIAMOND-SAFE (order-dependent / unverified enablement)".into()
        };
        out.push(format!("[structure] commutativity: {head} (commutes={commutes}, diamond_safe={safe}, non_commutative={failed})"));
        out.extend(detail);
        Ok(safe + failed > 0)
    }
}

// Encode sparse attainable sums rather than taking the Cartesian product of all
// variables in the comparison. Keep declaration terms in expression order.
fn linear(e: &IntAst, spec: &Spec) -> Result<(i128, Vec<(usize, i128)>)> {
    match e {
        IntAst::Const(c) => Ok((*c, vec![])),
        IntAst::Var {
            name,
            is_next: false,
        } => Ok((
            0,
            vec![(
                spec.decls
                    .iter()
                    .position(|v| v.name == *name)
                    .ok_or("unknown variable")?,
                1,
            )],
        )),
        IntAst::Var { .. } => Err("unexpected next-state reference".into()),
        IntAst::Bin { op, lhs, rhs } => {
            let (c, mut terms) = linear(lhs, spec)?;
            let (d, right) = linear(rhs, spec)?;
            let sign = if *op == '+' { 1 } else { -1 };
            for (i, k) in right {
                if let Some(j) = terms.iter().position(|(v, _)| *v == i) {
                    terms[j].1 += sign * k;
                    if terms[j].1 == 0 {
                        terms.remove(j);
                    }
                } else {
                    terms.push((i, sign * k))
                }
            }
            let c = if sign == 1 {
                c.checked_add(d)
            } else {
                c.checked_sub(d)
            }
            .ok_or("Integer arithmetic overflow")?;
            Ok((c, terms))
        }
    }
}
impl Builder<'_> {
    fn at_most_one(&mut self, lits: &[i32]) {
        let n = lits.len();
        if n <= 4 {
            for (i, &x) in lits.iter().enumerate() {
                for &y in &lits[i + 1..] {
                    self.clause(vec![-x, -y])
                }
            }
            return;
        }
        let ladder: Vec<_> = (0..n - 1).map(|_| self.fresh()).collect();
        self.clause(vec![-lits[0], ladder[0]]);
        for i in 1..n - 1 {
            self.clause(vec![-lits[i], ladder[i]]);
            self.clause(vec![-ladder[i - 1], ladder[i]]);
            self.clause(vec![-ladder[i - 1], -lits[i]]);
        }
        self.clause(vec![-ladder[n - 2], -lits[n - 1]])
    }
    fn sums(&mut self, c: i128, terms: &[(usize, i128)], t: usize) -> Result<Vec<(i128, i32)>> {
        let mut row = vec![];
        if terms.is_empty() {
            let lit = self.fresh();
            self.clause(vec![lit]);
            return Ok(vec![(c, lit)]);
        }
        for &(i, k) in terms {
            let d = &self.m.spec.decls[i];
            let mut values = vec![];
            for (&slot, v) in d.atom_slots.iter().zip(&d.values) {
                let Val::Int(v) = v else {
                    return Err("expected integer variable".into());
                };
                values.push((k * i128::from(*v), self.rows[t][slot]))
            }
            if row.is_empty() {
                for (v, lit) in values {
                    row.push((c.checked_add(v).ok_or("Integer arithmetic overflow")?, lit))
                }
                continue;
            }
            let mut next = BTreeMap::new();
            for &(s, _) in &row {
                for &(v, _) in &values {
                    next.insert(s.checked_add(v).ok_or("Integer arithmetic overflow")?, 0);
                    if next.len() > 65536 {
                        return Err(
                            "linear integer expression range spans more than 65536 values".into(),
                        );
                    }
                }
            }
            for lit in next.values_mut() {
                *lit = self.fresh()
            }
            for (s, x) in row {
                for &(v, y) in &values {
                    self.clause(vec![-x, -y, next[&(s + v)]])
                }
            }
            self.at_most_one(&next.values().copied().collect::<Vec<_>>());
            row = next.into_iter().collect();
        }
        Ok(row)
    }
}

enum Property {
    Conserve(IntAst),
    Increase(IntAst),
    Latch(Ast),
    Symmetry(Vec<usize>),
}
impl Model {
    /// `structure_audit._parse_symmetry_cli_spec`: the same checks, in the same order.
    fn permutation(&self, sym_str: &str) -> Result<Vec<usize>> {
        let decls = &self.spec.decls;
        let raw = crate::py_text::py_strip(sym_str);
        if raw.is_empty() {
            return Err("--symmetry requires at least one `v:w` variable pair".into());
        }
        let split = split_top_level(raw).ok_or_else(|| {
            format!("invalid --symmetry spec {}: unbalanced brackets", py_repr(sym_str))
        })?;
        let parts: Vec<&str> = split.into_iter().map(crate::py_text::py_strip).collect();
        if parts.iter().any(|p| p.is_empty()) {
            return Err(format!("invalid --symmetry spec {}: empty pair entry", py_repr(sym_str)).into());
        }
        let lookup = |s: &str| self.names.iter().position(|n| n == s);
        let distinct = |part: &str| format!("--symmetry requires distinct variables (`v != w`), got {}", py_repr(part));
        let disjoint = || {
            format!(
                "--symmetry variables must be pairwise disjoint (involution), duplicate in {}",
                py_repr(sym_str)
            )
        };
        let mut seen = HashSet::new();
        let mut pairs = vec![];
        for part in parts {
            if part.matches(':').count() != 1 {
                return Err(format!("invalid --symmetry pair {}: expected `v:w`", py_repr(part)).into());
            }
            let (l, r) = part.split_once(':').unwrap_or_default();
            let (l, r) = (canonical_ref_key(l), canonical_ref_key(r));
            if l.is_empty() || r.is_empty() {
                return Err(format!("invalid --symmetry pair {}: expected non-empty `v:w`", py_repr(part)).into());
            }
            // Whole pool-slot or record-map-slot shorthand `pool[k1]:pool[k2]` / `u[k1]:u[k2]`
            if let (Some((d, _)), Some((pl, kl)), Some((pr, kr))) = (
                &self.domain,
                l.strip_suffix(']').and_then(|s| s.split_once('[')),
                r.strip_suffix(']').and_then(|s| s.split_once('[')),
            ) {
                if let Some(pool) = d.pools.get(pl) {
                    if !d.pools.contains_key(pr) || pl != pr {
                        return Err(format!(
                            "--symmetry pool slot pair {} must reference the same declared pool",
                            py_repr(part)
                        )
                        .into());
                    }
                    let resolve_key = |ks: &str| {
                        let ks = ks.trim();
                        if let Ok(n) = ks.parse::<i64>() {
                            pool.key_index(&xiryu_decl_ir::MapKey::Int(n))
                        } else {
                            pool.key_index(&xiryu_decl_ir::MapKey::Label(ks.to_string()))
                        }
                    };
                    let (Some(il), Some(ir)) = (resolve_key(kl), resolve_key(kr)) else {
                        return Err(format!(
                            "--symmetry pool index out of range 0..{} in {}",
                            pool.size - 1,
                            py_repr(part)
                        )
                        .into());
                    };
                    if il == ir {
                        return Err(distinct(part).into());
                    }
                    let kl_disp = pool.keys[il].display();
                    let kr_disp = pool.keys[ir].display();
                    for f in &pool.fields {
                        let i = lookup(&format!("{pl}[{kl_disp}].{}", f.name)).ok_or("missing translated variable")?;
                        let j = lookup(&format!("{pr}[{kr_disp}].{}", f.name)).ok_or("missing translated variable")?;
                        if seen.contains(&i) || seen.contains(&j) {
                            return Err(disjoint().into());
                        }
                        seen.extend([i, j]);
                        pairs.push((i, j));
                    }
                    continue;
                }
                if let Some(m) = d.maps.get(pl) {
                    if let xiryu_decl_ir::MapValueKind::Record(ref fields) = m.value {
                        if !d.maps.contains_key(pr) || pl != pr {
                            return Err(format!(
                                "--symmetry record map pair {} must reference the same declared map",
                                py_repr(part)
                            )
                            .into());
                        }
                        let parse_ks = |ks: &str| -> Option<Vec<usize>> {
                            let keys: Vec<xiryu_decl_ir::MapKey> = ks
                                .split(',')
                                .map(|s| {
                                    let s = s.trim();
                                    if let Ok(n) = s.parse::<i64>() {
                                        xiryu_decl_ir::MapKey::Int(n)
                                    } else {
                                        xiryu_decl_ir::MapKey::Label(s.to_string())
                                    }
                                })
                                .collect();
                            m.key_indices(&keys)
                        };
                        let (Some(kil), Some(kir)) = (parse_ks(kl), parse_ks(kr)) else {
                            return Err(format!(
                                "--symmetry map key out of domain in {}",
                                py_repr(part)
                            )
                            .into());
                        };
                        if kil == kir {
                            return Err(distinct(part).into());
                        }
                        for f in fields {
                            let i = lookup(&m.cell_display_name(&kil, Some(&f.name)))
                                .ok_or("missing translated variable")?;
                            let j = lookup(&m.cell_display_name(&kir, Some(&f.name)))
                                .ok_or("missing translated variable")?;
                            if seen.contains(&i) || seen.contains(&j) {
                                return Err(disjoint().into());
                            }
                            seen.extend([i, j]);
                            pairs.push((i, j));
                        }
                        continue;
                    }
                }
            }
            let i = lookup(&l)
                .ok_or_else(|| format!("--symmetry: unknown state variable {}", py_repr(&l)))?;
            let j = lookup(&r)
                .ok_or_else(|| format!("--symmetry: unknown state variable {}", py_repr(&r)))?;
            if i == j {
                return Err(distinct(part).into());
            }
            if seen.contains(&i) || seen.contains(&j) {
                return Err(disjoint().into());
            }
            let (a, b) = (&decls[i], &decls[j]);
            let tag = |i: usize| {
                self.domain
                    .as_ref()
                    .and_then(|(d, _)| d.find_decl_by_xry_name(&decls[i].name))
                    .map(|v| match v.kind.as_str() {
                        "var" | "flag" => "bool",
                        "counter" | "int" => "int",
                        other => other,
                    })
            };
            if a.kind != b.kind
                || tag(i) != tag(j)
                || a.values.len() != b.values.len()
                || !a.values.iter().all(|x| b.values.contains(x))
            {
                return Err(format!(
                    "--symmetry pair {} has incompatible kinds/domains ({} vs {})",
                    py_repr(part),
                    py_repr(&l),
                    py_repr(&r)
                )
                .into());
            }
            seen.extend([i, j]);
            pairs.push((i, j));
        }
        let mut swap: Vec<usize> = (0..decls.len()).collect();
        for (i, j) in pairs {
            swap.swap(i, j)
        }
        Ok(swap)
    }
    fn symmetry(&self, name: &str, swap: &[usize]) -> Result<(String, bool)> {
        let mut perm: Vec<usize> = (0..self.spec.num_atoms).collect();
        for (d, &i) in self.spec.decls.iter().zip(swap) {
            let other = &self.spec.decls[i];
            for (j, &slot) in d.atom_slots.iter().enumerate() {
                let k = if d.kind == DeclKind::Bool {
                    0
                } else {
                    other.values.iter().position(|v| *v == d.values[j]).unwrap()
                };
                perm[slot] = other.atom_slots[k]
            }
        }
        let mut tr = self.spec.transitions.clone();
        tr.extend(self.disjunction());
        let mut checks = vec![
            ("Assume", make_and(self.rules().to_vec())),
            ("Init", make_and(self.spec.inits.clone())),
            ("Trans", make_and(tr)),
        ];
        if matches!(self.spec.mode, Mode::Bmc | Mode::Induction) && !self.spec.forbids.is_empty() {
            checks.push(("Property", make_or(self.spec.forbids.clone())))
        }
        for (component, e) in checks {
            let two = component == "Trans";
            let n = if two { 2 } else { 1 };
            let mut q = Builder::new(self, n, component != "Assume")?;
            for t in 0..n {
                q.rows.push(q.ids(t, &perm))
            }
            let x = q.tseitin(&e, 0, two.then_some(1))?;
            let y = q.tseitin(&e, n, two.then_some(n + 1))?;
            q.clause(vec![x, y]);
            q.clause(vec![-x, -y]);
            if let Some(w) = q.solve()? {
                let sw: Witness = w
                    .iter()
                    .map(|s| swap.iter().map(|&i| s[i].clone()).collect())
                    .collect();
                replay(self.holds(&e, &w[0], w.get(1))? != self.holds(&e, &sw[0], sw.get(1))?)?;
                let mut s = self.fmt(&w[0]);
                let mut sig = self.fmt(&sw[0]);
                if two {
                    s += &format!(" -> s' = {}", self.fmt(&w[1]));
                    sig += &format!(" -> sigma(s') = {}", self.fmt(&sw[1]))
                }
                return Ok((format!("[structure] symmetry: ASYMMETRIC: {name} (component {component}: s = {s}, sigma(s) = {sig})"),false));
            }
        }
        Ok((
            format!("[structure] symmetry: SYMMETRIC: {name} (1-step DRAT equivariant)"),
            true,
        ))
    }
    fn property(&self, expr: &str, prop: &Property) -> Result<(String, bool)> {
        let name = printable(crate::py_text::py_strip(expr));
        if let Property::Symmetry(perm) = prop {
            return self.symmetry(&name, perm);
        }
        let mut q = Builder::new(self, 2, true)?;
        for t in &self.spec.transitions {
            q.require(t, 0, Some(1), false)?
        }
        if let Some(actions) = self.disjunction() {
            q.require(&actions, 0, Some(1), false)?
        }
        let conserve = matches!(prop, Property::Conserve(_));
        let kind = if conserve { "conserve" } else { "monotone" };
        let head = match prop {
            Property::Conserve(e) | Property::Increase(e) => {
                let (c, terms) = linear(e, &self.spec)?;
                let mut pre = q.sums(c, &terms, 0)?;
                let post = q.sums(c, &terms, 1)?;
                if conserve {
                    for ((_, x), (_, y)) in pre.into_iter().zip(post) {
                        q.clause(vec![-x, -y])
                    }
                    "CONSERVED"
                } else {
                    pre.sort_unstable();
                    let mut ge = vec![0; pre.len()];
                    let last = pre.len() - 1;
                    ge[last] = pre[last].1;
                    for i in (0..last).rev() {
                        ge[i] = q.fresh();
                        q.clause(vec![-ge[i], pre[i].1, ge[i + 1]])
                    }
                    for (v, x) in post {
                        let i = pre.partition_point(|(w, _)| *w <= v);
                        if let Some(&lit) = ge.get(i) {
                            q.clause(vec![-x, lit])
                        } else {
                            q.clause(vec![-x])
                        }
                    }
                    "MONOTONE (>=)"
                }
            }
            Property::Latch(e) => {
                q.require(e, 0, None, false)?;
                q.require(e, 1, None, true)?;
                "MONOTONE (latch: true -> true)"
            }
            Property::Symmetry(_) => unreachable!(),
        };
        let Some(w) = q.solve()? else {
            return Ok((
                format!("[structure] {kind}: {head}: {name} (1-step inductive DRAT)"),
                true,
            ));
        };
        let (s, t) = (&w[0], &w[1]);
        let change = match prop {
            Property::Conserve(e) | Property::Increase(e) => {
                let a = e.evaluate(&self.spec, s)?;
                let b = e.evaluate(&self.spec, t)?;
                replay(if conserve { a != b } else { b < a })?;
                format!("{a} -> {b}")
            }
            Property::Latch(e) => {
                replay(self.holds(e, s, None)? && !self.holds(e, t, None)?)?;
                "true -> false".into()
            }
            Property::Symmetry(_) => unreachable!(),
        };
        for i in 0..self.spec.actions.len().max(1) {
            if self.holds(&self.action_expr(i), s, Some(t))? {
                return Ok((format!("[structure] {kind}: VIOLATION ({kind}): {name} (action {}: {change}; s0 = {}, s1 = {})",self.label(i),self.fmt(s),self.fmt(t)),false));
            }
        }
        Err("structure: SAT witness has no matching action".into())
    }
}
/// The 1-step translation validation `Model::load` runs on a `--domain` spec: `validate_translation`, or a stand-in
/// in tests.
type TvFn<'a> = dyn Fn(&SolverConfig, &BSemantics, &Spec) -> std::result::Result<crate::tv::TvOutput, SolveError> + 'a;

#[cfg(test)]
fn audit_with(o: Options, tv: &TvFn<'_>) -> Result<(u8, Vec<String>)> {
    audit_with_registry(
        o,
        tv,
        &crate::verified_domain_registry::default_verified_domain_registry(),
    )
}

fn audit_with_registry(
    o: Options,
    tv: &TvFn<'_>,
    registry: &crate::verified_domain_impl::DefaultVerifiedDomainRegistry,
) -> Result<(u8, Vec<String>)> {
    let m = Model::load(&o, tv, registry)?;
    audit_model(m, &o)
}

/// Result returned to `xiryu check --audit` when reusing an already-validated model.
pub(super) struct AuditStructureOutput {
    pub(super) exit_code: u8,
    pub(super) status: String,
    pub(super) lines: Vec<String>,
}

/// Run the default 5 structural checks (`coverage`, `determinism`, `idempotence`, `commutativity`,
/// `scc`) against an already-parsed, lowered, and 1-step-TV-validated model.
#[allow(clippy::too_many_arguments)]
pub(super) fn run_for_audit(
    path: String,
    cfg: SolverConfig,
    mut spec: Spec,
    domain: Option<(DeclarativeSpec, Option<DeclarativeSchema>)>,
    verified_domain: Option<String>,
    tier1_origin: Option<String>,
    strict: bool,
) -> std::result::Result<AuditStructureOutput, (u8, String)> {
    let (labels, names) = if let Some((ref decl, _)) = domain {
        let mut labels = Vec::new();
        let mut actions = Vec::new();
        for (axry, alabel, is_st) in decl.effective_action_entries() {
            if is_st {
                continue;
            }
            let Some(found) = spec.actions.iter().find(|x| x.name == axry) else {
                return Err((2, "missing translated action".to_owned()));
            };
            actions.push(found.clone());
            labels.push(alabel);
        }
        spec.actions = actions;
        if spec.actions.is_empty() && spec.transitions.is_empty() {
            spec.transitions.push(Ast::Const(false));
        }
        let mut names = Vec::with_capacity(spec.decls.len());
        for v in &spec.decls {
            let Some(decl_var) = decl.find_decl_by_xry_name(&v.name) else {
                return Err((2, "missing translated variable".to_owned()));
            };
            names.push(display_name(&decl_var));
        }
        (labels, names)
    } else {
        let labels = spec
            .actions
            .iter()
            .map(|a| spec.public_name(&a.name).to_owned())
            .collect();
        let names = spec
            .decls
            .iter()
            .map(|d| spec.public_name(&d.name).to_owned())
            .collect();
        (labels, names)
    };
    let rule_start = spec
        .decls
        .iter()
        .filter(|d| d.kind != DeclKind::Bool)
        .map(|d| {
            let n = d.values.len();
            1 + n * (n - 1) / 2
        })
        .sum();
    let m = Model {
        spec,
        cfg,
        domain,
        verified_domain,
        tier1_origin,
        names,
        labels,
        rule_start,
    };
    let o = Options {
        path,
        checks: CHECKS.map(str::to_owned).into(),
        max: 50000,
        strict,
        ..Default::default()
    };
    match audit_model(m, &o) {
        Ok((code, lines)) => {
            let status = lines
                .last()
                .and_then(|l| l.strip_prefix("[structure] Result: "))
                .map(|s| s.split(' ').next().unwrap_or(s).to_owned())
                .unwrap_or_else(|| match code {
                    0 => "PASS".to_owned(),
                    1 => "FAIL".to_owned(),
                    3 => "VACUOUS".to_owned(),
                    4 => "REJECTED".to_owned(),
                    _ => "ERROR".to_owned(),
                });
            Ok(AuditStructureOutput {
                exit_code: code,
                status,
                lines,
            })
        }
        Err(Error::Rejected(msg)) => Err((4, msg)),
        Err(Error::Cli(e)) => Err((2, match e {
            CliErr::Msg(m) | CliErr::Spec(m) => m,
        })),
    }
}

fn audit_model(m: Model, o: &Options) -> Result<(u8, Vec<String>)> {
    let actions = m.select(&o)?;
    let terminals = std::cell::LazyCell::new(|| StateExpr::new(&m.spec, "--terminal", None));
    let terminal = make_or(
        o.terminals
            .iter()
            .map(|t| m.boolean(t, "--terminal", &terminals))
            .collect::<Result<_>>()?,
    );
    let mut props = vec![];
    for s in &o.conserves {
        props.push((s, Property::Conserve(m.integer(s, "--conserve")?)))
    }
    let monotones = std::cell::LazyCell::new(|| StateExpr::new(&m.spec, "--monotone", None));
    for s in &o.monotones {
        if crate::py_text::py_strip(s).is_empty() {
            return Err(CliErr::spec("--monotone: empty expression").into());
        }
        // `structure_audit._parse_monotone_cli_expr`: a `.xry` spec decides from the tokens
        // (Issues #119, #127); a `--domain` spec from the message / text (c445bb9).
        let toks = m.cli_tokens(s);
        // Python hands the stripped text to its integer parser (its messages quote it so).
        let prop = match m.integer(crate::py_text::py_strip(s), "--monotone") {
            Ok(e) => Property::Increase(e),
            Err(int_err) => {
                let next = match &toks {
                    Some(t) => t.iter().any(|t| t.starts_with("next.")),
                    None => matches!(&int_err, Error::Cli(CliErr::Spec(e) | CliErr::Msg(e)) if e.contains("next")),
                };
                if next {
                    return Err(int_err);
                }
                match m.boolean(s, "--monotone", &monotones) {
                    Ok(b) => Property::Latch(b),
                    Err(bool_err) => {
                        let arith = match &toks {
                            Some(t) => t.iter().any(|t| t == "+" || t == "-"),
                            None => s.contains('+') || s.contains('-'),
                        };
                        // A formula size limit (Issue #136) is the answer for either reading.
                        let size = matches!(&bool_err, Error::Cli(CliErr::Spec(e) | CliErr::Msg(e))
                            if crate::xry_parser::is_formula_size_error(e));
                        return Err(if arith && !size { int_err } else { bool_err });
                    }
                }
            }
        };
        props.push((s, prop));
    }
    for s in &o.symmetries {
        props.push((s, Property::Symmetry(m.permutation(s)?)))
    }
    let Some(init) = m.solve(&cnf::sanity_cnf(&m.spec)?)? else {
        return Ok((
            3,
            vec!["[structure] Result: VACUOUS (init + assume/rule is unsatisfiable)".into()],
        ));
    };
    for e in m.spec.inits.iter().chain(&m.spec.rules) {
        replay(m.holds(e, &init[0], None)?)?
    }
    let domain = m
        .domain
        .as_ref()
        .map(|(d, _)| {
            format!(
                " (domain: {}, 1-step DRAT TV: PASS)",
                printable(&d.schema_name)
            )
        })
        .unwrap_or_default();
    let mut out = vec![format!("[structure] Spec: {}{domain}", printable(&o.path))];
    if let Some(ref dname) = m.verified_domain {
        out.push(format!(
            "[xiryu] Assurance: {}",
            crate::verified_domain_registry::tier2_assurance_line(
                dname,
                crate::verified_domain_spec::Tier2Assurance::NativeDomainTv
            )
        ));
        out.push(format!(
            "[xiryu] Scope: Tier 2 native domain structure audit (1-step DRAT TV); unmodeled: {}",
            crate::verified_domain_registry::tier2_unmodeled_line(
                "anything not declared in the spec or audited property",
                dname
            )
        ));
    } else if let Some(ref origin) = m.tier1_origin {
        out.push(format!(
            "[xiryu] Assurance: {}",
            crate::frontend_plugin_stdio::tier1_assurance_line(origin)
        ));
        out.push(format!(
            "[xiryu] Scope: Tier 1 external frontend plugin structure audit; unmodeled: {}",
            crate::frontend_plugin_stdio::tier1_unmodeled_line(
                "anything not declared in the spec or audited property",
                origin
            )
        ));
    }
    let mut failed = false;
    if !o.checks.is_empty() {
        let explicit = !o.actions.is_empty();
        let comm = if o.checks.iter().any(|s| s == "commutativity")
            && (explicit || actions.len() <= MAX_PAIRS_AUTO)
        {
            pairs(&actions).collect()
        } else {
            vec![]
        };
        let g = m.graph(&o, &terminal, &init[0], &comm)?;
        let mut cache = DetCache::new();
        for k in &o.checks {
            let defect = match k.as_str() {
                "coverage" => m.coverage(&g, &terminal, &mut out)?,
                "determinism" => m.determinism(&g, &actions, &mut cache, &mut out)?,
                "idempotence" => m.idempotence(&g, &actions, &mut out)?,
                "commutativity" => m.commutativity(&g, &actions, explicit, &mut cache, &mut out)?,
                "scc" => m.scc(&g, &mut out),
                _ => unreachable!(),
            };
            failed |= defect && o.strict;
        }
    }
    for (s, p) in props {
        let (line, ok) = m.property(s, &p)?;
        out.push(line);
        failed |= !ok
    }
    out.push(format!(
        "[structure] Result: {}",
        if failed { "FAIL" } else { "PASS" }
    ));
    Ok((u8::from(failed), out))
}

#[cfg(test)]
mod tests {
    use super::{canonical_ref_key, split_top_level};

    /// The TV-failure branch (Issue #137 P2c; its Python test mocked `validate_translation` under
    /// `audit_structure`): the real audit path (`audit_with` -> `Model::load` -> `tv_gate`, then `render`, which
    /// `cmd_structure` writes) with a TV stand-in that returns a real `FAIL` (real `validate_translation` against
    /// a Path A spec that lost its actions; the correspondence check fails before any solver runs). Nothing is
    /// audited: no `[structure]` line, `[xiryu] ERROR` on stderr, exit 2.
    #[test]
    fn declarative_tv_failure_stops_the_audit_with_an_error() {
        use super::*;
        use std::cell::{Cell, RefCell};
        if tools::find_cadical().is_err() || tools::find_kernel("XIRYU_KERNEL", "xiryu-kernel").is_err() {
            assert!(
                std::env::var_os("CI").is_none() && std::env::var_os("XIRYU_REQUIRE_CADICAL").is_none(),
                "cadical / xiryu-kernel not found in CI"
            );
            return;
        }
        let dir = std::env::temp_dir().join(format!("xiryu-structure-tv-{}", std::process::id()));
        std::fs::create_dir_all(&dir).unwrap();
        let path = dir.join("ok.dsl");
        std::fs::write(&path, "states s0, s1\ninitial s0\ntransition go: s0 -> s1\nforbid false\n").unwrap();
        let path_s = path.to_string_lossy().into_owned();
        let args: Vec<String> = ["--domain", "state_machine", path_s.as_str()].iter().map(|s| s.to_string()).collect();
        let calls = Cell::new(0);
        let reason = RefCell::new(String::new());
        let failing = |cfg: &SolverConfig, sem: &BSemantics, spec: &Spec| {
            calls.set(calls.get() + 1);
            let mut broken = spec.clone();
            broken.actions.clear();
            let out = validate_translation(cfg, sem, &broken)?;
            assert_eq!(out.status, "FAIL");
            *reason.borrow_mut() = out.reason.clone();
            Ok(out)
        };
        let (code, stdout, stderr) = render(audit_with(parse(&args).ok().expect("options parse"), &failing));
        std::fs::remove_dir_all(&dir).ok();
        assert_eq!(calls.get(), 1);
        assert_eq!((code, stdout.as_str()), (2, ""), "{stderr}");
        assert_eq!(
            stderr,
            format!(
                "[xiryu] ERROR: DOMAIN MISMATCH: 1-step translation validation failed on {path_s} (declarative domain 'state_machine'): {}\n",
                reason.borrow()
            )
        );

        // The same path with the real `validate_translation` audits the spec (the stand-in is the only change).
        let (code, stdout, stderr) = {
            std::fs::create_dir_all(&dir).unwrap();
            std::fs::write(&path, "states s0, s1\ninitial s0\ntransition go: s0 -> s1\nforbid false\n").unwrap();
            let r = render(audit_with(parse(&args).ok().expect("options parse"), &validate_translation));
            std::fs::remove_dir_all(&dir).ok();
            r
        };
        assert_eq!(code, 0, "{stdout}{stderr}");
        assert!(stdout.contains("(domain: state_machine, 1-step DRAT TV: PASS)"), "{stdout}");
        assert!(stdout.ends_with("[structure] Result: PASS\n"), "{stdout}");
    }

    #[test]
    fn split_top_level_keeps_bracketed_commas() {
        for raw in ["a", "a,b", " a , b ", "a,,b", ",", "", "a:b,c:d", "x y,z"] {
            assert_eq!(split_top_level(raw).unwrap(), raw.split(',').collect::<Vec<_>>());
        }
        assert_eq!(
            split_top_level("m[a,b]:m[b,a],mv(a,b)").unwrap(),
            ["m[a,b]:m[b,a]", "mv(a,b)"]
        );
        for raw in ["(", "]", "(]", "[)", "a(b", "a)b("] {
            assert!(split_top_level(raw).is_none(), "{raw}");
        }
    }

    #[test]
    fn canonical_ref_key_matches_python_regex() {
        // Expected values from `re.sub(r"\[\s*(-?\d+)\s*\]", r"[\1]", text.strip())`.
        for (raw, want) in [
            (" m[  1 ]x[ -2]", "m[1]x[-2]"),
            ("p[ a ]", "p[ a ]"),
            ("m[ -]", "m[ -]"),
            ("m[]", "m[]"),
            ("a[[ 3 ]]", "a[[3]]"),
            ("q[ 0 ].f:q[1 ].f", "q[0].f:q[1].f"),
            ("m[-01 ]", "m[-01]"),
            ("n[ 1 2]", "n[ 1 2]"),
            ("x[ 7 ", "x[ 7"),
            ("é[ 1 ]", "é[1]"),
        ] {
            assert_eq!(canonical_ref_key(raw), want, "{raw:?}");
        }
    }
}
