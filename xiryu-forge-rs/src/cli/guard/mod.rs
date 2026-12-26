//! Native `xiryu guard` for both `config_policy` and `sql_migration` packs.
use super::{agent, check_solver, handle_decl_check, tools, Json, VERSION};
use crate::py_text::{py_repr, py_strerror};
use pack::{Check, Pack, Waiver};
use select::Selection;
use std::{
    collections::{BTreeMap, BTreeSet},
    fs,
    io::{Read, Write},
    path::{Path, PathBuf},
    process::ExitCode,
};
use tools::one_line;

// Keep the order of the versioned reports without sorting their keys.
macro_rules! obj {
    ($($key:literal : $value:expr),* $(,)?) => {
        Json::Object(vec![$(($key.into(), $value)),*])
    };
}

fn s(value: impl AsRef<str>) -> Json {
    Json::Str(value.as_ref().to_owned())
}

fn opt(v: &str) -> Json {
    if v.is_empty() {
        Json::Null
    } else {
        s(v)
    }
}

fn num(n: usize) -> Json {
    Json::Int(n as i64)
}

fn strings(items: &[String]) -> Json {
    Json::Array(items.iter().map(s).collect())
}

mod evaluate;
mod pack;
mod report;
mod sarif;
mod select;

#[derive(Default)]
struct Args {
    pack: String,
    targets: Vec<String>,
    stdin: bool,
    name: String,
    include: Vec<String>,
    exclude: Vec<String>,
    changed: String,
    checks: String,
    waivers: String,
    strict: bool,
    audit: String,
    sarif: String,
    verbose: bool,
    json: bool,
    out: String,
    releases: String,
}

struct Unit {
    name: String,
    files: Vec<String>,
    stdin: Option<String>,
    na: Vec<String>,
}

#[derive(Default)]
struct Finding {
    unit: String,
    check: String,
    entity: String,
    status: String,
    msg: String,
    hint: String,
    location: Option<(String, usize)>,
    waived: Option<usize>,
    expired: Option<usize>,
}

impl Finding {
    fn code(&self) -> usize {
        match self.status.as_str() {
            "NOT_APPLICABLE" | "WAIVED" => 0,
            "WAIVER EXPIRED" => 1,
            status => tools::check_exit_code(status) as usize,
        }
    }
    fn entity_label(&self) -> String {
        if self.entity.is_empty() {
            String::new()
        } else {
            format!(" [{}]", self.entity)
        }
    }
}

const HELP: &str = include_str!("help.txt");

// The Python guard CLI accepts unique long-option prefixes. Use the same
// interpretation to invalidate stale JSON on a refused command line.
fn option(name: &str) -> Result<&str, String> {
    const LONG: &[&str] = &[
        "--help",
        "--from-stdin",
        "--stdin-name",
        "--include",
        "--exclude",
        "--changed-files",
        "--checks",
        "--waivers",
        "--strict",
        "--audit-log",
        "--sarif",
        "--releases",
        "--verbose",
        "--json",
        "--json-out",
    ];
    if !name.starts_with("--") || LONG.contains(&name) {
        return Ok(name);
    }
    let matches: Vec<_> = LONG
        .iter()
        .copied()
        .filter(|o| o.starts_with(name))
        .collect();
    match matches.as_slice() {
        [] => Ok(name),
        [one] => Ok(one),
        _ => Err(format!(
            "ambiguous option: {name} could match {}",
            matches.join(", ")
        )),
    }
}

fn parse(args: &[String]) -> Result<Option<Args>, String> {
    let mut a = Args::default();
    let mut it = args.iter().peekable();
    let mut pos = vec![];
    let mut unknown = vec![];
    while let Some(t) = it.next() {
        if t == "--" {
            pos.extend(it.cloned());
            break;
        }
        if !t.starts_with('-') || t == "-" {
            pos.push(t.clone());
            continue;
        }
        let (flag, inline) = super::split_flag(t);
        let flag = option(flag)?;
        let mut val = || -> Result<String, String> {
            if let Some(v) = inline {
                return Ok(v.to_owned());
            }
            if it.peek().is_some_and(|v| !v.starts_with('-') || *v == "-") {
                return Ok(it.next().unwrap().clone());
            }
            Err(format!("argument {flag}: expected one argument"))
        };
        match flag {
            "--stdin-name" => {
                a.name = val()?;
                if a.name.is_empty() {
                    return Err("--stdin-name: must not be empty".into());
                }
            }
            "--include" => a.include.push(val()?),
            "--exclude" => a.exclude.push(val()?),
            "--changed-files" => a.changed = val()?,
            "--checks" => a.checks = val()?,
            "--waivers" => a.waivers = val()?,
            "--audit-log" => a.audit = val()?,
            "--sarif" => a.sarif = val()?,
            "--json-out" => {
                a.out = val()?;
                if a.out.is_empty() {
                    a.out = ".".into()
                }
            }
            "--releases" => {
                a.releases = val()?;
                if a.releases.is_empty() {
                    return Err("--releases: must not be empty".into());
                }
            }
            "-h" | "--help" | "--from-stdin" | "--strict" | "-v" | "--verbose" | "--json" => {
                if let Some(v) = inline {
                    return Err(format!(
                        "argument {flag}: ignored explicit argument {}",
                        py_repr(v)
                    ));
                }
                match flag {
                    "-h" | "--help" => return Ok(None),
                    "--from-stdin" => a.stdin = true,
                    "--strict" => a.strict = true,
                    "--json" => a.json = true,
                    _ => a.verbose = true,
                }
            }
            _ => unknown.push(t.clone()),
        }
    }
    if pos.is_empty() {
        return Err("the following arguments are required: pack".into());
    }
    if !unknown.is_empty() {
        return Err(format!("unrecognized arguments: {}", unknown.join(" ")));
    }
    a.pack = pos.remove(0);
    a.targets = pos;
    if a.out == "-" {
        a.json = true;
        a.out.clear()
    }
    Ok(Some(a))
}

fn validate_args(a: &Args) -> Result<(), String> {
    if a.stdin && !a.targets.is_empty() {
        return Err("--from-stdin reads one input from stdin; do not also give targets".into());
    }
    if a.stdin && !a.changed.is_empty() {
        return Err("--changed-files does not apply to --from-stdin".into());
    }
    if !a.name.is_empty() && !a.stdin {
        return Err("--stdin-name requires --from-stdin".into());
    }
    if !a.releases.is_empty() && !a.stdin {
        return Err("--releases requires --from-stdin (directory units use the pack's `releases` file name)".into());
    }
    if !a.audit.is_empty() && a.waivers.is_empty() {
        return Err("--audit-log records waiver decisions; give --waivers".into());
    }
    Ok(())
}

fn run_pack(a: &Args, p: &Pack) -> Result<(usize, String, Json), String> {
    if !a.releases.is_empty() && p.extractor != "sql_migration" {
        return Err("--releases applies to sql_migration packs only".into());
    }
    let mut checks: Vec<_> = p.checks.iter().collect();
    if !a.checks.is_empty() {
        let wanted: Vec<_> = a
            .checks
            .split(',')
            .map(str::trim)
            .filter(|c| !c.is_empty())
            .collect();
        let mut unknown: Vec<_> = wanted
            .iter()
            .filter(|id| !checks.iter().any(|c| c.id == **id))
            .map(|v| py_repr(v))
            .collect();
        if wanted.is_empty() {
            unknown.push(py_repr(&a.checks))
        }
        if !unknown.is_empty() {
            return Err(format!(
                "--checks: unknown check id(s) [{}] (pack {}: {})",
                unknown.join(", "),
                p.name,
                checks
                    .iter()
                    .map(|c| c.id.as_str())
                    .collect::<Vec<_>>()
                    .join(", ")
            ));
        }
        checks.retain(|c| wanted.contains(&c.id.as_str()));
    }
    let mut waivers = pack::waivers(&a.waivers)?;
    let cwd = std::env::current_dir().map_err(|e| e.to_string())?;
    let mut d = select::discover(a, p, &cwd)?;
    if d.units.is_empty() && a.changed.is_empty() {
        let extra = if d.skipped.is_empty() && d.excluded == 0 {
            String::new()
        } else {
            format!(" ({} skipped, {} excluded)", d.skipped.len(), d.excluded)
        };
        return Err(format!("no input matched the pack's include globs{extra}; check the targets, --include/--exclude, or pick another pack"));
    }
    let findings = evaluate::run(a, p, &checks, &mut d, &mut waivers, &cwd);
    if crate::solver::is_interrupted() {
        return Err(String::new());
    }
    let (code, human, doc) = report::render(a, p, &checks, &d, &findings, &waivers);
    if !waivers.is_empty() && (a.strict || !a.audit.is_empty()) {
        report::audit(a, p, &findings, &waivers)?
    }
    if !a.sarif.is_empty() {
        sarif::write(a, Some(p), &findings, code, None, &waivers)?
    }
    Ok((code, human, doc))
}

fn write_report(path: &str, doc: &Json) -> Result<(), String> {
    if path.is_empty() {
        return Ok(());
    }
    let file = Path::new(path);
    if let Some(dir) = file.parent() {
        fs::create_dir_all(dir).map_err(|e| {
            format!(
                "cannot write {path}: cannot create directory {}: {}",
                dir.display(),
                py_strerror(&e)
            )
        })?
    }
    fs::write(file, doc.to_json_string() + "\n")
        .map_err(|e| format!("cannot write {path}: {}", py_strerror(&e)))
}

fn fail(a: &Args, msg: String) -> ExitCode {
    if crate::solver::is_interrupted() {
        return ExitCode::from(130);
    }
    let msg = one_line(&msg);
    if !a.sarif.is_empty() {
        let _ = sarif::write(a, None, &[], 2, Some(&msg), &[]);
    }
    let _ = write_report(&a.out, &report::error(&msg));
    tools::CliErr::msg(msg).print_and_exit()
}

/// Best-effort scan of a rejected command line so overwrite protection still sees
/// explicit outputs, inputs, pack, and target directories on `parse()` failure.
fn partial_args_for_error(args: &[String]) -> Args {
    let mut a = Args::default();
    let mut it = args.iter().peekable();
    let mut pos = Vec::new();
    while let Some(t) = it.next() {
        if t == "--" {
            pos.extend(it.cloned());
            break;
        }
        if !t.starts_with('-') || t == "-" {
            pos.push(t.clone());
            continue;
        }
        let (raw_flag, inline) = super::split_flag(t);
        let flag = option(raw_flag).unwrap_or(raw_flag);
        let take_val = |it: &mut std::iter::Peekable<std::slice::Iter<'_, String>>| -> Option<String> {
            if let Some(v) = inline {
                return Some(v.to_owned());
            }
            if it.peek().is_some_and(|v| !v.starts_with('-') || *v == "-") {
                return it.next().cloned();
            }
            None
        };
        match flag {
            "--stdin-name" => {
                if let Some(v) = take_val(&mut it) {
                    a.name = v;
                }
            }
            "--include" => {
                if let Some(v) = take_val(&mut it) {
                    a.include.push(v);
                }
            }
            "--exclude" => {
                if let Some(v) = take_val(&mut it) {
                    a.exclude.push(v);
                }
            }
            "--changed-files" => {
                if let Some(v) = take_val(&mut it) {
                    a.changed = v;
                }
            }
            "--checks" => {
                if let Some(v) = take_val(&mut it) {
                    a.checks = v;
                }
            }
            "--waivers" => {
                if let Some(v) = take_val(&mut it) {
                    a.waivers = v;
                }
            }
            "--audit-log" => {
                if let Some(v) = take_val(&mut it) {
                    a.audit = v;
                }
            }
            "--sarif" => {
                if let Some(v) = take_val(&mut it) {
                    a.sarif = v;
                }
            }
            "--json-out" => {
                if let Some(v) = take_val(&mut it) {
                    a.out = if v == "-" { String::new() } else if v.is_empty() { ".".into() } else { v };
                }
            }
            "--releases" => {
                if let Some(v) = take_val(&mut it) {
                    a.releases = v;
                }
            }
            "--from-stdin" => a.stdin = true,
            _ => {}
        }
    }
    if !pos.is_empty() {
        a.pack = pos.remove(0);
        a.targets = pos;
    }
    a
}

fn check_outputs_safe(a: &Args) -> Result<(), String> {
    let given = |p: &'_ str| (!p.is_empty()).then(|| p.to_owned());
    let (out, sarif, audit) = (given(&a.out), given(&a.sarif), given(&a.audit));
    // The SARIF report is first written next to its place.
    let partial = sarif.as_ref().map(|p| format!("{p}.tmp"));
    let outputs = [
        ("--json-out", out.as_deref()),
        ("--sarif", sarif.as_deref()),
        ("--sarif", partial.as_deref()),
        ("--audit-log", audit.as_deref()),
    ];
    let inputs: Vec<&str> = a
        .targets
        .iter()
        .chain([&a.pack, &a.waivers, &a.changed, &a.releases])
        .filter(|s| !s.is_empty())
        .map(String::as_str)
        .collect();
    // An error report would overwrite an input too.
    super::options::keep_files(&outputs, &inputs).and_then(|()| {
        if !outputs
            .iter()
            .any(|(_, p)| p.is_some_and(|p| Path::new(p).symlink_metadata().is_ok()))
        {
            return Ok(());
        }
        // An earlier report that the globs also select is replaced, as in any other folder.
        let selected: Vec<_> = select::reads(a)
            .into_iter()
            .filter(|f| !report::is_report(Path::new(f)))
            .collect();
        super::options::keep_files(
            &outputs,
            &selected.iter().map(String::as_str).collect::<Vec<_>>(),
        )
    })
}

pub(super) fn run(raw: &[String]) -> ExitCode {
    let args = &raw[1..];
    let a = match parse(args) {
        Ok(Some(a)) => a,
        Ok(None) => {
            print!("{HELP}");
            return ExitCode::SUCCESS;
        }
        Err(msg) => {
            let partial = partial_args_for_error(args);
            if let Err(m) = check_outputs_safe(&partial) {
                return tools::CliErr::msg(m).print_and_exit();
            }
            if !partial.out.is_empty() && !partial.out.starts_with('-') {
                let _ = write_report(
                    &partial.out,
                    &report::error(&format!("invalid arguments: {}", one_line(&msg))),
                );
            }
            if msg.starts_with("unrecognized arguments:") {
                eprintln!("{}xiryu: error: {msg}", super::trace_cmd::TOP_USAGE)
            } else {
                eprintln!(
                    "{}\nxiryu guard: error: {msg}",
                    HELP.split("\n\n").next().unwrap()
                )
            }
            return ExitCode::from(2);
        }
    };
    if let Err(m) = check_outputs_safe(&a) {
        return tools::CliErr::msg(m).print_and_exit();
    }
    // Publish a no-verdict document before loading any input. Only print
    // a human verdict once all requested report files have been written.
    if let Err(e) = write_report(
        &a.out,
        &report::error("guard did not finish: no report was written"),
    ) {
        return fail(&a, e);
    }
    if let Err(e) = validate_args(&a) {
        return fail(&a, e);
    }
    let p = match pack::load(&a.pack) {
        Ok(p) => p,
        Err(e) => return fail(&a, e),
    };
    let (code, human, doc) = match run_pack(&a, &p) {
        Ok(r) => r,
        Err(e) => {
            if crate::solver::is_interrupted() {
                return ExitCode::from(130);
            }
            return fail(&a, e);
        }
    };
    if crate::solver::is_interrupted() {
        return ExitCode::from(130);
    }
    if let Err(e) = write_report(&a.out, &doc) {
        return tools::CliErr::msg(e).print_and_exit();
    }
    let output = if a.json { doc.to_json_string() } else { human };
    if writeln!(std::io::stdout().lock(), "{output}").is_err() {
        return ExitCode::from(2);
    }
    ExitCode::from(code as u8)
}
