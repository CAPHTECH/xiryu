//! Reproducible CNF & minimal-fragment AST dumper for Lean <-> Rust correspondence testing (Issue #165).
//!
//! Runs the real Rust declarative DSFL pipeline:
//!   `xiryu-decl-ir` (`parse_declarative_spec`)
//!   -> Path A `xiryu-decl-xry` (`emit_xry`)
//!   -> `xry_parser::parse_xry_spec`
//!   -> `cnf::build_safety(&spec, 1, true, false)`
//!
//! Optional `--fault <guard-inversion|missing-frame|drop-init|negate-forbid>` injects a
//! deliberate translation bug after `.xry` parsing to calibrate the correspondence oracle.
//!
//! This is a verification/test harness only; it is not part of the `xiryu` or `xiryu-forge` binaries
//! and does not touch `xiryu-kernel`.

use std::collections::HashMap;
use std::io::Read;
use std::path::Path;

use xiryu_decl_ir::parser::{parse_declarative_spec, ParseOptions};
use xiryu_decl_ir::schema::load_declarative_schema_from_source;
use xiryu_decl_ir::{BoolExpr, DeclarativeSpec, VarKind};
use xiryu_decl_xry::emit_xry;
use xiryu_forge_rs::cnf::{build_safety, BoolAst, Spec};
use xiryu_forge_rs::json::Json;
use xiryu_forge_rs::xry_parser::parse_xry_spec;

fn bexpr_to_json(e: &BoolExpr, idx_by_domain: &HashMap<&str, usize>) -> Result<Json, String> {
    match e {
        BoolExpr::Const(b) => Ok(Json::Array(vec![
            Json::Str("const".to_string()),
            Json::Bool(*b),
        ])),
        BoolExpr::BoolRef {
            name,
            positive,
            is_next,
        } => {
            let &idx = idx_by_domain
                .get(name.as_str())
                .ok_or_else(|| format!("unknown bool var {name:?}"))?;
            Ok(Json::Array(vec![
                Json::Str("lit".to_string()),
                Json::Bool(*positive),
                Json::Bool(*is_next),
                Json::Int(idx as i64),
            ]))
        }
        BoolExpr::Not(sub) => Ok(Json::Array(vec![
            Json::Str("not".to_string()),
            bexpr_to_json(sub, idx_by_domain)?,
        ])),
        BoolExpr::And(items) => {
            let mut arr = Vec::with_capacity(items.len());
            for it in items {
                arr.push(bexpr_to_json(it, idx_by_domain)?);
            }
            Ok(Json::Array(vec![
                Json::Str("and".to_string()),
                Json::Array(arr),
            ]))
        }
        BoolExpr::Or(items) => {
            let mut arr = Vec::with_capacity(items.len());
            for it in items {
                arr.push(bexpr_to_json(it, idx_by_domain)?);
            }
            Ok(Json::Array(vec![
                Json::Str("or".to_string()),
                Json::Array(arr),
            ]))
        }
        BoolExpr::Imp(lhs, rhs) => Ok(Json::Array(vec![
            Json::Str("imp".to_string()),
            bexpr_to_json(lhs, idx_by_domain)?,
            bexpr_to_json(rhs, idx_by_domain)?,
        ])),
        BoolExpr::Iff(lhs, rhs) => Ok(Json::Array(vec![
            Json::Str("iff".to_string()),
            bexpr_to_json(lhs, idx_by_domain)?,
            bexpr_to_json(rhs, idx_by_domain)?,
        ])),
        other => Err(format!(
            "expression outside minimal Bool fragment: {other:?}"
        )),
    }
}

fn fragment_to_json(decl_spec: &DeclarativeSpec) -> Result<Json, String> {
    if decl_spec.mode != "bmc" || decl_spec.steps != 1 {
        return Err(format!(
            "minimal fragment requires mode=bmc and steps=1 (got mode={}, steps={})",
            decl_spec.mode, decl_spec.steps
        ));
    }
    if !decl_spec.raw_trans.is_empty() {
        return Err("minimal fragment excludes raw `trans` directives".to_string());
    }
    if decl_spec.actions.is_empty() {
        return Err("minimal fragment requires at least one guarded action".to_string());
    }
    if decl_spec.forbids.len() != 1 {
        return Err(format!(
            "minimal fragment requires exactly one `forbid` condition (got {})",
            decl_spec.forbids.len()
        ));
    }

    let mut idx_by_domain: HashMap<&str, usize> = HashMap::new();
    let mut idx_by_xry: HashMap<&str, usize> = HashMap::new();
    let mut var_names = Vec::with_capacity(decl_spec.decls.len());
    for (i, d) in decl_spec.decls.iter().enumerate() {
        if !matches!(d.kind, VarKind::Var | VarKind::Flag) {
            return Err(format!(
                "minimal fragment supports Bool vars/flags only (found {:?} '{}')",
                d.kind, d.domain_name
            ));
        }
        idx_by_domain.insert(d.domain_name.as_str(), i);
        idx_by_xry.insert(d.xry_name.as_str(), i);
        var_names.push(Json::Str(d.domain_name.clone()));
    }

    let mut inits = Vec::with_capacity(decl_spec.inits.len());
    for e in &decl_spec.inits {
        inits.push(bexpr_to_json(e, &idx_by_domain)?);
    }
    let mut assumes = Vec::with_capacity(decl_spec.assumes.len());
    for e in &decl_spec.assumes {
        assumes.push(bexpr_to_json(e, &idx_by_domain)?);
    }

    let mut actions = Vec::with_capacity(decl_spec.actions.len());
    for a in &decl_spec.actions {
        let mut modified = Vec::with_capacity(a.modified.len());
        for m in &a.modified {
            let &mi = idx_by_xry
                .get(m.as_str())
                .ok_or_else(|| format!("unknown modified xry var {m:?}"))?;
            modified.push(Json::Int(mi as i64));
        }
        actions.push(Json::Object(vec![
            ("name".to_string(), Json::Str(a.label.clone())),
            ("guard".to_string(), bexpr_to_json(&a.guard, &idx_by_domain)?),
            ("effect".to_string(), bexpr_to_json(&a.effect, &idx_by_domain)?),
            ("modified".to_string(), Json::Array(modified)),
        ]));
    }

    let forbid = bexpr_to_json(&decl_spec.forbids[0], &idx_by_domain)?;

    Ok(Json::Object(vec![
        ("num_vars".to_string(), Json::Int(decl_spec.decls.len() as i64)),
        ("var_names".to_string(), Json::Array(var_names)),
        ("inits".to_string(), Json::Array(inits)),
        ("assumes".to_string(), Json::Array(assumes)),
        ("actions".to_string(), Json::Array(actions)),
        ("forbid".to_string(), forbid),
    ]))
}

fn inject_fault(spec: &mut Spec, fault: &str) -> Result<(), String> {
    match fault {
        "none" => Ok(()),
        "guard-inversion" => {
            let act = spec
                .actions
                .first_mut()
                .ok_or_else(|| "cannot inject guard-inversion without actions".to_string())?;
            act.guard = BoolAst::Not(Box::new(act.guard.clone()));
            Ok(())
        }
        "missing-frame" => {
            // `xry_parser` appends the implicit frame conjunct as `BoolAst::And(vec![effect, frame])`
            // whenever `frame_vars` is non-empty. Drop that frame conjunct on the first action that has one.
            for act in &mut spec.actions {
                if let BoolAst::And(parts) = &act.effect {
                    if parts.len() == 2 {
                        act.effect = parts[0].clone();
                        return Ok(());
                    }
                }
            }
            Err("no action had an implicit frame conjunct to drop".to_string())
        }
        "drop-init" => {
            spec.inits.clear();
            Ok(())
        }
        "negate-forbid" => {
            let f = spec
                .forbids
                .first_mut()
                .ok_or_else(|| "cannot inject negate-forbid without forbid".to_string())?;
            *f = BoolAst::Not(Box::new(f.clone()));
            Ok(())
        }
        other => Err(format!("unknown fault {other:?}")),
    }
}

fn main() {
    let args: Vec<String> = std::env::args().collect();
    let mut domain = "protocol".to_string();
    let mut fault = "none".to_string();
    let mut input_path: Option<String> = None;

    let mut i = 1;
    while i < args.len() {
        match args[i].as_str() {
            "--domain" => {
                i += 1;
                if i >= args.len() {
                    eprintln!("missing value for --domain");
                    std::process::exit(2);
                }
                domain = args[i].clone();
            }
            "--fault" => {
                i += 1;
                if i >= args.len() {
                    eprintln!("missing value for --fault");
                    std::process::exit(2);
                }
                fault = args[i].clone();
            }
            path => {
                if input_path.is_some() {
                    eprintln!("unexpected extra argument: {path}");
                    std::process::exit(2);
                }
                input_path = Some(path.to_string());
            }
        }
        i += 1;
    }

    let Some(path) = input_path else {
        eprintln!("usage: decl_cnf_dump [--domain NAME_OR_TOML] [--fault none|guard-inversion|missing-frame|drop-init|negate-forbid] <spec.dsl|->");
        std::process::exit(2);
    };

    let spec_text = if path == "-" {
        let mut buf = String::new();
        if let Err(e) = std::io::stdin().read_to_string(&mut buf) {
            eprintln!("failed to read stdin: {e}");
            std::process::exit(2);
        }
        buf
    } else {
        match std::fs::read_to_string(&path) {
            Ok(t) => t,
            Err(e) => {
                eprintln!("failed to read {path}: {e}");
                std::process::exit(2);
            }
        }
    };

    let tdir = Path::new(env!("CARGO_MANIFEST_DIR")).join("../xiryu-forge/declarative_templates");
    let schema = match load_declarative_schema_from_source(&domain, None, Some(&tdir)) {
        Ok(s) => s,
        Err(e) => {
            eprintln!("schema error: {e}");
            std::process::exit(2);
        }
    };
    let decl_spec = match parse_declarative_spec(&schema, &spec_text, &ParseOptions::default()) {
        Ok(s) => s,
        Err(e) => {
            eprintln!("spec error: {e}");
            std::process::exit(2);
        }
    };
    let fragment_j = match fragment_to_json(&decl_spec) {
        Ok(j) => j,
        Err(e) => {
            eprintln!("fragment error: {e}");
            std::process::exit(2);
        }
    };
    let xry_text = emit_xry(&decl_spec);
    let mut parsed_xry = match parse_xry_spec(&xry_text) {
        Ok(s) => s,
        Err(e) => {
            eprintln!("xry parse error: {e}");
            std::process::exit(2);
        }
    };
    if let Err(e) = inject_fault(&mut parsed_xry, &fault) {
        eprintln!("fault injection error: {e}");
        std::process::exit(2);
    }
    let compiled = match build_safety(&parsed_xry, 1, true, false) {
        Ok(c) => c,
        Err(e) => {
            eprintln!("cnf build error: {e}");
            std::process::exit(2);
        }
    };

    let clauses_j = Json::Array(
        compiled
            .clauses
            .iter()
            .map(|c| Json::Array(c.iter().map(|&l| Json::Int(i64::from(l))).collect()))
            .collect(),
    );
    let out = Json::Object(vec![
        ("fault".to_string(), Json::Str(fault)),
        ("fragment".to_string(), fragment_j),
        ("xry".to_string(), Json::Str(xry_text)),
        ("num_vars".to_string(), Json::Int(compiled.num_vars as i64)),
        ("clauses".to_string(), clauses_j),
    ]);
    println!("{}", out.to_json_string());
}
