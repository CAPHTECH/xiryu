//! Disposable BoDD Phase B implementation of
//! [`crate::trace_concurrent_spec::ConcurrentTraceEngine`] (Issue #457 Step 3/3: native Rust
//! `xiryu trace refine --concurrent`).
//!
//! Pure, Port-isolated implementation with zero external dependencies, zero `unwrap()`/`expect()`/
//! `panic!()`/`todo!()`, and no direct FS/env/process I/O bypassing Ports. Reuses
//! `crate::conformance::{strict_json, expr, value, Names, Obs, Target}`, `crate::cnf`,
//! `crate::json`, `crate::py_text`, `crate::trace_json`, `crate::trace_refine_impl` (dispatch),
//! and `xiryu_decl_ir::toml`.

use std::cell::Cell;
use std::collections::{BTreeMap, BTreeSet, HashMap, HashSet};
use std::fmt::Write as _;

use xiryu_decl_ir::toml::{parse_toml, TomlVal};

use crate::cnf::{
    checked_vid, eval_ast, make_and, to_nnf, BoolAst, CnfEmitter, CompiledCnf, DeclKind,
    EmitterEnv, Mode, Spec, Val,
};
use crate::conformance::expr::{
    self, eval, path_text, Allow, Env, Expr, Func, JPath, Root, Seg, MAX_AGGREGATE_STEPS,
};
use crate::conformance::value::{Fault, V};
use crate::conformance::{strict_json, ConfErr, Miss, Names, Obs, Target};
use crate::json::write_json_str;
use crate::py_text::{py_repr, PyInt};
use crate::trace_json::{int_str, jprintable, jrepr, PyVal};
use crate::trace_refine_impl::DefaultTraceRefineEngine;
use crate::trace_refine_spec::{CliArgs, DispatchDecision, TraceRefineEngine};

use crate::trace_concurrent_spec::{
    AuditSeverity, CertificateStatus, ConcurrentCertInfo, ConcurrentCertResult, ConcurrentCliArgs,
    ConcurrentCoverage, ConcurrentDiagnostic, ConcurrentDispatch, ConcurrentError,
    ConcurrentKernelCertifier, ConcurrentLimits, ConcurrentPremises, ConcurrentReasonCode,
    ConcurrentReport, ConcurrentReportSink, ConcurrentRequest, ConcurrentSatResult,
    ConcurrentSpecLoader, ConcurrentStatus, ConcurrentTraceEngine, FailedEvent, HistoryResult,
    LeafCounts, LoadedConcurrentSpec, ObsAudit, ObsAuditFinding, OpBrief, OpOutcome,
    PendingCertificate, SeqNum, MAX_CONCURRENCY, MAX_REPORTED_BELIEF, MAX_REPORTED_UNMAPPED,
    MAX_SUCCESSOR_ENUM, OBS_SCHEMA, SCHEMA_VERSION,
};

const ASSURANCE_TEXT: &str =
    "dynamic linearizability of the observed concurrent histories only; not a proof";
const COUNTED_OVER_TEXT: &str = "histories that are linearizable (CONFORMS); an action counts as covered when one of its operations was applied; overlapping pairs are operations whose intervals overlap";
const SPEC_PROPERTIES_TEXT: &str = "not checked by trace refine: the spec's forbid/invariant carry over to the implementation only if `xiryu check` on this spec returns VERIFIED (refinement transitivity)";
const UNMODELED_TEXT: &str = "interleavings not observed in these histories, implementation steps not recorded as operations, state not read by obs.toml, the spec's own properties (see premises)";
const TRUSTED_TEXT: &str =
    "xiryu-kernel (DRAT check); the CNF encoding and projection are untrusted Rust";
const REPLAY_NOTE: &str =
    "the linearization was re-checked by an independent replay (real-time order, snapshots, actions)";

/// Default implementation of [`ConcurrentTraceEngine`].
#[derive(Debug, Clone, Copy, Default)]
pub struct DefaultConcurrentTraceEngine;

impl ConcurrentTraceEngine for DefaultConcurrentTraceEngine {
    fn classify_dispatch(&self, argv: &[String]) -> ConcurrentDispatch {
        match DefaultTraceRefineEngine.classify_dispatch(argv) {
            DispatchDecision::DelegateConcurrent(a) => {
                ConcurrentDispatch::Concurrent(convert_cli_args(a))
            }
            DispatchDecision::Native(a) => ConcurrentDispatch::Serial(convert_cli_args(a)),
            DispatchDecision::Help => ConcurrentDispatch::Help,
            DispatchDecision::Unrecognized(u) => ConcurrentDispatch::Unrecognized(u),
            DispatchDecision::Error(msg) => {
                if msg == "argument --concurrent: not allowed with argument --domain" {
                    ConcurrentDispatch::Error(
                        "trace refine --concurrent does not support --domain".to_owned(),
                    )
                } else if msg
                    == "argument --concurrent: not allowed with argument --check-properties"
                {
                    ConcurrentDispatch::Error(
                        "trace refine --concurrent does not support --check-properties".to_owned(),
                    )
                } else {
                    ConcurrentDispatch::Error(msg)
                }
            }
        }
    }

    fn run(
        &self,
        req: &ConcurrentRequest,
        loader: &dyn ConcurrentSpecLoader,
        certifier: &dyn ConcurrentKernelCertifier,
        sink: &dyn ConcurrentReportSink,
    ) -> Result<ConcurrentReport, ConcurrentError> {
        run_engine(req, loader, certifier, sink)
    }

    fn format_text_report(&self, report: &ConcurrentReport) -> String {
        render_text_report(report)
    }

    fn render_json(&self, report: &ConcurrentReport, compact: bool) -> String {
        render_report_json(report, compact)
    }
}

fn convert_cli_args(a: CliArgs) -> ConcurrentCliArgs {
    ConcurrentCliArgs {
        spec: a.spec,
        obs: a.obs,
        traces: a.traces,
        jsonl: a.jsonl,
        json_out: a.json_out,
        check_init: a.check_init,
        require_action_coverage: a.require_action_coverage,
        domain: a.domain,
        certificate_dir: a.certificate_dir,
        strict_obs: a.strict_obs,
        check_properties: a.check_properties,
        json_compact: a.json_compact,
        concurrent: a.concurrent,
    }
}

// ------------------------------------------------------------------ Input & spec guards

fn is_stdin_target(s: &str) -> bool {
    if s == "-" || s == "/dev/stdin" || s == "/dev/fd/0" {
        return true;
    }
    if let Some(rest) = s
        .strip_prefix("/proc/")
        .and_then(|r| r.strip_suffix("/fd/0"))
    {
        return rest == "self" || (!rest.is_empty() && rest.bytes().all(|b| b.is_ascii_digit()));
    }
    false
}

fn ast_has_action_ref(node: &BoolAst) -> bool {
    match node {
        BoolAst::Const(_) | BoolAst::Lit { .. } => false,
        BoolAst::ActionTaken { .. } => true,
        BoolAst::Not(sub) => ast_has_action_ref(sub),
        BoolAst::And(items) | BoolAst::Or(items) => items.iter().any(ast_has_action_ref),
        BoolAst::Imp(lhs, rhs) | BoolAst::Iff { lhs, rhs, .. } => {
            ast_has_action_ref(lhs) || ast_has_action_ref(rhs)
        }
    }
}

fn assert_no_action_refs(spec: &Spec) -> Result<(), ConcurrentError> {
    if spec.transitions.iter().any(ast_has_action_ref) {
        return Err(ConcurrentError::Error(
            "trace refine --concurrent: action reference in a step formula (no verdict)".to_owned(),
        ));
    }
    Ok(())
}

// ------------------------------------------------------------------ TOML / obs / [op.ACTION]

fn escape_toml_str(s: &str, out: &mut String) {
    out.push('"');
    for ch in s.chars() {
        match ch {
            '\\' => out.push_str("\\\\"),
            '"' => out.push_str("\\\""),
            '\u{08}' => out.push_str("\\b"),
            '\t' => out.push_str("\\t"),
            '\n' => out.push_str("\\n"),
            '\u{0c}' => out.push_str("\\f"),
            '\r' => out.push_str("\\r"),
            c if (c as u32) < 0x20 || c == '\u{7f}' => {
                let _ = write!(out, "\\u{:04x}", c as u32);
            }
            c => out.push(c),
        }
    }
    out.push('"');
}

fn write_toml_key(k: &str, out: &mut String) {
    if !k.is_empty()
        && k.bytes()
            .all(|b| b.is_ascii_alphanumeric() || b == b'_' || b == b'-')
    {
        out.push_str(k);
    } else {
        escape_toml_str(k, out);
    }
}

fn serialize_base_obs_toml(doc: &TomlVal, source: &str) -> Result<String, ConcurrentError> {
    let Some(top) = doc.as_table() else {
        return Err(ConcurrentError::Obs(format!(
            "{source}: top-level value must be a table"
        )));
    };
    let mut out = String::new();
    let mut map_table: Option<&[(String, TomlVal)]> = None;
    for (k, v) in top {
        match k.as_str() {
            "op" => continue,
            "schema" | "unmapped_fields" => {
                let Some(s) = v.as_str() else {
                    return Err(ConcurrentError::Obs(format!(
                        "{source}: `{k}` must be a string"
                    )));
                };
                out.push_str(k);
                out.push_str(" = ");
                escape_toml_str(s, &mut out);
                out.push('\n');
            }
            "hidden" | "ignore" => {
                let Some(arr) = v.as_array() else {
                    return Err(ConcurrentError::Obs(format!(
                        "{source}: `{k}` must be a list of strings"
                    )));
                };
                out.push_str(k);
                out.push_str(" = [");
                for (i, item) in arr.iter().enumerate() {
                    if i > 0 {
                        out.push_str(", ");
                    }
                    let Some(s) = item.as_str() else {
                        return Err(ConcurrentError::Obs(format!(
                            "{source}: `{k}` must be a list of strings"
                        )));
                    };
                    escape_toml_str(s, &mut out);
                }
                out.push_str("]\n");
            }
            "map" => {
                let Some(tbl) = v.as_table() else {
                    return Err(ConcurrentError::Obs(format!(
                        "{source}: `[map]` table is required"
                    )));
                };
                map_table = Some(tbl);
            }
            other => {
                return Err(ConcurrentError::Obs(format!(
                    "{source}: unknown top-level key(s) {other}"
                )));
            }
        }
    }
    if let Some(tbl) = map_table {
        out.push_str("[map]\n");
        for (mk, mv) in tbl {
            let Some(s) = mv.as_str() else {
                return Err(ConcurrentError::Obs(format!(
                    "{source} [map] {mk}: mapping must be an expression string"
                )));
            };
            write_toml_key(mk, &mut out);
            out.push_str(" = ");
            escape_toml_str(s, &mut out);
            out.push('\n');
        }
    }
    Ok(out)
}

#[derive(Default)]
struct PatternCoverage {
    subtree: Vec<Vec<Seg>>,
    exact: Vec<Vec<Seg>>,
    empty: Vec<Vec<Seg>>,
}

impl PatternCoverage {
    fn collect_read(&mut self, x: &Expr) {
        for n in x.walk() {
            if let Expr::Path(JPath {
                root: Root::Cur,
                segs,
                ..
            }) = n
            {
                self.subtree.push(segs.clone());
            }
        }
    }

    fn collect_element(&mut self, x: &Expr, prefix: Option<&[Seg]>) {
        match (x, prefix) {
            (Expr::Path(p), _) if p.root == Root::Cur => self.subtree.push(p.segs.clone()),
            (Expr::Path(p), Some(pre)) if p.root == Root::Elem => {
                let full = [pre, &p.segs].concat();
                for k in pre.len()..full.len() {
                    self.empty.push(full[..k].to_vec());
                }
                self.exact.push(full);
            }
            (Expr::Call(f, args), _) if f.per_element() || *f == Func::Contains => {
                let own = match (&args[0], prefix) {
                    (Expr::Path(p), Some(pre)) if p.root == Root::Elem => {
                        let full = [pre, &p.segs].concat();
                        for k in pre.len()..full.len() {
                            self.empty.push(full[..k].to_vec());
                        }
                        self.empty.push(full.clone());
                        Some([full.as_slice(), &[Seg::Wild]].concat())
                    }
                    _ => {
                        self.collect_element(&args[0], prefix);
                        None
                    }
                };
                if *f == Func::Contains {
                    self.exact.extend(own);
                    self.collect_element(&args[1], prefix);
                } else {
                    self.collect_element(&args[1], own.as_deref());
                }
            }
            _ => {
                for c in x.children() {
                    self.collect_element(c, prefix);
                }
            }
        }
    }
}

fn segs_fit(pattern: &[Seg], path: &[Seg]) -> bool {
    pattern
        .iter()
        .zip(path)
        .all(|(a, b)| *a == Seg::Wild || a == b)
}

fn count_all_leaves(node: &PyVal, total: &mut usize) {
    let mut stack = vec![node];
    while let Some(cur) = stack.pop() {
        match cur {
            PyVal::Dict(ps) if !ps.is_empty() => {
                for (_, v) in ps {
                    stack.push(v);
                }
            }
            PyVal::List(xs) if !xs.is_empty() => {
                for v in xs {
                    stack.push(v);
                }
            }
            _ => *total += 1,
        }
    }
}

fn count_leaves(
    raw: &PyVal,
    read: &PatternCoverage,
    ignore_subtrees: &[Vec<Seg>],
    counts: &mut LeafCounts,
) {
    let mut stack: Vec<(Vec<Seg>, &PyVal)> = vec![(Vec::new(), raw)];
    while let Some((path, node)) = stack.pop() {
        let is_read_sub = read
            .subtree
            .iter()
            .any(|p| p.len() <= path.len() && segs_fit(p, &path));
        let is_ign_sub = ignore_subtrees
            .iter()
            .any(|p| p.len() <= path.len() && segs_fit(p, &path));
        match node {
            PyVal::Dict(ps) if !ps.is_empty() => {
                if is_read_sub {
                    count_all_leaves(node, &mut counts.read);
                } else {
                    for (k, v) in ps.iter().rev() {
                        let mut next = path.clone();
                        next.push(Seg::Key(k.clone()));
                        stack.push((next, v));
                    }
                }
            }
            PyVal::List(xs) if !xs.is_empty() => {
                if is_read_sub {
                    count_all_leaves(node, &mut counts.read);
                } else {
                    for (i, v) in xs.iter().enumerate().rev() {
                        let mut next = path.clone();
                        next.push(Seg::Index(i));
                        stack.push((next, v));
                    }
                }
            }
            _ => {
                let is_container = matches!(node, PyVal::Dict(_) | PyVal::List(_));
                let exact =
                    |ps: &[Vec<Seg>]| ps.iter().any(|p| p.len() == path.len() && segs_fit(p, &path));
                if is_read_sub
                    || exact(&read.exact)
                    || (is_container && exact(&read.empty))
                {
                    counts.read += 1;
                } else if is_ign_sub {
                    counts.ignored += 1;
                } else {
                    counts.unmapped += 1;
                }
            }
        }
    }
}

fn first_snap_unmapped_path(
    raw: &PyVal,
    read: &PatternCoverage,
    ignore_subtrees: &[Vec<Seg>],
) -> Option<String> {
    let mut stack: Vec<(Vec<Seg>, &PyVal)> = vec![(Vec::new(), raw)];
    while let Some((path, node)) = stack.pop() {
        let covered_sub = read
            .subtree
            .iter()
            .chain(ignore_subtrees.iter())
            .any(|p| p.len() <= path.len() && segs_fit(p, &path));
        if covered_sub {
            continue;
        }
        match node {
            PyVal::Dict(ps) if !ps.is_empty() => {
                for (k, v) in ps.iter().rev() {
                    let mut next = path.clone();
                    next.push(Seg::Key(k.clone()));
                    stack.push((next, v));
                }
            }
            PyVal::List(xs) if !xs.is_empty() => {
                for (i, v) in xs.iter().enumerate().rev() {
                    let mut next = path.clone();
                    next.push(Seg::Index(i));
                    stack.push((next, v));
                }
            }
            _ => {
                let exact =
                    |ps: &[Vec<Seg>]| ps.iter().any(|p| p.len() == path.len() && segs_fit(p, &path));
                let is_container = matches!(node, PyVal::Dict(_) | PyVal::List(_));
                if !exact(&read.exact) && !(is_container && exact(&read.empty)) {
                    return Some(path_text("$", &path));
                }
            }
        }
    }
    None
}

fn unmapped_paths(raw: &PyVal, patterns: &[Vec<Seg>]) -> Vec<String> {
    let mut out = Vec::new();
    let mut stack: Vec<(Vec<Seg>, &PyVal)> = vec![(Vec::new(), raw)];
    while let Some((path, node)) = stack.pop() {
        if patterns
            .iter()
            .any(|p| p.len() <= path.len() && segs_fit(p, &path))
        {
            continue;
        }
        match node {
            PyVal::Dict(ps) if !ps.is_empty() => {
                for (k, v) in ps.iter().rev() {
                    let mut next = path.clone();
                    next.push(Seg::Key(k.clone()));
                    stack.push((next, v));
                }
            }
            PyVal::List(xs) if !xs.is_empty() => {
                for (i, v) in xs.iter().enumerate().rev() {
                    let mut next = path.clone();
                    next.push(Seg::Index(i));
                    stack.push((next, v));
                }
            }
            _ => out.push(path_text("$", &path)),
        }
    }
    out
}

fn is_object_call(src: &str) -> bool {
    src.trim_start()
        .strip_prefix("object")
        .is_some_and(|r| r.trim_start().starts_with('('))
}

fn build_snapshot_cover(
    doc: &TomlVal,
    names: &Names,
    source: &str,
) -> Result<(PatternCoverage, Vec<Vec<Seg>>, bool), ConcurrentError> {
    let reject_unmapped = match doc.get("unmapped_fields").and_then(TomlVal::as_str) {
        None | Some("reject") => true,
        Some("allow") => false,
        Some(_) => {
            return Err(ConcurrentError::Obs(format!(
                "{source}: `unmapped_fields` must be \"reject\" or \"allow\""
            )));
        }
    };
    let mut read = PatternCoverage::default();
    let mut ignore = Vec::new();
    let allow = Allow {
        ghosts: None,
        prev: false,
        wild: false,
    };
    if let Some(map) = doc.get("map").and_then(TomlVal::as_table) {
        for (given, val) in map {
            let Some(src) = val.as_str() else { continue };
            let at = format!("{source} [map] {given}");
            if names.whole.iter().any(|w| w.name == *given) && is_object_call(src) {
                let o = expr::parse_object(src, &at, allow).map_err(ConcurrentError::Obs)?;
                read.empty.push(o.path.segs.clone());
                let mut pre = o.path.segs.clone();
                pre.push(Seg::Wild);
                read.collect_element(&o.value, Some(&pre));
                if let Some(d) = &o.default {
                    read.collect_read(d);
                }
            } else {
                let x = expr::parse(src, &at, allow).map_err(ConcurrentError::Obs)?;
                read.collect_read(&x);
            }
        }
    }
    if let Some(arr) = doc.get("ignore").and_then(TomlVal::as_array) {
        for item in arr {
            let Some(s) = item.as_str() else { continue };
            let shown = py_repr(s);
            let x = expr::parse(
                s,
                &format!("{source} ignore {shown}"),
                Allow {
                    ghosts: None,
                    prev: false,
                    wild: true,
                },
            )
            .map_err(ConcurrentError::Obs)?;
            if let Expr::Path(p) = x {
                if p.root == Root::Cur {
                    ignore.push(p.segs);
                }
            }
        }
    }
    Ok((read, ignore, reject_unmapped))
}

fn check_symbols(
    x: &Expr,
    target: &Target,
    at: &str,
    result: bool,
) -> Result<(), ConcurrentError> {
    match x {
        Expr::Sym(s) if !result || !matches!(target, Target::Enum { .. }) => {
            Err(ConcurrentError::Obs(format!(
                "{at}: bare identifier '{s}' is only allowed as a case result of an enum"
            )))
        }
        Expr::Sym(s) if target.lookup(s).is_none() => Err(ConcurrentError::Obs(format!(
            "{at}: '{s}' is not a value of {target}"
        ))),
        Expr::Case(branches) => {
            for (cond, value) in branches {
                if let Some(c) = cond {
                    check_symbols(c, target, at, false)?;
                }
                check_symbols(value, target, at, result)?;
            }
            Ok(())
        }
        _ => x
            .children()
            .into_iter()
            .try_for_each(|c| check_symbols(c, target, at, false)),
    }
}

fn expr_read_patterns(x: &Expr) -> Vec<Vec<Seg>> {
    let mut out = Vec::new();
    for n in x.walk() {
        if let Expr::Path(JPath {
            root: Root::Cur,
            segs,
            ..
        }) = n
        {
            out.push(segs.clone());
        }
    }
    out
}

struct OpItem {
    var_idx: usize,
    var_name: String,
    expr: Expr,
    target: Target,
}

struct OpTable {
    pre: Vec<OpItem>,
    post: Vec<OpItem>,
    rejected: Vec<OpItem>,
    applied_patterns: Vec<Vec<Seg>>,
    rejected_patterns: Vec<Vec<Seg>>,
    applied_read: PatternCoverage,
    rejected_read: PatternCoverage,
    ignore_patterns: Vec<Vec<Seg>>,
}

fn load_op_tables(
    raw: Option<&TomlVal>,
    names: &Names,
    source: &str,
) -> Result<(HashMap<usize, OpTable>, Vec<ObsAuditFinding>), ConcurrentError> {
    let mut out = HashMap::new();
    let mut audit = Vec::new();
    let Some(raw) = raw else {
        return Ok((out, audit));
    };
    let Some(tbls) = raw.as_table() else {
        return Err(ConcurrentError::Obs(format!(
            "{source}: `op` must be a table of `[op.ACTION]` tables"
        )));
    };
    let allowed_keys = ["pre", "post", "rejected", "ignore"];
    for (act_name, tbl_val) in tbls {
        let where_ctx = format!("{source} [op.{act_name}]");
        let Some(&act_idx) = names.action_in.get(act_name) else {
            return Err(ConcurrentError::Obs(format!(
                "{where_ctx}: undeclared action {}",
                py_repr(act_name)
            )));
        };
        let Some(fields) = tbl_val.as_table() else {
            return Err(ConcurrentError::Obs(format!(
                "{where_ctx}: must be a table"
            )));
        };
        let extra: BTreeSet<&str> = fields
            .iter()
            .map(|(k, _)| k.as_str())
            .filter(|k| !allowed_keys.contains(k))
            .collect();
        if !extra.is_empty() {
            let joined: Vec<&str> = extra.into_iter().collect();
            return Err(ConcurrentError::Obs(format!(
                "{where_ctx}: unknown key(s) {} (allowed: pre, post, rejected, ignore)",
                joined.join(", ")
            )));
        }

        let mut parse_part = |part: &str| -> Result<Vec<OpItem>, ConcurrentError> {
            let Some(sub_val) = tbl_val.get(part) else {
                return Ok(Vec::new());
            };
            let Some(sub) = sub_val.as_table() else {
                return Err(ConcurrentError::Obs(format!(
                    "{where_ctx}: `{part}` must be a table {{ variable = \"expression\", ... }}"
                )));
            };
            let mut items = Vec::with_capacity(sub.len());
            for (var_name, expr_val) in sub {
                let w = format!("{where_ctx} {part}.{var_name}");
                let Some(&var_idx) = names.var_in.get(var_name) else {
                    return Err(ConcurrentError::Obs(format!(
                        "{w}: undeclared abstract variable {}",
                        py_repr(var_name)
                    )));
                };
                let Some(expr_str) = expr_val.as_str() else {
                    return Err(ConcurrentError::Obs(format!(
                        "{w}: must be an expression string"
                    )));
                };
                let target = names.targets[var_idx].clone();
                let parsed = expr::parse(
                    expr_str,
                    &w,
                    Allow {
                        ghosts: None,
                        prev: false,
                        wild: false,
                    },
                )
                .map_err(ConcurrentError::Obs)?;
                check_symbols(&parsed, &target, &w, true)?;
                if expr_read_patterns(&parsed).is_empty() {
                    audit.push(ObsAuditFinding {
                        code: "CONSTANT_PROJECTION".to_owned(),
                        severity: AuditSeverity::Warning,
                        detail: format!(
                            "[op.{act_name}] {part}.{var_name} reads no JSON value of the operation"
                        ),
                    });
                }
                items.push(OpItem {
                    var_idx,
                    var_name: var_name.clone(),
                    expr: parsed,
                    target,
                });
            }
            Ok(items)
        };

        let pre = parse_part("pre")?;
        let post = parse_part("post")?;
        let rejected = parse_part("rejected")?;

        let mut ignore_patterns = Vec::new();
        if let Some(ign_val) = tbl_val.get("ignore") {
            let Some(ign_arr) = ign_val.as_array() else {
                return Err(ConcurrentError::Obs(format!(
                    "{where_ctx}: `ignore` must be a list of JSON path strings"
                )));
            };
            for item in ign_arr {
                let Some(p) = item.as_str() else {
                    return Err(ConcurrentError::Obs(format!(
                        "{where_ctx}: `ignore` must be a list of JSON path strings"
                    )));
                };
                let shown = py_repr(p);
                let parsed = expr::parse(
                    p,
                    &format!("{where_ctx} ignore {shown}"),
                    Allow {
                        ghosts: None,
                        prev: false,
                        wild: true,
                    },
                )
                .map_err(ConcurrentError::Obs)?;
                match parsed {
                    Expr::Path(jp) if jp.root == Root::Cur => {
                        if jp.segs.iter().all(|s| *s == Seg::Wild) {
                            audit.push(ObsAuditFinding {
                                code: "BROAD_IGNORE".to_owned(),
                                severity: AuditSeverity::Warning,
                                detail: format!(
                                    "[op.{act_name}] ignore {shown} matches every value at its depth"
                                ),
                            });
                        }
                        ignore_patterns.push(jp.segs);
                    }
                    _ => {
                        return Err(ConcurrentError::Obs(format!(
                            "{where_ctx}: ignore entry {shown} must be a `$...` path"
                        )));
                    }
                }
            }
        }

        let mut applied_read = PatternCoverage::default();
        let mut applied_patterns = Vec::new();
        for it in pre.iter().chain(&post) {
            applied_read.collect_read(&it.expr);
            applied_patterns.extend(expr_read_patterns(&it.expr));
        }
        applied_patterns.extend(ignore_patterns.iter().cloned());

        let mut rejected_read = PatternCoverage::default();
        let mut rejected_patterns = Vec::new();
        for it in &rejected {
            rejected_read.collect_read(&it.expr);
            rejected_patterns.extend(expr_read_patterns(&it.expr));
        }
        rejected_patterns.extend(ignore_patterns.iter().cloned());

        out.insert(
            act_idx,
            OpTable {
                pre,
                post,
                rejected,
                applied_patterns,
                rejected_patterns,
                applied_read,
                rejected_read,
                ignore_patterns,
            },
        );
    }
    Ok((out, audit))
}

struct LoadedObs {
    obs: Obs,
    snap_read: PatternCoverage,
    snap_ignore: Vec<Vec<Seg>>,
    reject_unmapped: bool,
    tables: HashMap<usize, OpTable>,
    audit: Vec<ObsAuditFinding>,
}

fn load_concurrent_obs(
    obs_text: &str,
    source: &str,
    names: &Names,
) -> Result<LoadedObs, ConcurrentError> {
    let stripped = obs_text.strip_prefix('\u{feff}').unwrap_or(obs_text);
    let doc = parse_toml(stripped).map_err(|e| {
        ConcurrentError::Obs(format!(
            "{source}: invalid TOML ({} at line {})",
            e.msg, e.line
        ))
    })?;
    let Some(top) = doc.as_table() else {
        return Err(ConcurrentError::Obs(format!(
            "{source}: top-level value must be a table"
        )));
    };
    if doc.get("partition_by").is_some() {
        return Err(ConcurrentError::Obs(format!(
            "{source}: partition_by is not supported with --concurrent (no verdict)"
        )));
    }
    if doc.get("ghost").is_some() {
        return Err(ConcurrentError::Obs(format!(
            "{source}: ghost variables is not supported with --concurrent (no verdict)"
        )));
    }
    if doc.get("rank").is_some() || doc.get("@rank").is_some() {
        return Err(ConcurrentError::Obs(format!(
            "{source}: rank is not supported with --concurrent (no verdict)"
        )));
    }
    let allowed_top = ["schema", "hidden", "unmapped_fields", "ignore", "map", "op"];
    let extra: BTreeSet<&str> = top
        .iter()
        .map(|(k, _)| k.as_str())
        .filter(|k| !allowed_top.contains(k))
        .collect();
    if !extra.is_empty() {
        let joined: Vec<&str> = extra.into_iter().collect();
        return Err(ConcurrentError::Obs(format!(
            "{source}: unknown top-level key(s) {}",
            joined.join(", ")
        )));
    }
    if doc.get("schema").and_then(TomlVal::as_str) != Some(OBS_SCHEMA) {
        return Err(ConcurrentError::Obs(format!(
            "{source}: `schema = \"{OBS_SCHEMA}\"` is required"
        )));
    }
    let base_toml = serialize_base_obs_toml(&doc, source)?;
    let obs = Obs::load(&base_toml, source, names).map_err(conf_err_to_obs)?;
    let (snap_read, snap_ignore, reject_unmapped) = build_snapshot_cover(&doc, names, source)?;
    let (tables, op_audit) = load_op_tables(doc.get("op"), names, source)?;
    let mut audit = Vec::new();
    for (code, sev, detail) in obs.audit(names) {
        audit.push(ObsAuditFinding {
            code: code.to_owned(),
            severity: if sev == "warning" {
                AuditSeverity::Warning
            } else {
                AuditSeverity::Info
            },
            detail,
        });
    }
    audit.extend(op_audit);
    Ok(LoadedObs {
        obs,
        snap_read,
        snap_ignore,
        reject_unmapped,
        tables,
        audit,
    })
}

fn conf_err_to_obs(e: ConfErr) -> ConcurrentError {
    match e {
        ConfErr::Msg(m)
        | ConfErr::Limit(_, m)
        | ConfErr::Unsupported(m)
        | ConfErr::Annotation(m) => ConcurrentError::Obs(m),
        ConfErr::Cli(c) => ConcurrentError::Obs(c.line()),
    }
}

fn to_target(v: &V<'_>, target: &Target, what: &str) -> Result<u32, Fault> {
    match (target, v) {
        (Target::Bool, V::Bool(b)) => Ok(u32::from(*b)),
        (Target::Bool, _) => Err(Fault::Type(format!(
            "{what}: expected bool, got {}",
            v.kind()
        ))),
        (Target::Enum { .. }, V::Str(s)) => match target.lookup(s) {
            Some(i) => Ok(i as u32),
            None => Err(Fault::NotTotal(format!(
                "{what}: value {} is outside {target}",
                jrepr(s)
            ))),
        },
        (Target::Enum { .. }, _) => Err(Fault::Type(format!(
            "{what}: expected an enum value (string), got {}",
            v.kind()
        ))),
        (Target::Int(lo, hi), _) => {
            let Some(n) = v.num()? else {
                return Err(Fault::Type(format!(
                    "{what}: expected an integer, got {}",
                    v.kind()
                )));
            };
            let Some(i) = n.whole()? else {
                return Err(Fault::NotTotal(format!(
                    "{what}: non-integral number {n} is outside {target}"
                )));
            };
            if i < i128::from(*lo) || i > i128::from(*hi) {
                let shown = if matches!(i, i128::MIN | i128::MAX) {
                    n.to_string()
                } else {
                    i.to_string()
                };
                return Err(Fault::NotTotal(format!(
                    "{what}: value {shown} is outside {target} (use clamp() only if saturation is intended)"
                )));
            }
            u32::try_from(i - i128::from(*lo))
                .map_err(|_| Fault::Limit(format!("{what}: int range too wide (no verdict)")))
        }
    }
}

enum OpProjErr {
    Invalid(ConcurrentReasonCode, String, Option<String>),
    Fatal(ConcurrentError),
}

fn project_op(
    op: &mut HistOp,
    tables: &HashMap<usize, OpTable>,
    reject_unmapped: bool,
    where_ctx: &str,
) -> Result<(), OpProjErr> {
    let tbl = tables.get(&op.act_idx);
    let patterns: &[Vec<Seg>] = match (op.outcome, tbl) {
        (OpOutcome::Applied, Some(t)) => &t.applied_patterns,
        (OpOutcome::Rejected, Some(t)) => &t.rejected_patterns,
        (_, None) => &[],
        (OpOutcome::Error, _) => &[],
    };
    if reject_unmapped && !op.doc_empty() {
        let missed = unmapped_paths(&op.doc, patterns);
        if !missed.is_empty() {
            let more = if missed.len() > MAX_REPORTED_UNMAPPED {
                format!(" (+{} more)", missed.len() - MAX_REPORTED_UNMAPPED)
            } else {
                String::new()
            };
            let shown = format!(
                "{}{more}",
                missed[..missed.len().min(MAX_REPORTED_UNMAPPED)].join(", ")
            );
            return Err(OpProjErr::Invalid(
                ConcurrentReasonCode::UnmappedField,
                format!(
                    "operation {}: JSON value(s) of its args/response read by no `[op.{}]` mapping and not in its `ignore`: {shown}",
                    jrepr(&op.id),
                    op.label
                ),
                Some(missed[0].clone()),
            ));
        }
    }
    let work = Cell::new(MAX_AGGREGATE_STEPS);
    let eval_group = |part: &str,
                      items: &[OpItem],
                      dest: &mut Vec<(usize, u32)>|
     -> Result<(), OpProjErr> {
        dest.clear();
        for it in items {
            let mut env = Env {
                cur: &op.doc,
                prev: None,
                ghosts: &[],
                elems: Vec::new(),
                work: &work,
            };
            let item_label = format!(
                "operation {} [op.{}] {part}.{}",
                jrepr(&op.id),
                op.label,
                it.var_name
            );
            let res = eval(&it.expr, &mut env)
                .and_then(|v| to_target(&v, &it.target, &it.var_name));
            match res {
                Ok(idx) => {
                    if let Some(pos) = dest.iter().position(|(vi, _)| *vi == it.var_idx) {
                        dest[pos].1 = idx;
                    } else {
                        dest.push((it.var_idx, idx));
                    }
                }
                Err(Fault::NotTotal(e)) => {
                    return Err(OpProjErr::Invalid(
                        ConcurrentReasonCode::MapNotTotal,
                        format!("{item_label}: {e}"),
                        Some(item_label),
                    ));
                }
                Err(Fault::Undefined(p)) => {
                    return Err(OpProjErr::Fatal(ConcurrentError::Error(format!(
                        "{where_ctx}: {item_label}: JSON path {p} is undefined (guard it with exists()/coalesce())"
                    ))));
                }
                Err(Fault::Type(e)) => {
                    return Err(OpProjErr::Fatal(ConcurrentError::Error(format!(
                        "{where_ctx}: {item_label}: type error: {e}"
                    ))));
                }
                Err(Fault::Limit(e)) => {
                    return Err(OpProjErr::Fatal(ConcurrentError::Error(format!(
                        "{where_ctx}: {item_label}: {e}"
                    ))));
                }
            }
        }
        Ok(())
    };
    if let Some(t) = tbl {
        if op.outcome == OpOutcome::Applied {
            eval_group("pre", &t.pre, &mut op.pre)?;
            eval_group("post", &t.post, &mut op.post)?;
        } else {
            eval_group("rejected", &t.rejected, &mut op.rej)?;
        }
    }
    Ok(())
}

fn op_leaf_counts(op: &HistOp, tables: &HashMap<usize, OpTable>, leaves: &mut LeafCounts) {
    if op.doc_empty() {
        return;
    }
    let Some(t) = tables.get(&op.act_idx) else {
        let empty = PatternCoverage::default();
        count_leaves(&op.doc, &empty, &[], leaves);
        return;
    };
    let read = if op.outcome == OpOutcome::Applied {
        &t.applied_read
    } else {
        &t.rejected_read
    };
    count_leaves(&op.doc, read, &t.ignore_patterns, leaves);
}

// ------------------------------------------------------------------ History parsing & validation

struct HistOp {
    id: String,
    label: String,
    act_idx: usize,
    start: SeqNum,
    end: SeqNum,
    outcome: OpOutcome,
    doc: PyVal,
    pre: Vec<(usize, u32)>,
    post: Vec<(usize, u32)>,
    rej: Vec<(usize, u32)>,
}

impl HistOp {
    fn brief(&self) -> OpBrief {
        OpBrief {
            id: self.id.clone(),
            action: self.label.clone(),
            outcome: self.outcome,
            start_seq: self.start.clone(),
            end_seq: self.end.clone(),
        }
    }

    fn doc_empty(&self) -> bool {
        match &self.doc {
            PyVal::Dict(ps) => ps.is_empty(),
            _ => true,
        }
    }
}

struct HistSnap {
    seq: SeqNum,
    raw: PyVal,
    record: usize,
}

enum HistEvent {
    Snap(usize),
    Seg(Vec<usize>),
}

struct History {
    name: String,
    ops: Vec<HistOp>,
    snaps: Vec<HistSnap>,
    events: Vec<HistEvent>,
    width: usize,
}

enum RawRec {
    Snap { seq: SeqNum, state: PyVal },
    Op {
        id: String,
        action: String,
        start: SeqNum,
        end: SeqNum,
        outcome: OpOutcome,
        doc: PyVal,
    },
}

fn parse_seq(v: &PyVal, what: &str, ctx: &str) -> Result<SeqNum, ConcurrentError> {
    if let PyVal::Int(n) = v {
        if !n.neg {
            if let Ok(val) = SeqNum::parse_decimal(&int_str(n)) {
                return Ok(val);
            }
        }
    }
    Err(ConcurrentError::Error(format!(
        "{ctx}: `{what}` must be a non-negative integer (a logical sequence number)"
    )))
}

fn parse_outcome_str(v: &PyVal, ctx: &str) -> Result<OpOutcome, ConcurrentError> {
    match v {
        PyVal::Str(s) if s == "applied" => Ok(OpOutcome::Applied),
        PyVal::Str(s) if s == "rejected" => Ok(OpOutcome::Rejected),
        PyVal::Str(s) if s == "error" => Ok(OpOutcome::Error),
        _ => Err(ConcurrentError::Error(format!(
            "{ctx}: `outcome` must be one of applied, rejected, error"
        ))),
    }
}

fn parse_record(obj: &PyVal, idx: usize, ctx: &str) -> Result<RawRec, ConcurrentError> {
    let PyVal::Dict(entries) = obj else {
        return Err(ConcurrentError::Error(format!(
            "{ctx}: record {idx} must be an object"
        )));
    };
    let rec_ctx = format!("{ctx}: record {idx}");
    let find = |k: &str| entries.iter().find(|(ek, _)| ek == k).map(|(_, v)| v);
    if let Some(state_val) = find("state") {
        let allowed = ["seq", "state"];
        let extra: BTreeSet<&str> = entries
            .iter()
            .map(|(k, _)| k.as_str())
            .filter(|k| !allowed.contains(k))
            .collect();
        if !extra.is_empty() {
            let joined: Vec<&str> = extra.into_iter().collect();
            return Err(ConcurrentError::Error(format!(
                "{rec_ctx} (snapshot) has unknown key(s) {}",
                joined.join(", ")
            )));
        }
        let Some(seq_val) = find("seq") else {
            return Err(ConcurrentError::Error(format!(
                "{rec_ctx} (snapshot) needs `seq`"
            )));
        };
        let seq = parse_seq(seq_val, "seq", &rec_ctx)?;
        return Ok(RawRec::Snap {
            seq,
            state: state_val.clone(),
        });
    }
    if let Some(act_val) = find("action") {
        let allowed = [
            "id",
            "action",
            "outcome",
            "start_seq",
            "end_seq",
            "args",
            "response",
        ];
        let extra: BTreeSet<&str> = entries
            .iter()
            .map(|(k, _)| k.as_str())
            .filter(|k| !allowed.contains(k))
            .collect();
        if !extra.is_empty() {
            let joined: Vec<&str> = extra.into_iter().collect();
            return Err(ConcurrentError::Error(format!(
                "{rec_ctx} (operation) has unknown key(s) {}",
                joined.join(", ")
            )));
        }
        let PyVal::Str(action) = act_val else {
            return Err(ConcurrentError::Error(format!(
                "{rec_ctx}: `action` must be a string"
            )));
        };
        let Some(start_val) = find("start_seq") else {
            return Err(ConcurrentError::Error(format!(
                "{rec_ctx}: operation needs `start_seq` (incomplete operations are not supported)"
            )));
        };
        let start = parse_seq(start_val, "start_seq", &rec_ctx)?;
        let Some(end_val) = find("end_seq") else {
            return Err(ConcurrentError::Error(format!(
                "{rec_ctx}: operation needs `end_seq` (incomplete operations are not supported)"
            )));
        };
        let end = parse_seq(end_val, "end_seq", &rec_ctx)?;
        if end <= start {
            return Err(ConcurrentError::Error(format!(
                "{rec_ctx}: `end_seq` must be greater than `start_seq`"
            )));
        }
        let outcome = match find("outcome") {
            None => OpOutcome::Applied,
            Some(ov) => parse_outcome_str(ov, &rec_ctx)?,
        };
        let id = match find("id") {
            None => format!("#{idx}"),
            Some(PyVal::Str(s)) => s.clone(),
            Some(_) => {
                return Err(ConcurrentError::Error(format!(
                    "{rec_ctx}: `id` must be a string"
                )));
            }
        };
        let mut doc_entries = Vec::new();
        for k in ["args", "response"] {
            if let Some(v) = find(k) {
                doc_entries.push((k.to_owned(), v.clone()));
            }
        }
        return Ok(RawRec::Op {
            id,
            action: action.clone(),
            start,
            end,
            outcome,
            doc: PyVal::Dict(doc_entries),
        });
    }
    Err(ConcurrentError::Error(format!(
        "{rec_ctx} is neither a snapshot (`seq` + `state`) nor an operation (`action` + interval)"
    )))
}

fn parse_history(text: &str, name: &str, jsonl: bool) -> Result<Vec<RawRec>, ConcurrentError> {
    let mut recs = Vec::new();
    if jsonl {
        for (i, raw) in text.split('\n').enumerate() {
            let line = raw.strip_suffix('\r').unwrap_or(raw);
            if line.trim().is_empty() {
                continue;
            }
            let ctx = format!("{name} line {}", i + 1);
            let val = strict_json(line, &ctx).map_err(|e| match e {
                ConfErr::Msg(m)
                | ConfErr::Limit(_, m)
                | ConfErr::Unsupported(m)
                | ConfErr::Annotation(m) => ConcurrentError::Error(m),
                ConfErr::Cli(c) => ConcurrentError::Error(c.line()),
            })?;
            recs.push(parse_record(&val, recs.len(), name)?);
        }
    } else {
        let doc = strict_json(text, name).map_err(|e| match e {
            ConfErr::Msg(m)
            | ConfErr::Limit(_, m)
            | ConfErr::Unsupported(m)
            | ConfErr::Annotation(m) => ConcurrentError::Error(m),
            ConfErr::Cli(c) => ConcurrentError::Error(c.line()),
        })?;
        let PyVal::Dict(ref entries) = doc else {
            return Err(ConcurrentError::Error(format!(
                "{name}: top-level value must be an object"
            )));
        };
        let extra: BTreeSet<&str> = entries
            .iter()
            .map(|(k, _)| k.as_str())
            .filter(|k| *k != "history")
            .collect();
        if !extra.is_empty() {
            let joined: Vec<&str> = extra.into_iter().collect();
            return Err(ConcurrentError::Error(format!(
                "{name}: unknown top-level key(s) {} (expected `history`)",
                joined.join(", ")
            )));
        }
        let Some(PyVal::List(items)) = entries.iter().find(|(k, _)| k == "history").map(|(_, v)| v)
        else {
            return Err(ConcurrentError::Error(format!(
                "{name}: `history` must be a list"
            )));
        };
        for (idx, item) in items.iter().enumerate() {
            recs.push(parse_record(item, idx, name)?);
        }
    }
    if recs.is_empty() {
        return Err(ConcurrentError::Error(format!(
            "{name}: history must contain at least one record"
        )));
    }
    Ok(recs)
}

fn build_history(recs: Vec<RawRec>, name: &str, names: &Names) -> Result<History, ConcurrentError> {
    let mut used: HashMap<SeqNum, usize> = HashMap::new();
    let mut ids: HashMap<String, usize> = HashMap::new();
    let mut ops = Vec::new();
    let mut snaps = Vec::new();

    let mut claim = |seq: &SeqNum, idx: usize| -> Result<(), ConcurrentError> {
        if let Some(&prev) = used.get(seq) {
            return Err(ConcurrentError::Error(format!(
                "{name}: sequence number {seq} is used by record {prev} and record {idx} (every invocation, response and snapshot needs its own number from one monotone counter)"
            )));
        }
        used.insert(seq.clone(), idx);
        Ok(())
    };

    for (idx, rec) in recs.into_iter().enumerate() {
        match rec {
            RawRec::Snap { seq, state } => {
                claim(&seq, idx)?;
                snaps.push(HistSnap {
                    seq,
                    raw: state,
                    record: idx,
                });
            }
            RawRec::Op {
                id,
                action,
                start,
                end,
                outcome,
                doc,
            } => {
                claim(&start, idx)?;
                claim(&end, idx)?;
                if let Some(&prev) = ids.get(&id) {
                    return Err(ConcurrentError::Error(format!(
                        "{name}: operation id {} is used by record {prev} and record {idx}",
                        jrepr(&id)
                    )));
                }
                ids.insert(id.clone(), idx);
                let Some(&act_idx) = names.action_in.get(&action) else {
                    return Err(ConcurrentError::Error(format!(
                        "{name}: record {idx}: undeclared action {}",
                        jrepr(&action)
                    )));
                };
                ops.push(HistOp {
                    id,
                    label: action,
                    act_idx,
                    start,
                    end,
                    outcome,
                    doc,
                    pre: Vec::new(),
                    post: Vec::new(),
                    rej: Vec::new(),
                });
            }
        }
    }
    if snaps.is_empty() {
        return Err(ConcurrentError::Error(format!(
            "{name}: a concurrent history needs an initial snapshot (`seq` + `state`)"
        )));
    }
    ops.sort_by(|a, b| a.start.cmp(&b.start));
    snaps.sort_by(|a, b| a.seq.cmp(&b.seq));
    if let Some(first_op) = ops.first() {
        if first_op.start < snaps[0].seq {
            return Err(ConcurrentError::Error(format!(
                "{name}: operation {} starts (seq {}) before the first snapshot (seq {}); the first snapshot must precede every operation",
                jrepr(&first_op.id),
                first_op.start,
                snaps[0].seq
            )));
        }
    }
    for sn in &snaps {
        for o in &ops {
            if o.start < sn.seq && sn.seq < o.end {
                return Err(ConcurrentError::Error(format!(
                    "{name}: snapshot at seq {} (record {}) is not quiescent: operation {} [{}, {}] is pending",
                    sn.seq,
                    sn.record,
                    jrepr(&o.id),
                    o.start,
                    o.end
                )));
            }
        }
    }
    let mut points: Vec<(SeqNum, i32)> = Vec::with_capacity(ops.len() * 2);
    for o in &ops {
        points.push((o.start.clone(), 1));
        points.push((o.end.clone(), -1));
    }
    points.sort_unstable();
    let mut cur: i32 = 0;
    let mut width: usize = 0;
    for (_, d) in points {
        cur += d;
        if cur > 0 {
            width = width.max(cur as usize);
        }
    }
    if width > MAX_CONCURRENCY {
        return Err(ConcurrentError::Error(format!(
            "{name}: {width} operations are pending at once; --concurrent supports at most {MAX_CONCURRENCY} (the search is exponential in this width; no verdict)"
        )));
    }
    let mut events = Vec::new();
    let mut oi = 0usize;
    for (si, sn) in snaps.iter().enumerate() {
        let mut seg = Vec::new();
        while oi < ops.len() && ops[oi].start < sn.seq {
            seg.push(oi);
            oi += 1;
        }
        if !seg.is_empty() {
            events.push(HistEvent::Seg(seg));
        }
        events.push(HistEvent::Snap(si));
    }
    if oi < ops.len() {
        events.push(HistEvent::Seg((oi..ops.len()).collect()));
    }
    Ok(History {
        name: name.to_owned(),
        ops,
        snaps,
        events,
        width,
    })
}

// ------------------------------------------------------------------ Abstract model & Wing-Gong search

type AState = Vec<u32>;

/// Arbitrary-size bitset for linearized subsets in one segment.
/// `Ord` compares from most-significant word down to match Python integer ordering (`min(mask)`).
#[derive(Clone, PartialEq, Eq, Hash)]
struct BitMask {
    words: Vec<u64>,
}

impl BitMask {
    fn empty(bits: usize) -> Self {
        Self {
            words: vec![0; bits.div_ceil(64)],
        }
    }

    fn full(bits: usize) -> Self {
        let mut words = vec![0; bits.div_ceil(64)];
        for i in 0..bits {
            words[i / 64] |= 1u64 << (i % 64);
        }
        Self { words }
    }

    fn get(&self, i: usize) -> bool {
        (self.words[i / 64] >> (i % 64)) & 1 != 0
    }

    fn set(&mut self, i: usize) {
        self.words[i / 64] |= 1u64 << (i % 64);
    }

    fn with_set(&self, i: usize) -> Self {
        let mut next = self.clone();
        next.set(i);
        next
    }

    /// True iff every bit set in `pred` is also set in `self`.
    fn covers(&self, pred: &BitMask) -> bool {
        self.words
            .iter()
            .zip(&pred.words)
            .all(|(m, p)| (p & !m) == 0)
    }
}

impl Ord for BitMask {
    fn cmp(&self, other: &Self) -> std::cmp::Ordering {
        let len = self.words.len().max(other.words.len());
        for i in (0..len).rev() {
            let a = self.words.get(i).copied().unwrap_or(0);
            let b = other.words.get(i).copied().unwrap_or(0);
            match a.cmp(&b) {
                std::cmp::Ordering::Equal => {}
                ord => return ord,
            }
        }
        std::cmp::Ordering::Equal
    }
}

impl PartialOrd for BitMask {
    fn partial_cmp(&self, other: &Self) -> Option<std::cmp::Ordering> {
        Some(self.cmp(other))
    }
}

struct Model<'a> {
    spec: &'a Spec,
    names: &'a Names,
    user_rules: &'a [BoolAst],
    writes: Vec<Vec<usize>>,
    budget_total: usize,
    budget: usize,
    succ_cache: HashMap<(usize, AState), Vec<AState>>,
}

impl<'a> Model<'a> {
    fn new(
        spec: &'a Spec,
        names: &'a Names,
        domain_expr_count: usize,
        action_frames: &[Vec<String>],
        budget: usize,
    ) -> Self {
        let rule_start = domain_expr_count.min(spec.rules.len());
        let writes = action_frames
            .iter()
            .map(|frame| {
                let framed: HashSet<&str> = frame.iter().map(String::as_str).collect();
                spec.decls
                    .iter()
                    .enumerate()
                    .filter(|(_, d)| !framed.contains(d.name.as_str()))
                    .map(|(vi, _)| vi)
                    .collect()
            })
            .collect();
        Self {
            spec,
            names,
            user_rules: &spec.rules[rule_start..],
            writes,
            budget_total: budget,
            budget,
            succ_cache: HashMap::new(),
        }
    }

    fn tick(&mut self, n: usize) -> Result<(), ConcurrentError> {
        if self.budget < n {
            return Err(ConcurrentError::Error(format!(
                "trace refine --concurrent: linearizability search exceeded {} steps (no verdict)",
                self.budget_total
            )));
        }
        self.budget -= n;
        Ok(())
    }

    fn to_atoms(&self, s: &[u32]) -> Vec<bool> {
        let mut atoms = vec![false; self.spec.num_atoms];
        for (vi, d) in self.spec.decls.iter().enumerate() {
            match d.kind {
                DeclKind::Bool => atoms[d.atom_slots[0]] = s[vi] == 1,
                DeclKind::Enum | DeclKind::Int => atoms[d.atom_slots[s[vi] as usize]] = true,
            }
        }
        atoms
    }

    fn eval_node(
        &self,
        node: &BoolAst,
        s_atoms: &[bool],
        c_atoms: Option<&[bool]>,
        act_name: Option<&str>,
    ) -> Result<bool, ConcurrentError> {
        eval_ast(node, s_atoms, c_atoms, act_name).map_err(ConcurrentError::Error)
    }

    fn rules_hold(&self, s: &[u32]) -> Result<bool, ConcurrentError> {
        let sa = self.to_atoms(s);
        for r in self.user_rules {
            if !self.eval_node(r, &sa, None, None)? {
                return Ok(false);
            }
        }
        Ok(true)
    }

    fn inits_hold(&self, s: &[u32]) -> Result<bool, ConcurrentError> {
        let sa = self.to_atoms(s);
        for e in &self.spec.inits {
            if !self.eval_node(e, &sa, None, None)? {
                return Ok(false);
            }
        }
        Ok(true)
    }

    fn guard(&self, act_idx: usize, s: &[u32]) -> Result<bool, ConcurrentError> {
        let sa = self.to_atoms(s);
        self.eval_node(&self.spec.actions[act_idx].guard, &sa, None, None)
    }

    fn fires(&self, act_idx: usize, s: &[u32], c: &[u32]) -> Result<bool, ConcurrentError> {
        let act = &self.spec.actions[act_idx];
        let sa = self.to_atoms(s);
        if !self.eval_node(&act.guard, &sa, None, None)? {
            return Ok(false);
        }
        let ca = self.to_atoms(c);
        if !self.eval_node(&act.effect, &sa, Some(&ca), None)? {
            return Ok(false);
        }
        for t in &self.spec.transitions {
            if !self.eval_node(t, &sa, Some(&ca), Some(&act.name))? {
                return Ok(false);
            }
        }
        Ok(true)
    }

    fn successors(&mut self, act_idx: usize, s: &[u32]) -> Result<Vec<AState>, ConcurrentError> {
        let ck = (act_idx, s.to_vec());
        if let Some(hit) = self.succ_cache.get(&ck) {
            return Ok(hit.clone());
        }
        let mut out = Vec::new();
        if self.guard(act_idx, s)? {
            let written = self.writes[act_idx].clone();
            let mut sizes = Vec::with_capacity(written.len());
            let mut total = 1usize;
            for &vi in &written {
                let sz = self.names.targets[vi].size();
                total = total.checked_mul(sz).unwrap_or(usize::MAX);
                if total > MAX_SUCCESSOR_ENUM {
                    return Err(ConcurrentError::Error(format!(
                        "trace refine --concurrent: action `{}` writes {} variables ({total} assignments > {MAX_SUCCESSOR_ENUM}); not supported (no verdict)",
                        self.names.actions[act_idx],
                        written.len()
                    )));
                }
                sizes.push(sz);
            }
            self.tick(total)?;
            let act = &self.spec.actions[act_idx];
            let sa = self.to_atoms(s);
            let mut c = s.to_vec();
            let mut idx = vec![0usize; written.len()];
            for _ in 0..total {
                for (k, &vi) in written.iter().enumerate() {
                    c[vi] = idx[k] as u32;
                }
                let ca = self.to_atoms(&c);
                let mut ok = self.eval_node(&act.effect, &sa, Some(&ca), None)?;
                if ok {
                    for t in &self.spec.transitions {
                        if !self.eval_node(t, &sa, Some(&ca), Some(&act.name))? {
                            ok = false;
                            break;
                        }
                    }
                }
                if ok {
                    for r in self.user_rules {
                        if !self.eval_node(r, &ca, None, None)? {
                            ok = false;
                            break;
                        }
                    }
                }
                if ok {
                    out.push(c.clone());
                }
                for k in (0..written.len()).rev() {
                    idx[k] += 1;
                    if idx[k] < sizes[k] {
                        break;
                    }
                    idx[k] = 0;
                }
            }
        }
        self.succ_cache.insert(ck, out.clone());
        Ok(out)
    }

    fn step(&mut self, op: &HistOp, s: &[u32]) -> Result<Vec<AState>, ConcurrentError> {
        if op.outcome == OpOutcome::Rejected {
            if self.guard(op.act_idx, s)? || !matches_cons(s, &op.rej) {
                return Ok(Vec::new());
            }
            return Ok(vec![s.to_vec()]);
        }
        if !matches_cons(s, &op.pre) {
            return Ok(Vec::new());
        }
        let succs = self.successors(op.act_idx, s)?;
        Ok(succs
            .into_iter()
            .filter(|c| matches_cons(c, &op.post))
            .collect())
    }

    fn cmp_state(&self, a: &[u32], b: &[u32]) -> std::cmp::Ordering {
        for (vi, d) in self.spec.decls.iter().enumerate() {
            let ord = match d.kind {
                DeclKind::Bool => a[vi].cmp(&b[vi]),
                DeclKind::Int => a[vi].cmp(&b[vi]),
                DeclKind::Enum => {
                    let sa = match d.values.get(a[vi] as usize) {
                        Some(Val::Enum(s)) => s.as_str(),
                        _ => "",
                    };
                    let sb = match d.values.get(b[vi] as usize) {
                        Some(Val::Enum(s)) => s.as_str(),
                        _ => "",
                    };
                    sa.cmp(sb)
                }
            };
            if ord != std::cmp::Ordering::Equal {
                return ord;
            }
        }
        std::cmp::Ordering::Equal
    }

    fn state_to_map(&self, s: &[u32]) -> BTreeMap<String, PyVal> {
        let mut map = BTreeMap::new();
        for (vi, d) in self.spec.decls.iter().enumerate() {
            let v = match d.kind {
                DeclKind::Bool => PyVal::Bool(s[vi] == 1),
                DeclKind::Int => match d.values.get(s[vi] as usize) {
                    Some(Val::Int(i)) => PyVal::Int(i128_to_pyint(i128::from(*i))),
                    _ => PyVal::Int(i128_to_pyint(0)),
                },
                DeclKind::Enum => match d.values.get(s[vi] as usize) {
                    Some(Val::Enum(name)) => PyVal::Str(name.clone()),
                    Some(Val::Int(i)) => PyVal::Int(i128_to_pyint(i128::from(*i))),
                    Some(Val::Bool(b)) => PyVal::Bool(*b),
                    None => PyVal::Null,
                },
            };
            map.insert(self.names.vars[vi].clone(), v);
        }
        map
    }
}

fn i128_to_pyint(v: i128) -> PyInt {
    if v == 0 {
        PyInt {
            neg: false,
            digits: String::new(),
        }
    } else if v < 0 {
        PyInt {
            neg: true,
            digits: v.unsigned_abs().to_string(),
        }
    } else {
        PyInt {
            neg: false,
            digits: v.to_string(),
        }
    }
}

fn matches_cons(s: &[u32], cons: &[(usize, u32)]) -> bool {
    cons.iter().all(|&(vi, val)| s[vi] == val)
}

fn sample_states(model: &Model<'_>, states: &[AState]) -> Vec<BTreeMap<String, PyVal>> {
    let mut sorted: Vec<&AState> = states.iter().collect();
    sorted.sort_by(|a, b| model.cmp_state(a, b));
    sorted
        .into_iter()
        .take(MAX_REPORTED_BELIEF)
        .map(|s| model.state_to_map(s))
        .collect()
}

fn expand_hidden_candidates(
    spec: &Spec,
    names: &Names,
    hidden: &[usize],
    base: &AState,
) -> Vec<AState> {
    if hidden.is_empty() {
        return vec![base.clone()];
    }
    let sizes: Vec<usize> = hidden.iter().map(|&vi| names.targets[vi].size()).collect();
    let total = sizes.iter().fold(1usize, |a, &b| a.saturating_mul(b));
    let mut out = Vec::with_capacity(total);
    let mut cur = base.clone();
    let mut idx = vec![0usize; hidden.len()];
    for _ in 0..total {
        for (k, &vi) in hidden.iter().enumerate() {
            cur[vi] = idx[k] as u32;
        }
        out.push(cur.clone());
        for k in (0..hidden.len()).rev() {
            idx[k] += 1;
            if idx[k] < sizes[k] {
                break;
            }
            idx[k] = 0;
        }
    }
    let _ = spec;
    out
}

type Parents = HashMap<(BitMask, AState), (BitMask, AState, usize)>;

fn search_segment(
    model: &mut Model<'_>,
    hist: &History,
    seg: &[usize],
    start: &[AState],
) -> Result<(Vec<AState>, Parents, BTreeMap<BitMask, Vec<AState>>), ConcurrentError> {
    let k = seg.len();
    let mut pred = vec![BitMask::empty(k); k];
    for a in 0..k {
        for b in 0..k {
            if hist.ops[seg[b]].end < hist.ops[seg[a]].start {
                pred[a].set(b);
            }
        }
    }
    let mut layer: BTreeMap<BitMask, Vec<AState>> = BTreeMap::new();
    let mut init_states = start.to_vec();
    init_states.sort_by(|a, b| model.cmp_state(a, b));
    init_states.dedup();
    layer.insert(BitMask::empty(k), init_states);
    let mut parents: Parents = HashMap::new();

    for _depth in 0..k {
        let mut nxt: BTreeMap<BitMask, Vec<AState>> = BTreeMap::new();
        let mut nxt_seen: BTreeMap<BitMask, HashSet<AState>> = BTreeMap::new();
        for (mask, states) in &layer {
            let cands: Vec<usize> = (0..k)
                .filter(|&i| !mask.get(i) && mask.covers(&pred[i]))
                .collect();
            for s in states {
                for &i in &cands {
                    model.tick(1)?;
                    let next_states = model.step(&hist.ops[seg[i]], s)?;
                    if next_states.is_empty() {
                        continue;
                    }
                    let nm = mask.with_set(i);
                    let seen = nxt_seen.entry(nm.clone()).or_default();
                    let bucket = nxt.entry(nm.clone()).or_default();
                    for c in next_states {
                        if seen.insert(c.clone()) {
                            bucket.push(c.clone());
                            parents.insert((nm.clone(), c), (mask.clone(), s.clone(), i));
                        }
                    }
                }
            }
        }
        if nxt.is_empty() {
            return Ok((Vec::new(), parents, layer));
        }
        layer = nxt;
    }
    let end = layer.get(&BitMask::full(k)).cloned().unwrap_or_default();
    Ok((end, parents, layer))
}

fn backtrack(parents: &Parents, mut mask: BitMask, mut state: AState) -> (Vec<usize>, Vec<AState>) {
    let mut order = Vec::new();
    let mut states = vec![state.clone()];
    while let Some((pmask, pstate, local_i)) = parents.get(&(mask, state)) {
        order.push(*local_i);
        states.push(pstate.clone());
        mask = pmask.clone();
        state = pstate.clone();
    }
    order.reverse();
    states.reverse();
    (order, states)
}

// ------------------------------------------------------------------ Independent replay

fn replay_linearization(
    model: &Model<'_>,
    hist: &History,
    n_events: usize,
    snap_images: &HashMap<usize, Vec<(usize, u32)>>,
    order: &[usize],
    states: &[AState],
    check_init: bool,
) -> Result<Option<String>, ConcurrentError> {
    let mut snaps = Vec::new();
    let mut included = Vec::new();
    for ev in &hist.events[..n_events] {
        match ev {
            HistEvent::Snap(si) => snaps.push(*si),
            HistEvent::Seg(seg) => included.extend(seg.iter().copied()),
        }
    }
    included.sort_unstable();
    let mut sorted_order = order.to_vec();
    sorted_order.sort_unstable();
    let unique_order: HashSet<usize> = order.iter().copied().collect();
    if sorted_order != included || unique_order.len() != order.len() {
        return Ok(Some(
            "the order is not a permutation of the operations".to_owned(),
        ));
    }
    if states.len() != order.len() + 1 {
        return Ok(Some("wrong number of states".to_owned()));
    }
    let pos: HashMap<usize, usize> = order.iter().enumerate().map(|(p, &op_i)| (op_i, p)).collect();
    for &a in order {
        for &b in order {
            if hist.ops[b].end < hist.ops[a].start && pos[&b] > pos[&a] {
                return Ok(Some(format!(
                    "operation {} is placed before {}, which ended before it started",
                    jrepr(&hist.ops[a].id),
                    jrepr(&hist.ops[b].id)
                )));
            }
        }
    }
    for s in states {
        if !model.rules_hold(s)? {
            return Ok(Some("a state violates `assume`/`rule`".to_owned()));
        }
    }
    if check_init && !model.inits_hold(&states[0])? {
        return Ok(Some("the first state violates `init`".to_owned()));
    }
    for si in snaps {
        let sn = &hist.snaps[si];
        let before: HashSet<usize> = included
            .iter()
            .copied()
            .filter(|&i| hist.ops[i].end < sn.seq)
            .collect();
        let p = before.len();
        let prefix_set: HashSet<usize> = order[..p].iter().copied().collect();
        if prefix_set != before {
            return Ok(Some(format!(
                "the snapshot at seq {} does not split the order",
                sn.seq
            )));
        }
        if let Some(img) = snap_images.get(&si) {
            if img.iter().any(|&(vi, val)| states[p][vi] != val) {
                return Ok(Some(format!(
                    "state {p} disagrees with the snapshot at seq {}",
                    sn.seq
                )));
            }
        }
    }
    for (idx, &op_i) in order.iter().enumerate() {
        let op = &hist.ops[op_i];
        let s = &states[idx];
        let c = &states[idx + 1];
        match op.outcome {
            OpOutcome::Rejected => {
                if c != s || model.guard(op.act_idx, s)? || !matches_cons(s, &op.rej) {
                    return Ok(Some(format!(
                        "rejected operation {} is not admissible",
                        jrepr(&op.id)
                    )));
                }
            }
            OpOutcome::Applied => {
                if !matches_cons(s, &op.pre)
                    || !matches_cons(c, &op.post)
                    || !model.fires(op.act_idx, s, c)?
                {
                    return Ok(Some(format!(
                        "operation {} is not admissible",
                        jrepr(&op.id)
                    )));
                }
            }
            OpOutcome::Error => {
                return Ok(Some(format!(
                    "operation {} has outcome {}",
                    jrepr(&op.id),
                    jrepr(op.outcome.as_str())
                )));
            }
        }
    }
    Ok(None)
}

// ------------------------------------------------------------------ Single history check

struct CheckedHistory {
    result: HistoryResult,
    snap_images: HashMap<usize, Vec<(usize, u32)>>,
}

fn diagnostic_item_for_miss(code: &str, detail: &str) -> String {
    if code == "UNMAPPED_FIELD" {
        if let Some((_, rest)) = detail.split_once(": ") {
            let first = rest.split(", ").next().unwrap_or(rest);
            let cleaned = first.split(" (+").next().unwrap_or(first).trim();
            if !cleaned.is_empty() {
                return cleaned.to_owned();
            }
        }
        return "unmapped".to_owned();
    }
    let head = detail.split(':').next().unwrap_or(detail).trim();
    if !head.is_empty() {
        head.to_owned()
    } else {
        "map".to_owned()
    }
}

fn make_fail_result(
    hist: &History,
    n_ops: usize,
    n_snaps: usize,
    n_segs: usize,
    width: usize,
    status: ConcurrentStatus,
    reason: ConcurrentReasonCode,
    ev_idx: usize,
    diag: ConcurrentDiagnostic,
    snap_images: HashMap<usize, Vec<(usize, u32)>>,
    search_steps: usize,
) -> CheckedHistory {
    let failed_event = match &hist.events[ev_idx] {
        HistEvent::Snap(si) => FailedEvent::Snapshot {
            seq: hist.snaps[*si].seq.clone(),
            record: hist.snaps[*si].record,
        },
        HistEvent::Seg(seg) => {
            let first_seq = hist.ops[seg[0]].start.clone();
            let last_seq = seg
                .iter()
                .map(|&i| &hist.ops[i].end)
                .max()
                .cloned()
                .unwrap_or_else(|| first_seq.clone());
            let operations = seg.iter().map(|&i| hist.ops[i].brief()).collect();
            FailedEvent::Segment {
                first_seq,
                last_seq,
                operations,
            }
        }
    };
    CheckedHistory {
        result: HistoryResult {
            trace: hist.name.clone(),
            operations: n_ops,
            snapshots: n_snaps,
            segments: n_segs,
            max_concurrency: width,
            status,
            reason_code: Some(reason),
            linearized: false,
            linearization: None,
            linearization_states: None,
            replay: None,
            failed_event: Some(failed_event),
            failing_prefix_events: Some(ev_idx + 1),
            diagnostic: Some(diag),
            search_steps,
            certificate: None,
        },
        snap_images,
    }
}

fn check_history(
    model: &mut Model<'_>,
    obs: &LoadedObs,
    hist: &mut History,
    check_init: bool,
    leaves: &mut LeafCounts,
) -> Result<CheckedHistory, ConcurrentError> {
    let n_ops = hist.ops.len();
    let n_snaps = hist.snaps.len();
    let n_segs = hist
        .events
        .iter()
        .filter(|e| matches!(e, HistEvent::Seg(_)))
        .count();
    let width = hist.width;
    let hidden_set: HashSet<usize> = obs.obs.hidden.iter().copied().collect();
    let mut snap_images: HashMap<usize, Vec<(usize, u32)>> = HashMap::new();
    let mut seg_data: Vec<(Vec<usize>, Parents)> = Vec::new();
    let make_fail = |hist: &History,
                     status: ConcurrentStatus,
                     reason: ConcurrentReasonCode,
                     ev_idx: usize,
                     diag: ConcurrentDiagnostic,
                     snap_images: HashMap<usize, Vec<(usize, u32)>>,
                     search_steps: usize| {
        make_fail_result(
            hist,
            n_ops,
            n_snaps,
            n_segs,
            width,
            status,
            reason,
            ev_idx,
            diag,
            snap_images,
            search_steps,
        )
    };

    let mut belief: Option<Vec<AState>> = None;
    let ev_count = hist.events.len();
    for ev_idx in 0..ev_count {
        match hist.events[ev_idx] {
            HistEvent::Snap(si) => {
                let seq = &hist.snaps[si].seq;
                let where_ctx = format!("{} snapshot seq {seq}", hist.name);
                let proj = obs
                    .obs
                    .project(&hist.snaps[si].raw, None, model.names, &where_ctx);
                let img = match proj {
                    Ok(im) => im,
                    Err(Miss::Step(code, detail)) => {
                        let reason = if code == "UNMAPPED_FIELD" {
                            ConcurrentReasonCode::UnmappedField
                        } else {
                            ConcurrentReasonCode::MapNotTotal
                        };
                        let item = if code == "UNMAPPED_FIELD" {
                            first_snap_unmapped_path(
                                &hist.snaps[si].raw,
                                &obs.snap_read,
                                &obs.snap_ignore,
                            )
                            .unwrap_or_else(|| diagnostic_item_for_miss(code, &detail))
                        } else {
                            diagnostic_item_for_miss(code, &detail)
                        };
                        let steps = model.budget_total - model.budget;
                        return Ok(make_fail(
                            hist,
                            ConcurrentStatus::InvalidTrace,
                            reason,
                            ev_idx,
                            ConcurrentDiagnostic {
                                detail,
                                item: Some(item),
                                observed: None,
                                reachable_size: None,
                                reachable_sample: None,
                                start_belief_size: None,
                                start_belief_sample: None,
                                longest_partial_linearization: None,
                                not_placeable: None,
                            },
                            snap_images,
                            steps,
                        ));
                    }
                    Err(Miss::Error(m)) => return Err(ConcurrentError::Error(m)),
                };
                count_leaves(&hist.snaps[si].raw, &obs.snap_read, &obs.snap_ignore, leaves);
                let mut observed_pairs = Vec::new();
                let mut observed_map = BTreeMap::new();
                let full_map = model.state_to_map(&img.state);
                for vi in 0..model.spec.decls.len() {
                    if !hidden_set.contains(&vi) {
                        observed_pairs.push((vi, img.state[vi]));
                        let name = &model.names.vars[vi];
                        if let Some(v) = full_map.get(name) {
                            observed_map.insert(name.clone(), v.clone());
                        }
                    }
                }
                snap_images.insert(si, observed_pairs);

                let all_cands =
                    expand_hidden_candidates(model.spec, model.names, &obs.obs.hidden, &img.state);
                let mut cands = Vec::new();
                for c in all_cands {
                    if model.rules_hold(&c)? {
                        cands.push(c);
                    }
                }
                if cands.is_empty() {
                    let steps = model.budget_total - model.budget;
                    return Ok(make_fail(
                        hist,
                        ConcurrentStatus::RefinementViolated,
                        ConcurrentReasonCode::AssumeViolated,
                        ev_idx,
                        ConcurrentDiagnostic {
                            detail: format!(
                                "no abstract state consistent with the snapshot at seq {seq} satisfies `assume`/`rule`"
                            ),
                            item: None,
                            observed: Some(observed_map),
                            reachable_size: None,
                            reachable_sample: None,
                            start_belief_size: None,
                            start_belief_sample: None,
                            longest_partial_linearization: None,
                            not_placeable: None,
                        },
                        snap_images,
                        steps,
                    ));
                }
                if belief.is_none() {
                    if check_init {
                        let mut init_cands = Vec::new();
                        for c in cands {
                            if model.inits_hold(&c)? {
                                init_cands.push(c);
                            }
                        }
                        if init_cands.is_empty() {
                            let steps = model.budget_total - model.budget;
                            return Ok(make_fail(
                                hist,
                                ConcurrentStatus::RefinementViolated,
                                ConcurrentReasonCode::InitViolated,
                                ev_idx,
                                ConcurrentDiagnostic {
                                    detail: "no abstract state consistent with the first snapshot satisfies `init`".to_owned(),
                                    item: None,
                                    observed: Some(observed_map),
                                    reachable_size: None,
                                    reachable_sample: None,
                                    start_belief_size: None,
                                    start_belief_sample: None,
                                    longest_partial_linearization: None,
                                    not_placeable: None,
                                },
                                snap_images,
                                steps,
                            ));
                        }
                        cands = init_cands;
                    }
                    belief = Some(cands);
                } else if let Some(prev_b) = belief.as_ref() {
                    let cand_set: HashSet<AState> = cands.into_iter().collect();
                    let next_b: Vec<AState> = prev_b
                        .iter()
                        .filter(|s| cand_set.contains(*s))
                        .cloned()
                        .collect();
                    if next_b.is_empty() {
                        let detail = if matches!(hist.events[ev_idx - 1], HistEvent::Seg(_)) {
                            format!(
                                "no linearization of the operations before seq {seq} ends in the state of this snapshot"
                            )
                        } else {
                            format!(
                                "the snapshot at seq {seq} differs from the previous one, but no operation lies between them"
                            )
                        };
                        let steps = model.budget_total - model.budget;
                        let r_size = prev_b.len();
                        let r_sample = sample_states(model, prev_b);
                        return Ok(make_fail(
                            hist,
                            ConcurrentStatus::NonLinearizable,
                            ConcurrentReasonCode::NoLinearization,
                            ev_idx,
                            ConcurrentDiagnostic {
                                detail,
                                item: None,
                                observed: Some(observed_map),
                                reachable_size: Some(r_size),
                                reachable_sample: Some(r_sample),
                                start_belief_size: None,
                                start_belief_sample: None,
                                longest_partial_linearization: None,
                                not_placeable: None,
                            },
                            snap_images,
                            steps,
                        ));
                    }
                    belief = Some(next_b);
                }
            }
            HistEvent::Seg(ref seg_ref) => {
                let seg = seg_ref.clone();
                if let Some(err_op_idx) = seg
                    .iter()
                    .copied()
                    .find(|&i| hist.ops[i].outcome == OpOutcome::Error)
                {
                    let err_op = &hist.ops[err_op_idx];
                    let detail = format!(
                        "operation {} (`{}`) has outcome \"error\" (unexpected implementation failure)",
                        jrepr(&err_op.id),
                        err_op.label
                    );
                    let steps = model.budget_total - model.budget;
                    return Ok(make_fail(
                        hist,
                        ConcurrentStatus::RefinementViolated,
                        ConcurrentReasonCode::OutcomeError,
                        ev_idx,
                        ConcurrentDiagnostic {
                            detail,
                            item: None,
                            observed: None,
                            reachable_size: None,
                            reachable_sample: None,
                            start_belief_size: None,
                            start_belief_sample: None,
                            longest_partial_linearization: None,
                            not_placeable: None,
                        },
                        snap_images,
                        steps,
                    ));
                }
                for &oi in &seg {
                    let where_ctx =
                        format!("{} operation {}", hist.name, jrepr(&hist.ops[oi].id));
                    match project_op(
                        &mut hist.ops[oi],
                        &obs.tables,
                        obs.reject_unmapped,
                        &where_ctx,
                    ) {
                        Ok(()) => op_leaf_counts(&hist.ops[oi], &obs.tables, leaves),
                        Err(OpProjErr::Fatal(e)) => return Err(e),
                        Err(OpProjErr::Invalid(reason, detail, item)) => {
                            let steps = model.budget_total - model.budget;
                            return Ok(make_fail(
                                hist,
                                ConcurrentStatus::InvalidTrace,
                                reason,
                                ev_idx,
                                ConcurrentDiagnostic {
                                    detail,
                                    item,
                                    observed: None,
                                    reachable_size: None,
                                    reachable_sample: None,
                                    start_belief_size: None,
                                    start_belief_sample: None,
                                    longest_partial_linearization: None,
                                    not_placeable: None,
                                },
                                snap_images,
                                steps,
                            ));
                        }
                    }
                }
                let start = belief.clone().unwrap_or_default();
                let (end, parents, last_layer) = search_segment(model, hist, &seg, &start)?;
                if end.is_empty() {
                    let min_entry = last_layer.iter().min_by(|a, b| a.0.cmp(&b.0));
                    let (part_ids, stuck_ids) = if let Some((mask, states)) = min_entry {
                        let skey = states
                            .iter()
                            .min_by(|a, b| model.cmp_state(a, b))
                            .cloned()
                            .unwrap_or_default();
                        let (part_local, _) = backtrack(&parents, mask.clone(), skey);
                        let part_ids = part_local
                            .into_iter()
                            .map(|li| hist.ops[seg[li]].id.clone())
                            .collect();
                        let stuck_ids = (0..seg.len())
                            .filter(|&li| !mask.get(li))
                            .map(|li| hist.ops[seg[li]].id.clone())
                            .collect();
                        (part_ids, stuck_ids)
                    } else {
                        (Vec::new(), seg.iter().map(|&i| hist.ops[i].id.clone()).collect())
                    };
                    let steps = model.budget_total - model.budget;
                    let s_size = start.len();
                    let s_sample = sample_states(model, &start);
                    return Ok(make_fail(
                        hist,
                        ConcurrentStatus::NonLinearizable,
                        ConcurrentReasonCode::NoLinearization,
                        ev_idx,
                        ConcurrentDiagnostic {
                            detail: format!(
                                "no order of the {} operation(s) in this segment that respects real time is admissible for the spec (actions, outcomes and projected arguments/responses)",
                                seg.len()
                            ),
                            item: None,
                            observed: None,
                            reachable_size: None,
                            reachable_sample: None,
                            start_belief_size: Some(s_size),
                            start_belief_sample: Some(s_sample),
                            longest_partial_linearization: Some(part_ids),
                            not_placeable: Some(stuck_ids),
                        },
                        snap_images,
                        steps,
                    ));
                }
                seg_data.push((seg, parents));
                belief = Some(end);
            }
        }
    }

    let final_belief = belief.unwrap_or_default();
    let Some(mut key) = final_belief
        .iter()
        .min_by(|a, b| model.cmp_state(a, b))
        .cloned()
    else {
        return Err(ConcurrentError::Error(
            "trace refine --concurrent: empty final belief (internal error)".to_owned(),
        ));
    };
    let mut order = Vec::new();
    let mut states = Vec::new();
    for (seg, parents) in seg_data.into_iter().rev() {
        let (local, mut seg_states) = backtrack(&parents, BitMask::full(seg.len()), key);
        let mut global_local: Vec<usize> = local.into_iter().map(|li| seg[li]).collect();
        global_local.append(&mut order);
        order = global_local;
        let first = seg_states.remove(0);
        seg_states.append(&mut states);
        states = seg_states;
        key = first;
    }
    let mut all_states = Vec::with_capacity(states.len() + 1);
    all_states.push(key);
    all_states.append(&mut states);

    if let Some(problem) =
        replay_linearization(model, hist, hist.events.len(), &snap_images, &order, &all_states, check_init)?
    {
        return Err(ConcurrentError::Error(format!(
            "trace refine --concurrent: {}: the found linearization does not replay ({problem}); internal disagreement, no verdict",
            hist.name
        )));
    }
    let lin_briefs: Vec<OpBrief> = order.iter().map(|&i| hist.ops[i].brief()).collect();
    let lin_states: Vec<BTreeMap<String, PyVal>> =
        all_states.iter().map(|s| model.state_to_map(s)).collect();
    let steps = model.budget_total - model.budget;
    Ok(CheckedHistory {
        result: HistoryResult {
            trace: hist.name.clone(),
            operations: n_ops,
            snapshots: n_snaps,
            segments: n_segs,
            max_concurrency: width,
            status: ConcurrentStatus::Conforms,
            reason_code: None,
            linearized: true,
            linearization: Some(lin_briefs),
            linearization_states: Some(lin_states),
            replay: Some(REPLAY_NOTE.to_owned()),
            failed_event: None,
            failing_prefix_events: None,
            diagnostic: None,
            search_steps: steps,
            certificate: None,
        },
        snap_images,
    })
}

// ------------------------------------------------------------------ history_cnf & certification

struct HistoryEnv {
    width: usize,
}

impl HistoryEnv {
    fn var_id(&self, t: usize, atom_idx: usize) -> Result<i32, String> {
        checked_vid(t * self.width + atom_idx + 1)
    }
}

impl EmitterEnv for HistoryEnv {
    fn lit_id(
        &self,
        t: usize,
        positive: bool,
        is_next: bool,
        atom_idx: usize,
    ) -> Result<i32, String> {
        let vid = self.var_id(if is_next { t + 1 } else { t }, atom_idx)?;
        Ok(if positive { vid } else { -vid })
    }

    fn act_id(&self, _t: usize, _positive: bool, _act_idx: usize) -> Result<i32, String> {
        Err("trace refine --concurrent: action reference in a step formula (no verdict)".to_owned())
    }
}

fn value_lit(
    env: &HistoryEnv,
    spec: &Spec,
    t: usize,
    var_idx: usize,
    val_idx: u32,
) -> Result<i32, ConcurrentError> {
    let d = &spec.decls[var_idx];
    match d.kind {
        DeclKind::Bool => {
            let vid = env
                .var_id(t, d.atom_slots[0])
                .map_err(ConcurrentError::Error)?;
            Ok(if val_idx == 1 { vid } else { -vid })
        }
        DeclKind::Enum | DeclKind::Int => env
            .var_id(t, d.atom_slots[val_idx as usize])
            .map_err(ConcurrentError::Error),
    }
}

fn make_same_ast(spec: &Spec) -> BoolAst {
    let mut parts = Vec::new();
    for d in &spec.decls {
        match d.kind {
            DeclKind::Bool => {
                let s = d.atom_slots[0];
                parts.push(BoolAst::Imp(
                    Box::new(BoolAst::Lit {
                        positive: true,
                        is_next: false,
                        atom_idx: s,
                    }),
                    Box::new(BoolAst::Lit {
                        positive: true,
                        is_next: true,
                        atom_idx: s,
                    }),
                ));
                parts.push(BoolAst::Imp(
                    Box::new(BoolAst::Lit {
                        positive: false,
                        is_next: false,
                        atom_idx: s,
                    }),
                    Box::new(BoolAst::Lit {
                        positive: false,
                        is_next: true,
                        atom_idx: s,
                    }),
                ));
            }
            DeclKind::Enum | DeclKind::Int => {
                for &s in &d.atom_slots {
                    parts.push(BoolAst::Imp(
                        Box::new(BoolAst::Lit {
                            positive: true,
                            is_next: false,
                            atom_idx: s,
                        }),
                        Box::new(BoolAst::Lit {
                            positive: true,
                            is_next: true,
                            atom_idx: s,
                        }),
                    ));
                }
            }
        }
    }
    make_and(parts)
}

fn check_clause_cap(clauses: &[Vec<i32>], limit: usize) -> Result<(), ConcurrentError> {
    if clauses.len() > limit {
        return Err(ConcurrentError::Error(format!(
            "trace refine --concurrent: certificate CNF exceeds {limit} clauses; no certificate"
        )));
    }
    Ok(())
}

fn history_cnf(
    spec: &Spec,
    hist: &History,
    n_events: usize,
    snap_images: &HashMap<usize, Vec<(usize, u32)>>,
    check_init: bool,
    clause_limit: usize,
) -> Result<(CompiledCnf, HashMap<(usize, usize), i32>), ConcurrentError> {
    let width = spec.num_atoms;
    let n_ops: usize = hist.events[..n_events]
        .iter()
        .map(|ev| match ev {
            HistEvent::Seg(seg) => seg.len(),
            HistEvent::Snap(_) => 0,
        })
        .sum();
    let env = HistoryEnv { width };
    let next_id = checked_vid(
        (n_ops + 1)
            .checked_mul(width)
            .and_then(|v| v.checked_add(1))
            .ok_or_else(|| {
                ConcurrentError::Error(
                    "trace refine --concurrent: CNF variable count overflow".to_owned(),
                )
            })?,
    )
    .map_err(ConcurrentError::Error)?;
    let mut emitter = CnfEmitter::new(next_id, &env);

    for t in 0..=n_ops {
        for d in &spec.decls {
            if d.kind == DeclKind::Bool {
                continue;
            }
            let mut ids = Vec::with_capacity(d.atom_slots.len());
            for &a in &d.atom_slots {
                ids.push(env.var_id(t, a).map_err(ConcurrentError::Error)?);
            }
            emitter.clauses.push(ids.clone());
            check_clause_cap(&emitter.clauses, clause_limit)?;
            for i in 0..ids.len() {
                for j in (i + 1)..ids.len() {
                    emitter.clauses.push(vec![-ids[i], -ids[j]]);
                }
                check_clause_cap(&emitter.clauses, clause_limit)?;
            }
        }
        for r in &spec.rules {
            emitter
                .emit_implies(&[], &to_nnf(r, false), t)
                .map_err(ConcurrentError::Error)?;
            check_clause_cap(&emitter.clauses, clause_limit)?;
        }
        check_clause_cap(&emitter.clauses, clause_limit)?;
    }
    if check_init {
        for e in &spec.inits {
            emitter
                .emit_implies(&[], &to_nnf(e, false), 0)
                .map_err(ConcurrentError::Error)?;
            check_clause_cap(&emitter.clauses, clause_limit)?;
        }
    }

    let same = make_same_ast(spec);
    let mut xvar: HashMap<(usize, usize), i32> = HashMap::new();
    let mut offset = 0usize;

    for ev in &hist.events[..n_events] {
        match ev {
            HistEvent::Snap(si) => {
                if let Some(img) = snap_images.get(si) {
                    for &(var_idx, val_idx) in img {
                        let lit = value_lit(&env, spec, offset, var_idx, val_idx)?;
                        emitter.clauses.push(vec![lit]);
                        check_clause_cap(&emitter.clauses, clause_limit)?;
                    }
                }
            }
            HistEvent::Seg(seg) => {
                let k = seg.len();
                let mut npred = vec![0usize; k];
                let mut nsucc = vec![0usize; k];
                for a in 0..k {
                    for b in 0..k {
                        if hist.ops[seg[b]].end < hist.ops[seg[a]].start {
                            npred[a] += 1;
                        }
                        if hist.ops[seg[a]].end < hist.ops[seg[b]].start {
                            nsucc[a] += 1;
                        }
                    }
                }
                let ranges: Vec<(usize, usize)> = (0..k)
                    .map(|a| (offset + 1 + npred[a], offset + k - nsucc[a]))
                    .collect();
                for a in 0..k {
                    let (lo, hi) = ranges[a];
                    for p in lo..=hi {
                        xvar.insert((seg[a], p), emitter.fresh());
                    }
                }
                // Each operation gets exactly one position.
                for a in 0..k {
                    let (lo, hi) = ranges[a];
                    let ids: Vec<i32> = (lo..=hi).map(|p| xvar[&(seg[a], p)]).collect();
                    emitter.clauses.push(ids.clone());
                    check_clause_cap(&emitter.clauses, clause_limit)?;
                    for i in 0..ids.len() {
                        for j in (i + 1)..ids.len() {
                            emitter.clauses.push(vec![-ids[i], -ids[j]]);
                        }
                        check_clause_cap(&emitter.clauses, clause_limit)?;
                    }
                }
                // Each position gets exactly one operation.
                for p in (offset + 1)..=(offset + k) {
                    let ids: Vec<i32> = (0..k)
                        .filter(|&a| p >= ranges[a].0 && p <= ranges[a].1)
                        .map(|a| xvar[&(seg[a], p)])
                        .collect();
                    emitter.clauses.push(ids.clone());
                    check_clause_cap(&emitter.clauses, clause_limit)?;
                    for i in 0..ids.len() {
                        for j in (i + 1)..ids.len() {
                            emitter.clauses.push(vec![-ids[i], -ids[j]]);
                        }
                        check_clause_cap(&emitter.clauses, clause_limit)?;
                    }
                }
                // Real-time order: b ended before a started => pos(b) < pos(a).
                for a in 0..k {
                    for b in 0..k {
                        if hist.ops[seg[b]].end < hist.ops[seg[a]].start {
                            for p in ranges[a].0..=ranges[a].1 {
                                for q in ranges[b].0..=ranges[b].1 {
                                    if q >= p {
                                        emitter
                                            .clauses
                                            .push(vec![-xvar[&(seg[a], p)], -xvar[&(seg[b], q)]]);
                                    }
                                }
                            }
                        }
                    }
                }
                check_clause_cap(&emitter.clauses, clause_limit)?;

                for a in 0..k {
                    let op = &hist.ops[seg[a]];
                    let act = &spec.actions[op.act_idx];
                    for p in ranges[a].0..=ranges[a].1 {
                        let x = xvar[&(seg[a], p)];
                        if op.outcome == OpOutcome::Rejected {
                            let step = make_and(vec![
                                BoolAst::Not(Box::new(act.guard.clone())),
                                same.clone(),
                            ]);
                            emitter
                                .emit_implies(&[-x], &to_nnf(&step, false), p - 1)
                                .map_err(ConcurrentError::Error)?;
                            for &(var_idx, val_idx) in &op.rej {
                                let lit = value_lit(&env, spec, p - 1, var_idx, val_idx)?;
                                emitter.clauses.push(vec![-x, lit]);
                            }
                        } else {
                            let mut parts = Vec::with_capacity(2 + spec.transitions.len());
                            parts.push(act.guard.clone());
                            parts.push(act.effect.clone());
                            parts.extend(spec.transitions.iter().cloned());
                            let step = make_and(parts);
                            emitter
                                .emit_implies(&[-x], &to_nnf(&step, false), p - 1)
                                .map_err(ConcurrentError::Error)?;
                            for &(var_idx, val_idx) in &op.pre {
                                let lit = value_lit(&env, spec, p - 1, var_idx, val_idx)?;
                                emitter.clauses.push(vec![-x, lit]);
                            }
                            for &(var_idx, val_idx) in &op.post {
                                let lit = value_lit(&env, spec, p, var_idx, val_idx)?;
                                emitter.clauses.push(vec![-x, lit]);
                            }
                        }
                        check_clause_cap(&emitter.clauses, clause_limit)?;
                    }
                    check_clause_cap(&emitter.clauses, clause_limit)?;
                }
                offset += k;
            }
        }
    }

    check_clause_cap(&emitter.clauses, clause_limit)?;
    let num_vars = (emitter.next_id - 1) as usize;
    let compiled = CompiledCnf {
        steps: n_ops,
        num_atoms: width,
        num_vars,
        clauses: emitter.clauses,
        loop_vars: Vec::new(),
    };
    Ok((compiled, xvar))
}

fn model_satisfies_cnf(cnf: &CompiledCnf, assign: &[bool]) -> bool {
    if assign.len() < cnf.num_vars {
        return false;
    }
    cnf.clauses.iter().all(|cl| {
        cl.iter().any(|&lit| {
            let v = lit.unsigned_abs() as usize;
            v >= 1 && v <= assign.len() && assign[v - 1] == (lit > 0)
        })
    })
}

fn decode_state_0based(spec: &Spec, assign: &[bool], t: usize) -> Result<AState, ConcurrentError> {
    let base = t * spec.num_atoms;
    let mut out = Vec::with_capacity(spec.decls.len());
    for d in &spec.decls {
        match d.kind {
            DeclKind::Bool => {
                let idx = base + d.atom_slots[0];
                let &val = assign.get(idx).ok_or_else(|| {
                    ConcurrentError::Error(
                        "trace refine --concurrent: certificate cross-check model is too short"
                            .to_owned(),
                    )
                })?;
                out.push(u32::from(val));
            }
            DeclKind::Enum | DeclKind::Int => {
                let mut found: Option<u32> = None;
                for (vi, &slot) in d.atom_slots.iter().enumerate() {
                    let idx = base + slot;
                    let &val = assign.get(idx).ok_or_else(|| {
                        ConcurrentError::Error(
                            "trace refine --concurrent: certificate cross-check model is too short"
                                .to_owned(),
                        )
                    })?;
                    if val {
                        if found.is_some() {
                            return Err(ConcurrentError::Error(format!(
                                "trace refine --concurrent: certificate cross-check model sets two values for {}",
                                d.name
                            )));
                        }
                        found = Some(vi as u32);
                    }
                }
                let val_idx = found.ok_or_else(|| {
                    ConcurrentError::Error(format!(
                        "trace refine --concurrent: certificate cross-check model sets no value for {}",
                        d.name
                    ))
                })?;
                out.push(val_idx);
            }
        }
    }
    Ok(out)
}

// ------------------------------------------------------------------ Driver

fn run_engine(
    req: &ConcurrentRequest,
    loader: &dyn ConcurrentSpecLoader,
    certifier: &dyn ConcurrentKernelCertifier,
    sink: &dyn ConcurrentReportSink,
) -> Result<ConcurrentReport, ConcurrentError> {
    // [Q2] Check output paths BEFORE calling load_spec or certifier.
    let mut inputs: Vec<&str> = Vec::with_capacity(2 + req.histories.len());
    inputs.push(&req.spec_arg);
    inputs.push(&req.obs_arg);
    for h in &req.histories {
        inputs.push(&h.name);
    }
    sink.check_output_path(
        req.json_out.as_deref(),
        req.certificate_dir.as_deref(),
        &inputs,
    )?;

    if req.histories.is_empty() {
        return Err(ConcurrentError::Error(
            "trace refine needs at least one trace".to_owned(),
        ));
    }
    if is_stdin_target(&req.spec_arg) {
        return Err(ConcurrentError::Error(
            "trace refine: SPEC cannot be read from stdin".to_owned(),
        ));
    }
    if is_stdin_target(&req.obs_arg) {
        return Err(ConcurrentError::Error(
            "trace refine: OBS cannot be read from stdin".to_owned(),
        ));
    }
    if req
        .histories
        .iter()
        .filter(|h| is_stdin_target(&h.name))
        .count()
        > 1
    {
        return Err(ConcurrentError::Error(
            "trace refine: at most one TRACE can be read from stdin".to_owned(),
        ));
    }

    let loaded: LoadedConcurrentSpec = loader.load_spec(
        &req.spec_text,
        req.base_dir.as_deref(),
        req.source_name.as_deref(),
    )?;
    if !loaded.spec.maps.is_empty() {
        return Err(ConcurrentError::Error(
            "trace refine --concurrent: specs declaring `map` / `set` are not supported (no verdict)"
                .to_owned(),
        ));
    }
    if loaded.action_frames.len() != loaded.spec.actions.len() {
        return Err(ConcurrentError::Error(format!(
            "trace refine --concurrent: action_frames length ({}) does not match spec.actions length ({}) (no verdict)",
            loaded.action_frames.len(),
            loaded.spec.actions.len()
        )));
    }
    assert_no_action_refs(&loaded.spec)?;
    if loaded.spec.actions.is_empty() {
        return Err(ConcurrentError::Error(
            "trace refine --concurrent: the spec declares no actions (operations name actions)"
                .to_owned(),
        ));
    }

    let obs = load_concurrent_obs(&req.obs_text, &req.obs_arg, &loaded.names)?;
    let mut findings = obs.audit.clone();
    if req.strict_obs {
        let bad: Vec<String> = findings
            .iter()
            .filter(|f| f.severity == AuditSeverity::Warning)
            .map(|f| format!("{}: {}", f.code, f.detail))
            .collect();
        if !bad.is_empty() {
            return Err(ConcurrentError::Obs(format!(
                "{}: rejected by --strict-obs: {}",
                req.obs_arg,
                bad.join("; ")
            )));
        }
    }

    let mut hists = Vec::with_capacity(req.histories.len());
    for h in &req.histories {
        let recs = parse_history(&h.text, &h.name, req.jsonl)?;
        hists.push(build_history(recs, &h.name, &loaded.names)?);
    }

    let mut leaves = LeafCounts::default();
    let mut results = Vec::with_capacity(hists.len());
    let mut snap_images_all = Vec::with_capacity(hists.len());
    for hist in &mut hists {
        let mut model = Model::new(
            &loaded.spec,
            &loaded.names,
            loaded.domain_expr_count,
            &loaded.action_frames,
            req.work_budget,
        );
        let checked = check_history(&mut model, &obs, hist, req.check_init, &mut leaves)?;
        results.push(checked.result);
        snap_images_all.push(checked.snap_images);
    }

    let n_static = findings.len();
    if leaves.ignored > leaves.read {
        findings.push(ObsAuditFinding {
            code: "EXCESSIVE_IGNORE".to_owned(),
            severity: AuditSeverity::Warning,
            detail: format!(
                "{} JSON leaf values were covered only by `ignore`, more than the {} read by a mapping",
                leaves.ignored, leaves.read
            ),
        });
    }
    if req.strict_obs {
        let bad: Vec<String> = findings[n_static..]
            .iter()
            .filter(|f| f.severity == AuditSeverity::Warning)
            .map(|f| format!("{}: {}", f.code, f.detail))
            .collect();
        if !bad.is_empty() {
            return Err(ConcurrentError::Error(format!(
                "{}: rejected by --strict-obs: {}",
                req.obs_arg,
                bad.join("; ")
            )));
        }
    }

    // [Q7] Deferred all-or-nothing batch certificate publication & path honesty.
    let mut any_rejected = false;
    let mut pending: Vec<(usize, PendingCertificate)> = Vec::new();
    if let Some(out_dir) = &req.certificate_dir {
        for (i, res) in results.iter_mut().enumerate() {
            if res.status == ConcurrentStatus::Conforms
                || res.status == ConcurrentStatus::InvalidTrace
            {
                continue;
            }
            let reason = res.reason_code;
            let certifiable = matches!(
                res.status,
                ConcurrentStatus::RefinementViolated | ConcurrentStatus::NonLinearizable
            ) && reason.is_some_and(ConcurrentReasonCode::is_certifiable);
            if !certifiable {
                let what = reason.map_or_else(|| res.status.as_str(), ConcurrentReasonCode::as_str);
                res.certificate = Some(ConcurrentCertInfo {
                    status: CertificateStatus::NotApplicable,
                    detail: Some(format!("no linearizability certificate for {what}")),
                    claim: None,
                    cnf: None,
                    drat: None,
                    prefix_events: None,
                    num_vars: None,
                    num_clauses: None,
                    cross_check: None,
                    trusted: None,
                });
                continue;
            }
            let n_events = res.failing_prefix_events.unwrap_or(0);
            let hist = &hists[i];
            let snap_images = &snap_images_all[i];
            let cross_check = if n_events >= 2 {
                let (shorter, xvar) = history_cnf(
                    &loaded.spec,
                    hist,
                    n_events - 1,
                    snap_images,
                    req.check_init,
                    req.cert_clause_limit,
                )?;
                let assign = match certifier.check_sat(&shorter)? {
                    ConcurrentSatResult::Unsat => {
                        return Err(ConcurrentError::Error(
                            "trace refine --concurrent: the linearizable prefix encodes as UNSAT (encoder/checker disagreement; no certificate)".to_owned(),
                        ));
                    }
                    ConcurrentSatResult::Sat(a) => a,
                };
                if !model_satisfies_cnf(&shorter, &assign) {
                    return Err(ConcurrentError::Error(
                        "trace refine --concurrent: certificate cross-check model violates the prefix CNF (no certificate)".to_owned(),
                    ));
                }
                let mut states = Vec::with_capacity(shorter.steps + 1);
                for t in 0..=shorter.steps {
                    states.push(decode_state_0based(&loaded.spec, &assign, t)?);
                }
                let mut order: Vec<Option<usize>> = vec![None; shorter.steps];
                for (&(op_i, p), &v) in &xvar {
                    let var_idx = (v.unsigned_abs() as usize).saturating_sub(1);
                    if assign.get(var_idx).copied().unwrap_or(false) {
                        if order[p - 1].is_some() {
                            return Err(ConcurrentError::Error(
                                "trace refine --concurrent: certificate cross-check model places two operations at one position".to_owned(),
                            ));
                        }
                        order[p - 1] = Some(op_i);
                    }
                }
                let mut concrete_order = Vec::with_capacity(shorter.steps);
                for slot in order {
                    let Some(op_i) = slot else {
                        return Err(ConcurrentError::Error(
                            "trace refine --concurrent: certificate cross-check model leaves a position empty".to_owned(),
                        ));
                    };
                    concrete_order.push(op_i);
                }
                let check_model = Model::new(
                    &loaded.spec,
                    &loaded.names,
                    loaded.domain_expr_count,
                    &loaded.action_frames,
                    req.work_budget,
                );
                if let Some(problem) = replay_linearization(
                    &check_model,
                    hist,
                    n_events - 1,
                    snap_images,
                    &concrete_order,
                    &states,
                    req.check_init,
                )? {
                    return Err(ConcurrentError::Error(format!(
                        "trace refine --concurrent: certificate cross-check replay failed ({problem}); no certificate"
                    )));
                }
                format!(
                    "the prefix of {} event(s) is satisfiable and its model replays as a linearization",
                    n_events - 1
                )
            } else {
                "none (the failing event is the first snapshot)".to_owned()
            };
            let (compiled, _) = history_cnf(
                &loaded.spec,
                hist,
                n_events,
                snap_images,
                req.check_init,
                req.cert_clause_limit,
            )?;
            let num_vars = compiled.num_vars;
            let num_clauses = compiled.clauses.len();
            match certifier.certify_unsat(&compiled)? {
                ConcurrentCertResult::Accepted {
                    cnf_bytes,
                    drat_bytes,
                } => {
                    pending.push((
                        i,
                        PendingCertificate {
                            out_dir: out_dir.clone(),
                            stem: format!("trace{i}"),
                            cnf_bytes,
                            drat_bytes,
                        },
                    ));
                    res.certificate = Some(ConcurrentCertInfo {
                        status: CertificateStatus::KernelAccepted,
                        detail: None,
                        claim: Some(format!(
                            "no linearization of the first {n_events} event(s) of the history exists (UNSAT of the history encoding; DRAT proof accepted by xiryu-kernel)"
                        )),
                        cnf: None,
                        drat: None,
                        prefix_events: Some(n_events),
                        num_vars: Some(num_vars),
                        num_clauses: Some(num_clauses),
                        cross_check: Some(cross_check),
                        trusted: Some(TRUSTED_TEXT.to_owned()),
                    });
                }
                ConcurrentCertResult::Rejected { detail } => {
                    any_rejected = true;
                    res.certificate = Some(ConcurrentCertInfo {
                        status: CertificateStatus::KernelRejected,
                        detail: Some(detail),
                        claim: None,
                        cnf: None,
                        drat: None,
                        prefix_events: Some(n_events),
                        num_vars: Some(num_vars),
                        num_clauses: Some(num_clauses),
                        cross_check: Some(cross_check),
                        trusted: Some(TRUSTED_TEXT.to_owned()),
                    });
                }
            }
        }

        if any_rejected {
            for (i, _) in pending {
                if let Some(cert) = results[i].certificate.as_mut() {
                    cert.detail = Some(
                        "certificate publication withheld because another history's proof was rejected by xiryu-kernel"
                            .to_owned(),
                    );
                    cert.cnf = None;
                    cert.drat = None;
                }
            }
        } else if !pending.is_empty() {
            let batch: Vec<PendingCertificate> = pending.iter().map(|(_, c)| c.clone()).collect();
            let written = sink.write_certificates(&batch)?;
            if written.len() != pending.len() {
                return Err(ConcurrentError::Error(
                    "trace refine --concurrent: certificate sink returned mismatched path count"
                        .to_owned(),
                ));
            }
            for ((i, _), (cnf_path, drat_path)) in pending.into_iter().zip(written) {
                if let Some(cert) = results[i].certificate.as_mut() {
                    cert.cnf = Some(cnf_path.to_string_lossy().into_owned());
                    cert.drat = Some(drat_path.to_string_lossy().into_owned());
                }
            }
        }
    }

    // Coverage over CONFORMS histories only.
    let action_names = &loaded.names.actions;
    let mut covered: HashSet<usize> = HashSet::new();
    let mut rejected_acts: HashSet<usize> = HashSet::new();
    let mut pairs: BTreeSet<(String, String)> = BTreeSet::new();
    let mut applied_ops = 0usize;
    let mut rejected_ops = 0usize;
    let mut max_depth = 0usize;
    for (res, hist) in results.iter().zip(&hists) {
        if res.status != ConcurrentStatus::Conforms {
            continue;
        }
        let mut depth = 0usize;
        for o in &hist.ops {
            match o.outcome {
                OpOutcome::Applied => {
                    covered.insert(o.act_idx);
                    applied_ops += 1;
                    depth += 1;
                }
                OpOutcome::Rejected => {
                    rejected_acts.insert(o.act_idx);
                    rejected_ops += 1;
                }
                OpOutcome::Error => {}
            }
        }
        max_depth = max_depth.max(depth);
        for a in 0..hist.ops.len() {
            for b in (a + 1)..hist.ops.len() {
                let oa = &hist.ops[a];
                let ob = &hist.ops[b];
                if !(oa.end < ob.start || ob.end < oa.start) {
                    let na = action_names[oa.act_idx].clone();
                    let nb = action_names[ob.act_idx].clone();
                    if na <= nb {
                        pairs.insert((na, nb));
                    } else {
                        pairs.insert((nb, na));
                    }
                }
            }
        }
    }
    let actions_covered: Vec<String> = (0..action_names.len())
        .filter(|i| covered.contains(i))
        .map(|i| action_names[i].clone())
        .collect();
    let actions_uncovered: Vec<String> = (0..action_names.len())
        .filter(|i| !covered.contains(i))
        .map(|i| action_names[i].clone())
        .collect();
    let actions_rejected: Vec<String> = (0..action_names.len())
        .filter(|i| rejected_acts.contains(i))
        .map(|i| action_names[i].clone())
        .collect();
    let overlapping_action_pairs: Vec<String> =
        pairs.into_iter().map(|(a, b)| format!("{a} || {b}")).collect();

    let mut warnings: Vec<String> = findings
        .iter()
        .filter(|f| f.severity == AuditSeverity::Warning)
        .map(|f| format!("{}: {}", f.code, f.detail))
        .collect();
    let spec_mode = loaded.spec.mode.as_str();
    let mut depth_note = None;
    if !req.check_init {
        depth_note = Some(
            "--no-check-init: histories may start in a non-initial state, so the depth says nothing about the bmc bound"
                .to_owned(),
        );
        warnings.push(
            "UNCHECKED_START: --no-check-init; the histories are not established as runs from `init`, so the spec's verified properties (and its bmc bound) do not transfer to them"
                .to_owned(),
        );
    } else if loaded.spec.mode == Mode::Bmc && max_depth > loaded.spec.steps {
        warnings.push(format!(
            "BMC_BOUND_EXCEEDED: a history applies up to {max_depth} operations, more than the spec's `steps {}`; a bmc VERIFIED result does not cover the states after step {}",
            loaded.spec.steps, loaded.spec.steps
        ));
    }

    let status = if results
        .iter()
        .any(|r| r.status == ConcurrentStatus::InvalidTrace)
    {
        ConcurrentStatus::InvalidTrace
    } else if any_rejected {
        ConcurrentStatus::Rejected
    } else if results
        .iter()
        .any(|r| r.status == ConcurrentStatus::RefinementViolated)
    {
        ConcurrentStatus::RefinementViolated
    } else if results
        .iter()
        .any(|r| r.status == ConcurrentStatus::NonLinearizable)
    {
        ConcurrentStatus::NonLinearizable
    } else if req.require_action_coverage && !actions_uncovered.is_empty() {
        ConcurrentStatus::CoverageInsufficient
    } else {
        ConcurrentStatus::Conforms
    };
    let exit_code = status.exit_code();
    let linearizability = matches!(
        status,
        ConcurrentStatus::Conforms | ConcurrentStatus::CoverageInsufficient
    )
    .then(|| "linearized".to_owned());

    let var_order: Vec<String> = obs
        .obs
        .order()
        .into_iter()
        .map(|i| loaded.names.vars[i].clone())
        .collect();
    let hidden: Vec<String> = obs
        .obs
        .hidden
        .iter()
        .map(|&i| loaded.names.vars[i].clone())
        .collect();
    let n_ops: usize = results.iter().map(|r| r.operations).sum();
    let n_hist = results.len();
    let suffix = if n_hist == 1 { "y" } else { "ies" };

    Ok(ConcurrentReport {
        schema: SCHEMA_VERSION.to_owned(),
        mode: "concurrent".to_owned(),
        status,
        exit_code,
        linearizability,
        assurance: ASSURANCE_TEXT.to_owned(),
        check_init: req.check_init,
        hidden,
        require_action_coverage: req.require_action_coverage,
        limits: ConcurrentLimits {
            max_concurrency: MAX_CONCURRENCY,
            work_budget: req.work_budget,
            max_successor_assignments: MAX_SUCCESSOR_ENUM,
        },
        assurance_warnings: warnings,
        premises: ConcurrentPremises {
            spec_mode: spec_mode.to_owned(),
            spec_steps: loaded.spec.steps,
            spec_properties: SPEC_PROPERTIES_TEXT.to_owned(),
            max_abstract_depth_upper_bound: max_depth,
            properties_checked_on_traces: false,
            depth_note,
        },
        obs_audit: ObsAudit {
            findings,
            leaf_values: leaves,
            strict: req.strict_obs,
        },
        coverage: ConcurrentCoverage {
            actions_total: action_names.len(),
            actions_covered,
            actions_uncovered,
            applied_operations: applied_ops,
            rejected_operations: rejected_ops,
            actions_rejected,
            overlapping_action_pairs,
            counted_over: COUNTED_OVER_TEXT.to_owned(),
        },
        traces: results,
        scope: format!(
            "{n_hist} observed concurrent histor{suffix} ({n_ops} operations) through the obs.toml projection, not a proof about other runs or interleavings"
        ),
        unmodeled: UNMODELED_TEXT.to_owned(),
        var_order,
    })
}

// ------------------------------------------------------------------ Text & JSON rendering

fn render_text_report(report: &ConcurrentReport) -> String {
    let n_hist = report.traces.len();
    let suffix = if n_hist == 1 { "y" } else { "ies" };
    let hidden_text = if report.hidden.is_empty() {
        "-".to_owned()
    } else {
        report.hidden.join(",")
    };
    let mut lines = vec![
        format!(
            "[trace] Result: {}{}",
            report.status.as_str(),
            if report.status == ConcurrentStatus::Conforms {
                " (linearized)"
            } else {
                ""
            }
        ),
        format!(
            "[trace] Detail: concurrent trace refinement (linearizability; {n_hist} histor{suffix}; dynamic conformance, not a proof), check_init={}, hidden={hidden_text}",
            if report.check_init { "true" } else { "false" }
        ),
    ];
    let cov = &report.coverage;
    let mut cov_line = format!(
        "[trace] Action coverage: {}/{}",
        cov.actions_covered.len(),
        cov.actions_total
    );
    if !cov.actions_uncovered.is_empty() {
        let _ = write!(cov_line, " (uncovered: {})", cov.actions_uncovered.join(", "));
    }
    let _ = write!(
        cov_line,
        ", applied={}, rejected={}",
        cov.applied_operations, cov.rejected_operations
    );
    lines.push(cov_line);
    let pairs_text = if cov.overlapping_action_pairs.is_empty() {
        "none".to_owned()
    } else {
        cov.overlapping_action_pairs.join(", ")
    };
    lines.push(format!("[trace] Overlapping action pairs: {pairs_text}"));
    let prem = &report.premises;
    lines.push(format!(
        "[trace] Premise: {} (mode {}, steps {}; linearizable histories apply <= {} operations)",
        prem.spec_properties, prem.spec_mode, prem.spec_steps, prem.max_abstract_depth_upper_bound
    ));
    for w in &report.assurance_warnings {
        lines.push(format!("[trace] Assurance warning: {}", jprintable(w)));
    }
    for r in &report.traces {
        let nm = jprintable(&r.trace);
        let shape = format!(
            "{} operations, {} snapshots, max concurrency {}",
            r.operations, r.snapshots, r.max_concurrency
        );
        if r.status == ConcurrentStatus::Conforms {
            let order = r
                .linearization
                .as_ref()
                .map(|ops| {
                    ops.iter()
                        .map(|o| jprintable(&o.id))
                        .collect::<Vec<_>>()
                        .join(" < ")
                })
                .filter(|s| !s.is_empty())
                .unwrap_or_else(|| "-".to_owned());
            lines.push(format!("[trace] {nm}: CONFORMS (linearized; {shape}): {order}"));
            continue;
        }
        let at = match &r.failed_event {
            Some(FailedEvent::Snapshot { seq, .. }) => format!("snapshot seq {seq}"),
            Some(FailedEvent::Segment {
                first_seq,
                last_seq,
                ..
            }) => format!("segment seq {first_seq}..{last_seq}"),
            None => "unknown".to_owned(),
        };
        let reason = r.reason_code.map_or("UNKNOWN", ConcurrentReasonCode::as_str);
        let detail = r
            .diagnostic
            .as_ref()
            .map_or("", |d| d.detail.as_str());
        lines.push(format!(
            "[trace] {nm}: {} ({reason}) at {at}: {}",
            r.status.as_str(),
            jprintable(detail)
        ));
        if let Some(diag) = &r.diagnostic {
            if let Some(part) = &diag.longest_partial_linearization {
                let prefix = if part.is_empty() {
                    "-".to_owned()
                } else {
                    part.iter()
                        .map(|x| jprintable(x))
                        .collect::<Vec<_>>()
                        .join(" < ")
                };
                let stuck = diag
                    .not_placeable
                    .as_ref()
                    .map(|xs| xs.iter().map(|x| jprintable(x)).collect::<Vec<_>>().join(", "))
                    .unwrap_or_default();
                lines.push(format!(
                    "[trace]   longest admissible prefix: {prefix}; not placeable after it: {stuck}"
                ));
            }
            if let Some(obs_map) = &diag.observed {
                let mut obs_s = String::new();
                write_py_sorted_json_inline(obs_map, &mut obs_s);
                lines.push(format!("[trace]   observed abstract: {obs_s}"));
            }
        }
        if let Some(cert) = &r.certificate {
            match (&cert.status, &cert.cnf, &cert.drat) {
                (CertificateStatus::KernelAccepted, Some(cnf), Some(drat)) => {
                    let n = cert.prefix_events.unwrap_or(0);
                    lines.push(format!(
                        "[trace]   certificate: KERNEL_ACCEPTED {} {} (prefix of {n} events)",
                        jprintable(cnf),
                        jprintable(drat)
                    ));
                }
                _ => {
                    let d = cert.detail.as_deref().unwrap_or("");
                    lines.push(format!(
                        "[trace]   certificate: {} ({d})",
                        cert.status.as_str()
                    ));
                }
            }
        }
    }
    let mut out = lines.join("\n");
    out.push('\n');
    out
}

fn write_py_sorted_json_inline(map: &BTreeMap<String, PyVal>, out: &mut String) {
    out.push('{');
    for (i, (k, v)) in map.iter().enumerate() {
        if i > 0 {
            out.push_str(", ");
        }
        write_json_str(k, out);
        out.push_str(": ");
        pyval_to_jval(v).write(out, None);
    }
    out.push('}');
}

enum JVal {
    Null,
    Bool(bool),
    U64(u64),
    RawNum(String),
    Str(String),
    Arr(Vec<JVal>),
    Obj(Vec<(&'static str, JVal)>),
    Map(Vec<(String, JVal)>),
}

impl JVal {
    fn str_list(xs: &[String]) -> Self {
        Self::Arr(xs.iter().cloned().map(Self::Str).collect())
    }

    fn write(&self, out: &mut String, indent: Option<usize>) {
        let nl = |o: &mut String, lvl: usize| {
            o.push('\n');
            for _ in 0..lvl {
                o.push_str("  ");
            }
        };
        match self {
            Self::Null => out.push_str("null"),
            Self::Bool(b) => out.push_str(if *b { "true" } else { "false" }),
            Self::U64(n) => {
                let _ = write!(out, "{n}");
            }
            Self::RawNum(s) => out.push_str(s),
            Self::Str(s) => write_json_str(s, out),
            Self::Arr(xs) if xs.is_empty() => out.push_str("[]"),
            Self::Arr(xs) => {
                out.push('[');
                for (i, x) in xs.iter().enumerate() {
                    if i > 0 {
                        out.push(',');
                    }
                    if let Some(l) = indent {
                        nl(out, l + 1);
                    }
                    x.write(out, indent.map(|l| l + 1));
                }
                if let Some(l) = indent {
                    nl(out, l);
                }
                out.push(']');
            }
            Self::Obj(ps) if ps.is_empty() => out.push_str("{}"),
            Self::Obj(ps) => {
                out.push('{');
                for (i, (k, v)) in ps.iter().enumerate() {
                    if i > 0 {
                        out.push(',');
                    }
                    if let Some(l) = indent {
                        nl(out, l + 1);
                    }
                    write_json_str(k, out);
                    out.push_str(if indent.is_some() { ": " } else { ":" });
                    v.write(out, indent.map(|l| l + 1));
                }
                if let Some(l) = indent {
                    nl(out, l);
                }
                out.push('}');
            }
            Self::Map(ps) if ps.is_empty() => out.push_str("{}"),
            Self::Map(ps) => {
                out.push('{');
                for (i, (k, v)) in ps.iter().enumerate() {
                    if i > 0 {
                        out.push(',');
                    }
                    if let Some(l) = indent {
                        nl(out, l + 1);
                    }
                    write_json_str(k, out);
                    out.push_str(if indent.is_some() { ": " } else { ":" });
                    v.write(out, indent.map(|l| l + 1));
                }
                if let Some(l) = indent {
                    nl(out, l);
                }
                out.push('}');
            }
        }
    }
}

fn pyval_to_jval(v: &PyVal) -> JVal {
    match v {
        PyVal::Null => JVal::Null,
        PyVal::Bool(b) => JVal::Bool(*b),
        PyVal::Int(n) => JVal::RawNum(int_str(n)),
        PyVal::Float(s) => JVal::RawNum(s.clone()),
        PyVal::Str(s) => JVal::Str(s.clone()),
        PyVal::List(xs) => JVal::Arr(xs.iter().map(pyval_to_jval).collect()),
        PyVal::Dict(ps) => JVal::Map(
            ps.iter()
                .map(|(k, val)| (k.clone(), pyval_to_jval(val)))
                .collect(),
        ),
    }
}

fn state_ordered_to_jval(m: &BTreeMap<String, PyVal>, var_order: &[String]) -> JVal {
    let mut entries = Vec::with_capacity(m.len());
    let mut seen: HashSet<&str> = HashSet::new();
    for k in var_order {
        if let Some(v) = m.get(k) {
            entries.push((k.clone(), pyval_to_jval(v)));
            seen.insert(k.as_str());
        }
    }
    for (k, v) in m {
        if !seen.contains(k.as_str()) {
            entries.push((k.clone(), pyval_to_jval(v)));
        }
    }
    JVal::Map(entries)
}

fn op_brief_to_jval(o: &OpBrief) -> JVal {
    JVal::Obj(vec![
        ("id", JVal::Str(o.id.clone())),
        ("action", JVal::Str(o.action.clone())),
        ("outcome", JVal::Str(o.outcome.as_str().to_owned())),
        ("start_seq", JVal::RawNum(o.start_seq.as_str().to_owned())),
        ("end_seq", JVal::RawNum(o.end_seq.as_str().to_owned())),
    ])
}

fn cert_to_jval(c: &ConcurrentCertInfo) -> JVal {
    let mut fields = vec![("status", JVal::Str(c.status.as_str().to_owned()))];
    if let Some(d) = &c.detail {
        fields.push(("detail", JVal::Str(d.clone())));
    }
    if let Some(cl) = &c.claim {
        fields.push(("claim", JVal::Str(cl.clone())));
    }
    if let Some(p) = &c.cnf {
        fields.push(("cnf", JVal::Str(p.clone())));
    }
    if let Some(p) = &c.drat {
        fields.push(("drat", JVal::Str(p.clone())));
    }
    if let Some(n) = c.prefix_events {
        fields.push(("prefix_events", JVal::U64(n as u64)));
    }
    if let Some(n) = c.num_vars {
        fields.push(("num_vars", JVal::U64(n as u64)));
    }
    if let Some(n) = c.num_clauses {
        fields.push(("num_clauses", JVal::U64(n as u64)));
    }
    if let Some(cc) = &c.cross_check {
        fields.push(("cross_check", JVal::Str(cc.clone())));
    }
    if let Some(t) = &c.trusted {
        fields.push(("trusted", JVal::Str(t.clone())));
    }
    JVal::Obj(fields)
}

fn diag_to_jval(d: &ConcurrentDiagnostic, var_order: &[String]) -> JVal {
    let mut fields = vec![("detail", JVal::Str(d.detail.clone()))];
    if let Some(item) = &d.item {
        fields.push(("item", JVal::Str(item.clone())));
    }
    if let Some(obs) = &d.observed {
        fields.push(("observed", state_ordered_to_jval(obs, var_order)));
    }
    if let Some(n) = d.reachable_size {
        fields.push(("reachable_size", JVal::U64(n as u64)));
    }
    if let Some(xs) = &d.reachable_sample {
        fields.push((
            "reachable_sample",
            JVal::Arr(
                xs.iter()
                    .map(|m| state_ordered_to_jval(m, var_order))
                    .collect(),
            ),
        ));
    }
    if let Some(n) = d.start_belief_size {
        fields.push(("start_belief_size", JVal::U64(n as u64)));
    }
    if let Some(xs) = &d.start_belief_sample {
        fields.push((
            "start_belief_sample",
            JVal::Arr(
                xs.iter()
                    .map(|m| state_ordered_to_jval(m, var_order))
                    .collect(),
            ),
        ));
    }
    if let Some(part) = &d.longest_partial_linearization {
        fields.push(("longest_partial_linearization", JVal::str_list(part)));
    }
    if let Some(stuck) = &d.not_placeable {
        fields.push(("not_placeable", JVal::str_list(stuck)));
    }
    JVal::Obj(fields)
}

fn render_report_json(report: &ConcurrentReport, compact: bool) -> String {
    let mut prem_fields = vec![
        ("spec_mode", JVal::Str(report.premises.spec_mode.clone())),
        ("spec_steps", JVal::U64(report.premises.spec_steps as u64)),
        (
            "spec_properties",
            JVal::Str(report.premises.spec_properties.clone()),
        ),
        (
            "max_abstract_depth_upper_bound",
            JVal::U64(report.premises.max_abstract_depth_upper_bound as u64),
        ),
        (
            "properties_checked_on_traces",
            JVal::Bool(report.premises.properties_checked_on_traces),
        ),
    ];
    if let Some(dn) = &report.premises.depth_note {
        prem_fields.push(("depth_note", JVal::Str(dn.clone())));
    }

    let findings = JVal::Arr(
        report
            .obs_audit
            .findings
            .iter()
            .map(|f| {
                JVal::Obj(vec![
                    ("code", JVal::Str(f.code.clone())),
                    ("severity", JVal::Str(f.severity.as_str().to_owned())),
                    ("detail", JVal::Str(f.detail.clone())),
                ])
            })
            .collect(),
    );

    let traces = JVal::Arr(
        report
            .traces
            .iter()
            .map(|r| {
                let mut fields = vec![
                    ("trace", JVal::Str(r.trace.clone())),
                    ("operations", JVal::U64(r.operations as u64)),
                    ("snapshots", JVal::U64(r.snapshots as u64)),
                    ("segments", JVal::U64(r.segments as u64)),
                    ("max_concurrency", JVal::U64(r.max_concurrency as u64)),
                    ("status", JVal::Str(r.status.as_str().to_owned())),
                    (
                        "reason_code",
                        r.reason_code
                            .map_or(JVal::Null, |rc| JVal::Str(rc.as_str().to_owned())),
                    ),
                    ("linearized", JVal::Bool(r.linearized)),
                    (
                        "linearization",
                        r.linearization.as_ref().map_or(JVal::Null, |ops| {
                            JVal::Arr(ops.iter().map(op_brief_to_jval).collect())
                        }),
                    ),
                ];
                if let Some(ls) = &r.linearization_states {
                    fields.push((
                        "linearization_states",
                        JVal::Arr(
                            ls.iter()
                                .map(|m| state_ordered_to_jval(m, &report.var_order))
                                .collect(),
                        ),
                    ));
                }
                if let Some(rep) = &r.replay {
                    fields.push(("replay", JVal::Str(rep.clone())));
                }
                fields.push((
                    "failed_event",
                    match &r.failed_event {
                        None => JVal::Null,
                        Some(FailedEvent::Snapshot { seq, record }) => JVal::Obj(vec![
                            ("kind", JVal::Str("snapshot".to_owned())),
                            ("seq", JVal::RawNum(seq.as_str().to_owned())),
                            ("record", JVal::U64(*record as u64)),
                        ]),
                        Some(FailedEvent::Segment {
                            first_seq,
                            last_seq,
                            operations,
                        }) => JVal::Obj(vec![
                            ("kind", JVal::Str("segment".to_owned())),
                            ("first_seq", JVal::RawNum(first_seq.as_str().to_owned())),
                            ("last_seq", JVal::RawNum(last_seq.as_str().to_owned())),
                            (
                                "operations",
                                JVal::Arr(operations.iter().map(op_brief_to_jval).collect()),
                            ),
                        ]),
                    },
                ));
                fields.push((
                    "failing_prefix_events",
                    r.failing_prefix_events
                        .map_or(JVal::Null, |n| JVal::U64(n as u64)),
                ));
                fields.push((
                    "diagnostic",
                    r.diagnostic
                        .as_ref()
                        .map_or(JVal::Null, |d| diag_to_jval(d, &report.var_order)),
                ));
                fields.push(("search_steps", JVal::U64(r.search_steps as u64)));
                if let Some(cert) = &r.certificate {
                    fields.push(("certificate", cert_to_jval(cert)));
                }
                JVal::Obj(fields)
            })
            .collect(),
    );

    let root = JVal::Obj(vec![
        ("schema", JVal::Str(report.schema.clone())),
        ("mode", JVal::Str(report.mode.clone())),
        ("status", JVal::Str(report.status.as_str().to_owned())),
        ("exit_code", JVal::U64(u64::from(report.exit_code))),
        (
            "linearizability",
            report
                .linearizability
                .as_ref()
                .map_or(JVal::Null, |s| JVal::Str(s.clone())),
        ),
        ("assurance", JVal::Str(report.assurance.clone())),
        ("check_init", JVal::Bool(report.check_init)),
        ("hidden", JVal::str_list(&report.hidden)),
        (
            "require_action_coverage",
            JVal::Bool(report.require_action_coverage),
        ),
        (
            "limits",
            JVal::Obj(vec![
                (
                    "max_concurrency",
                    JVal::U64(report.limits.max_concurrency as u64),
                ),
                ("work_budget", JVal::U64(report.limits.work_budget as u64)),
                (
                    "max_successor_assignments",
                    JVal::U64(report.limits.max_successor_assignments as u64),
                ),
            ]),
        ),
        (
            "assurance_warnings",
            JVal::str_list(&report.assurance_warnings),
        ),
        ("premises", JVal::Obj(prem_fields)),
        (
            "obs_audit",
            JVal::Obj(vec![
                ("findings", findings),
                (
                    "leaf_values",
                    JVal::Obj(vec![
                        ("read", JVal::U64(report.obs_audit.leaf_values.read as u64)),
                        (
                            "ignored",
                            JVal::U64(report.obs_audit.leaf_values.ignored as u64),
                        ),
                        (
                            "unmapped",
                            JVal::U64(report.obs_audit.leaf_values.unmapped as u64),
                        ),
                    ]),
                ),
                ("strict", JVal::Bool(report.obs_audit.strict)),
            ]),
        ),
        (
            "coverage",
            JVal::Obj(vec![
                (
                    "actions_total",
                    JVal::U64(report.coverage.actions_total as u64),
                ),
                (
                    "actions_covered",
                    JVal::str_list(&report.coverage.actions_covered),
                ),
                (
                    "actions_uncovered",
                    JVal::str_list(&report.coverage.actions_uncovered),
                ),
                (
                    "applied_operations",
                    JVal::U64(report.coverage.applied_operations as u64),
                ),
                (
                    "rejected_operations",
                    JVal::U64(report.coverage.rejected_operations as u64),
                ),
                (
                    "actions_rejected",
                    JVal::str_list(&report.coverage.actions_rejected),
                ),
                (
                    "overlapping_action_pairs",
                    JVal::str_list(&report.coverage.overlapping_action_pairs),
                ),
                (
                    "counted_over",
                    JVal::Str(report.coverage.counted_over.clone()),
                ),
            ]),
        ),
        ("traces", traces),
        ("scope", JVal::Str(report.scope.clone())),
        ("unmodeled", JVal::Str(report.unmodeled.clone())),
    ]);

    let mut out = String::new();
    root.write(&mut out, if compact { None } else { Some(0) });
    out
}
