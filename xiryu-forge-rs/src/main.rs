//! `xiryu-forge` CLI entrypoint: fast Rust acceleration backend for `xiryu-forge`.
//! Protocol 1: reads JSON request from stdin, writes JSON response to stdout.

mod cnf;
mod explore;
mod json;
mod solver;
mod tv;
mod verify;

use std::io::{self, BufRead as _, BufWriter, Read as _, Write as _};
use std::path::PathBuf;
use std::process::ExitCode;

use crate::cnf::Spec;
use crate::explore::run_explore;
use crate::json::{parse_json, Json};
use crate::solver::SolverConfig;
use crate::tv::{validate_translation, BSemantics};
use crate::verify::verify_spec;

const PROTOCOL_LINE: &str = "xiryu-forge protocol 1";

fn err_json(kind: &str, msg: &str) -> String {
    Json::Object(vec![
        ("error_kind".to_string(), Json::Str(kind.to_string())),
        ("message".to_string(), Json::Str(msg.to_string())),
    ])
    .to_json_string()
}

fn default_threads() -> usize {
    std::thread::available_parallelism()
        .map(|n| n.get().min(8))
        .unwrap_or(1)
}

fn parse_solver_args(args: &[String]) -> Result<SolverConfig, String> {
    let mut cadical: Option<PathBuf> = None;
    let mut kernel: Option<PathBuf> = None;
    let mut threads: usize = default_threads();
    let mut skip_protocol_check = false;
    let mut i = 0;
    while i < args.len() {
        match args[i].as_str() {
            "--cadical" => {
                i += 1;
                let v = args.get(i).ok_or_else(|| "missing --cadical value".to_string())?;
                cadical = Some(PathBuf::from(v));
            }
            "--kernel" => {
                i += 1;
                let v = args.get(i).ok_or_else(|| "missing --kernel value".to_string())?;
                kernel = Some(PathBuf::from(v));
            }
            "--threads" => {
                i += 1;
                let v = args.get(i).ok_or_else(|| "missing --threads value".to_string())?;
                threads = v
                    .parse::<usize>()
                    .map_err(|_| format!("invalid --threads value {v:?}"))?
                    .max(1);
            }
            "--kernel-protocol-verified" => {
                skip_protocol_check = true;
            }
            other => return Err(format!("unknown flag {other:?}")),
        }
        i += 1;
    }
    Ok(SolverConfig {
        cadical: cadical.ok_or_else(|| "missing required --cadical".to_string())?,
        kernel: kernel.ok_or_else(|| "missing required --kernel".to_string())?,
        threads,
        skip_protocol_check,
    })
}

fn solver_config_from_json(j: &Json) -> Result<SolverConfig, String> {
    let cadical = j
        .get("cadical")
        .and_then(Json::as_str)
        .filter(|s| !s.is_empty())
        .ok_or_else(|| "missing required 'cadical'".to_string())?;
    let kernel = j
        .get("kernel")
        .and_then(Json::as_str)
        .filter(|s| !s.is_empty())
        .ok_or_else(|| "missing required 'kernel'".to_string())?;
    let threads = match j.get("threads") {
        None | Some(Json::Null) => default_threads(),
        Some(Json::Int(n)) if *n >= 1 => (*n as usize).max(1),
        Some(_) => return Err("invalid 'threads' in serve request".to_string()),
    };
    let skip_protocol_check = match j.get("kernel_protocol_verified") {
        None | Some(Json::Null) => false,
        Some(Json::Bool(b)) => *b,
        Some(_) => return Err("invalid 'kernel_protocol_verified' in serve request".to_string()),
    };
    Ok(SolverConfig {
        cadical: PathBuf::from(cadical),
        kernel: PathBuf::from(kernel),
        threads,
        skip_protocol_check,
    })
}

fn read_stdin_json() -> Result<Json, String> {
    let mut raw = String::new();
    std::io::stdin()
        .read_to_string(&mut raw)
        .map_err(|e| format!("failed reading stdin: {e}"))?;
    parse_json(&raw)
}

fn handle_verify_spec(cfg: &SolverConfig, j: &Json) -> (bool, String) {
    let spec = match Spec::from_json(j) {
        Ok(s) => s,
        Err(m) => return (false, err_json("tool", &m)),
    };
    match verify_spec(cfg, &spec) {
        Ok(out) => (true, out.to_json(&spec).to_json_string()),
        Err(e) => (false, err_json(e.kind(), e.message())),
    }
}

fn handle_tv(cfg: &SolverConfig, j: &Json) -> (bool, String) {
    let sem_j = match j.get("semantics") {
        Some(v) => v,
        None => return (false, err_json("tool", "missing 'semantics' in tv request")),
    };
    let spec_j = match j.get("spec") {
        Some(v) => v,
        None => return (false, err_json("tool", "missing 'spec' in tv request")),
    };
    let sem = match BSemantics::from_json(sem_j) {
        Ok(s) => s,
        Err(m) => return (false, err_json("tool", &m)),
    };
    let spec = match Spec::from_json(spec_j) {
        Ok(s) => s,
        Err(m) => return (false, err_json("tool", &m)),
    };
    match validate_translation(cfg, &sem, &spec) {
        Ok(out) => (true, out.to_json(&sem).to_json_string()),
        Err(e) => (false, err_json(e.kind(), e.message())),
    }
}

fn handle_explore(j: &Json) -> (bool, String) {
    let mode = match j.get("explore_mode").and_then(Json::as_str) {
        Some(m) => m.to_string(),
        None => return (false, err_json("tool", "missing 'explore_mode' in explore request")),
    };
    let max_states = match j
        .get("max_states")
        .and_then(Json::as_i64)
        .and_then(|v| usize::try_from(v).ok())
    {
        Some(m) => m,
        None => return (false, err_json("tool", "missing or invalid 'max_states'")),
    };
    let timeout_ms = match j.get("timeout_ms") {
        Some(Json::Null) | None => None,
        Some(Json::Int(ms)) => Some((*ms).max(0) as u64),
        Some(_) => return (false, err_json("tool", "invalid 'timeout_ms'")),
    };
    let sem_j = match j.get("semantics") {
        Some(v) => v,
        None => return (false, err_json("tool", "missing 'semantics' in explore request")),
    };
    let sem = match BSemantics::from_json(sem_j) {
        Ok(s) => s,
        Err(m) => return (false, err_json("tool", &m)),
    };
    match run_explore(&sem, &mode, max_states, timeout_ms) {
        Ok(out) => (true, out.to_json().to_json_string()),
        Err(e) => (false, err_json("budget", &e.0)),
    }
}

fn dispatch_serve_line(line: &str) -> String {
    let j = match parse_json(line) {
        Ok(v) => v,
        Err(m) => return err_json("tool", &m),
    };
    let cmd = match j.get("cmd").and_then(Json::as_str) {
        Some(c) => c,
        None => return err_json("tool", "missing 'cmd' in serve request"),
    };
    let payload = match j.get("payload") {
        Some(p) => p,
        None => return err_json("tool", "missing 'payload' in serve request"),
    };
    match cmd {
        "explore" => handle_explore(payload).1,
        "verify-spec" => match solver_config_from_json(&j) {
            Ok(cfg) => handle_verify_spec(&cfg, payload).1,
            Err(m) => err_json("tool", &m),
        },
        "tv" => match solver_config_from_json(&j) {
            Ok(cfg) => handle_tv(&cfg, payload).1,
            Err(m) => err_json("tool", &m),
        },
        other => err_json("tool", &format!("unknown serve command {other:?}")),
    }
}

fn run_serve() -> ExitCode {
    let stdin = io::stdin();
    let stdout = io::stdout();
    let mut reader = io::BufReader::new(stdin.lock());
    let mut writer = BufWriter::new(stdout.lock());
    let mut line = String::new();
    loop {
        line.clear();
        match reader.read_line(&mut line) {
            Ok(0) | Err(_) => break,
            Ok(_) => {}
        }
        let trimmed = line.trim();
        if trimmed.is_empty() {
            continue;
        }
        let resp = dispatch_serve_line(trimmed);
        if writeln!(writer, "{resp}").is_err() || writer.flush().is_err() {
            break;
        }
    }
    ExitCode::SUCCESS
}

fn exit_with_handled((ok, line): (bool, String)) -> ExitCode {
    println!("{line}");
    if ok {
        ExitCode::SUCCESS
    } else {
        ExitCode::from(2)
    }
}

fn main() -> ExitCode {
    let args: Vec<String> = std::env::args().skip(1).collect();
    match args.first().map(String::as_str) {
        Some("--protocol") => {
            println!("{PROTOCOL_LINE}");
            ExitCode::SUCCESS
        }
        Some("serve") => run_serve(),
        Some("verify-spec") => {
            let cfg = match parse_solver_args(&args[1..]) {
                Ok(c) => c,
                Err(m) => {
                    println!("{}", err_json("tool", &m));
                    return ExitCode::from(2);
                }
            };
            let j = match read_stdin_json() {
                Ok(v) => v,
                Err(m) => {
                    println!("{}", err_json("tool", &m));
                    return ExitCode::from(2);
                }
            };
            exit_with_handled(handle_verify_spec(&cfg, &j))
        }
        Some("tv") => {
            let cfg = match parse_solver_args(&args[1..]) {
                Ok(c) => c,
                Err(m) => {
                    println!("{}", err_json("tool", &m));
                    return ExitCode::from(2);
                }
            };
            let j = match read_stdin_json() {
                Ok(v) => v,
                Err(m) => {
                    println!("{}", err_json("tool", &m));
                    return ExitCode::from(2);
                }
            };
            exit_with_handled(handle_tv(&cfg, &j))
        }
        Some("explore") => {
            let j = match read_stdin_json() {
                Ok(v) => v,
                Err(m) => {
                    println!("{}", err_json("tool", &m));
                    return ExitCode::from(2);
                }
            };
            exit_with_handled(handle_explore(&j))
        }
        _ => {
            eprintln!("Usage: xiryu-forge (--protocol | serve | verify-spec ... | tv ... | explore)");
            ExitCode::from(2)
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn serve_dispatch_handles_errors_and_continues() {
        let bad = parse_json(&dispatch_serve_line("{not valid json")).unwrap();
        assert_eq!(bad.get("error_kind").and_then(Json::as_str), Some("tool"));

        let bad_cmd = parse_json(&dispatch_serve_line(r#"{"cmd":"bogus","payload":{}}"#)).unwrap();
        assert_eq!(bad_cmd.get("error_kind").and_then(Json::as_str), Some("tool"));

        let explore_req = r#"{"cmd":"explore","payload":{"explore_mode":"explore","max_states":100,"timeout_ms":null,"semantics":{"mode":"bmc","horizon":1,"vars":[{"name":"a","kind":"bool"}],"init":["cur","a",false],"assume":["const",true],"bad":["cur","a",true],"transitions":[{"name":"stay","label":"stay","rel":["next","a",false]}],"eventuallies":[],"always_eventuallies":[],"justices":[],"compassions":[]}}}"#;
        let ok = parse_json(&dispatch_serve_line(explore_req)).unwrap();
        assert_eq!(ok.get("status").and_then(Json::as_str), Some("VERIFIED"));
    }
}
