//! `xiryu distinguish`: an input sequence that tells two specs, or a spec and one of its mutations, apart.
use std::path::Path;
use std::process::ExitCode;

use xiryu_decl_ir::DeclarativeSchema;

use super::fired_spec::{load, schema, Loaded, Source, Translated};
use super::options::{command, domain_file, emit, finish, keep_inputs, number, split, Kinds};
use super::{help_scan, include_base_for_path, read_utf8_file, trace_cmd};
use crate::conformance::{contrast, listing, ConfErr, Contrast, Limits, Side};
use crate::meta_common::Mutants;
use crate::py_text::py_repr;

const MAX_DEPTH: i64 = 1_000;
const MAX_STATES: i64 = 1_000_000;
const KINDS: Kinds = Kinds {
    flags: &["--list-mutants", "--no-check-init", "--json"],
    valued: &["--domain", "--compare", "--mutant", "--depth", "--max-states", "--env", "--cmd", "--timeout", "--trace-out", "--json-out"],
};

struct Args {
    files: Vec<String>,
    domain: Option<String>,
    mode: Mode,
    limits: Limits,
    env: Option<String>,
    cmd: Option<String>,
    timeout: f64,
    check_init: bool,
    trace_out: Option<String>,
    json_out: Option<String>,
    json: bool,
}

enum Mode {
    Compare(String),
    Mutant(String),
    List,
}

fn parse(argv: &[String]) -> Result<Args, ConfErr> {
    let (files, options) = split(argv, &KINDS)?;
    let (mut domain, mut env, mut cmd, mut trace_out, mut json_out) = (None, None, None, None, None);
    let (mut depth, mut states, mut timeout, mut check_init, mut json) = (8, 50_000, 10.0, true, false);
    let mut mode: Option<(&str, Mode)> = None;
    for (name, value) in options {
        let chosen = match name {
            "--compare" => Mode::Compare(value),
            "--mutant" => Mode::Mutant(value),
            "--list-mutants" => Mode::List,
            _ => {
                match name {
                    "--no-check-init" => check_init = false,
                    "--json" => json = true,
                    "--domain" => domain = Some(value),
                    "--depth" => depth = number(name, &value)?,
                    "--max-states" => states = number(name, &value)?,
                    "--env" => env = Some(value),
                    "--cmd" => cmd = Some(value),
                    "--timeout" => timeout = number(name, &value)?,
                    "--trace-out" => trace_out = Some(value),
                    _ => json_out = Some(value),
                }
                continue;
            }
        };
        if let Some((other, _)) = mode.as_ref().filter(|m| m.0 != name) {
            return ConfErr::fail(format!("argument {name}: not allowed with argument {other}"));
        }
        mode = Some((name, chosen));
    }
    let Some((_, mode)) = mode else {
        return ConfErr::fail("one of the arguments --compare --mutant --list-mutants is required");
    };
    if files.is_empty() {
        return ConfErr::fail("the following arguments are required: SPEC");
    }
    if files.len() > 2 {
        return ConfErr::fail(format!("unrecognized arguments: {}", files[2..].join(" ")));
    }
    let listing = matches!(mode, Mode::List);
    if listing && (cmd.is_some() || trace_out.is_some() || files.len() > 1) {
        return ConfErr::fail("--list-mutants takes only SPEC (and optional --domain / --json / --json-out)");
    }
    if !listing && files.len() < 2 {
        return ConfErr::fail("distinguish requires OBS (the obs.toml observation contract)");
    }
    if trace_out.is_some() && cmd.is_none() {
        return ConfErr::fail("--trace-out requires --cmd");
    }
    let place = |p: &Option<String>| p.as_deref().map(|p| crate::annotations::py_resolve(Path::new(p)));
    if trace_out.is_some() && place(&trace_out) == place(&json_out) {
        return ConfErr::fail("write --trace-out and --json-out to different files");
    }
    let schema = domain.as_deref().map(domain_file);
    let mut inputs: Vec<&str> = files.iter().chain(&schema).map(String::as_str).collect();
    if let Mode::Compare(other) = &mode {
        inputs.push(other);
    }
    keep_inputs(&[("--trace-out", trace_out.as_deref()), ("--json-out", json_out.as_deref())], &inputs)?;
    if env.is_some() && cmd.is_some() {
        return ConfErr::fail(
            "--env cannot be combined with --cmd (with --cmd, the implementation's handshake.env determines which env \
             actions are drivable)",
        );
    }
    if !(0..=MAX_DEPTH).contains(&depth) {
        return ConfErr::fail(format!("--depth must be in 0..{MAX_DEPTH}"));
    }
    if !(1..=MAX_STATES).contains(&states) {
        return ConfErr::fail(format!("--max-states must be in 1..{MAX_STATES}"));
    }
    if !(timeout > 0.0 && timeout <= 3600.0) {
        return ConfErr::fail("--timeout must be in (0, 3600] seconds");
    }
    let limits = Limits { depth: depth as usize, states: states as usize };
    Ok(Args { files, domain, mode, limits, env, cmd, timeout, check_init, trace_out, json_out, json })
}

fn mutants(schema: Option<&DeclarativeSchema>, Source { text, base, name }: Source<'_>) -> Result<Mutants, ConfErr> {
    Ok(match schema {
        Some(s) => crate::decl_meta::mutants(s, text, base, name)?,
        None => crate::xry_meta::mutants(text, base, name)?,
    })
}

/// One of the models. `obs`: its text and name.
pub(super) fn side(label: &str, source: Source<'_>, schema: Option<&DeclarativeSchema>, obs: (&str, &str))
    -> Result<(Side, Option<Translated>), ConfErr> {
    let Loaded { model, obs, translated } = load(&format!("{label}: distinguish"), source, schema, obs)?;
    Ok((Side::new(label, model, obs)?, translated))
}

/// The text of a file that must not be stdin.
pub(super) fn read(path: &str, what: &str) -> Result<String, ConfErr> {
    if trace_cmd::is_stdin_target(path) {
        return ConfErr::fail(format!("{what} must be a file"));
    }
    Ok(read_utf8_file(Path::new(path))?)
}

fn run(a: &Args) -> Result<(u8, String), ConfErr> {
    let spec = a.files[0].as_str();
    let text = read(spec, "SPEC")?;
    let (base, name) = include_base_for_path(Path::new(spec));
    let source = Source { text: &text, base: base.as_deref(), name: name.as_deref() };
    let obs = a.files.get(1).map(|o| Ok::<_, ConfErr>((read(o, "OBS")?, o))).transpose()?;
    let schema = a.domain.as_deref().map(|d| schema("distinguish", d)).transpose()?;
    let schema = schema.as_ref();
    let Some((obs_text, obs_name)) = obs else {
        let found = mutants(schema, source)?;
        let (json, text) = listing(spec, a.domain.as_deref(), found.format, &found.each);
        return Ok((0, emit(&json, text, a.json_out.as_deref(), a.json)?));
    };
    let obs = (obs_text.as_str(), obs_name.as_str());
    let argv = a.cmd.as_deref().map(|c| command(c, "--cmd")).transpose()?;
    if argv.as_ref().is_some_and(Vec::is_empty) {
        return ConfErr::fail("--cmd is empty");
    }

    let left = name.as_deref().unwrap_or("left");
    let (found, other);
    let (mutant, (l, l_tv), (r, r_tv)) = if let Mode::Compare(path) = &a.mode {
        other = read(path, "--compare OTHER")?;
        let (base, name) = include_base_for_path(Path::new(path));
        let right = name.as_deref().unwrap_or("right");
        let source_r = Source { text: &other, base: base.as_deref(), name: Some(right) };
        (None, side(left, source, schema, obs)?, side(right, source_r, schema, obs)?)
    } else {
        let Mode::Mutant(id) = &a.mode else { return ConfErr::fail("internal error: no model to compare; no verdict") };
        found = mutants(schema, source)?;
        let Some(m) = found.each.iter().find(|m| m.id == *id) else {
            let known: Vec<&str> = found.each.iter().map(|m| m.id.as_str()).collect();
            let known = if known.is_empty() { "(none)".into() } else { known.join(", ") };
            return ConfErr::fail(format!("unknown mutant id {} (available: {known})", py_repr(id)));
        };
        // Both bodies have their `include` lines resolved.
        let right = format!("mutant:{id}");
        let resolved = |text, name| Source { text, base: None, name };
        let l = side(left, resolved(&found.original, name.as_deref()), schema, obs)?;
        (Some(m), l, side(&right, resolved(&m.text, Some(&right)), schema, obs)?)
    };
    let domain = match (&a.domain, &l_tv, &r_tv) {
        (Some(d), Some(l), Some(r)) => Some((d.as_str(), &l.mapping[..], [l.obligations, r.obligations])),
        _ => None,
    };
    let cx = Contrast {
        limits: a.limits,
        env: a.env.as_deref(),
        argv: argv.as_deref(),
        timeout: a.timeout,
        check_init: a.check_init,
        mutant,
        domain,
    };
    let out = contrast(&mut [l, r], &cx)?;
    if let (Some(path), Some(trace)) = (&a.trace_out, &out.trace) {
        trace_cmd::write_json_out(path, trace)?;
    }
    Ok((out.code, emit(&out.json, out.text, a.json_out.as_deref(), a.json)?))
}

/// `argv`: the words after `distinguish`.
pub(super) fn cmd_distinguish(argv: &[String]) -> ExitCode {
    if let Some(code) = help_scan::gate(argv, &help_scan::DISTINGUISH) {
        return code;
    }
    finish(parse(argv).and_then(|a| run(&a)))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn command_lines() {
        let parsed = |line: &str| match parse(&line.split(' ').map(str::to_owned).collect::<Vec<_>>()) {
            Ok(_) => "ok".to_owned(),
            Err(ConfErr::Msg(m)) => m,
            Err(e) => format!("{e:?}"),
        };
        for (line, want) in [
            ("s o --mutant M1", "ok"), ("--list-mutants s", "ok"), ("s o --compare t --cmd x --trace-out p", "ok"),
            ("s o", "one of the arguments --compare"), ("s o --mutant M1 --compare t", "--compare: not allowed with argument --mutant"),
            ("--mutant M1", "required: SPEC"), ("s --mutant M1", "requires OBS"), ("s o --list-mutants", "takes only SPEC"),
            ("s o --mutant M1 --trace-out p", "--trace-out requires --cmd"),
            ("s o --mutant M1 --cmd x --trace-out p --json-out ./p", "different files"), ("s o --mutant M1 --env a --cmd x", "--env cannot"),
            ("s o --mutant M1 --depth 1001", "0..1000"), ("s o --mutant M1 --depth -1", "0..1000"),
            ("s o --mutant M1 --max-states 0", "1..1000000"), ("s o --mutant M1 --timeout nan", "(0, 3600]"),
            ("s o e --mutant M1", "unrecognized arguments: e"), ("s o --mut M1", "unrecognized arguments: --mut"),
        ] {
            assert!(parsed(line).contains(want), "{line}: {}", parsed(line));
        }
    }
}
