//! Private worker for benchmarks/stage_cost.py. No changes to production solver paths.
use std::{env, fs, io::Write, process::Command, time::Instant};
use xiryu_decl_ir::{
    parser::{parse_declarative_spec, ParseOptions},
    schema::load_declarative_schema_from_source,
};
use xiryu_decl_semantics::build_semantics;
use xiryu_decl_xry::emit_xry;
use xiryu_forge_rs::{
    cnf::Spec,
    explore::{run_explore, ExploreError},
    json::parse_json,
    solver::{verify_kernel_protocol, SolverConfig},
    tv::{validate_translation, BSemantics},
    verify::verify_spec_reporting_bmc_failures,
    xry_parser::parse_xry_spec,
};

// Each process appends one complete line per event, including parallel obligations.
fn record(line: String) {
    let mut f = fs::OpenOptions::new()
        .append(true)
        .open(env::var_os("COST_EVENTS").unwrap())
        .unwrap();
    f.write_all(format!("{line}\n").as_bytes()).unwrap();
}

// Forge invokes this same executable as its solver/kernel. Preserve stdin (CNF),
// stdout (witness or verdict), stderr and exit status of the actual child.
fn measure_child(args: &[String]) -> Result<(), String> {
    let (tool, bin, file) = match args {
        [flag, cnf, _] if flag == "--no-binary" => ("sat", "COST_CADICAL", cnf),
        [dash, proof] if dash == "-" => ("proof", "COST_KERNEL", proof),
        _ => return Err(format!("unexpected solver arguments {args:?}")),
    };
    // Record the attempt outside the child timer, before a cutoff can
    // prevent a completion event. Parallel attempts can overlap.
    record(format!(r#"{{"attempt":"{tool}"}}"#));
    let bytes = fs::metadata(file).map_err(|e| e.to_string())?.len();
    let start = Instant::now();
    let status = Command::new(env::var_os(bin).unwrap())
        .args(args)
        .status()
        .map_err(|e| e.to_string())?;
    let ns = start.elapsed().as_nanos();
    // Match Python subprocess returncode in the event log. The proxy
    // itself must exit with a positive failure code for a killed tool.
    #[cfg(unix)]
    let code = {
        use std::os::unix::process::ExitStatusExt;
        status.code().unwrap_or_else(|| -status.signal().unwrap())
    };
    #[cfg(not(unix))]
    let code = status.code().unwrap_or(2);
    record(format!(
        r#"{{"tool":"{tool}","ns":{ns},"bytes":{bytes},"exit":{code}}}"#
    ));
    std::process::exit(if code < 0 { 128 - code } else { code })
}

fn begin(stage: &str) -> Instant {
    record(format!(r#"{{"begin":"{stage}"}}"#));
    Instant::now()
}

fn finish(start: Instant, status: &str, depth: Option<usize>, states: Option<usize>) {
    let ns = start.elapsed().as_nanos();
    let number = |n: Option<usize>| n.map_or("null".into(), |x| x.to_string());
    record(format!(
        r#"{{"elapsed_ns":{ns},"status":"{status}","depth":{},"states":{}}}"#,
        number(depth),
        number(states)
    ));
}

fn failed(start: Instant, message: &str) -> String {
    finish(start, "ERROR", None, None);
    message.to_owned()
}

fn prepare() -> Result<(SolverConfig, Spec, BSemantics), String> {
    // Bind the schema to the recorded worker digest, even after moving the build.
    let schema =
        load_declarative_schema_from_source("protocol", None, None).map_err(|e| e.to_string())?;
    let text = std::io::read_to_string(std::io::stdin()).map_err(|e| e.to_string())?;
    let ir = parse_declarative_spec(&schema, &text, &ParseOptions::default())
        .map_err(|e| e.to_string())?;
    let spec = parse_xry_spec(&emit_xry(&ir))?;
    let model = build_semantics(&ir).map_err(|e| e.to_string())?;
    let sem = BSemantics::from_json(&parse_json(&model.to_tv_json())?)?;
    let exe = env::current_exe().map_err(|e| e.to_string())?;
    let cfg = SolverConfig {
        cadical: exe.clone(),
        kernel: exe,
        threads: env::var("COST_JOBS").unwrap().parse().unwrap(),
        skip_protocol_check: true,
        cancel: None,
        parent_cancel: None,
    };
    verify_kernel_protocol(std::path::Path::new(&env::var_os("COST_KERNEL").unwrap()))
        .map_err(|e| e.message().to_owned())?;
    Ok((cfg, spec, sem))
}

fn main() -> Result<(), String> {
    let args: Vec<_> = env::args().skip(1).collect();
    if args == ["--version"] {
        println!("stage_cost {}", env!("CARGO_PKG_VERSION"));
        return Ok(());
    }
    if !args.is_empty() {
        return measure_child(&args);
    }
    let start = begin("prepare");
    let (cfg, spec, sem) = prepare().map_err(|e| failed(start, &e))?;
    finish(start, "OK", None, None);
    let start = begin("tv");
    let tv = validate_translation(&cfg, &sem, &spec).map_err(|e| failed(start, e.message()))?;
    finish(start, tv.status, None, None);
    // Preserve the existing TV per-obligation sizes, verdicts and timers.
    let report = tv.to_json(&sem);
    let obligations = report.get("obligations").unwrap().to_json_string();
    record(format!(r#"{{"obligations":{obligations}}}"#));
    if tv.status != "PASS" {
        return Err(tv.reason);
    }
    let start = begin("bmc");
    let bmc = verify_spec_reporting_bmc_failures(&cfg, &spec, &|depth, kind| {
        record(format!(r#"{{"failed_depth":{depth},"kind":"{kind}"}}"#));
    })
    .map_err(|e| failed(start, e.message()))?;
    finish(
        start,
        bmc.status,
        bmc.trace.as_ref().map(|t| t.len() - 1),
        None,
    );
    let start = begin("explore");
    let limit = env::var("COST_STATES").unwrap().parse().unwrap();
    match run_explore(&sem, "explore", limit, None) {
        Ok(result) => finish(start, result.status, result.depth, Some(result.states)),
        Err(ExploreError::Budget(msg)) => {
            finish(start, "LIMIT", None, None);
            eprintln!("{msg}");
        }
        Err(e) => return Err(failed(start, e.message())),
    }
    Ok(())
}
