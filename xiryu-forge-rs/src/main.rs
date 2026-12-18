//! `xiryu-forge` CLI entrypoint: fast Rust acceleration backend for `xiryu-forge`.
//! Protocol 1: reads JSON request from stdin, writes JSON response to stdout.

use xiryu_forge_rs::{
    config_extract, decl, decl_meta, explore, json, refine, solver, sql_extract, structure,
    tt_bridge, tv, verify, xry_meta, cnf,
};

use std::io::{self, BufRead as _, BufWriter, Read as _, Write as _};
use std::path::PathBuf;
use std::process::ExitCode;
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::Arc;
#[cfg(unix)]
use std::time::Duration;

use cnf::{Spec, AST_COMMAND_STACK_BYTES};
use explore::run_explore;
use json::{parse_json, Json};
use refine::{run_refine, RefineRequest};
use solver::SolverConfig;
use structure::{parse_batch_problems, run_structure_bfs, solve_cnf_batch, StructureBfsRequest};
use tv::{validate_translation, validate_translation_for, BSemantics, TvScope};
use verify::verify_spec;

const PROTOCOL_LINE: &str = "xiryu-forge protocol 9";
const MAX_THREADS: usize = 32;
/// JSON nesting of `payload` in a serve request line (`{"cmd":..,"payload":{..}}`); one-shot
/// commands read the payload as the document root (0). Decoders use it to bound `ast_nodes`
/// expansions exactly as the JSON parser bounds the inline encoding.
const SERVE_PAYLOAD_DEPTH: usize = 1;

fn err_obj(kind: &str, msg: &str) -> Json {
    Json::Object(vec![
        ("error_kind".to_string(), Json::Str(kind.to_string())),
        ("message".to_string(), Json::Str(msg.to_string())),
    ])
}

fn default_threads() -> usize {
    std::thread::available_parallelism()
        .map(|n| n.get().min(16))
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
                    .clamp(1, MAX_THREADS);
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
        cancel: None,
        parent_cancel: None,
    })
}

fn solver_config_from_json(j: &Json, cancel: Option<Arc<AtomicBool>>) -> Result<SolverConfig, String> {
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
        Some(Json::Int(n)) if *n >= 1 => usize::try_from(*n).unwrap_or(MAX_THREADS).clamp(1, MAX_THREADS),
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
        cancel,
        parent_cancel: None,
    })
}

fn read_stdin_json() -> Result<Json, String> {
    let mut raw = String::new();
    std::io::stdin()
        .read_to_string(&mut raw)
        .map_err(|e| format!("failed reading stdin: {e}"))?;
    parse_json(&raw)
}

fn handle_verify_spec(cfg: &SolverConfig, j: &Json, depth: usize) -> (bool, Json) {
    let spec = match Spec::from_json_at(j, depth) {
        Ok(s) => s,
        Err(m) => return (false, err_obj("tool", &m)),
    };
    match verify_spec(cfg, &spec) {
        Ok(out) => (true, out.to_json(&spec)),
        Err(e) => (false, err_obj(e.kind(), e.message())),
    }
}

fn handle_tv(cfg: &SolverConfig, j: &Json, depth: usize) -> (bool, Json) {
    let sem_j = match j.get("semantics") {
        Some(v) => v,
        None => return (false, err_obj("tool", "missing 'semantics' in tv request")),
    };
    let spec_j = match j.get("spec") {
        Some(v) => v,
        None => return (false, err_obj("tool", "missing 'spec' in tv request")),
    };
    let sem = match BSemantics::from_json_at(sem_j, depth + 1) {
        Ok(s) => s,
        Err(m) => return (false, err_obj("tool", &m)),
    };
    let spec = match Spec::from_json_at(spec_j, depth + 1) {
        Ok(s) => s,
        Err(m) => return (false, err_obj("tool", &m)),
    };
    let include_transitions = match j.get("include_transitions") {
        None | Some(Json::Null) => false,
        Some(Json::Bool(b)) => *b,
        Some(_) => return (false, err_obj("tool", "invalid 'include_transitions' in tv request")),
    };
    let result = if include_transitions {
        validate_translation_for(cfg, &sem, &spec, TvScope::IncludeTransitions)
    } else {
        validate_translation(cfg, &sem, &spec)
    };
    match result {
        Ok(out) => (true, out.to_json(&sem)),
        Err(e) => (false, err_obj(e.kind(), e.message())),
    }
}

fn handle_meta_generate(j: &Json) -> (bool, Json) {
    match j.get("schema_source") {
        Some(Json::Str(_)) => decl_meta::handle_decl_meta_generate(j),
        None | Some(Json::Null) => xry_meta::handle_xry_meta_generate(j),
        Some(_) => (false, err_obj("tool", "invalid 'schema_source' in meta-generate request")),
    }
}

fn handle_explore(j: &Json, depth: usize) -> (bool, Json) {
    let mode = match j.get("explore_mode").and_then(Json::as_str) {
        Some(m) => m.to_string(),
        None => return (false, err_obj("tool", "missing 'explore_mode' in explore request")),
    };
    let max_states = match j
        .get("max_states")
        .and_then(Json::as_i64)
        .and_then(|v| usize::try_from(v).ok())
    {
        Some(m) => m,
        None => return (false, err_obj("tool", "missing or invalid 'max_states'")),
    };
    let timeout_ms = match j.get("timeout_ms") {
        Some(Json::Null) | None => None,
        Some(Json::Int(ms)) => Some((*ms).max(0) as u64),
        Some(_) => return (false, err_obj("tool", "invalid 'timeout_ms'")),
    };
    let sem_j = match j.get("semantics") {
        Some(v) => v,
        None => return (false, err_obj("tool", "missing 'semantics' in explore request")),
    };
    let sem = match BSemantics::from_json_at(sem_j, depth + 1) {
        Ok(s) => s,
        Err(m) => return (false, err_obj("tool", &m)),
    };
    match run_explore(&sem, &mode, max_states, timeout_ms) {
        Ok(out) => (true, out.to_json()),
        Err(e) => (false, err_obj(e.kind(), e.message())),
    }
}

fn handle_refine(cfg: &SolverConfig, j: &Json, depth: usize) -> (bool, Json) {
    let req = match RefineRequest::from_json_at(j, depth) {
        Ok(r) => r,
        Err(m) => return (false, err_obj("tool", &m)),
    };
    match run_refine(cfg, &req) {
        Ok(out) => (true, out.to_json(&req.design)),
        Err(e) => (false, err_obj(e.kind(), e.message())),
    }
}

fn handle_solve_cnf_batch(cfg: &SolverConfig, j: &Json, _depth: usize) -> (bool, Json) {
    let problems = match parse_batch_problems(j) {
        Ok(p) => p,
        Err(m) => return (false, err_obj("tool", &m)),
    };
    match solve_cnf_batch(cfg, &problems) {
        Ok(out) => (true, out.to_json()),
        Err(e) => (false, err_obj(e.kind(), e.message())),
    }
}

fn handle_structure_bfs(j: &Json, depth: usize, cancel: Option<&Arc<AtomicBool>>) -> (bool, Json) {
    let req = match StructureBfsRequest::from_json_at(j, depth) {
        Ok(r) => r,
        Err(m) => return (false, err_obj("tool", &m)),
    };
    let cancel_ref = cancel.map(|c| c.as_ref());
    match run_structure_bfs(&req, cancel_ref) {
        Ok(out) => (true, out.to_json()),
        Err(e) => (false, err_obj(e.kind(), e.message())),
    }
}

fn with_req_id(obj: Json, req_id: Option<i64>) -> String {
    match (obj, req_id) {
        (Json::Object(mut fields), Some(id)) => {
            fields.push(("req_id".to_string(), Json::Int(id)));
            Json::Object(fields).to_json_string()
        }
        (other, _) => other.to_json_string(),
    }
}

fn dispatch_serve_line(line: &str, cancel: Option<Arc<AtomicBool>>) -> String {
    let j = match parse_json(line) {
        Ok(v) => v,
        Err(m) => return err_obj("tool", &m).to_json_string(),
    };
    let req_id = match j.get("req_id") {
        None | Some(Json::Null) => None,
        Some(Json::Int(id)) => Some(*id),
        Some(_) => return err_obj("tool", "invalid 'req_id' in serve request").to_json_string(),
    };
    let cmd = match j.get("cmd").and_then(Json::as_str) {
        Some(c) => c,
        None => return with_req_id(err_obj("tool", "missing 'cmd' in serve request"), req_id),
    };
    let payload = match j.get("payload") {
        Some(p) => p,
        None => return with_req_id(err_obj("tool", "missing 'payload' in serve request"), req_id),
    };
    let obj = match cmd {
        "explore" => handle_explore(payload, SERVE_PAYLOAD_DEPTH).1,
        "structure_bfs" => handle_structure_bfs(payload, SERVE_PAYLOAD_DEPTH, cancel.as_ref()).1,
        "spec-ir" => match xiryu_forge_rs::spec_ir::parse(payload) {
            Ok(ir) => ir,
            Err((kind, msg)) => err_obj(kind, &msg),
        },
        "decl-schema" => decl::handle_decl_schema(payload),
        "decl-compile" => decl::handle_decl_compile(payload).1,
        "decl-check" => match solver_config_from_json(&j, cancel) {
            Ok(cfg) => decl::handle_decl_check(&cfg, payload).1,
            Err(m) => err_obj("tool", &m),
        },
        "decl-gate" => match solver_config_from_json(&j, cancel) {
            Ok(cfg) => decl::handle_decl_gate(&cfg, payload).1,
            Err(m) => err_obj("tool", &m),
        },
        "meta-xry" => match solver_config_from_json(&j, cancel) {
            Ok(cfg) => xry_meta::handle_meta_xry(&cfg, payload).1,
            Err(m) => err_obj("tool", &m),
        },
        "decl-meta" => match solver_config_from_json(&j, cancel) {
            Ok(cfg) => decl_meta::handle_decl_meta(&cfg, payload).1,
            Err(m) => err_obj("tool", &m),
        },
        "meta-generate" => handle_meta_generate(payload).1,
        "tt-prove" => tt_bridge::handle_tt_prove(payload, cancel.as_deref()).1,
        "tt-bundle" => tt_bridge::handle_tt_bundle(payload, cancel.as_deref()).1,
        "sql-extract" => sql_extract::handle_sql_extract(payload).1,
        "config-extract" => config_extract::handle_config_extract(payload).1,
        "verify-spec" => match solver_config_from_json(&j, cancel) {
            Ok(cfg) => handle_verify_spec(&cfg, payload, SERVE_PAYLOAD_DEPTH).1,
            Err(m) => err_obj("tool", &m),
        },
        "tv" => match solver_config_from_json(&j, cancel) {
            Ok(cfg) => handle_tv(&cfg, payload, SERVE_PAYLOAD_DEPTH).1,
            Err(m) => err_obj("tool", &m),
        },
        "refine" => match solver_config_from_json(&j, cancel) {
            Ok(cfg) => handle_refine(&cfg, payload, SERVE_PAYLOAD_DEPTH).1,
            Err(m) => err_obj("tool", &m),
        },
        "solve_cnf_batch" => match solver_config_from_json(&j, cancel) {
            Ok(cfg) => handle_solve_cnf_batch(&cfg, payload, SERVE_PAYLOAD_DEPTH).1,
            Err(m) => err_obj("tool", &m),
        },
        other => err_obj("tool", &format!("unknown serve command {other:?}")),
    };
    with_req_id(obj, req_id)
}

fn parse_serve_parent_pid(args: &[String]) -> Option<u32> {
    let mut i = 0;
    while i < args.len() {
        if args[i] == "--parent-pid" {
            if let Some(v) = args.get(i + 1) {
                if let Ok(pid) = v.parse::<u32>() {
                    return Some(pid);
                }
            }
        }
        i += 1;
    }
    None
}

fn run_serve(args: &[String]) -> ExitCode {
    let cancel = Arc::new(AtomicBool::new(false));
    let idle = Arc::new(AtomicBool::new(true));

    #[cfg(unix)]
    if let Some(expected_ppid) = parse_serve_parent_pid(args) {
        let cancel_w = Arc::clone(&cancel);
        let idle_w = Arc::clone(&idle);
        std::thread::spawn(move || loop {
            std::thread::sleep(Duration::from_millis(50));
            if std::os::unix::process::parent_id() != expected_ppid {
                cancel_w.store(true, Ordering::Release);
                if idle_w.load(Ordering::Acquire) {
                    std::process::exit(0);
                }
                // Wait briefly for active request to kill children and unwind TempDirGuard.
                for _ in 0..40 {
                    std::thread::sleep(Duration::from_millis(25));
                    if idle_w.load(Ordering::Acquire) {
                        std::process::exit(0);
                    }
                }
                std::process::exit(0);
            }
        });
    }
    #[cfg(not(unix))]
    let _ = parse_serve_parent_pid(args);

    let stdin = io::stdin();
    let stdout = io::stdout();
    let mut reader = io::BufReader::new(stdin.lock());
    let mut writer = BufWriter::new(stdout.lock());
    let mut line = String::new();
    loop {
        if cancel.load(Ordering::Acquire) {
            break;
        }
        line.clear();
        idle.store(true, Ordering::Release);
        match reader.read_line(&mut line) {
            Ok(0) | Err(_) => break,
            Ok(_) => {}
        }
        let trimmed = line.trim();
        if trimmed.is_empty() {
            continue;
        }
        if cancel.load(Ordering::Acquire) {
            break;
        }
        idle.store(false, Ordering::Release);
        let resp = dispatch_serve_line(trimmed, Some(Arc::clone(&cancel)));
        idle.store(true, Ordering::Release);
        if cancel.load(Ordering::Acquire) {
            break;
        }
        if writeln!(writer, "{resp}").is_err() || writer.flush().is_err() {
            break;
        }
    }
    ExitCode::SUCCESS
}

fn exit_with_handled((ok, obj): (bool, Json)) -> ExitCode {
    println!("{}", obj.to_json_string());
    if ok {
        ExitCode::SUCCESS
    } else {
        ExitCode::from(2)
    }
}

fn run_solver_cli(args: &[String], f: fn(&SolverConfig, &Json, usize) -> (bool, Json)) -> ExitCode {
    let cfg = match parse_solver_args(args) {
        Ok(c) => c,
        Err(m) => {
            println!("{}", err_obj("tool", &m).to_json_string());
            return ExitCode::from(2);
        }
    };
    let j = match read_stdin_json() {
        Ok(v) => v,
        Err(m) => {
            println!("{}", err_obj("tool", &m).to_json_string());
            return ExitCode::from(2);
        }
    };
    exit_with_handled(f(&cfg, &j, 0))
}

/// Every command runs on a thread with `AST_COMMAND_STACK_BYTES` of stack: decoding, evaluating,
/// encoding and dropping an AST recurse once per nesting level, and the main thread's stack is
/// whatever the caller's `ulimit -s` (or 1 MiB on Windows) gives. If that thread cannot be created
/// (e.g. under a tight address-space limit), the command fails with a tool error instead of running
/// on a stack that may be too small.
/// The process-wide memory cap (`XIRYU_MAX_MEMORY_MB`, Issue #136): over it, exit 2 with no response
/// (the Python bridge reports a worker that ends without a response as an ERROR, no verdict).
#[global_allocator]
static ALLOC: xiryu_forge_rs::mem_cap::CapAlloc = xiryu_forge_rs::mem_cap::CapAlloc;

fn main() -> ExitCode {
    if let Err(e) = xiryu_forge_rs::mem_cap::init() {
        eprintln!("[xiryu] ERROR: {e}");
        return ExitCode::from(2);
    }
    match std::thread::Builder::new()
        .name("xiryu-forge".to_string())
        .stack_size(AST_COMMAND_STACK_BYTES)
        .spawn(run_main)
    {
        // A panic has already been reported by the panic hook; exit as an unwinding `main` would.
        Ok(h) => h.join().unwrap_or_else(|_| ExitCode::from(101)),
        Err(e) => {
            let msg = format!(
                "cannot start the xiryu-forge command thread with a {} MiB stack: {e}",
                AST_COMMAND_STACK_BYTES >> 20
            );
            println!("{}", err_obj("tool", &msg).to_json_string());
            ExitCode::from(2)
        }
    }
}

fn run_main() -> ExitCode {
    let args: Vec<String> = std::env::args().skip(1).collect();
    match args.first().map(String::as_str) {
        Some("--protocol") => {
            println!("{PROTOCOL_LINE}");
            ExitCode::SUCCESS
        }
        Some("serve") => run_serve(&args[1..]),
        Some("decl-compile") => {
            let j = match read_stdin_json() {
                Ok(v) => v,
                Err(m) => {
                    println!("{}", err_obj("tool", &m).to_json_string());
                    return ExitCode::from(2);
                }
            };
            exit_with_handled(decl::handle_decl_compile(&j))
        }
        Some("decl-check") => decl::run_decl_check_cli(&args[1..]),
        Some("decl-gate") => decl::run_decl_gate_cli(&args[1..]),
        Some("meta-xry") => xry_meta::run_meta_xry_cli(&args[1..]),
        Some("decl-meta") => decl_meta::run_decl_meta_cli(&args[1..]),
        Some("meta-generate") => {
            let j = match read_stdin_json() {
                Ok(v) => v,
                Err(m) => {
                    println!("{}", err_obj("tool", &m).to_json_string());
                    return ExitCode::from(2);
                }
            };
            exit_with_handled(handle_meta_generate(&j))
        }
        Some("tt-prove") => tt_bridge::run_tt_prove_cli(&args[1..]),
        Some("sql-extract") => sql_extract::run_sql_extract_cli(&args[1..]),
        Some("config-extract") => config_extract::run_config_extract_cli(&args[1..]),
        Some("verify-spec") => run_solver_cli(&args[1..], handle_verify_spec),
        Some("tv") => run_solver_cli(&args[1..], handle_tv),
        Some("refine") => run_solver_cli(&args[1..], handle_refine),
        Some("solve_cnf_batch") => run_solver_cli(&args[1..], handle_solve_cnf_batch),
        Some("explore") | Some("structure_bfs") => {
            let cmd = args[0].as_str();
            let j = match read_stdin_json() {
                Ok(v) => v,
                Err(m) => {
                    println!("{}", err_obj("tool", &m).to_json_string());
                    return ExitCode::from(2);
                }
            };
            if cmd == "explore" {
                exit_with_handled(handle_explore(&j, 0))
            } else {
                exit_with_handled(handle_structure_bfs(&j, 0, None))
            }
        }
        _ => {
            eprintln!("Usage: xiryu-forge (--protocol | serve | verify-spec ... | tv ... | refine ... | solve_cnf_batch ... | explore | structure_bfs | decl-compile | decl-check ... | decl-gate ... | meta-xry ... | decl-meta ... | tt-prove ... | sql-extract ... | config-extract ...)");
            ExitCode::from(2)
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn serve_dispatch_handles_errors_and_continues() {
        let bad = parse_json(&dispatch_serve_line("{not valid json", None)).unwrap();
        assert_eq!(bad.get("error_kind").and_then(Json::as_str), Some("tool"));

        let bad_cmd =
            parse_json(&dispatch_serve_line(r#"{"req_id":7,"cmd":"bogus","payload":{}}"#, None))
                .unwrap();
        assert_eq!(bad_cmd.get("error_kind").and_then(Json::as_str), Some("tool"));
        assert_eq!(bad_cmd.get("req_id").and_then(Json::as_i64), Some(7));

        let explore_req = r#"{"req_id":42,"cmd":"explore","payload":{"explore_mode":"explore","max_states":100,"timeout_ms":null,"semantics":{"mode":"bmc","horizon":1,"vars":[{"name":"a","kind":"bool"}],"init":["cur","a",false],"assume":["const",true],"bad":["cur","a",true],"transitions":[{"name":"stay","label":"stay","rel":["next","a",false]}],"eventuallies":[],"always_eventuallies":[],"justices":[],"compassions":[]}}}"#;
        let ok = parse_json(&dispatch_serve_line(explore_req, None)).unwrap();
        assert_eq!(ok.get("status").and_then(Json::as_str), Some("VERIFIED"));
        assert_eq!(ok.get("req_id").and_then(Json::as_i64), Some(42));

        let decl_req = r#"{"req_id":99,"cmd":"decl-compile","payload":{"schema_source":"state_machine","spec_text":"mode bmc\nsteps 2\nstates s0 s1\ninitial s0\ntransition go: s0 -> s1\nforbid state == s1"}}"#;
        let dok = parse_json(&dispatch_serve_line(decl_req, None)).unwrap();
        assert_eq!(dok.get("ok").and_then(Json::as_bool), Some(true));
        assert_eq!(dok.get("req_id").and_then(Json::as_i64), Some(99));
        assert!(dok.get("xry").and_then(Json::as_str).unwrap().contains("mode bmc"));
        assert_eq!(dok.get("mode").and_then(Json::as_str), Some("bmc"));

        let sql_req = r#"{"req_id":100,"cmd":"sql-extract","payload":{"inputs":["-"],"stdin_text":"CREATE TABLE items (id INT PRIMARY KEY);"}}"#;
        let sok = parse_json(&dispatch_serve_line(sql_req, None)).unwrap();
        assert_eq!(sok.get("ok").and_then(Json::as_bool), Some(true));
        assert_eq!(sok.get("req_id").and_then(Json::as_i64), Some(100));
        assert!(sok.get("sqlm").and_then(Json::as_str).unwrap().contains("table items"));

        let cfg_req = r#"{"req_id":101,"cmd":"config-extract","payload":{"action":"extract","format":"auto","text":"services:\n  web:\n    image: nginx\n"}}"#;
        let cok = parse_json(&dispatch_serve_line(cfg_req, None)).unwrap();
        assert_eq!(cok.get("ok").and_then(Json::as_bool), Some(true));
        assert_eq!(cok.get("req_id").and_then(Json::as_i64), Some(101));
        assert!(cok.get("dsl").and_then(Json::as_str).unwrap().contains("int cfg_web_replicas 0..4"));

        let mg_xry = r#"{"req_id":102,"cmd":"meta-generate","payload":{"spec_text":"mode bmc\nsteps 2\nint c 0..2\ninit c == 0\naction inc: c < 2 => next.c == c + 1\nforbid c > 2\n","source_name":"t.xry"}}"#;
        let mg_xry_ok = parse_json(&dispatch_serve_line(mg_xry, None)).unwrap();
        assert_eq!(mg_xry_ok.get("ok").and_then(Json::as_bool), Some(true));
        assert_eq!(mg_xry_ok.get("format").and_then(Json::as_str), Some("xry"));
        let xry_muts = mg_xry_ok.get("mutants").and_then(Json::as_array).unwrap();
        assert!(xry_muts.iter().any(|m| {
            m.get("id").and_then(Json::as_str) == Some("M1")
                && m.get("kind").and_then(Json::as_str) == Some("weaken_action_guard")
                && m.get("leaves_transitions_unchanged").and_then(Json::as_bool) == Some(false)
                && m.get("location").and_then(|l| l.get("line")).and_then(Json::as_i64) == Some(5)
        }));
        assert!(xry_muts.iter().any(|m| {
            m.get("category").and_then(Json::as_str) == Some("property_strengthening")
                && m.get("leaves_transitions_unchanged").and_then(Json::as_bool) == Some(true)
                && m.get("mutation_scope").and_then(Json::as_str) == Some("property_only")
        }));

        let mg_decl = r#"{"req_id":103,"cmd":"meta-generate","payload":{"schema_source":"workflow","spec_text":"mode bmc\nhorizon 3\nstates s0, s1\ninitial s0\nroles u\ncounter c 2\ntransition go: s0 -> s1 by u when c < 1 inc c\nforbid c > 1\n","source_name":"t.dsl"}}"#;
        let mg_decl_ok = parse_json(&dispatch_serve_line(mg_decl, None)).unwrap();
        assert_eq!(mg_decl_ok.get("ok").and_then(Json::as_bool), Some(true));
        assert_eq!(mg_decl_ok.get("format").and_then(Json::as_str), Some("declarative"));
        let decl_muts = mg_decl_ok.get("mutants").and_then(Json::as_array).unwrap();
        assert!(decl_muts.iter().any(|m| {
            m.get("id").and_then(Json::as_str) == Some("M1")
                && m.get("kind").and_then(Json::as_str) == Some("weaken_guard_drop")
                && m.get("leaves_transitions_unchanged").and_then(Json::as_bool) == Some(false)
                && m.get("location").and_then(|l| l.get("line")).and_then(Json::as_i64) == Some(7)
        }));
        assert!(decl_muts.iter().any(|m| {
            m.get("category").and_then(Json::as_str) == Some("property_strengthening")
                && m.get("leaves_transitions_unchanged").and_then(Json::as_bool) == Some(true)
        }));
    }
}
