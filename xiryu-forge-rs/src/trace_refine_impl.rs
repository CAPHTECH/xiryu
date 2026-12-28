//! Disposable BoDD Phase B implementation of [`crate::trace_refine_spec::TraceRefineEngine`]
//! (Issue #457 Step 1: native serial `xiryu trace refine`).
//!
//! Pure, Port-isolated implementation with zero external dependencies and no direct FS/env/process
//! I/O. Reuses `crate::conformance::{Obs, Names, expr}`, `crate::trace_json`, `crate::cnf`,
//! `crate::json`, and `xiryu_decl_ir::toml`.

use std::collections::{BTreeMap, BTreeSet, HashMap, HashSet, VecDeque};
use std::fmt::Write as _;

use xiryu_decl_ir::toml::{parse_toml, TomlVal};

use crate::cnf::{
    checked_vid, to_nnf, BoolAst, CnfEmitter, CompiledCnf, DeclKind, EmitterEnv, Spec, Val,
};
use crate::conformance::expr::{self, Allow, Expr, Func, JPath, Root, Scalar, Seg};
use crate::conformance::{strict_json, ConfErr, Ghosts, Image, Miss, Names, Obs, Target};
use crate::json::write_json_str;
use crate::py_text::{py_decimal, py_repr, py_strip};
use crate::trace_json::{code_points, int_str, PyVal};
use crate::trace_refine_spec::{
    AuditSeverity, CertificateInfo, CertificateStatus, CliArgs, CoverageReport, Diagnostic,
    DispatchDecision, KernelCertResult, KernelCertifier, KernelSatResult, LeafCounts, LoadedSpec,
    NearMiss, ObsAudit, ObsAuditFinding, Outcome, PendingCertificate, PremisesReport,
    PropertyWarning, ReasonCode, RefineRequest, ReportSink, SpecLoader, StepInternal, StepRecord,
    TraceInput, TraceRefineEngine, TraceRefineError, TraceRefineReport, TraceRefineStatus,
    TraceResult, MAX_NEAR_MISS_PAIRS, MAX_PAIR_CHECKS, MAX_REPORTED_BELIEF, REJECTED_LABEL,
    SCHEMA_VERSION, STUTTER_LABEL, TRANS_LABEL,
};

const ASSURANCE_TEXT: &str = "dynamic conformance of the observed traces only; not a proof";
const PREM_UNCHECKED: &str = "not checked by trace refine: the spec's forbid/invariant carry over to the implementation only if `xiryu check` on this spec returns VERIFIED (refinement transitivity)";
const PREM_CHECKED: &str = "checked on the explained states of these traces only (--check-properties); for other runs the spec's forbid/invariant carry over to the implementation only if `xiryu check` on this spec returns VERIFIED (refinement transitivity)";
const REACH_NOTE_EXACT: &str = "denominator: distinct (s, s') action/`trans` steps from abstract states reachable from `init` under `assume`/`rule` (unbounded, not limited to `steps`); numerator: those that are the certain explanation of a step between uniquely determined states";
const COUNTED_OVER_TEXT: &str = "traces that refine the spec (CONFORMS, or PROPERTY_VIOLATED under --check-properties); an action counts as covered only where it is the unique explanation of a step; rejected steps count only as negative coverage";
const UNMODELED_TEXT: &str = "runs other than these traces, implementation state not read by obs.toml, interleavings between partitions, the spec's own properties (see premises)";

/// Default implementation of [`TraceRefineEngine`].
#[derive(Debug, Clone, Copy, Default)]
pub struct DefaultTraceRefineEngine;

impl TraceRefineEngine for DefaultTraceRefineEngine {
    fn classify_dispatch(&self, argv: &[String]) -> DispatchDecision {
        parse_cli_args(argv)
    }

    fn run(
        &self,
        req: &RefineRequest,
        loader: &dyn SpecLoader,
        certifier: &dyn KernelCertifier,
        sink: &dyn ReportSink,
    ) -> Result<TraceRefineReport, TraceRefineError> {
        run_engine(req, loader, certifier, sink)
    }

    fn format_text_report(&self, report: &TraceRefineReport) -> String {
        render_text(report)
    }

    fn render_json(&self, report: &TraceRefineReport, compact: bool) -> String {
        render_report_json(report, compact)
    }
}

// ------------------------------------------------------------------ Argparse dispatch ([Q2], [Q4])

#[derive(Clone, Copy, PartialEq, Eq, Debug)]
enum CliAct {
    Help,
    Jsonl,
    JsonOut,
    NoCheckInit,
    RequireActionCoverage,
    Domain,
    EmitCertificate,
    StrictObs,
    CheckProperties,
    Concurrent,
    Json,
}

const OPTION_STRINGS: [(&str, CliAct); 12] = [
    ("-h", CliAct::Help),
    ("--help", CliAct::Help),
    ("--jsonl", CliAct::Jsonl),
    ("--json-out", CliAct::JsonOut),
    ("--no-check-init", CliAct::NoCheckInit),
    ("--require-action-coverage", CliAct::RequireActionCoverage),
    ("--domain", CliAct::Domain),
    ("--emit-certificate", CliAct::EmitCertificate),
    ("--strict-obs", CliAct::StrictObs),
    ("--check-properties", CliAct::CheckProperties),
    ("--concurrent", CliAct::Concurrent),
    ("--json", CliAct::Json),
];

fn act_name(a: CliAct) -> &'static str {
    match a {
        CliAct::Help => "-h/--help",
        CliAct::Jsonl => "--jsonl",
        CliAct::JsonOut => "--json-out",
        CliAct::NoCheckInit => "--no-check-init",
        CliAct::RequireActionCoverage => "--require-action-coverage",
        CliAct::Domain => "--domain",
        CliAct::EmitCertificate => "--emit-certificate",
        CliAct::StrictObs => "--strict-obs",
        CliAct::CheckProperties => "--check-properties",
        CliAct::Concurrent => "--concurrent",
        CliAct::Json => "--json",
    }
}

fn act_takes_value(a: CliAct) -> bool {
    matches!(a, CliAct::JsonOut | CliAct::Domain | CliAct::EmitCertificate)
}

fn exact_opt(s: &str) -> Option<CliAct> {
    OPTION_STRINGS.iter().find(|(n, _)| *n == s).map(|(_, a)| *a)
}

#[derive(Clone, Debug)]
struct OptMatch {
    act: Option<CliAct>,
    opt: String,
    sep: Option<String>,
    explicit: Option<String>,
}

fn is_negative_number(s: &str) -> bool {
    let Some(rest) = s.strip_prefix('-') else {
        return false;
    };
    let digits = |t: &str| !t.is_empty() && t.chars().all(|c| py_decimal(c).is_some());
    digits(rest)
        || rest
            .split_once('.')
            .is_some_and(|(a, b)| (a.is_empty() || digits(a)) && digits(b))
}

fn parse_optional(arg: &str) -> Option<Vec<OptMatch>> {
    if !arg.starts_with('-') {
        return None;
    }
    if let Some(a) = exact_opt(arg) {
        return Some(vec![OptMatch {
            act: Some(a),
            opt: arg.to_owned(),
            sep: None,
            explicit: None,
        }]);
    }
    if arg.chars().count() == 1 {
        return None;
    }
    if let Some((head, explicit)) = arg.split_once('=') {
        if let Some(a) = exact_opt(head) {
            return Some(vec![OptMatch {
                act: Some(a),
                opt: head.to_owned(),
                sep: Some("=".to_owned()),
                explicit: Some(explicit.to_owned()),
            }]);
        }
    }
    let mut result = Vec::new();
    let (prefix, sep, explicit) = match arg.split_once('=') {
        Some((p, e)) => (p, Some("="), Some(e)),
        None => (arg, None, None),
    };
    if arg[1..].starts_with('-') {
        for (n, a) in OPTION_STRINGS {
            if n.starts_with(prefix) {
                result.push(OptMatch {
                    act: Some(a),
                    opt: n.to_owned(),
                    sep: sep.map(str::to_owned),
                    explicit: explicit.map(str::to_owned),
                });
            }
        }
    } else if let Some(ch) = arg[1..].chars().next() {
        let k = 1 + ch.len_utf8();
        let (short, short_explicit) = arg.split_at(k);
        for (n, a) in OPTION_STRINGS {
            if n == short {
                result.push(OptMatch {
                    act: Some(a),
                    opt: n.to_owned(),
                    sep: Some(String::new()),
                    explicit: Some(short_explicit.to_owned()),
                });
            } else if n.starts_with(prefix) {
                result.push(OptMatch {
                    act: Some(a),
                    opt: n.to_owned(),
                    sep: sep.map(str::to_owned),
                    explicit: explicit.map(str::to_owned),
                });
            }
        }
    }
    if !result.is_empty() {
        return Some(result);
    }
    if is_negative_number(arg) || arg.contains(' ') {
        return None;
    }
    Some(vec![OptMatch {
        act: None,
        opt: arg.to_owned(),
        sep: None,
        explicit: None,
    }])
}

/// Match `SPEC` (1), `OBS` (1), `TRACE` (1+) against a slice of pattern tokens `'A'`/`'-'`.
fn match_positionals_plus(pat: &[char], remaining_required: usize) -> Option<Vec<usize>> {
    fn go_fixed(pat: &[char], at: usize, fixed_left: usize, need_plus: bool, out: &mut Vec<usize>) -> bool {
        if fixed_left == 0 {
            if !need_plus {
                return true;
            }
            let mut i = at;
            let mut count_a = 0usize;
            while i < pat.len() {
                match pat[i] {
                    'A' => {
                        count_a += 1;
                        i += 1;
                    }
                    '-' => i += 1,
                    _ => break,
                }
            }
            if count_a == 0 {
                return false;
            }
            out.push(i - at);
            return true;
        }
        let mut i = at;
        while i < pat.len() && pat[i] == '-' {
            i += 1;
        }
        if i >= pat.len() || pat[i] != 'A' {
            return false;
        }
        let mut j = i + 1;
        while j < pat.len() && pat[j] == '-' {
            j += 1;
        }
        loop {
            out.push(j - at);
            if go_fixed(pat, j, fixed_left - 1, need_plus, out) {
                return true;
            }
            out.pop();
            if j == i + 1 {
                return false;
            }
            j -= 1;
        }
    }

    let mut out = Vec::new();
    match remaining_required {
        3 => {
            // Try SPEC + OBS + TRACE+, then SPEC + OBS, then SPEC.
            if go_fixed(pat, 0, 2, true, &mut out) {
                return Some(out);
            }
            out.clear();
            if go_fixed(pat, 0, 2, false, &mut out) {
                return Some(out);
            }
            out.clear();
            if go_fixed(pat, 0, 1, false, &mut out) {
                return Some(out);
            }
        }
        2 => {
            // OBS + TRACE+, then OBS.
            if go_fixed(pat, 0, 1, true, &mut out) {
                return Some(out);
            }
            out.clear();
            if go_fixed(pat, 0, 1, false, &mut out) {
                return Some(out);
            }
        }
        1 => {
            if go_fixed(pat, 0, 0, true, &mut out) {
                return Some(out);
            }
        }
        _ => {}
    }
    None
}

fn parse_cli_args(argv: &[String]) -> DispatchDecision {
    let mut pattern: Vec<char> = Vec::with_capacity(argv.len());
    let mut options: BTreeMap<usize, Vec<OptMatch>> = BTreeMap::new();
    let mut it = argv.iter().enumerate();
    while let Some((i, a)) = it.next() {
        if a == "--" {
            pattern.push('-');
            pattern.extend(it.by_ref().map(|_| 'A'));
            break;
        }
        match parse_optional(a) {
            None => pattern.push('A'),
            Some(m) => {
                options.insert(i, m);
                pattern.push('O');
            }
        }
    }

    let mut spec: Option<String> = None;
    let mut obs: Option<String> = None;
    let mut traces: Vec<String> = Vec::new();
    let mut jsonl = false;
    let mut json_out: Option<String> = None;
    let mut check_init = true;
    let mut require_action_coverage = false;
    let mut domain: Option<String> = None;
    let mut certificate_dir: Option<String> = None;
    let mut strict_obs = false;
    let mut check_properties = false;
    let mut concurrent = false;
    let mut json_compact = false;

    let mut pos_left = 3usize; // 3 = need spec,obs,trace+; 2 = need obs,trace+; 1 = need trace+; 0 = done (more traces allowed)
    let mut trace_closed = false;
    let mut extras: Vec<String> = Vec::new();

    let consume_pos = |start: usize,
                       pos_left: &mut usize,
                       trace_closed: bool,
                       spec: &mut Option<String>,
                       obs: &mut Option<String>,
                       traces: &mut Vec<String>|
     -> usize {
        if *pos_left == 0 {
            if trace_closed {
                return start;
            }
            let mut idx = start;
            while idx < pattern.len() && matches!(pattern[idx], 'A' | '-') {
                if pattern[idx] == 'A' {
                    traces.push(argv[idx].clone());
                }
                idx += 1;
            }
            return idx;
        }
        let Some(counts) = match_positionals_plus(&pattern[start..], *pos_left) else {
            return start;
        };
        let mut idx = start;
        for c in counts {
            let mut vals: Vec<&String> = Vec::new();
            for offset in 0..c {
                if pattern[idx + offset] == 'A' {
                    vals.push(&argv[idx + offset]);
                }
            }
            match *pos_left {
                3 => {
                    if let Some(v) = vals.first() {
                        *spec = Some((*v).clone());
                        *pos_left = 2;
                    }
                }
                2 => {
                    if let Some(v) = vals.first() {
                        *obs = Some((*v).clone());
                        *pos_left = 1;
                    }
                }
                1 => {
                    if !vals.is_empty() {
                        traces.extend(vals.into_iter().cloned());
                        *pos_left = 0;
                    }
                }
                _ => {
                    traces.extend(vals.into_iter().cloned());
                }
            }
            idx += c;
        }
        idx
    };

    let apply_act = |a: CliAct,
                     vals: &[String],
                     jsonl: &mut bool,
                     json_out: &mut Option<String>,
                     check_init: &mut bool,
                     require_action_coverage: &mut bool,
                     domain: &mut Option<String>,
                     certificate_dir: &mut Option<String>,
                     strict_obs: &mut bool,
                     check_properties: &mut bool,
                     concurrent: &mut bool,
                     json_compact: &mut bool|
     -> Option<DispatchDecision> {
        match a {
            CliAct::Help => return Some(DispatchDecision::Help),
            CliAct::Jsonl => *jsonl = true,
            CliAct::JsonOut => *json_out = vals.first().cloned(),
            CliAct::NoCheckInit => *check_init = false,
            CliAct::RequireActionCoverage => *require_action_coverage = true,
            CliAct::Domain => *domain = vals.first().cloned(),
            CliAct::EmitCertificate => *certificate_dir = vals.first().cloned(),
            CliAct::StrictObs => *strict_obs = true,
            CliAct::CheckProperties => *check_properties = true,
            CliAct::Concurrent => *concurrent = true,
            CliAct::Json => *json_compact = true,
        }
        None
    };

    let max_opt = options.keys().next_back().copied();
    let mut start = 0usize;
    while let Some(mo) = max_opt.filter(|&m| start <= m) {
        let mut next_opt = start;
        while next_opt <= mo && !options.contains_key(&next_opt) {
            next_opt += 1;
        }
        if start != next_opt {
            let end = consume_pos(
                start,
                &mut pos_left,
                trace_closed,
                &mut spec,
                &mut obs,
                &mut traces,
            );
            if end > start {
                start = end;
                continue;
            }
            start = end;
        }
        if !options.contains_key(&start) {
            for idx in start..next_opt {
                if pattern[idx] != '-' {
                    extras.push(argv[idx].clone());
                }
            }
            start = next_opt;
        }
        if pos_left == 0 {
            trace_closed = true;
        }
        let Some(matches) = options.get(&start) else {
            break;
        };
        if matches.len() > 1 {
            let names: Vec<&str> = matches.iter().map(|t| t.opt.as_str()).collect();
            return DispatchDecision::Error(format!(
                "ambiguous option: {} could match {}",
                argv[start],
                names.join(", ")
            ));
        }
        let first = &matches[0];
        let mut cur_act = first.act;
        let mut cur_opt = first.opt.clone();
        let mut cur_sep = first.sep.clone();
        let mut cur_explicit = first.explicit.clone();
        let mut actions: Vec<(CliAct, Vec<String>)> = Vec::new();
        let stop;
        loop {
            let Some(a) = cur_act else {
                extras.push(argv[start].clone());
                stop = start + 1;
                break;
            };
            let takes_val = act_takes_value(a);
            if let Some(ex) = cur_explicit.clone() {
                if !takes_val && !cur_opt[1..].starts_with('-') && !ex.is_empty() {
                    if cur_sep.as_deref().is_some_and(|s| !s.is_empty()) || ex.starts_with('-') {
                        return DispatchDecision::Error(format!(
                            "argument {}: ignored explicit argument {}",
                            act_name(a),
                            py_repr(&ex)
                        ));
                    }
                    actions.push((a, Vec::new()));
                    let Some(ch) = ex.chars().next() else {
                        stop = start + 1;
                        break;
                    };
                    let k = ch.len_utf8();
                    let next_short = format!("-{}", &ex[..k]);
                    match exact_opt(&next_short) {
                        Some(na) => {
                            cur_act = Some(na);
                            cur_opt = next_short;
                            let rest = &ex[k..];
                            if rest.is_empty() {
                                cur_sep = None;
                                cur_explicit = None;
                            } else if let Some(r) = rest.strip_prefix('=') {
                                cur_sep = Some("=".to_owned());
                                cur_explicit = Some(r.to_owned());
                            } else {
                                cur_sep = Some(String::new());
                                cur_explicit = Some(rest.to_owned());
                            }
                            continue;
                        }
                        None => {
                            extras.push(format!("-{ex}"));
                            stop = start + 1;
                            break;
                        }
                    }
                } else if takes_val {
                    actions.push((a, vec![ex]));
                    stop = start + 1;
                    break;
                } else {
                    return DispatchDecision::Error(format!(
                        "argument {}: ignored explicit argument {}",
                        act_name(a),
                        py_repr(&ex)
                    ));
                }
            }
            let s = start + 1;
            if takes_val {
                if pattern.get(s) != Some(&'A') {
                    return DispatchDecision::Error(format!(
                        "argument {}: expected one argument",
                        act_name(a)
                    ));
                }
                actions.push((a, vec![argv[s].clone()]));
                stop = s + 1;
            } else {
                actions.push((a, Vec::new()));
                stop = s;
            }
            break;
        }
        for (a, vals) in actions {
            if let Some(done) = apply_act(
                a,
                &vals,
                &mut jsonl,
                &mut json_out,
                &mut check_init,
                &mut require_action_coverage,
                &mut domain,
                &mut certificate_dir,
                &mut strict_obs,
                &mut check_properties,
                &mut concurrent,
                &mut json_compact,
            ) {
                return done;
            }
        }
        start = stop;
    }

    let end = consume_pos(
        start,
        &mut pos_left,
        trace_closed,
        &mut spec,
        &mut obs,
        &mut traces,
    );
    for idx in end..argv.len() {
        if pattern[idx] != '-' {
            extras.push(argv[idx].clone());
        }
    }

    if pos_left > 0 {
        let missing = match pos_left {
            3 => "SPEC, OBS, TRACE",
            2 => "OBS, TRACE",
            _ => "TRACE",
        };
        return DispatchDecision::Error(format!("the following arguments are required: {missing}"));
    }
    if !extras.is_empty() {
        return DispatchDecision::Unrecognized(extras.join(" "));
    }
    let (Some(spec), Some(obs)) = (spec, obs) else {
        return DispatchDecision::Error("the following arguments are required: SPEC, OBS, TRACE".to_owned());
    };
    if concurrent && domain.is_some() {
        return DispatchDecision::Error(
            "argument --concurrent: not allowed with argument --domain".to_owned(),
        );
    }
    if concurrent && check_properties {
        return DispatchDecision::Error(
            "argument --concurrent: not allowed with argument --check-properties".to_owned(),
        );
    }

    let parsed = CliArgs {
        spec,
        obs,
        traces,
        jsonl,
        json_out,
        check_init,
        require_action_coverage,
        domain,
        certificate_dir,
        strict_obs,
        check_properties,
        json_compact,
        concurrent,
    };
    if concurrent {
        DispatchDecision::DelegateConcurrent(parsed)
    } else {
        DispatchDecision::Native(parsed)
    }
}

// ------------------------------------------------------------------ Stdin guard ([Q4])

fn is_stdin_target(s: &str) -> bool {
    if s == "-" || s == "/dev/stdin" || s == "/dev/fd/0" {
        return true;
    }
    if let Some(rest) = s.strip_prefix("/proc/").and_then(|r| r.strip_suffix("/fd/0")) {
        return rest == "self" || (!rest.is_empty() && rest.bytes().all(|b| b.is_ascii_digit()));
    }
    false
}

// ------------------------------------------------------------------ Local obs.toml audit & partition_by ([Q1])

struct ObsExtra {
    partition_by: Option<(String, JPath)>,
    read_subtrees: Vec<Vec<Seg>>,
    read_exact: Vec<Vec<Seg>>,
    read_empty: Vec<Vec<Seg>>,
    ignore_subtrees: Vec<Vec<Seg>>,
}

impl ObsExtra {
    fn from_text(text: &str, source: &str, names: &Names) -> Result<Self, TraceRefineError> {
        let stripped = text.strip_prefix('\u{feff}').unwrap_or(text);
        let doc = parse_toml(stripped).map_err(|e| {
            TraceRefineError::Obs(format!("{source}: invalid TOML ({} at line {})", e.msg, e.line))
        })?;
        let known_ghosts: BTreeSet<String> = doc
            .get("ghost")
            .and_then(TomlVal::as_table)
            .map(|t| t.iter().map(|(k, _)| k.clone()).collect())
            .unwrap_or_default();
        let allow_map = Allow {
            ghosts: Some(&known_ghosts),
            prev: false,
            wild: false,
        };
        let allow_ghost_next = Allow {
            ghosts: Some(&known_ghosts),
            prev: true,
            wild: false,
        };

        let mut read_subtrees = Vec::new();
        let mut read_exact = Vec::new();
        let mut read_empty = Vec::new();
        let mut ignore_subtrees = Vec::new();

        let collect_read = |x: &Expr, sub: &mut Vec<Vec<Seg>>| {
            for n in x.walk() {
                if let Expr::Path(JPath {
                    root: Root::Cur,
                    segs,
                    ..
                }) = n
                {
                    sub.push(segs.clone());
                }
            }
        };

        if let Some(ghosts) = doc.get("ghost").and_then(TomlVal::as_table) {
            for (gname, gv) in ghosts {
                let at = format!("{source} [ghost.{gname}]");
                if let Some(src) = gv.get("init").and_then(TomlVal::as_str) {
                    let x = expr::parse(src, &format!("{at} init"), Allow::default())
                        .map_err(TraceRefineError::Obs)?;
                    collect_read(&x, &mut read_subtrees);
                }
                if let Some(src) = gv.get("next").and_then(TomlVal::as_str) {
                    let x = expr::parse(src, &format!("{at} next"), allow_ghost_next)
                        .map_err(TraceRefineError::Obs)?;
                    collect_read(&x, &mut read_subtrees);
                }
            }
        }

        if let Some(rank_src) = doc
            .get("rank")
            .or_else(|| doc.get("@rank"))
            .and_then(TomlVal::as_str)
        {
            let x = expr::parse(rank_src, &format!("{source} rank"), allow_map)
                .map_err(TraceRefineError::Obs)?;
            collect_read(&x, &mut read_subtrees);
        }

        if let Some(map_tbl) = doc.get("map").and_then(TomlVal::as_table) {
            for (given, val) in map_tbl {
                let Some(src) = val.as_str() else {
                    continue;
                };
                let at = format!("{source} [map] {given}");
                let is_whole = names.whole.iter().any(|w| w.name == *given);
                if is_whole {
                    let o = expr::parse_object(src, &at, allow_map).map_err(TraceRefineError::Obs)?;
                    read_empty.push(o.path.segs.clone());
                    let prefix = [o.path.segs.as_slice(), &[Seg::Wild]].concat();
                    collect_element(
                        &o.value,
                        Some(&prefix),
                        &mut read_subtrees,
                        &mut read_exact,
                        &mut read_empty,
                    );
                    if let Some(d) = &o.default {
                        collect_read(d, &mut read_subtrees);
                    }
                } else {
                    let x = expr::parse(src, &at, allow_map).map_err(TraceRefineError::Obs)?;
                    collect_read(&x, &mut read_subtrees);
                }
            }
        }

        let partition_by = match doc.get("partition_by").and_then(TomlVal::as_str) {
            Some(src) => match expr::parse(src, &format!("{source} partition_by"), Allow::default())
                .map_err(TraceRefineError::Obs)?
            {
                Expr::Path(p) if p.root == Root::Cur && !p.segs.is_empty() => {
                    read_subtrees.push(p.segs.clone());
                    Some((src.to_owned(), p))
                }
                _ => {
                    return Err(TraceRefineError::Obs(format!(
                        "{source}: `partition_by` must be a `$.field...` path (not `$` itself)"
                    )))
                }
            },
            None => None,
        };

        if let Some(items) = doc.get("ignore").and_then(TomlVal::as_array) {
            for item in items {
                if let Some(p) = item.as_str() {
                    if let Ok(Expr::Path(jp)) = expr::parse(
                        p,
                        &format!("{source} ignore"),
                        Allow {
                            wild: true,
                            ..Default::default()
                        },
                    ) {
                        if jp.root == Root::Cur {
                            ignore_subtrees.push(jp.segs);
                        }
                    }
                }
            }
        }

        Ok(Self {
            partition_by,
            read_subtrees,
            read_exact,
            read_empty,
            ignore_subtrees,
        })
    }

    fn count_leaves(&self, raw: &PyVal, counts: &mut LeafCounts) {
        let mut stack: Vec<(Vec<Seg>, &PyVal)> = vec![(Vec::new(), raw)];
        while let Some((path, node)) = stack.pop() {
            let fits = |p: &[Seg]| p.iter().zip(&path).all(|(a, b)| *a == Seg::Wild || a == b);
            let is_read_sub = self
                .read_subtrees
                .iter()
                .any(|p| p.len() <= path.len() && fits(p));
            let is_ign_sub = self
                .ignore_subtrees
                .iter()
                .any(|p| p.len() <= path.len() && fits(p));
            match node {
                PyVal::Dict(ps) if !ps.is_empty() => {
                    if is_read_sub {
                        count_all_leaves(node, &mut counts.read);
                    } else if is_ign_sub {
                        count_all_leaves(node, &mut counts.ignored);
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
                    } else if is_ign_sub {
                        count_all_leaves(node, &mut counts.ignored);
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
                    let exact = |ps: &[Vec<Seg>]| ps.iter().any(|p| p.len() == path.len() && fits(p));
                    if is_read_sub
                        || exact(&self.read_exact)
                        || (is_container && exact(&self.read_empty))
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

fn collect_element(
    x: &Expr,
    prefix: Option<&[Seg]>,
    sub: &mut Vec<Vec<Seg>>,
    exact: &mut Vec<Vec<Seg>>,
    empty: &mut Vec<Vec<Seg>>,
) {
    match (x, prefix) {
        (Expr::Path(p), _) if p.root == Root::Cur => sub.push(p.segs.clone()),
        (Expr::Path(p), Some(pre)) if p.root == Root::Elem => {
            let full = [pre, &p.segs].concat();
            for k in pre.len()..full.len() {
                empty.push(full[..k].to_vec());
            }
            exact.push(full);
        }
        (Expr::Call(f, args), _) if f.per_element() || *f == Func::Contains => {
            let own = match (&args[0], prefix) {
                (Expr::Path(p), Some(pre)) if p.root == Root::Elem => {
                    let full = [pre, &p.segs].concat();
                    for k in pre.len()..full.len() {
                        empty.push(full[..k].to_vec());
                    }
                    empty.push(full.clone());
                    Some([full.as_slice(), &[Seg::Wild]].concat())
                }
                _ => {
                    collect_element(&args[0], prefix, sub, exact, empty);
                    None
                }
            };
            if *f == Func::Contains {
                if let Some(o) = own {
                    exact.push(o);
                }
                collect_element(&args[1], prefix, sub, exact, empty);
            } else {
                collect_element(&args[1], own.as_deref(), sub, exact, empty);
            }
        }
        _ => {
            for c in x.children() {
                collect_element(c, prefix, sub, exact, empty);
            }
        }
    }
}

fn conf_err_to_refine(e: ConfErr) -> TraceRefineError {
    match e {
        ConfErr::Msg(m) | ConfErr::Limit(_, m) | ConfErr::Unsupported(m) => {
            TraceRefineError::Obs(m)
        }
        ConfErr::Annotation(m) => TraceRefineError::Annotation(m),
        ConfErr::Cli(c) => TraceRefineError::Error(c.line()),
    }
}

// ------------------------------------------------------------------ Abstract model (no frames needed)

#[derive(Clone)]
enum Formula {
    Const(bool),
    Is {
        next: bool,
        var: usize,
        value: u32,
        positive: bool,
    },
    Taken,
    Not(Box<Formula>),
    And(Vec<Formula>),
    Or(Vec<Formula>),
    Imp(Box<Formula>, Box<Formula>),
    Iff(Box<Formula>, Box<Formula>, bool),
}

impl Formula {
    fn holds(&self, s: &[u32], next: &[u32]) -> bool {
        match self {
            Formula::Const(b) => *b,
            Formula::Is {
                next: n,
                var,
                value,
                positive,
            } => {
                let st = if *n { next } else { s };
                st.get(*var).is_some_and(|v| (*v == *value) == *positive)
            }
            Formula::Taken => false,
            Formula::Not(a) => !a.holds(s, next),
            Formula::And(xs) => xs.iter().all(|x| x.holds(s, next)),
            Formula::Or(xs) => xs.iter().any(|x| x.holds(s, next)),
            Formula::Imp(a, b) => !a.holds(s, next) || b.holds(s, next),
            Formula::Iff(a, b, neg) => (a.holds(s, next) == b.holds(s, next)) != *neg,
        }
    }

    fn has_taken(&self) -> bool {
        match self {
            Formula::Taken => true,
            Formula::Not(a) => a.has_taken(),
            Formula::And(xs) | Formula::Or(xs) => xs.iter().any(Formula::has_taken),
            Formula::Imp(a, b) | Formula::Iff(a, b, _) => a.has_taken() || b.has_taken(),
            _ => false,
        }
    }

    fn has_next(&self) -> bool {
        match self {
            Formula::Is { next: true, .. } => true,
            Formula::Not(a) => a.has_next(),
            Formula::And(xs) | Formula::Or(xs) => xs.iter().any(Formula::has_next),
            Formula::Imp(a, b) | Formula::Iff(a, b, _) => a.has_next() || b.has_next(),
            _ => false,
        }
    }
}

struct CompiledAction {
    guard: Formula,
    effect: Formula,
    guard_conjuncts: Vec<(Formula, String)>,
    effect_conjuncts: Vec<(Formula, String)>,
    frame_vars: Vec<usize>,
}

struct RefineModel<'a> {
    spec: &'a Spec,
    names: &'a Names,
    hidden: Vec<usize>,
    order: Vec<usize>,
    inits: Vec<Formula>,
    rules: Vec<Formula>,
    transitions: Vec<Formula>,
    trans_conjuncts: Vec<(Formula, String)>,
    actions: Vec<CompiledAction>,
    forbids: Vec<(Formula, String)>,
}

fn flatten_conjuncts<'a>(ast: &'a BoolAst, out: &mut Vec<&'a BoolAst>) {
    match ast {
        BoolAst::And(items) => {
            for item in items {
                flatten_conjuncts(item, out);
            }
        }
        other => out.push(other),
    }
}

fn unchanged_var_of(ast: &BoolAst, owner: &[(usize, u32)]) -> Option<usize> {
    match ast {
        BoolAst::Imp(lhs, rhs) => match (lhs.as_ref(), rhs.as_ref()) {
            (
                BoolAst::Lit {
                    positive: p1,
                    is_next: false,
                    atom_idx: a1,
                },
                BoolAst::Lit {
                    positive: p2,
                    is_next: true,
                    atom_idx: a2,
                },
            ) if p1 == p2 && a1 == a2 => owner.get(*a1).map(|(v, _)| *v),
            _ => None,
        },
        _ => None,
    }
}

fn extract_frame_vars(ast: &BoolAst, owner: &[(usize, u32)]) -> Option<Vec<usize>> {
    let mut parts = Vec::new();
    flatten_conjuncts(ast, &mut parts);
    if parts.is_empty() {
        return None;
    }
    let mut seen = BTreeSet::new();
    let mut vars = Vec::new();
    for p in parts {
        let v = unchanged_var_of(p, owner)?;
        if seen.insert(v) {
            vars.push(v);
        }
    }
    Some(vars)
}

fn split_effect_core<'a>(ast: &'a BoolAst, owner: &[(usize, u32)]) -> (&'a BoolAst, Vec<usize>) {
    if let BoolAst::And(items) = ast {
        if items.len() == 2 {
            if let Some(fvars) = extract_frame_vars(&items[1], owner) {
                return (&items[0], fvars);
            }
        }
    }
    (ast, Vec::new())
}

impl<'a> RefineModel<'a> {
    fn compile(spec: &'a Spec, names: &'a Names, obs: &Obs) -> Result<Self, TraceRefineError> {
        let mut owner = vec![(0usize, 0u32); spec.num_atoms];
        for (vi, d) in spec.decls.iter().enumerate() {
            for (val_i, &slot) in d.atom_slots.iter().enumerate() {
                if let Some(entry) = owner.get_mut(slot) {
                    *entry = (
                        vi,
                        if d.kind == DeclKind::Bool {
                            1
                        } else {
                            val_i as u32
                        },
                    );
                }
            }
        }
        let conv = |ast: &BoolAst| convert_ast(ast, &owner);
        let one_state = |ast: &BoolAst| -> Result<Formula, TraceRefineError> {
            let f = conv(ast);
            if f.has_next() {
                return Err(TraceRefineError::Error(
                    "internal error: next-state literal in one-state formula".to_owned(),
                ));
            }
            if f.has_taken() {
                return Err(TraceRefineError::Error(
                    "`taken(...)` action references are not supported in trace refine".to_owned(),
                ));
            }
            Ok(f)
        };
        let step_form = |ast: &BoolAst| -> Result<Formula, TraceRefineError> {
            let f = conv(ast);
            if f.has_taken() {
                return Err(TraceRefineError::Error(
                    "`taken(...)` action references are not supported in step formulas".to_owned(),
                ));
            }
            Ok(f)
        };

        let own_rules: usize = spec
            .decls
            .iter()
            .filter(|d| d.kind != DeclKind::Bool)
            .map(|d| 1 + d.values.len() * d.values.len().saturating_sub(1) / 2)
            .sum();
        let written_rules = spec.rules.get(own_rules..).unwrap_or(&[]);

        let inits = spec
            .inits
            .iter()
            .map(one_state)
            .collect::<Result<Vec<_>, _>>()?;
        let rules = written_rules
            .iter()
            .map(one_state)
            .collect::<Result<Vec<_>, _>>()?;
        let transitions = spec
            .transitions
            .iter()
            .map(step_form)
            .collect::<Result<Vec<_>, _>>()?;
        let mut trans_conjuncts = Vec::new();
        for tr_ast in &spec.transitions {
            let mut parts = Vec::new();
            flatten_conjuncts(tr_ast, &mut parts);
            for p in parts {
                trans_conjuncts.push((step_form(p)?, render_ast(p, spec, names, &owner)));
            }
        }
        let mut actions = Vec::with_capacity(spec.actions.len());
        for a in &spec.actions {
            let mut g_parts = Vec::new();
            flatten_conjuncts(&a.guard, &mut g_parts);
            let mut guard_conjuncts = Vec::with_capacity(g_parts.len());
            for gp in g_parts {
                guard_conjuncts.push((one_state(gp)?, render_ast(gp, spec, names, &owner)));
            }
            let (core_ast, frame_vars) = split_effect_core(&a.effect, &owner);
            let mut e_parts = Vec::new();
            flatten_conjuncts(core_ast, &mut e_parts);
            let mut effect_conjuncts = Vec::with_capacity(e_parts.len());
            for ep in e_parts {
                effect_conjuncts.push((step_form(ep)?, render_ast(ep, spec, names, &owner)));
            }
            actions.push(CompiledAction {
                guard: one_state(&a.guard)?,
                effect: step_form(&a.effect)?,
                guard_conjuncts,
                effect_conjuncts,
                frame_vars,
            });
        }
        let mut forbids = Vec::with_capacity(spec.forbids.len());
        for f in &spec.forbids {
            forbids.push((one_state(f)?, render_ast(f, spec, names, &owner)));
        }

        Ok(Self {
            spec,
            names,
            hidden: obs.hidden.clone(),
            order: obs.order(),
            inits,
            rules,
            transitions,
            trans_conjuncts,
            actions,
            forbids,
        })
    }

    fn rules_hold(&self, s: &[u32]) -> bool {
        self.rules.iter().all(|r| r.holds(s, s))
    }

    fn init_holds(&self, s: &[u32]) -> bool {
        self.inits.iter().all(|i| i.holds(s, s))
    }

    fn guard_holds(&self, ai: usize, s: &[u32]) -> bool {
        self.actions.get(ai).is_some_and(|a| a.guard.holds(s, s))
    }

    fn effect_holds(&self, ai: usize, s: &[u32], next: &[u32]) -> bool {
        self.actions
            .get(ai)
            .is_some_and(|a| a.effect.holds(s, next))
    }

    fn transitions_hold(&self, s: &[u32], next: &[u32]) -> bool {
        self.transitions.iter().all(|t| t.holds(s, next))
    }

    fn candidates(&self, image_state: &[u32]) -> Vec<Vec<u32>> {
        let mut out = Vec::new();
        let vars = &self.hidden;
        if vars.is_empty() {
            if self.rules_hold(image_state) {
                out.push(image_state.to_vec());
            }
            return out;
        }
        let sizes: Vec<u32> = vars
            .iter()
            .map(|&v| self.names.targets[v].size() as u32)
            .collect();
        if sizes.contains(&0) {
            return out;
        }
        let mut cur = image_state.to_vec();
        let mut idxs = vec![0u32; vars.len()];
        loop {
            for (k, &v) in vars.iter().enumerate() {
                cur[v] = idxs[k];
            }
            if self.rules_hold(&cur) {
                out.push(cur.clone());
            }
            let Some(pos) = (0..vars.len()).rev().find(|&k| idxs[k] + 1 < sizes[k]) else {
                break;
            };
            idxs[pos] += 1;
            for item in idxs.iter_mut().skip(pos + 1) {
                *item = 0;
            }
        }
        out
    }

    fn val_to_py(&self, var: usize, idx: u32) -> PyVal {
        match &self.names.targets[var] {
            Target::Bool => PyVal::Bool(idx == 1),
            Target::Int(lo, _) => PyVal::Int(i128_to_pyint(i128::from(*lo) + i128::from(idx))),
            Target::Enum { shown, .. } => PyVal::Str(
                shown
                    .get(idx as usize)
                    .cloned()
                    .unwrap_or_default(),
            ),
        }
    }

    fn state_map(&self, s: &[u32], observed_only: bool) -> BTreeMap<String, PyVal> {
        let mut map = BTreeMap::new();
        for &v in &self.order {
            if observed_only && self.hidden.contains(&v) {
                continue;
            }
            if let (Some(name), Some(&val)) = (self.names.vars.get(v), s.get(v)) {
                map.insert(name.clone(), self.val_to_py(v, val));
            }
        }
        map
    }

    fn state_diff(
        &self,
        prev: &[u32],
        cur: &[u32],
    ) -> BTreeMap<String, (PyVal, PyVal)> {
        let mut diff = BTreeMap::new();
        for &v in &self.order {
            if self.hidden.contains(&v) {
                continue;
            }
            if let (Some(name), Some(&pv), Some(&cv)) = (self.names.vars.get(v), prev.get(v), cur.get(v))
            {
                if pv != cv {
                    diff.insert(name.clone(), (self.val_to_py(v, pv), self.val_to_py(v, cv)));
                }
            }
        }
        diff
    }
}

fn convert_ast(ast: &BoolAst, owner: &[(usize, u32)]) -> Formula {
    match ast {
        BoolAst::Const(b) => Formula::Const(*b),
        BoolAst::Lit {
            positive,
            is_next,
            atom_idx,
        } => {
            let (var, value) = owner.get(*atom_idx).copied().unwrap_or((0, 0));
            Formula::Is {
                next: *is_next,
                var,
                value,
                positive: *positive,
            }
        }
        BoolAst::ActionTaken { .. } => Formula::Taken,
        BoolAst::Not(a) => Formula::Not(Box::new(convert_ast(a, owner))),
        BoolAst::And(xs) => Formula::And(xs.iter().map(|x| convert_ast(x, owner)).collect()),
        BoolAst::Or(xs) => Formula::Or(xs.iter().map(|x| convert_ast(x, owner)).collect()),
        BoolAst::Imp(a, b) => Formula::Imp(
            Box::new(convert_ast(a, owner)),
            Box::new(convert_ast(b, owner)),
        ),
        BoolAst::Iff { lhs, rhs, negated } => Formula::Iff(
            Box::new(convert_ast(lhs, owner)),
            Box::new(convert_ast(rhs, owner)),
            *negated,
        ),
    }
}

fn render_ast(ast: &BoolAst, spec: &Spec, names: &Names, owner: &[(usize, u32)]) -> String {
    match ast {
        BoolAst::Const(b) => b.to_string(),
        BoolAst::Lit {
            positive,
            is_next,
            atom_idx,
        } => {
            let (var, value) = owner.get(*atom_idx).copied().unwrap_or((0, 0));
            let Some(d) = spec.decls.get(var) else {
                return "?".to_owned();
            };
            let vname = names.vars.get(var).map(String::as_str).unwrap_or(&d.name);
            let name = if *is_next {
                format!("next.{vname}")
            } else {
                vname.to_owned()
            };
            if d.kind == DeclKind::Bool {
                return if *positive {
                    name
                } else {
                    format!("not {name}")
                };
            }
            let shown = match d.values.get(value as usize) {
                Some(Val::Enum(s)) => s.clone(),
                Some(Val::Int(i)) => i.to_string(),
                Some(Val::Bool(b)) => b.to_string(),
                None => String::new(),
            };
            format!("{name} {} {shown}", if *positive { "==" } else { "!=" })
        }
        BoolAst::ActionTaken { positive, name, .. } => {
            format!("{}taken({name})", if *positive { "" } else { "not " })
        }
        BoolAst::Not(a) => format!("not ({})", render_ast(a, spec, names, owner)),
        BoolAst::And(xs) => xs
            .iter()
            .map(|x| {
                let s = render_ast(x, spec, names, owner);
                if matches!(x, BoolAst::Or(_) | BoolAst::Imp(..) | BoolAst::Iff { .. }) {
                    format!("({s})")
                } else {
                    s
                }
            })
            .collect::<Vec<_>>()
            .join(" and "),
        BoolAst::Or(xs) => xs
            .iter()
            .map(|x| {
                let s = render_ast(x, spec, names, owner);
                if matches!(x, BoolAst::And(_) | BoolAst::Imp(..) | BoolAst::Iff { .. }) {
                    format!("({s})")
                } else {
                    s
                }
            })
            .collect::<Vec<_>>()
            .join(" or "),
        BoolAst::Imp(a, b) => format!(
            "({}) -> ({})",
            render_ast(a, spec, names, owner),
            render_ast(b, spec, names, owner)
        ),
        BoolAst::Iff { lhs, rhs, negated } => format!(
            "({}) {} ({})",
            render_ast(lhs, spec, names, owner),
            if *negated { "!=" } else { "==" },
            render_ast(rhs, spec, names, owner)
        ),
    }
}

fn i128_to_pyint(v: i128) -> crate::py_text::PyInt {
    if v == 0 {
        crate::py_text::PyInt {
            neg: false,
            digits: String::new(),
        }
    } else if v < 0 {
        crate::py_text::PyInt {
            neg: true,
            digits: v.unsigned_abs().to_string(),
        }
    } else {
        crate::py_text::PyInt {
            neg: false,
            digits: v.to_string(),
        }
    }
}

fn scalar_to_py(s: &Scalar) -> PyVal {
    match s {
        Scalar::Bool(b) => PyVal::Bool(*b),
        Scalar::Int(i) => PyVal::Int(i128_to_pyint(i128::from(*i))),
        Scalar::Name(n) => PyVal::Str(n.clone()),
    }
}

fn ghosts_map(ghosts: &Ghosts) -> BTreeMap<String, PyVal> {
    ghosts
        .iter()
        .map(|(k, v)| (k.clone(), scalar_to_py(v)))
        .collect()
}

// ------------------------------------------------------------------ Trace parsing & partitioning ([Q5], [Q1])

struct RawTraceStep {
    state: PyVal,
    action: Option<String>,
    outcome: Outcome,
}

fn parse_outcome(val: Option<&PyVal>, step_idx: usize, ctx: &str) -> Result<Outcome, String> {
    match val {
        None => Ok(Outcome::Applied),
        Some(PyVal::Null) => Err(format!(
            "{ctx}: step {step_idx} `outcome` must be a string ('applied', 'rejected', or 'error'), not null"
        )),
        Some(PyVal::Str(s)) => match s.as_str() {
            "applied" => Ok(Outcome::Applied),
            "rejected" => Ok(Outcome::Rejected),
            "error" => Ok(Outcome::Error),
            other => Err(format!(
                "{ctx}: step {step_idx} invalid `outcome` '{other}' (expected applied, rejected, or error)"
            )),
        },
        Some(other) => Err(format!(
            "{ctx}: step {step_idx} `outcome` must be a string, got {}",
            other.type_name()
        )),
    }
}

fn parse_step_action(val: Option<&PyVal>, step_idx: usize, ctx: &str) -> Result<Option<String>, String> {
    match val {
        None | Some(PyVal::Null) => Ok(None),
        Some(PyVal::Str(s)) => {
            if step_idx == 0 {
                return Err(format!("{ctx}: step 0 must not specify an `action`"));
            }
            Ok(Some(s.clone()))
        }
        Some(other) => Err(format!(
            "{ctx}: step {step_idx} `action` must be a string or null, got {}",
            other.type_name()
        )),
    }
}

fn validate_step_items(
    items: &mut Vec<(String, PyVal)>,
    step_idx: usize,
    ctx: &str,
) -> Result<RawTraceStep, String> {
    let mut extra: Vec<&str> = items
        .iter()
        .map(|(k, _)| k.as_str())
        .filter(|k| !matches!(*k, "state" | "action" | "outcome"))
        .collect();
    if !extra.is_empty() {
        extra.sort_by_cached_key(|s| code_points(s));
        return Err(format!(
            "{ctx}: step {step_idx} unknown key(s) {}",
            extra.join(", ")
        ));
    }
    let action = parse_step_action(
        items.iter().find(|(k, _)| k == "action").map(|(_, v)| v),
        step_idx,
        ctx,
    )?;
    let outcome = parse_outcome(
        items.iter().find(|(k, _)| k == "outcome").map(|(_, v)| v),
        step_idx,
        ctx,
    )?;
    if step_idx == 0 && outcome != Outcome::Applied {
        return Err(format!("{ctx}: step 0 must have outcome 'applied'"));
    }
    if outcome == Outcome::Rejected && action.is_none() {
        return Err(format!(
            "{ctx}: step {step_idx} with `outcome: \"rejected\"` must name an `action`"
        ));
    }
    let Some(pos) = items.iter().position(|(k, _)| k == "state") else {
        return Err(format!("{ctx}: step {step_idx} must include a `state` key"));
    };
    let (_, state) = items.swap_remove(pos);
    Ok(RawTraceStep {
        state,
        action,
        outcome,
    })
}

fn parse_raw_trace(input: &TraceInput, jsonl: bool) -> Result<Vec<RawTraceStep>, String> {
    if jsonl {
        let non_empty: Vec<(usize, &str)> = input
            .text
            .split('\n')
            .enumerate()
            .map(|(i, raw)| (i + 1, raw.strip_suffix('\r').unwrap_or(raw)))
            .filter(|(_, raw)| !py_strip(raw).is_empty())
            .collect();
        if non_empty.is_empty() {
            return Err("trace JSONL: empty trace".to_owned());
        }
        let mut steps = Vec::with_capacity(non_empty.len());
        for (ln_no, raw) in non_empty {
            let ctx = format!("trace JSONL line {ln_no}");
            let mut obj = strict_json(raw, &ctx).map_err(|e| match e {
                ConfErr::Msg(m) | ConfErr::Limit(_, m) | ConfErr::Unsupported(m) => m,
                ConfErr::Annotation(m) => m,
                ConfErr::Cli(c) => c.line(),
            })?;
            let PyVal::Dict(items) = &mut obj else {
                return Err(format!("{ctx}: line must be a JSON object"));
            };
            let step_idx = steps.len();
            steps.push(validate_step_items(items, step_idx, &ctx)?);
        }
        Ok(steps)
    } else {
        let mut doc = strict_json(&input.text, "trace JSON").map_err(|e| match e {
            ConfErr::Msg(m) | ConfErr::Limit(_, m) | ConfErr::Unsupported(m) => m,
            ConfErr::Annotation(m) => m,
            ConfErr::Cli(c) => c.line(),
        })?;
        let PyVal::Dict(top) = &mut doc else {
            return Err("trace JSON: top-level value must be an object".to_owned());
        };
        let mut extra: Vec<&str> = top
            .iter()
            .map(|(k, _)| k.as_str())
            .filter(|k| *k != "steps")
            .collect();
        if !extra.is_empty() {
            extra.sort_by_cached_key(|s| code_points(s));
            return Err(format!("trace JSON: unknown top-level key(s) {}", extra.join(", ")));
        }
        let Some(steps_pos) = top.iter().position(|(k, _)| k == "steps") else {
            return Err("trace JSON: `steps` must be a non-empty list".to_owned());
        };
        let (_, mut steps_val) = top.swap_remove(steps_pos);
        let PyVal::List(raw_steps) = &mut steps_val else {
            return Err("trace JSON: `steps` must be a non-empty list".to_owned());
        };
        let raw_steps = std::mem::take(raw_steps);
        if raw_steps.is_empty() {
            return Err("trace JSON: trace must contain at least 1 step".to_owned());
        }
        let mut steps = Vec::with_capacity(raw_steps.len());
        for (idx, mut item) in raw_steps.into_iter().enumerate() {
            let PyVal::Dict(items) = &mut item else {
                return Err(format!("trace JSON: step {idx} must be an object"));
            };
            steps.push(validate_step_items(items, idx, "trace JSON")?);
        }
        Ok(steps)
    }
}

#[derive(Clone, Copy, PartialEq, Eq)]
enum PartKind {
    Str,
    Int,
}

#[derive(Clone, PartialEq, Eq, Hash)]
enum PartKey {
    Str(String),
    Int(String),
}

fn part_key_of(v: &PyVal) -> Option<(PartKind, PartKey)> {
    match v {
        PyVal::Str(s) => Some((PartKind::Str, PartKey::Str(s.clone()))),
        PyVal::Int(n) => Some((PartKind::Int, PartKey::Int(int_str(n)))),
        _ => None,
    }
}

fn format_partition_label(trace_name: &str, key: &PyVal) -> String {
    let mut ks = String::new();
    pyval_to_jval(key).write(&mut ks, None);
    format!("{trace_name}[{ks}]")
}

fn resolve_jpath<'a>(root: &'a PyVal, path: &JPath) -> Option<&'a PyVal> {
    let mut cur = root;
    for seg in &path.segs {
        cur = match (seg, cur) {
            (Seg::Key(k), PyVal::Dict(_)) => cur.get(k)?,
            (Seg::Index(i), PyVal::List(xs)) => xs.get(*i)?,
            _ => return None,
        };
    }
    Some(cur)
}

fn partition_steps(
    trace_name: &str,
    steps: Vec<RawTraceStep>,
    pby: Option<(&str, &JPath)>,
) -> Result<Vec<(String, Option<PyVal>, Vec<RawTraceStep>)>, TraceRefineError> {
    let Some((expr_str, jpath)) = pby else {
        return Ok(vec![(trace_name.to_owned(), None, steps)]);
    };
    let mut file_kind: Option<PartKind> = None;
    let mut group_idx: HashMap<PartKey, usize> = HashMap::new();
    let mut groups: Vec<(String, PyVal, Vec<RawTraceStep>)> = Vec::new();
    for (idx, step) in steps.into_iter().enumerate() {
        let Some(val) = resolve_jpath(&step.state, jpath) else {
            return Err(TraceRefineError::Error(format!(
                "{trace_name} step {idx}: partition_by path {expr_str} is undefined"
            )));
        };
        let Some((kind, pkey)) = part_key_of(val) else {
            return Err(TraceRefineError::Error(format!(
                "{trace_name} step {idx}: partition_by path {expr_str} must be str or int (got {})",
                val.type_name()
            )));
        };
        match file_kind {
            None => file_kind = Some(kind),
            Some(prev) if prev != kind => {
                return Err(TraceRefineError::Error(format!(
                    "{trace_name} step {idx}: mixed partition_by key types for {expr_str}"
                )));
            }
            _ => {}
        }
        if let Some(&gi) = group_idx.get(&pkey) {
            groups[gi].2.push(step);
        } else {
            let label = format_partition_label(trace_name, val);
            let gi = groups.len();
            group_idx.insert(pkey, gi);
            groups.push((label, val.clone(), vec![step]));
        }
    }
    Ok(groups
        .into_iter()
        .map(|(lbl, k, v)| (lbl, Some(k), v))
        .collect())
}

// ------------------------------------------------------------------ Prefix CNF & SAT cross-check ([Q6])

struct PrefixEnv {
    num_atoms: usize,
    num_actions: usize,
    act_base: i32,
}

impl EmitterEnv for PrefixEnv {
    fn lit_id(&self, t: usize, positive: bool, is_next: bool, atom_idx: usize) -> Result<i32, String> {
        let step = if is_next { t + 1 } else { t };
        let vid = step
            .checked_mul(self.num_atoms)
            .and_then(|v| v.checked_add(atom_idx))
            .and_then(|v| v.checked_add(1))
            .ok_or_else(|| "DIMACS variable overflow".to_owned())?;
        let id = checked_vid(vid)?;
        Ok(if positive { id } else { -id })
    }

    fn act_id(&self, t: usize, positive: bool, act_idx: usize) -> Result<i32, String> {
        let offset = t
            .checked_mul(self.num_actions)
            .and_then(|v| v.checked_add(act_idx))
            .ok_or_else(|| "DIMACS action variable overflow".to_owned())?;
        let id = (self.act_base as usize)
            .checked_add(offset)
            .ok_or_else(|| "DIMACS action variable overflow".to_owned())?;
        let vid = checked_vid(id)?;
        Ok(if positive { vid } else { -vid })
    }
}

struct PrefixStepObs<'a> {
    image_state: &'a [u32],
    rank: Option<i128>,
    action: Option<usize>,
    outcome: Outcome,
}

fn emit_state_eq(
    emitter: &mut CnfEmitter<'_, PrefixEnv>,
    t: usize,
    num_atoms: usize,
    guards: &[i32],
) -> Result<(), String> {
    for atom in 0..num_atoms {
        let a0 = emitter.env.lit_id(t, true, false, atom)?;
        let a1 = emitter.env.lit_id(t, true, true, atom)?;
        let mut c1 = guards.to_vec();
        c1.push(-a0);
        c1.push(a1);
        emitter.clauses.push(c1);
        let mut c2 = guards.to_vec();
        c2.push(a0);
        c2.push(-a1);
        emitter.clauses.push(c2);
    }
    Ok(())
}

fn emit_state_neq(
    emitter: &mut CnfEmitter<'_, PrefixEnv>,
    t: usize,
    num_atoms: usize,
    guards: &[i32],
) -> Result<(), String> {
    if num_atoms == 0 {
        emitter.clauses.push(guards.to_vec());
        return Ok(());
    }
    let mut diffs = Vec::with_capacity(num_atoms);
    for atom in 0..num_atoms {
        let a0 = emitter.env.lit_id(t, true, false, atom)?;
        let a1 = emitter.env.lit_id(t, true, true, atom)?;
        let d = emitter.fresh();
        emitter.clauses.push(vec![-d, a0, a1]);
        emitter.clauses.push(vec![-d, -a0, -a1]);
        emitter.clauses.push(vec![d, -a0, a1]);
        emitter.clauses.push(vec![d, a0, -a1]);
        diffs.push(d);
    }
    let mut clause = guards.to_vec();
    clause.extend(diffs);
    emitter.clauses.push(clause);
    Ok(())
}

fn build_prefix_cnf(
    spec: &Spec,
    obs: &Obs,
    prefix: &[PrefixStepObs<'_>],
    check_init: bool,
) -> Result<CompiledCnf, TraceRefineError> {
    let prefix_len = prefix.len();
    if prefix_len == 0 {
        return Err(TraceRefineError::Error(
            "cannot build prefix CNF for empty prefix".to_owned(),
        ));
    }
    let steps = prefix_len - 1;
    let act_base_usize = prefix_len
        .checked_mul(spec.num_atoms)
        .and_then(|v| v.checked_add(1))
        .ok_or_else(|| TraceRefineError::Error("DIMACS variable count overflow".to_owned()))?;
    let act_base = checked_vid(act_base_usize).map_err(TraceRefineError::Error)?;
    let env = PrefixEnv {
        num_atoms: spec.num_atoms,
        num_actions: spec.actions.len(),
        act_base,
    };
    let next_id_usize = act_base_usize
        .checked_add(steps.saturating_mul(spec.actions.len()))
        .ok_or_else(|| TraceRefineError::Error("DIMACS variable count overflow".to_owned()))?;
    let next_id = checked_vid(next_id_usize).map_err(TraceRefineError::Error)?;
    let mut emitter = CnfEmitter::new(next_id, &env);

    // 1. Rules at every step (includes one-hot/exclusivity and written rules).
    for t in 0..prefix_len {
        for rule in &spec.rules {
            emitter
                .emit_implies(&[], &to_nnf(rule, false), t)
                .map_err(TraceRefineError::Error)?;
        }
    }

    // 2. Init at step 0.
    if check_init {
        for init in &spec.inits {
            emitter
                .emit_implies(&[], &to_nnf(init, false), 0)
                .map_err(TraceRefineError::Error)?;
        }
    }

    // 3. Observed variable assignments at every step.
    for (t, step_obs) in prefix.iter().enumerate() {
        for (vi, decl) in spec.decls.iter().enumerate() {
            if obs.hidden.contains(&vi) {
                continue;
            }
            let Some(&val_idx) = step_obs.image_state.get(vi) else {
                continue;
            };
            if decl.kind == DeclKind::Bool {
                if let Some(&slot) = decl.atom_slots.first() {
                    let lit = emitter
                        .env
                        .lit_id(t, val_idx == 1, false, slot)
                        .map_err(TraceRefineError::Error)?;
                    emitter.clauses.push(vec![lit]);
                }
            } else if let Some(&slot) = decl.atom_slots.get(val_idx as usize) {
                let lit = emitter
                    .env
                    .lit_id(t, true, false, slot)
                    .map_err(TraceRefineError::Error)?;
                emitter.clauses.push(vec![lit]);
            }
        }
    }

    // 4. Transitions between consecutive steps.
    for t in 0..steps {
        let next_obs = &prefix[t + 1];
        if next_obs.outcome == Outcome::Rejected {
            let Some(ai) = next_obs.action else {
                return Err(TraceRefineError::Error(format!(
                    "step {}: rejected step must name an action",
                    t + 1
                )));
            };
            let Some(act) = spec.actions.get(ai) else {
                return Err(TraceRefineError::Error(format!(
                    "internal error: unknown action index {ai}"
                )));
            };
            emit_state_eq(&mut emitter, t, spec.num_atoms, &[])
                .map_err(TraceRefineError::Error)?;
            emitter
                .emit_implies(&[], &to_nnf(&act.guard, true), t)
                .map_err(TraceRefineError::Error)?;
            continue;
        }

        // Applied step: exact step disjunction (`trace_refine.py:2523-2532`).
        let rank_decreased = obs.rank.is_none()
            || matches!((prefix[t].rank, next_obs.rank), (Some(p), Some(n)) if n < p);

        if let Some(ai) = next_obs.action {
            let Some(act) = spec.actions.get(ai) else {
                return Err(TraceRefineError::Error(format!(
                    "internal error: unknown action index {ai}"
                )));
            };
            let av = emitter.env.act_id(t, true, ai).map_err(TraceRefineError::Error)?;
            emitter.clauses.push(vec![av]);
            emitter
                .emit_implies(&[], &to_nnf(&act.guard, false), t)
                .map_err(TraceRefineError::Error)?;
            emitter
                .emit_implies(&[], &to_nnf(&act.effect, false), t)
                .map_err(TraceRefineError::Error)?;
            for tr in &spec.transitions {
                emitter
                    .emit_implies(&[], &to_nnf(tr, false), t)
                    .map_err(TraceRefineError::Error)?;
            }
            if !rank_decreased {
                emit_state_neq(&mut emitter, t, spec.num_atoms, &[])
                    .map_err(TraceRefineError::Error)?;
            }
        } else if spec.actions.is_empty() {
            if rank_decreased {
                let sel_trans = emitter.fresh();
                let sel_stut = emitter.fresh();
                emitter.clauses.push(vec![sel_trans, sel_stut]);
                emit_state_neq(&mut emitter, t, spec.num_atoms, &[-sel_trans])
                    .map_err(TraceRefineError::Error)?;
                for tr in &spec.transitions {
                    emitter
                        .emit_implies(&[-sel_trans], &to_nnf(tr, false), t)
                        .map_err(TraceRefineError::Error)?;
                }
                emit_state_eq(&mut emitter, t, spec.num_atoms, &[-sel_stut])
                    .map_err(TraceRefineError::Error)?;
            } else {
                emit_state_neq(&mut emitter, t, spec.num_atoms, &[])
                    .map_err(TraceRefineError::Error)?;
                for tr in &spec.transitions {
                    emitter
                        .emit_implies(&[], &to_nnf(tr, false), t)
                        .map_err(TraceRefineError::Error)?;
                }
            }
        } else {
            let mut choices: Vec<i32> = Vec::with_capacity(spec.actions.len() + 1);
            for (ai, act) in spec.actions.iter().enumerate() {
                let av = emitter.env.act_id(t, true, ai).map_err(TraceRefineError::Error)?;
                emitter
                    .emit_implies(&[-av], &to_nnf(&act.guard, false), t)
                    .map_err(TraceRefineError::Error)?;
                emitter
                    .emit_implies(&[-av], &to_nnf(&act.effect, false), t)
                    .map_err(TraceRefineError::Error)?;
                for tr in &spec.transitions {
                    emitter
                        .emit_implies(&[-av], &to_nnf(tr, false), t)
                        .map_err(TraceRefineError::Error)?;
                }
                if !rank_decreased {
                    emit_state_neq(&mut emitter, t, spec.num_atoms, &[-av])
                        .map_err(TraceRefineError::Error)?;
                }
                choices.push(av);
            }
            if rank_decreased {
                let stut = emitter.fresh();
                emit_state_eq(&mut emitter, t, spec.num_atoms, &[-stut])
                    .map_err(TraceRefineError::Error)?;
                choices.push(stut);
            }
            emitter.clauses.push(choices);
        }
    }

    let num_vars = (emitter.next_id - 1).max(0) as usize;
    Ok(CompiledCnf {
        steps,
        num_atoms: spec.num_atoms,
        num_vars,
        clauses: emitter.clauses,
        loop_vars: Vec::new(),
    })
}

/// Concrete SAT replay check per `[Q6]`: `assignment[v - 1]` is the truth value of DIMACS var `v`.
fn verify_sat_replay(
    cnf: &CompiledCnf,
    assignment: &[bool],
    model: &RefineModel<'_>,
    obs: &Obs,
    prefix: &[PrefixStepObs<'_>],
    check_init: bool,
) -> Result<(), String> {
    if assignment.len() < cnf.num_vars {
        return Err(format!(
            "SAT assignment length {} < num_vars {}",
            assignment.len(),
            cnf.num_vars
        ));
    }
    for (ci, clause) in cnf.clauses.iter().enumerate() {
        let satisfied = clause.iter().any(|&lit| {
            let var = lit.unsigned_abs() as usize;
            if var == 0 {
                return false;
            }
            assignment
                .get(var - 1)
                .is_some_and(|&val| val == (lit > 0))
        });
        if !satisfied {
            return Err(format!("clause {ci} is falsified by SAT assignment"));
        }
    }

    // Decode concrete abstract states from 0-indexed DIMACS assignment.
    let mut states: Vec<Vec<u32>> = Vec::with_capacity(prefix.len());
    for (t, step_obs) in prefix.iter().enumerate() {
        let base = t * cnf.num_atoms;
        let mut st = vec![0u32; model.spec.decls.len()];
        for (vi, decl) in model.spec.decls.iter().enumerate() {
            if decl.kind == DeclKind::Bool {
                let slot = *decl.atom_slots.first().ok_or_else(|| {
                    format!("step {t}: bool decl '{}' has no atom slot", decl.name)
                })?;
                let vid = base + slot + 1;
                st[vi] = u32::from(
                    *assignment
                        .get(vid - 1)
                        .ok_or_else(|| format!("step {t}: missing assignment for var {vid}"))?,
                );
            } else {
                let mut picked = None;
                let mut count = 0usize;
                for (val_i, &slot) in decl.atom_slots.iter().enumerate() {
                    let vid = base + slot + 1;
                    let is_true = *assignment
                        .get(vid - 1)
                        .ok_or_else(|| format!("step {t}: missing assignment for var {vid}"))?;
                    if is_true {
                        count += 1;
                        picked = Some(val_i as u32);
                    }
                }
                if count != 1 {
                    return Err(format!(
                        "step {t}: decl '{}' has {count} values set in SAT model",
                        decl.name
                    ));
                }
                st[vi] = picked.ok_or_else(|| format!("step {t}: empty pick"))?;
            }
            if !obs.hidden.contains(&vi) && step_obs.image_state.get(vi) != Some(&st[vi]) {
                return Err(format!(
                    "step {t}: SAT model disagrees with observation on '{}'",
                    model.names.vars.get(vi).map(String::as_str).unwrap_or(&decl.name)
                ));
            }
        }
        if !model.rules_hold(&st) {
            return Err(format!("step {t}: SAT model violates assume/rule"));
        }
        states.push(st);
    }
    if check_init && !states.is_empty() && !model.init_holds(&states[0]) {
        return Err("step 0: SAT model violates init".to_owned());
    }
    for t in 0..prefix.len().saturating_sub(1) {
        let s = &states[t];
        let next = &states[t + 1];
        let next_obs = &prefix[t + 1];
        let rank_decreased = obs.rank.is_none()
            || matches!((prefix[t].rank, next_obs.rank), (Some(p), Some(n)) if n < p);
        if next_obs.outcome == Outcome::Rejected {
            let Some(ai) = next_obs.action else {
                return Err(format!("step {}: rejected step missing action", t + 1));
            };
            if s != next {
                return Err(format!("step {}: SAT model changed state on rejected step", t + 1));
            }
            if model.guard_holds(ai, s) {
                return Err(format!(
                    "step {}: SAT model has guard true on rejected step",
                    t + 1
                ));
            }
        } else {
            let ok = if let Some(ai) = next_obs.action {
                model.guard_holds(ai, s)
                    && model.effect_holds(ai, s, next)
                    && model.transitions_hold(s, next)
                    && (s != next || rank_decreased)
            } else if model.actions.is_empty() {
                (s == next && rank_decreased) || (s != next && model.transitions_hold(s, next))
            } else {
                let stut = s == next && rank_decreased;
                let any_act = model.transitions_hold(s, next)
                    && (0..model.actions.len()).any(|ai| {
                        model.guard_holds(ai, s)
                            && model.effect_holds(ai, s, next)
                            && (s != next || rank_decreased)
                    });
                stut || any_act
            };
            if !ok {
                return Err(format!(
                    "step {}: SAT model transition is not explained by spec",
                    t + 1
                ));
            }
        }
    }
    Ok(())
}

// ------------------------------------------------------------------ Single trace refinement ([Q5]-[Q8])

struct Edge {
    from: usize,
    to: usize,
    labels: Vec<String>,
    internal_labels: Vec<String>,
}

struct ProjectedStep {
    image: Image,
    raw: PyVal,
    action_idx: Option<usize>,
    action_name: Option<String>,
    outcome: Outcome,
}

struct SingleTraceOutcome {
    result: TraceResult,
    forbid_possible_warnings: Vec<String>,
    unique_states: Vec<Vec<u32>>,
    unique_edges: Vec<(Vec<u32>, Vec<u32>)>,
    staged_cert: Option<(String, Vec<u8>, Vec<u8>)>,
}

fn format_belief_sample(model: &RefineModel<'_>, belief: &[Vec<u32>]) -> Option<Vec<BTreeMap<String, PyVal>>> {
    if belief.is_empty() {
        return None;
    }
    Some(
        belief
            .iter()
            .take(MAX_REPORTED_BELIEF)
            .map(|s| model.state_map(s, false))
            .collect(),
    )
}

fn maybe_certify_violation(
    trace_index: usize,
    req: &RefineRequest,
    model: &RefineModel<'_>,
    obs: &Obs,
    projected: &[ProjectedStep],
    reason: ReasonCode,
    failing_prefix_len: usize,
    certifier: &dyn KernelCertifier,
) -> Result<(Option<CertificateInfo>, bool, Option<(String, Vec<u8>, Vec<u8>)>), TraceRefineError> {
    let Some(_cert_dir) = req.certificate_dir.as_deref() else {
        return Ok((None, false, None));
    };
    if !reason.is_certifiable() {
        return Ok((
            Some(CertificateInfo {
                status: CertificateStatus::NotApplicable,
                detail: format!("reason {} does not produce a prefix UNSAT proof obligation", reason.as_str()),
                claim: None,
                cnf: None,
                drat: None,
                prefix_length: Some(failing_prefix_len),
                num_vars: None,
                num_clauses: None,
                cross_check: None,
                trusted: None,
            }),
            false,
            None,
        ));
    }

    let obs_prefix: Vec<PrefixStepObs<'_>> = projected
        .iter()
        .take(failing_prefix_len)
        .map(|ps| PrefixStepObs {
            image_state: &ps.image.state,
            rank: ps.image.rank,
            action: ps.action_idx,
            outcome: ps.outcome,
        })
        .collect();

    let mut cross_check_note: Option<String> = None;
    if failing_prefix_len >= 2 {
        let shorter = &obs_prefix[..failing_prefix_len - 1];
        let sat_cnf = build_prefix_cnf(model.spec, obs, shorter, req.check_init)?;
        match certifier.check_sat(&sat_cnf)? {
            KernelSatResult::Unsat => {
                return Err(TraceRefineError::Error(format!(
                    "encoder/checker disagreement: explainable prefix of length {} was reported UNSAT",
                    failing_prefix_len - 1
                )));
            }
            KernelSatResult::Sat(assignment) => {
                if let Err(reason_msg) =
                    verify_sat_replay(&sat_cnf, &assignment, model, obs, shorter, req.check_init)
                {
                    return Err(TraceRefineError::Error(format!(
                        "encoder/checker disagreement on prefix length {}: {reason_msg}",
                        failing_prefix_len - 1
                    )));
                }
                cross_check_note = Some(format!(
                    "prefix length {} SAT and concretely replayed",
                    failing_prefix_len - 1
                ));
            }
        }
    }

    let unsat_cnf = build_prefix_cnf(model.spec, obs, &obs_prefix, req.check_init)?;
    let num_vars = unsat_cnf.num_vars;
    let num_clauses = unsat_cnf.clauses.len();
    match certifier.certify_unsat(&unsat_cnf)? {
        KernelCertResult::Accepted {
            cnf_bytes,
            drat_bytes,
        } => {
            let stem = format!("trace{trace_index}");
            Ok((
                Some(CertificateInfo {
                    status: CertificateStatus::KernelAccepted,
                    detail: "DRAT proof accepted by xiryu-kernel".to_owned(),
                    claim: Some(format!(
                        "no abstract execution explains prefix length {failing_prefix_len}"
                    )),
                    cnf: None,
                    drat: None,
                    prefix_length: Some(failing_prefix_len),
                    num_vars: Some(num_vars),
                    num_clauses: Some(num_clauses),
                    cross_check: cross_check_note,
                    trusted: Some("xiryu-kernel DRAT checker".to_owned()),
                }),
                false,
                Some((stem, cnf_bytes, drat_bytes)),
            ))
        }
        KernelCertResult::Rejected { detail } => Ok((
            Some(CertificateInfo {
                status: CertificateStatus::KernelRejected,
                detail,
                claim: Some(format!(
                    "no abstract execution explains prefix length {failing_prefix_len}"
                )),
                cnf: None,
                drat: None,
                prefix_length: Some(failing_prefix_len),
                num_vars: Some(num_vars),
                num_clauses: Some(num_clauses),
                cross_check: cross_check_note,
                trusted: Some("xiryu-kernel DRAT checker".to_owned()),
            }),
            true,
            None,
        )),
    }
}

fn find_near_miss(
    model: &RefineModel<'_>,
    prev_belief: &[Vec<u32>],
    cands: &[Vec<u32>],
    action_idx: Option<usize>,
    stutter_ok: bool,
) -> Option<NearMiss> {
    if prev_belief.is_empty() || cands.is_empty() || model.actions.is_empty() {
        return None;
    }
    let act_indices: Vec<usize> = match action_idx {
        Some(ai) if ai < model.actions.len() => vec![ai],
        Some(_) => return None,
        None => (0..model.actions.len()).collect(),
    };
    let mut best: Option<(
        usize,
        usize,
        &Vec<u32>,
        &Vec<u32>,
        Vec<String>,
        Vec<String>,
        Vec<String>,
        Vec<String>,
        bool,
    )> = None;
    let mut budget: isize = MAX_NEAR_MISS_PAIRS as isize;
    let mut truncated = false;

    for s in prev_belief.iter().take(MAX_REPORTED_BELIEF) {
        for &ai in &act_indices {
            let act = &model.actions[ai];
            let g_fail: Vec<String> = act
                .guard_conjuncts
                .iter()
                .filter(|(f, _)| !f.holds(s, s))
                .map(|(_, txt)| txt.clone())
                .collect();
            for c in cands {
                budget -= 1;
                if budget < 0 {
                    truncated = true;
                    break;
                }
                let e_fail: Vec<String> = act
                    .effect_conjuncts
                    .iter()
                    .filter(|(f, _)| !f.holds(s, c))
                    .map(|(_, txt)| txt.clone())
                    .collect();
                let f_fail: Vec<String> = act
                    .frame_vars
                    .iter()
                    .filter(|&&v| s.get(v) != c.get(v))
                    .filter_map(|&v| model.names.vars.get(v).cloned())
                    .collect();
                let t_fail: Vec<String> = model
                    .trans_conjuncts
                    .iter()
                    .filter(|(f, _)| !f.holds(s, c))
                    .map(|(_, txt)| txt.clone())
                    .collect();
                let blocked = s == c && !stutter_ok;
                let score = g_fail.len()
                    + e_fail.len()
                    + f_fail.len()
                    + t_fail.len()
                    + usize::from(blocked);
                if best.as_ref().is_none_or(|b| score < b.0) {
                    best = Some((score, ai, s, c, g_fail.clone(), e_fail, f_fail, t_fail, blocked));
                }
            }
            if truncated {
                break;
            }
        }
        if truncated {
            break;
        }
    }

    let (score, ai, from, to, failing_guard, failing_effect, frame_violations, failing_trans, blocked) =
        best?;
    let action_name = model
        .names
        .actions
        .get(ai)
        .cloned()
        .unwrap_or_else(|| STUTTER_LABEL.to_owned());
    Some(NearMiss {
        action: action_name,
        mismatches: score,
        from: model.state_map(from, false),
        to: model.state_map(to, false),
        failing_guard,
        failing_effect,
        frame_violations,
        failing_trans,
        stutter_without_rank_decrease: blocked,
        searched: if truncated {
            "truncated".to_owned()
        } else {
            "complete over the reported belief sample".to_owned()
        },
    })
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

fn build_prefix_steps(
    model: &RefineModel<'_>,
    projected: &[ProjectedStep],
    layers: &[Vec<Vec<u32>>],
    forward_belief_sizes: &[usize],
    edges: &[Vec<Edge>],
) -> Vec<StepRecord> {
    let prefix_len = layers.len();
    if prefix_len == 0 {
        return Vec::new();
    }
    let mut alive_masks: Vec<Vec<bool>> = layers.iter().map(|l| vec![false; l.len()]).collect();
    if let Some(last) = alive_masks.last_mut() {
        for flag in last.iter_mut() {
            *flag = true;
        }
    }
    let mut pruned_edges: Vec<Vec<(usize, usize, Vec<String>, Vec<String>)>> =
        vec![Vec::new(); prefix_len];
    for t in (1..prefix_len).rev() {
        let to_alive = alive_masks[t].clone();
        for e in &edges[t] {
            if to_alive.get(e.to).copied().unwrap_or(false) {
                if let Some(f) = alive_masks[t - 1].get_mut(e.from) {
                    *f = true;
                }
                pruned_edges[t].push((e.from, e.to, e.labels.clone(), e.internal_labels.clone()));
            }
        }
    }
    let mut steps = Vec::with_capacity(prefix_len);
    for t in 0..prefix_len {
        let surviving: Vec<&Vec<u32>> = layers[t]
            .iter()
            .enumerate()
            .filter_map(|(i, s)| alive_masks[t].get(i).copied().unwrap_or(false).then_some(s))
            .collect();
        let mut pub_labels: BTreeSet<String> = BTreeSet::new();
        let mut int_labels: BTreeSet<String> = BTreeSet::new();
        for (_, _, ls, ils) in &pruned_edges[t] {
            for l in ls {
                pub_labels.insert(l.clone());
            }
            for l in ils {
                int_labels.insert(l.clone());
            }
        }
        let explanations: Vec<String> = pub_labels.into_iter().collect();
        let int_explanations: Vec<String> = int_labels.into_iter().collect();
        let certain_label = (explanations.len() == 1).then(|| explanations[0].clone());
        let int_certain = (int_explanations.len() == 1).then(|| int_explanations[0].clone());
        let explained_size = surviving.len();
        let abstract_state = (explained_size == 1).then(|| model.state_map(surviving[0], false));
        let ps = &projected[t];
        steps.push(StepRecord {
            index: t,
            action: ps.action_name.clone(),
            outcome: ps.outcome,
            observed: model.state_map(&ps.image.state, true),
            ghost: ghosts_map(&ps.image.ghosts),
            rank: ps.image.rank,
            belief_size: forward_belief_sizes[t],
            explained_belief_size: explained_size,
            abstract_state,
            explanations,
            certain_label,
            internal: StepInternal {
                action: ps.action_idx.map(|ai| model.spec.actions[ai].name.clone()),
                explanations: int_explanations,
                certain_label: int_certain,
            },
        });
    }
    steps
}

fn invalid_trace_result(
    trace_name: String,
    partition: Option<PyVal>,
    reason: Option<ReasonCode>,
    item: Option<String>,
    failed_step: Option<usize>,
    detail: String,
    outcome: Outcome,
    steps: Vec<StepRecord>,
) -> SingleTraceOutcome {
    SingleTraceOutcome {
        result: TraceResult {
            trace: trace_name,
            partition,
            status: TraceRefineStatus::InvalidTrace,
            reason_code: reason,
            failed_step,
            failing_prefix_length: failed_step.map(|s| s + 1),
            diagnostic: Some(Diagnostic {
                detail,
                item,
                action: None,
                observed: None,
                prev_belief_size: None,
                prev_belief_sample: None,
                explanation_sample: None,
                outcome,
                diff: BTreeMap::new(),
                near_miss: None,
            }),
            property_warnings: Vec::new(),
            certificate: None,
            steps,
        },
        forbid_possible_warnings: Vec::new(),
        unique_states: Vec::new(),
        unique_edges: Vec::new(),
        staged_cert: None,
    }
}

fn violation_outcome(
    trace_index: usize,
    trace_name: String,
    partition: Option<PyVal>,
    reason: ReasonCode,
    failed_step: usize,
    diagnostic: Diagnostic,
    req: &RefineRequest,
    model: &RefineModel<'_>,
    obs: &Obs,
    projected: &[ProjectedStep],
    steps: Vec<StepRecord>,
    certifier: &dyn KernelCertifier,
    _sink: &dyn ReportSink,
) -> Result<SingleTraceOutcome, TraceRefineError> {
    let failing_prefix_len = failed_step + 1;
    let (certificate, rejected, staged_cert) = maybe_certify_violation(
        trace_index,
        req,
        model,
        obs,
        projected,
        reason,
        failing_prefix_len,
        certifier,
    )?;
    let status = if rejected {
        TraceRefineStatus::Rejected
    } else {
        TraceRefineStatus::RefinementViolated
    };
    Ok(SingleTraceOutcome {
        result: TraceResult {
            trace: trace_name,
            partition,
            status,
            reason_code: Some(reason),
            failed_step: Some(failed_step),
            failing_prefix_length: Some(failing_prefix_len),
            diagnostic: Some(diagnostic),
            property_warnings: Vec::new(),
            certificate,
            steps,
        },
        forbid_possible_warnings: Vec::new(),
        unique_states: Vec::new(),
        unique_edges: Vec::new(),
        staged_cert,
    })
}

fn check_single_trace(
    trace_index: usize,
    trace_name: String,
    partition: Option<PyVal>,
    raw_steps: Vec<RawTraceStep>,
    req: &RefineRequest,
    model: &RefineModel<'_>,
    obs: &Obs,
    extra: &ObsExtra,
    leaf_counts: &mut LeafCounts,
    certifier: &dyn KernelCertifier,
    sink: &dyn ReportSink,
) -> Result<SingleTraceOutcome, TraceRefineError> {
    if raw_steps.is_empty() {
        return Err(TraceRefineError::Error(format!(
            "{trace_name}: trace contains no steps"
        )));
    }
    if raw_steps[0].outcome != Outcome::Applied {
        return Err(TraceRefineError::Error(format!(
            "{trace_name}: step 0 must have outcome 'applied'"
        )));
    }
    if raw_steps[0].action.is_some() {
        return Err(TraceRefineError::Error(format!(
            "{trace_name}: step 0 must not specify an `action`"
        )));
    }

    let n = raw_steps.len();
    let mut projected: Vec<ProjectedStep> = Vec::with_capacity(n);
    let mut layers: Vec<Vec<Vec<u32>>> = Vec::with_capacity(n);
    let mut forward_belief_sizes: Vec<usize> = Vec::with_capacity(n);
    let mut edges: Vec<Vec<Edge>> = Vec::with_capacity(n);
    edges.push(Vec::new()); // no incoming edges at step 0

    let mut pair_checks = 0usize;

    for (t, step) in raw_steps.into_iter().enumerate() {
        let at = format!("{trace_name} step {t}");

        // [Q7]: outcome "error" is an immediate REFINEMENT_VIOLATED without projecting the snapshot.
        if step.outcome == Outcome::Error {
            let prev_belief = layers.last().map(Vec::as_slice).unwrap_or(&[]);
            let diag = Diagnostic {
                detail: format!("{at}: trace reported outcome 'error'"),
                item: None,
                action: step.action,
                observed: None,
                prev_belief_size: (!prev_belief.is_empty()).then_some(prev_belief.len()),
                prev_belief_sample: format_belief_sample(model, prev_belief),
                explanation_sample: None,
                outcome: Outcome::Error,
                diff: BTreeMap::new(),
                near_miss: None,
            };
            return violation_outcome(
                trace_index,
                trace_name,
                partition,
                ReasonCode::OutcomeError,
                t,
                diag,
                req,
                model,
                obs,
                &projected,
                build_prefix_steps(model, &projected, &layers, &forward_belief_sizes, &edges),
                certifier,
                sink,
            );
        }

        let prev_ref = projected.last().map(|p| (&p.raw, &p.image.ghosts));
        let image = match obs.project(&step.state, prev_ref, model.names, &at) {
            Ok(img) => {
                extra.count_leaves(&step.state, leaf_counts);
                img
            }
            Err(Miss::Step(code, detail)) => {
                let rc = if code == "UNMAPPED_FIELD" {
                    ReasonCode::UnmappedField
                } else {
                    ReasonCode::MapNotTotal
                };
                let item = diagnostic_item_for_miss(code, &detail);
                let prefix_steps =
                    build_prefix_steps(model, &projected, &layers, &forward_belief_sizes, &edges);
                return Ok(invalid_trace_result(
                    trace_name,
                    partition,
                    Some(rc),
                    Some(item),
                    Some(t),
                    detail,
                    step.outcome,
                    prefix_steps,
                ));
            }
            Err(Miss::Error(m)) => return Err(TraceRefineError::Error(m)),
        };

        let action_idx = match &step.action {
            None => None,
            Some(name) => match model.names.action_in.get(name) {
                Some(&ai) => Some(ai),
                None => {
                    let prefix_steps = build_prefix_steps(
                        model,
                        &projected,
                        &layers,
                        &forward_belief_sizes,
                        &edges,
                    );
                    return Ok(invalid_trace_result(
                        trace_name,
                        partition,
                        Some(ReasonCode::MapNotTotal),
                        Some("action".to_owned()),
                        Some(t),
                        format!("undeclared action '{name}'"),
                        step.outcome,
                        prefix_steps,
                    ));
                }
            },
        };
        let canonical_action = action_idx
            .and_then(|ai| model.names.actions.get(ai).cloned())
            .or_else(|| step.action.clone());

        let cur_rank = image.rank;
        let obs_map = model.state_map(&image.state, true);
        let prev_belief_opt = layers.last().cloned();
        let prev_rank = projected.last().and_then(|p| p.image.rank);

        projected.push(ProjectedStep {
            image,
            raw: step.state,
            action_idx,
            action_name: canonical_action.clone(),
            outcome: step.outcome,
        });

        // Rank non-negativity check.
        if let Some(r) = cur_rank.filter(|r| *r < 0) {
            let diag = Diagnostic {
                detail: format!("{at}: rank = {r} < 0 (RankNonNeg)"),
                item: Some("rank".to_owned()),
                action: canonical_action,
                observed: Some(obs_map),
                prev_belief_size: prev_belief_opt.as_ref().map(Vec::len),
                prev_belief_sample: prev_belief_opt
                    .as_deref()
                    .and_then(|b| format_belief_sample(model, b)),
                explanation_sample: None,
                outcome: step.outcome,
                diff: BTreeMap::new(),
                near_miss: None,
            };
            return violation_outcome(
                trace_index,
                trace_name,
                partition,
                ReasonCode::RankNegative,
                t,
                diag,
                req,
                model,
                obs,
                &projected,
                build_prefix_steps(model, &projected, &layers, &forward_belief_sizes, &edges),
                certifier,
                sink,
            );
        }

        let cur_image_state = &projected[t].image.state;
        let mut cands = model.candidates(cur_image_state);
        if cands.is_empty() {
            let diag = Diagnostic {
                detail: format!(
                    "{at}: no abstract state consistent with observation satisfies assume/rule"
                ),
                item: None,
                action: canonical_action,
                observed: Some(obs_map),
                prev_belief_size: prev_belief_opt.as_ref().map(Vec::len),
                prev_belief_sample: prev_belief_opt
                    .as_deref()
                    .and_then(|b| format_belief_sample(model, b)),
                explanation_sample: None,
                outcome: step.outcome,
                diff: BTreeMap::new(),
                near_miss: None,
            };
            return violation_outcome(
                trace_index,
                trace_name,
                partition,
                ReasonCode::AssumeViolated,
                t,
                diag,
                req,
                model,
                obs,
                &projected,
                build_prefix_steps(model, &projected, &layers, &forward_belief_sizes, &edges),
                certifier,
                sink,
            );
        }

        if t == 0 {
            if req.check_init {
                cands.retain(|s| model.init_holds(s));
                if cands.is_empty() {
                    let diag = Diagnostic {
                        detail: format!(
                            "{at}: no abstract state consistent with observation satisfies init"
                        ),
                        item: None,
                        action: None,
                        observed: Some(obs_map),
                        prev_belief_size: None,
                        prev_belief_sample: None,
                        explanation_sample: None,
                        outcome: Outcome::Applied,
                        diff: BTreeMap::new(),
                        near_miss: None,
                    };
                    return violation_outcome(
                        trace_index,
                        trace_name,
                        partition,
                        ReasonCode::InitViolated,
                        0,
                        diag,
                        req,
                        model,
                        obs,
                        &projected,
                        build_prefix_steps(model, &projected, &layers, &forward_belief_sizes, &edges),
                        certifier,
                        sink,
                    );
                }
            }
            forward_belief_sizes.push(cands.len());
            layers.push(cands);
            continue;
        }

        let prev_belief = &layers[t - 1];
        let rank_decreased = obs.rank.is_none()
            || matches!((prev_rank, cur_rank), (Some(p), Some(nv)) if nv < p);
        let rank_increased = obs.rank.is_some()
            && matches!((prev_rank, cur_rank), (Some(p), Some(nv)) if nv > p);

        let mut step_edges: Vec<Edge> = Vec::new();
        let mut reachable_to = vec![false; cands.len()];

        if step.outcome == Outcome::Rejected {
            let mut same_pairs: Vec<(usize, usize)> = Vec::new();
            for (fi, s) in prev_belief.iter().enumerate() {
                for (ti, c) in cands.iter().enumerate() {
                    pair_checks += 1;
                    if pair_checks > MAX_PAIR_CHECKS {
                        return Err(TraceRefineError::Error(format!(
                            "{trace_name}: exceeded {MAX_PAIR_CHECKS} belief state-pair checks"
                        )));
                    }
                    if s == c {
                        same_pairs.push((fi, ti));
                    }
                }
            }
            if same_pairs.is_empty() {
                let diff = model.state_diff(&prev_belief[0], &cands[0]);
                let diag = Diagnostic {
                    detail: format!("{at}: rejected step changed the abstract state"),
                    item: None,
                    action: canonical_action,
                    observed: Some(obs_map),
                    prev_belief_size: Some(prev_belief.len()),
                    prev_belief_sample: format_belief_sample(model, prev_belief),
                    explanation_sample: None,
                    outcome: Outcome::Rejected,
                    diff,
                    near_miss: None,
                };
                return violation_outcome(
                    trace_index,
                    trace_name,
                    partition,
                    ReasonCode::RejectedStateChanged,
                    t,
                    diag,
                    req,
                    model,
                    obs,
                    &projected,
                    build_prefix_steps(model, &projected, &layers, &forward_belief_sizes, &edges),
                    certifier,
                    sink,
                );
            }
            if rank_increased {
                let diag = Diagnostic {
                    detail: format!(
                        "{at}: rejected step increased rank ({prev_rank:?} -> {cur_rank:?})"
                    ),
                    item: Some("rank".to_owned()),
                    action: canonical_action,
                    observed: Some(obs_map),
                    prev_belief_size: Some(prev_belief.len()),
                    prev_belief_sample: format_belief_sample(model, prev_belief),
                    explanation_sample: None,
                    outcome: Outcome::Rejected,
                    diff: BTreeMap::new(),
                    near_miss: None,
                };
                return violation_outcome(
                    trace_index,
                    trace_name,
                    partition,
                    ReasonCode::RejectedRankIncreased,
                    t,
                    diag,
                    req,
                    model,
                    obs,
                    &projected,
                    build_prefix_steps(model, &projected, &layers, &forward_belief_sizes, &edges),
                    certifier,
                    sink,
                );
            }
            for (fi, ti) in same_pairs {
                if let Some(ai) = action_idx {
                    if model.guard_holds(ai, &prev_belief[fi]) {
                        continue;
                    }
                }
                reachable_to[ti] = true;
                step_edges.push(Edge {
                    from: fi,
                    to: ti,
                    labels: vec![REJECTED_LABEL.to_owned()],
                    internal_labels: vec![REJECTED_LABEL.to_owned()],
                });
            }
            if step_edges.is_empty() {
                let act_label = canonical_action.clone().unwrap_or_default();
                let diag = Diagnostic {
                    detail: format!(
                        "{at}: step rejected, but spec guard of `{act_label}` holds in every surviving belief state"
                    ),
                    item: None,
                    action: canonical_action,
                    observed: Some(obs_map),
                    prev_belief_size: Some(prev_belief.len()),
                    prev_belief_sample: format_belief_sample(model, prev_belief),
                    explanation_sample: None,
                    outcome: Outcome::Rejected,
                    diff: BTreeMap::new(),
                    near_miss: None,
                };
                return violation_outcome(
                    trace_index,
                    trace_name,
                    partition,
                    ReasonCode::RejectionGuardTrue,
                    t,
                    diag,
                    req,
                    model,
                    obs,
                    &projected,
                    build_prefix_steps(model, &projected, &layers, &forward_belief_sizes, &edges),
                    certifier,
                    sink,
                );
            }
        } else if let Some(ai) = action_idx {
            let enabled: Vec<usize> = (0..prev_belief.len())
                .filter(|&fi| model.guard_holds(ai, &prev_belief[fi]))
                .collect();
            if enabled.is_empty() {
                let act_label = model.names.actions[ai].clone();
                let near_miss = find_near_miss(model, prev_belief, &cands, Some(ai), rank_decreased);
                let diag = Diagnostic {
                    detail: format!(
                        "guard of `{act_label}` is false in every belief state at step {}",
                        t - 1
                    ),
                    item: None,
                    action: canonical_action,
                    observed: Some(obs_map),
                    prev_belief_size: Some(prev_belief.len()),
                    prev_belief_sample: format_belief_sample(model, prev_belief),
                    explanation_sample: None,
                    outcome: Outcome::Applied,
                    diff: BTreeMap::new(),
                    near_miss,
                };
                return violation_outcome(
                    trace_index,
                    trace_name,
                    partition,
                    ReasonCode::GuardFalse,
                    t,
                    diag,
                    req,
                    model,
                    obs,
                    &projected,
                    build_prefix_steps(model, &projected, &layers, &forward_belief_sizes, &edges),
                    certifier,
                    sink,
                );
            }
            let mut stutter_blocked = false;
            let pub_lbl = model.names.actions[ai].clone();
            let int_lbl = model.spec.actions[ai].name.clone();
            for &fi in &enabled {
                let s = &prev_belief[fi];
                for (ti, c) in cands.iter().enumerate() {
                    pair_checks += 1;
                    if pair_checks > MAX_PAIR_CHECKS {
                        return Err(TraceRefineError::Error(format!(
                            "{trace_name}: exceeded {MAX_PAIR_CHECKS} belief state-pair checks"
                        )));
                    }
                    if model.effect_holds(ai, s, c) && model.transitions_hold(s, c) {
                        if s == c && !rank_decreased {
                            stutter_blocked = true;
                            continue;
                        }
                        reachable_to[ti] = true;
                        step_edges.push(Edge {
                            from: fi,
                            to: ti,
                            labels: vec![pub_lbl.clone()],
                            internal_labels: vec![int_lbl.clone()],
                        });
                    }
                }
            }
            if step_edges.is_empty() {
                let (rc, detail) = if stutter_blocked {
                    (
                        ReasonCode::StutterNotDecreasing,
                        format!(
                            "step {} -> {t}: abstract state unchanged but rank did not decrease ({prev_rank:?} -> {cur_rank:?})",
                            t - 1
                        ),
                    )
                } else {
                    (
                        ReasonCode::EffectMismatch,
                        format!(
                            "step {} -> {t} does not match `{pub_lbl}` effect, auto-frame, or `trans`",
                            t - 1
                        ),
                    )
                };
                let diff = model.state_diff(&prev_belief[enabled[0]], &cands[0]);
                let near_miss = find_near_miss(model, prev_belief, &cands, Some(ai), rank_decreased);
                let diag = Diagnostic {
                    detail,
                    item: None,
                    action: canonical_action,
                    observed: Some(obs_map),
                    prev_belief_size: Some(prev_belief.len()),
                    prev_belief_sample: format_belief_sample(model, prev_belief),
                    explanation_sample: None,
                    outcome: Outcome::Applied,
                    diff,
                    near_miss,
                };
                return violation_outcome(
                    trace_index,
                    trace_name,
                    partition,
                    rc,
                    t,
                    diag,
                    req,
                    model,
                    obs,
                    &projected,
                    build_prefix_steps(model, &projected, &layers, &forward_belief_sizes, &edges),
                    certifier,
                    sink,
                );
            }
        } else {
            let mut stutter_blocked = false;
            for (fi, s) in prev_belief.iter().enumerate() {
                for (ti, c) in cands.iter().enumerate() {
                    pair_checks += 1;
                    if pair_checks > MAX_PAIR_CHECKS {
                        return Err(TraceRefineError::Error(format!(
                            "{trace_name}: exceeded {MAX_PAIR_CHECKS} belief state-pair checks"
                        )));
                    }
                    let mut labels = Vec::new();
                    let mut internal_labels = Vec::new();
                    if model.actions.is_empty() {
                        if s == c {
                            if rank_decreased {
                                labels.push(STUTTER_LABEL.to_owned());
                                internal_labels.push(STUTTER_LABEL.to_owned());
                            } else {
                                stutter_blocked = true;
                            }
                        } else if model.transitions_hold(s, c) {
                            labels.push(TRANS_LABEL.to_owned());
                            internal_labels.push(TRANS_LABEL.to_owned());
                        }
                    } else {
                        if model.transitions_hold(s, c) {
                            for ai in 0..model.actions.len() {
                                if model.guard_holds(ai, s) && model.effect_holds(ai, s, c) {
                                    if s == c && !rank_decreased {
                                        stutter_blocked = true;
                                        continue;
                                    }
                                    labels.push(model.names.actions[ai].clone());
                                    internal_labels.push(model.spec.actions[ai].name.clone());
                                }
                            }
                        }
                        if s == c {
                            if rank_decreased {
                                labels.push(STUTTER_LABEL.to_owned());
                                internal_labels.push(STUTTER_LABEL.to_owned());
                            } else {
                                stutter_blocked = true;
                            }
                        }
                    }
                    if !labels.is_empty() {
                        reachable_to[ti] = true;
                        step_edges.push(Edge {
                            from: fi,
                            to: ti,
                            labels,
                            internal_labels,
                        });
                    }
                }
            }
            if step_edges.is_empty() {
                let (rc, detail) = if stutter_blocked {
                    (
                        ReasonCode::StutterNotDecreasing,
                        format!(
                            "step {} -> {t}: abstract state unchanged but rank did not decrease ({prev_rank:?} -> {cur_rank:?})",
                            t - 1
                        ),
                    )
                } else {
                    (
                        ReasonCode::NoMatchingTransition,
                        format!(
                            "step {} -> {t}: no action, transition, or valid stutter explains this step",
                            t - 1
                        ),
                    )
                };
                let diff = model.state_diff(&prev_belief[0], &cands[0]);
                let near_miss = find_near_miss(model, prev_belief, &cands, None, rank_decreased);
                let diag = Diagnostic {
                    detail,
                    item: None,
                    action: None,
                    observed: Some(obs_map),
                    prev_belief_size: Some(prev_belief.len()),
                    prev_belief_sample: format_belief_sample(model, prev_belief),
                    explanation_sample: None,
                    outcome: Outcome::Applied,
                    diff,
                    near_miss,
                };
                return violation_outcome(
                    trace_index,
                    trace_name,
                    partition,
                    rc,
                    t,
                    diag,
                    req,
                    model,
                    obs,
                    &projected,
                    build_prefix_steps(model, &projected, &layers, &forward_belief_sizes, &edges),
                    certifier,
                    sink,
                );
            }
        }

        // Compact surviving states at step `t`.
        let mut remap = vec![usize::MAX; cands.len()];
        let mut next_layer = Vec::new();
        for (ti, c) in cands.into_iter().enumerate() {
            if reachable_to[ti] {
                remap[ti] = next_layer.len();
                next_layer.push(c);
            }
        }
        for e in &mut step_edges {
            e.to = remap[e.to];
        }
        forward_belief_sizes.push(next_layer.len());
        layers.push(next_layer);
        edges.push(step_edges);
    }

    // Backward pruning: keep only states and edges on complete explanations.
    let mut alive_masks: Vec<Vec<bool>> = layers.iter().map(|l| vec![false; l.len()]).collect();
    if let Some(last) = alive_masks.last_mut() {
        for flag in last.iter_mut() {
            *flag = true;
        }
    }
    for t in (1..n).rev() {
        let to_alive = alive_masks[t].clone();
        let mut kept = Vec::new();
        for e in edges[t].drain(..) {
            if to_alive.get(e.to).copied().unwrap_or(false) {
                if let Some(f) = alive_masks[t - 1].get_mut(e.from) {
                    *f = true;
                }
                kept.push(e);
            }
        }
        edges[t] = kept;
    }

    // Compact pruned layers and remap edge indices.
    let mut pruned_layers: Vec<Vec<Vec<u32>>> = Vec::with_capacity(n);
    let mut remaps: Vec<Vec<usize>> = Vec::with_capacity(n);
    for t in 0..n {
        let mut map = vec![usize::MAX; layers[t].len()];
        let mut compacted = Vec::new();
        for (i, s) in layers[t].drain(..).enumerate() {
            if alive_masks[t][i] {
                map[i] = compacted.len();
                compacted.push(s);
            }
        }
        remaps.push(map);
        pruned_layers.push(compacted);
    }
    for t in 1..n {
        for e in &mut edges[t] {
            e.from = remaps[t - 1][e.from];
            e.to = remaps[t][e.to];
        }
    }

    // Build StepRecords.
    let mut steps = Vec::with_capacity(n);
    let mut unique_states = Vec::new();
    let mut unique_edges = Vec::new();
    for t in 0..n {
        let mut pub_labels: BTreeSet<String> = BTreeSet::new();
        let mut int_labels: BTreeSet<String> = BTreeSet::new();
        for e in &edges[t] {
            for l in &e.labels {
                pub_labels.insert(l.clone());
            }
            for l in &e.internal_labels {
                int_labels.insert(l.clone());
            }
        }
        let explanations: Vec<String> = pub_labels.into_iter().collect();
        let int_explanations: Vec<String> = int_labels.into_iter().collect();
        let certain_label = (explanations.len() == 1).then(|| explanations[0].clone());
        let int_certain = (int_explanations.len() == 1).then(|| int_explanations[0].clone());
        let explained_size = pruned_layers[t].len();
        let abstract_state = (explained_size == 1).then(|| model.state_map(&pruned_layers[t][0], false));
        if explained_size == 1 {
            unique_states.push(pruned_layers[t][0].clone());
            if t > 0
                && pruned_layers[t - 1].len() == 1
                && certain_label
                    .as_deref()
                    .is_some_and(|l| l != STUTTER_LABEL && l != REJECTED_LABEL)
            {
                unique_edges.push((pruned_layers[t - 1][0].clone(), pruned_layers[t][0].clone()));
            }
        }
        let ps = &projected[t];
        steps.push(StepRecord {
            index: t,
            action: ps.action_name.clone(),
            outcome: ps.outcome,
            observed: model.state_map(&ps.image.state, true),
            ghost: ghosts_map(&ps.image.ghosts),
            rank: ps.image.rank,
            belief_size: forward_belief_sizes[t],
            explained_belief_size: explained_size,
            abstract_state,
            explanations,
            certain_label,
            internal: StepInternal {
                action: ps.action_idx.map(|ai| model.spec.actions[ai].name.clone()),
                explanations: int_explanations,
                certain_label: int_certain,
            },
        });
    }

    // [Q8]: --check-properties over surviving paths in pruned belief graph.
    let mut status = TraceRefineStatus::Conforms;
    let mut reason_code = None;
    let mut failed_step = None;
    let mut failing_prefix_length = None;
    let mut diagnostic = None;
    let mut property_warnings = Vec::new();
    let mut forbid_possible_warnings = Vec::new();

    if req.check_properties && !model.forbids.is_empty() {
        let mut safe_alive: Vec<Vec<bool>> = Vec::with_capacity(n);
        let mut first_dead: Option<usize> = None;
        for t in 0..n {
            let mut flags = Vec::with_capacity(pruned_layers[t].len());
            for (si, s) in pruned_layers[t].iter().enumerate() {
                let bad = model.forbids.iter().any(|(f, _)| f.holds(s, s));
                let reachable_safe = if t == 0 {
                    true
                } else {
                    edges[t]
                        .iter()
                        .any(|e| e.to == si && safe_alive[t - 1].get(e.from).copied().unwrap_or(false))
                };
                flags.push(!bad && reachable_safe);
            }
            if !flags.iter().any(|&b| b) && first_dead.is_none() {
                first_dead = Some(t);
            }
            safe_alive.push(flags);
        }

        if let Some(dead_step) = first_dead {
            let hit_forbids: Vec<String> = model
                .forbids
                .iter()
                .filter(|(f, _)| pruned_layers[dead_step].iter().any(|s| f.holds(s, s)))
                .map(|(_, txt)| txt.clone())
                .collect::<BTreeSet<_>>()
                .into_iter()
                .collect();
            status = TraceRefineStatus::PropertyViolated;
            reason_code = Some(ReasonCode::ForbidReached);
            failed_step = Some(dead_step);
            failing_prefix_length = Some(dead_step + 1);
            diagnostic = Some(Diagnostic {
                detail: format!(
                    "{trace_name} step {dead_step}: every complete explanation enters forbidden state ({})",
                    hit_forbids.join("; ")
                ),
                item: hit_forbids.first().cloned(),
                action: projected[dead_step].action_name.clone(),
                observed: Some(model.state_map(&projected[dead_step].image.state, true)),
                prev_belief_size: (dead_step > 0).then(|| pruned_layers[dead_step - 1].len()),
                prev_belief_sample: (dead_step > 0)
                    .then(|| format_belief_sample(model, &pruned_layers[dead_step - 1]))
                    .flatten(),
                explanation_sample: format_belief_sample(model, &pruned_layers[dead_step]),
                outcome: projected[dead_step].outcome,
                diff: BTreeMap::new(),
                near_miss: None,
            });
        } else {
            for t in 0..n {
                let mut hit_forbids: BTreeSet<String> = BTreeSet::new();
                let mut hits = 0usize;
                for s in &pruned_layers[t] {
                    let mut any_bad = false;
                    for (f, txt) in &model.forbids {
                        if f.holds(s, s) {
                            hit_forbids.insert(txt.clone());
                            any_bad = true;
                        }
                    }
                    if any_bad {
                        hits += 1;
                    }
                }
                if hits > 0 {
                    let explained = pruned_layers[t].len();
                    let joined: Vec<String> = hit_forbids.into_iter().collect();
                    let forbid_str = joined.join(" | ");
                    let detail = format!("{hits} of {explained} explanations satisfy a forbid");
                    property_warnings.push(PropertyWarning {
                        step: t,
                        forbid: forbid_str.clone(),
                        detail: detail.clone(),
                    });
                    forbid_possible_warnings.push(format!(
                        "FORBID_POSSIBLE: {trace_name} step {t}: {detail} ({forbid_str})"
                    ));
                }
            }
        }
    }

    Ok(SingleTraceOutcome {
        result: TraceResult {
            trace: trace_name,
            partition,
            status,
            reason_code,
            failed_step,
            failing_prefix_length,
            diagnostic,
            property_warnings,
            certificate: None,
            steps,
        },
        forbid_possible_warnings,
        unique_states,
        unique_edges,
        staged_cert: None,
    })
}

// ------------------------------------------------------------------ Reachability coverage ([Q7], [Q9])

fn compute_reachable_coverage(
    model: &RefineModel<'_>,
    budget: usize,
    observed_edges: &HashSet<(Vec<u32>, Vec<u32>)>,
) -> (Option<usize>, Option<usize>, Option<usize>, Option<f64>, Option<usize>, String) {
    if budget == 0 {
        return (
            None,
            None,
            None,
            None,
            None,
            "reachable-transition work exceeded budget (0)".to_owned(),
        );
    }
    if model.spec.decls.is_empty() {
        return (None, None, None, None, None, "no state declarations".to_owned());
    }
    let total_space = model
        .names
        .targets
        .iter()
        .try_fold(1usize, |acc, t| acc.checked_mul(t.size()))
        .filter(|&n| n <= budget);
    let Some(space) = total_space else {
        return (
            None,
            None,
            None,
            None,
            None,
            format!("state space exceeds reachability budget ({budget})"),
        );
    };
    let all_vars: Vec<usize> = (0..model.spec.decls.len()).collect();
    let mut work = 0usize;
    let mut all_valid: Vec<Vec<u32>> = Vec::with_capacity(space.min(1024));
    let mut init_states: Vec<Vec<u32>> = Vec::new();
    let mut idxs = vec![0u32; all_vars.len()];
    let sizes: Vec<u32> = all_vars
        .iter()
        .map(|&v| model.names.targets[v].size() as u32)
        .collect();
    if sizes.contains(&0) {
        return (Some(0), Some(0), Some(0), None, Some(observed_edges.len()), "empty domain".to_owned());
    }
    loop {
        work += 1;
        if work > budget {
            return (
                None,
                None,
                None,
                None,
                None,
                format!("reachable-transition work exceeded budget ({budget})"),
            );
        }
        if model.rules_hold(&idxs) {
            if model.init_holds(&idxs) {
                init_states.push(idxs.clone());
            }
            all_valid.push(idxs.clone());
        }
        let Some(pos) = (0..all_vars.len()).rev().find(|&k| idxs[k] + 1 < sizes[k]) else {
            break;
        };
        idxs[pos] += 1;
        for item in idxs.iter_mut().skip(pos + 1) {
            *item = 0;
        }
    }

    let mut visited: HashSet<Vec<u32>> = HashSet::new();
    let mut queue: VecDeque<Vec<u32>> = VecDeque::new();
    for s in init_states {
        if visited.insert(s.clone()) {
            queue.push_back(s);
        }
    }
    let mut reach_edges: HashSet<(Vec<u32>, Vec<u32>)> = HashSet::new();
    while let Some(s) = queue.pop_front() {
        for next in &all_valid {
            work += 1;
            if work > budget {
                return (
                    None,
                    None,
                    None,
                    None,
                    None,
                    format!("reachable-transition work exceeded budget ({budget})"),
                );
            }
            if !model.transitions_hold(&s, next) {
                continue;
            }
            let can_step = if model.actions.is_empty() {
                s != *next
            } else {
                (0..model.actions.len())
                    .any(|ai| model.guard_holds(ai, &s) && model.effect_holds(ai, &s, next))
            };
            if can_step {
                reach_edges.insert((s.clone(), next.clone()));
                if visited.insert(next.clone()) {
                    queue.push_back(next.clone());
                }
            }
        }
    }
    let covered = observed_edges.intersection(&reach_edges).count();
    let outside = observed_edges.difference(&reach_edges).count();
    let ratio = if reach_edges.is_empty() {
        None
    } else {
        let raw = covered as f64 / reach_edges.len() as f64;
        Some((raw * 10_000.0).round() / 10_000.0)
    };
    (
        Some(visited.len()),
        Some(reach_edges.len()),
        Some(covered),
        ratio,
        Some(outside),
        REACH_NOTE_EXACT.to_owned(),
    )
}

// ------------------------------------------------------------------ Engine entrypoint

fn run_engine(
    req: &RefineRequest,
    loader: &dyn SpecLoader,
    certifier: &dyn KernelCertifier,
    sink: &dyn ReportSink,
) -> Result<TraceRefineReport, TraceRefineError> {
    // [Q4]: check output paths BEFORE invoking SpecLoader or KernelCertifier.
    let mut input_refs: Vec<&str> = Vec::with_capacity(req.traces.len() + 3);
    input_refs.push(&req.spec_arg);
    input_refs.push(&req.obs_arg);
    for t in &req.traces {
        input_refs.push(&t.name);
    }
    if let Some(d) = req.domain.as_deref() {
        if d.ends_with(".toml") {
            input_refs.push(d);
        }
    }
    sink.check_output_path(
        req.json_out.as_deref(),
        req.certificate_dir.as_deref(),
        &input_refs,
    )?;

    if req.traces.is_empty() {
        return Err(TraceRefineError::Usage(
            "at least one TRACE input is required".to_owned(),
        ));
    }
    if is_stdin_target(&req.spec_arg) {
        return Err(TraceRefineError::Error(
            "SPEC cannot be read from stdin".to_owned(),
        ));
    }
    if is_stdin_target(&req.obs_arg) {
        return Err(TraceRefineError::Error(
            "OBS cannot be read from stdin".to_owned(),
        ));
    }
    let stdin_traces = req.traces.iter().filter(|t| is_stdin_target(&t.name)).count();
    if stdin_traces > 1 {
        return Err(TraceRefineError::Error(
            "at most one TRACE input may be read from stdin".to_owned(),
        ));
    }

    let loaded: LoadedSpec = loader.load_spec(
        &req.spec_text,
        req.base_dir.as_deref(),
        req.source_name.as_deref(),
        req.domain.as_deref(),
        req.spec_path.as_deref(),
    )?;

    let obs = Obs::load(&req.obs_text, &req.obs_arg, &loaded.names).map_err(conf_err_to_refine)?;
    let obs_extra = ObsExtra::from_text(&req.obs_text, &req.obs_arg, &loaded.names)?;
    let model = RefineModel::compile(&loaded.spec, &loaded.names, &obs)?;

    let mut findings: Vec<ObsAuditFinding> = obs
        .audit(&loaded.names)
        .into_iter()
        .map(|(code, sev, detail)| ObsAuditFinding {
            code: code.to_owned(),
            severity: if sev == "warning" {
                AuditSeverity::Warning
            } else {
                AuditSeverity::Info
            },
            detail,
        })
        .collect();

    if req.strict_obs {
        if let Some(w) = findings.iter().find(|f| f.severity == AuditSeverity::Warning) {
            return Err(TraceRefineError::Obs(format!(
                "--strict-obs rejected warning {}: {}",
                w.code, w.detail
            )));
        }
    }

    let pby_ref = obs_extra
        .partition_by
        .as_ref()
        .map(|(s, p)| (s.as_str(), p));
    let mut leaf_counts = LeafCounts::default();

    let mut results: Vec<TraceResult> = Vec::new();
    let mut staged_certs: Vec<(usize, String, Vec<u8>, Vec<u8>)> = Vec::new();
    let mut forbid_warnings: Vec<String> = Vec::new();
    let mut unique_states_set: HashSet<Vec<u32>> = HashSet::new();
    let mut unique_edges_set: HashSet<(Vec<u32>, Vec<u32>)> = HashSet::new();

    let mut all_partitions: Vec<(String, Option<PyVal>, Vec<RawTraceStep>)> = Vec::new();
    for input in &req.traces {
        let parsed = parse_raw_trace(input, req.jsonl).map_err(TraceRefineError::Error)?;
        let partitions = partition_steps(&input.name, parsed, pby_ref)?;
        for (part_label, part_key, part_steps) in partitions {
            if part_steps.is_empty() {
                return Err(TraceRefineError::Error(format!(
                    "{part_label}: trace contains no steps"
                )));
            }
            if part_steps[0].outcome != Outcome::Applied {
                return Err(TraceRefineError::Error(format!(
                    "{part_label}: step 0 must have outcome 'applied'"
                )));
            }
            if part_steps[0].action.is_some() {
                return Err(TraceRefineError::Error(format!(
                    "{part_label}: step 0 must not specify an `action`"
                )));
            }
            all_partitions.push((part_label, part_key, part_steps));
        }
    }

    for (part_label, part_key, part_steps) in all_partitions {
        let trace_idx = results.len();
        let outcome = check_single_trace(
            trace_idx,
            part_label,
            part_key,
            part_steps,
            req,
            &model,
            &obs,
            &obs_extra,
            &mut leaf_counts,
            certifier,
            sink,
        )?;
        forbid_warnings.extend(outcome.forbid_possible_warnings);
        if matches!(
            outcome.result.status,
            TraceRefineStatus::Conforms | TraceRefineStatus::PropertyViolated
        ) {
            for s in outcome.unique_states {
                unique_states_set.insert(s);
            }
            for e in outcome.unique_edges {
                unique_edges_set.insert(e);
            }
        }
        if let Some((stem, cnf_bytes, drat_bytes)) = outcome.staged_cert {
            staged_certs.push((trace_idx, stem, cnf_bytes, drat_bytes));
        }
        results.push(outcome.result);
    }

    // Dynamic audit finding: EXCESSIVE_IGNORE when ignored leaves exceed read leaves.
    if leaf_counts.ignored > 0 && leaf_counts.ignored > leaf_counts.read {
        let f = ObsAuditFinding {
            code: "EXCESSIVE_IGNORE".to_owned(),
            severity: AuditSeverity::Warning,
            detail: format!(
                "{} JSON leaf values were covered only by `ignore`, more than the {} read by a mapping",
                leaf_counts.ignored, leaf_counts.read
            ),
        };
        if req.strict_obs {
            return Err(TraceRefineError::Obs(format!(
                "--strict-obs rejected warning {}: {}",
                f.code, f.detail
            )));
        }
        findings.push(f);
    }

    // Mirror `trace_refine.py:2912, 2925-2937`: `obs_audit` warnings -> depth warnings -> `FORBID_POSSIBLE`.
    let mut assurance_warnings: Vec<String> = findings
        .iter()
        .filter(|f| f.severity == AuditSeverity::Warning)
        .map(|f| format!("{}: {}", f.code, f.detail))
        .collect();

    // Action coverage strictly over CONFORMS and PROPERTY_VIOLATED traces ([Q9]).
    let mut covered_set: HashSet<String> = HashSet::new();
    let mut possibly_set: HashSet<String> = HashSet::new();
    let mut rejected_set: HashSet<String> = HashSet::new();
    let mut stutter_steps = 0usize;
    let mut rejected_steps = 0usize;
    for tr in &results {
        if !matches!(
            tr.status,
            TraceRefineStatus::Conforms | TraceRefineStatus::PropertyViolated
        ) {
            continue;
        }
        for st in tr.steps.iter().skip(1) {
            if st.outcome == Outcome::Rejected {
                rejected_steps += 1;
                if let Some(a) = &st.action {
                    if loaded.names.action_in.contains_key(a) {
                        rejected_set.insert(a.clone());
                    }
                }
                continue;
            }
            if let Some(lbl) = &st.certain_label {
                if lbl == STUTTER_LABEL {
                    stutter_steps += 1;
                } else if lbl != TRANS_LABEL && loaded.names.action_in.contains_key(lbl) {
                    covered_set.insert(lbl.clone());
                }
            } else {
                for lbl in &st.explanations {
                    if loaded.names.action_in.contains_key(lbl) {
                        possibly_set.insert(lbl.clone());
                    }
                }
            }
        }
    }

    let actions_covered: Vec<String> = loaded
        .names
        .actions
        .iter()
        .filter(|a| covered_set.contains(*a))
        .cloned()
        .collect();
    let actions_possibly_covered: Vec<String> = loaded
        .names
        .actions
        .iter()
        .filter(|a| !covered_set.contains(*a) && possibly_set.contains(*a))
        .cloned()
        .collect();
    let actions_uncovered: Vec<String> = loaded
        .names
        .actions
        .iter()
        .filter(|a| !covered_set.contains(*a))
        .cloned()
        .collect();
    let actions_rejected: Vec<String> = loaded
        .names
        .actions
        .iter()
        .filter(|a| rejected_set.contains(*a))
        .cloned()
        .collect();

    let (
        reachable_abstract_states,
        reachable_transitions,
        transitions_covered,
        transition_coverage_ratio,
        transitions_outside_reachable,
        reachable_transitions_note,
    ) = compute_reachable_coverage(&model, req.reach_budget, &unique_edges_set);

    if req.check_init && transitions_outside_reachable.is_some_and(|n| n > 0) {
        return Err(TraceRefineError::Error(format!(
            "internal error: {} observed transition(s) outside reachable abstract transitions",
            transitions_outside_reachable.unwrap_or(0)
        )));
    }

    // [Q5]: precedence:
    // INVALID_TRACE (5) > REJECTED (4) > REFINEMENT_VIOLATED (1) > PROPERTY_VIOLATED (1) > COVERAGE_INSUFFICIENT (3) > CONFORMS (0)
    let has_invalid = results
        .iter()
        .any(|r| r.status == TraceRefineStatus::InvalidTrace);
    let has_rejected = results
        .iter()
        .any(|r| r.status == TraceRefineStatus::Rejected);
    let has_ref_viol = results
        .iter()
        .any(|r| r.status == TraceRefineStatus::RefinementViolated);
    let has_prop_viol = results
        .iter()
        .any(|r| r.status == TraceRefineStatus::PropertyViolated);

    // [Q6] Deferred atomic batch publication: publish ALL certificates via `write_certificates`
    // ONLY after all traces, dynamic `--strict-obs`, and reachability checks succeed with zero
    // kernel rejections. Leave `cnf`/`drat` as `None` whenever files are not published.
    if !staged_certs.is_empty() {
        if !has_rejected && !has_invalid {
            if let Some(cert_dir) = req.certificate_dir.as_deref() {
                let pending: Vec<PendingCertificate> = staged_certs
                    .iter()
                    .map(|(_, stem, cnf_bytes, drat_bytes)| PendingCertificate {
                        out_dir: cert_dir.to_path_buf(),
                        stem: stem.clone(),
                        cnf_bytes: cnf_bytes.clone(),
                        drat_bytes: drat_bytes.clone(),
                    })
                    .collect();
                let written = sink.write_certificates(&pending)?;
                for ((r_idx, _, _, _), (cnf_path, drat_path)) in
                    staged_certs.into_iter().zip(written)
                {
                    if let Some(cert) = results.get_mut(r_idx).and_then(|r| r.certificate.as_mut())
                    {
                        cert.cnf = Some(cnf_path.to_string_lossy().into_owned());
                        cert.drat = Some(drat_path.to_string_lossy().into_owned());
                    }
                }
            }
        } else {
            for (r_idx, _, _, _) in staged_certs {
                if let Some(cert) = results.get_mut(r_idx).and_then(|r| r.certificate.as_mut()) {
                    cert.cnf = None;
                    cert.drat = None;
                    cert.detail = "DRAT proof accepted by xiryu-kernel; files not written because another trace failed certification or validation".to_owned();
                }
            }
        }
    }

    let status = if has_invalid {
        TraceRefineStatus::InvalidTrace
    } else if has_rejected {
        TraceRefineStatus::Rejected
    } else if has_ref_viol {
        TraceRefineStatus::RefinementViolated
    } else if has_prop_viol {
        TraceRefineStatus::PropertyViolated
    } else if req.require_action_coverage && !actions_uncovered.is_empty() {
        TraceRefineStatus::CoverageInsufficient
    } else {
        TraceRefineStatus::Conforms
    };

    let max_abstract_depth_upper_bound = results
        .iter()
        .filter(|tr| {
            matches!(
                tr.status,
                TraceRefineStatus::Conforms | TraceRefineStatus::PropertyViolated
            )
        })
        .map(|tr| {
            tr.steps
                .iter()
                .filter(|s| {
                    s.index > 0
                        && !s
                            .explanations
                            .iter()
                            .all(|l| l == STUTTER_LABEL || l == REJECTED_LABEL)
                })
                .count()
        })
        .max()
        .unwrap_or(0);

    let depth_note = if !req.check_init {
        assurance_warnings.push(
            "UNCHECKED_START: --no-check-init skipped init validation at step 0; depth says nothing about the bmc bound"
                .to_owned(),
        );
        Some(
            "--no-check-init: traces may start in a non-initial state, so the depth says nothing about the bmc bound"
                .to_owned(),
        )
    } else {
        if loaded.spec.mode.as_str() == "bmc" && max_abstract_depth_upper_bound > loaded.spec.steps
        {
            assurance_warnings.push(format!(
                "BMC_BOUND_EXCEEDED: observed abstract depth {max_abstract_depth_upper_bound} exceeds bmc steps {}",
                loaded.spec.steps
            ));
        }
        None
    };
    assurance_warnings.extend(forbid_warnings);

    let hidden_names: Vec<String> = obs
        .hidden
        .iter()
        .filter_map(|&vi| loaded.names.vars.get(vi).cloned())
        .collect();
    let ghost_names: Vec<String> = obs.ghost_names().into_iter().map(str::to_owned).collect();

    let var_order: Vec<String> = obs
        .order()
        .into_iter()
        .filter_map(|vi| loaded.names.vars.get(vi).cloned())
        .collect();
    let n_traces = results.len();
    let n_steps: usize = results.iter().map(|r| r.steps.len()).sum();

    Ok(TraceRefineReport {
        schema: SCHEMA_VERSION.to_owned(),
        status,
        exit_code: status.exit_code(),
        assurance: ASSURANCE_TEXT.to_owned(),
        check_init: req.check_init,
        hidden: hidden_names,
        ghosts: ghost_names,
        rank: obs.rank.is_some(),
        require_action_coverage: req.require_action_coverage,
        assurance_warnings,
        premises: PremisesReport {
            spec_mode: loaded.spec.mode.as_str().to_owned(),
            spec_steps: loaded.spec.steps,
            spec_properties: if req.check_properties {
                PREM_CHECKED.to_owned()
            } else {
                PREM_UNCHECKED.to_owned()
            },
            max_abstract_depth_upper_bound,
            properties_checked_on_traces: req.check_properties,
            depth_note,
        },
        obs_audit: ObsAudit {
            findings,
            leaf_values: leaf_counts,
            strict: req.strict_obs,
        },
        partition_by: obs_extra.partition_by.map(|(s, _)| s),
        spec_domain: loaded.domain,
        coverage: CoverageReport {
            actions_total: loaded.names.actions.len(),
            actions_covered,
            actions_possibly_covered,
            actions_uncovered,
            stutter_steps,
            rejected_steps,
            actions_rejected,
            distinct_abstract_states: unique_states_set.len(),
            distinct_abstract_transitions: unique_edges_set.len(),
            reachable_abstract_states,
            reachable_transitions,
            transitions_covered,
            transition_coverage_ratio,
            transitions_outside_reachable,
            reachable_transitions_note,
            counted_over: COUNTED_OVER_TEXT.to_owned(),
        },
        traces: results,
        scope: format!(
            "{n_traces} observed trace(s) ({n_steps} explained steps) through the obs.toml projection, not a proof about other runs"
        ),
        unmodeled: UNMODELED_TEXT.to_owned(),
        var_order,
    })
}

// ------------------------------------------------------------------ Text & JSON formatters ([Q9])

fn render_text(report: &TraceRefineReport) -> String {
    let mut lines: Vec<String> = Vec::new();
    lines.push(format!("[trace] Result: {}", report.status.as_str()));
    let n_traces = report.traces.len();
    let hidden_s = if report.hidden.is_empty() {
        "-".to_owned()
    } else {
        report.hidden.join(",")
    };
    let ghosts_s = if report.ghosts.is_empty() {
        "-".to_owned()
    } else {
        report.ghosts.join(",")
    };
    lines.push(format!(
        "[trace] Detail: trace refinement ({n_traces} trace{}; dynamic conformance, not a proof), check_init={}, hidden={hidden_s}, ghosts={ghosts_s}, rank={}",
        if n_traces != 1 { "s" } else { "" },
        if report.check_init { "true" } else { "false" },
        if report.rank { "true" } else { "false" },
    ));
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
        ", stutter_steps={}, abstract_transitions={}",
        cov.stutter_steps, cov.distinct_abstract_transitions
    );
    lines.push(cov_line);
    match cov.reachable_transitions {
        None => lines.push(format!(
            "[trace] Transition coverage: {} observed; ratio unavailable ({})",
            cov.distinct_abstract_transitions, cov.reachable_transitions_note
        )),
        Some(reach) => {
            let pct = cov
                .transition_coverage_ratio
                .map_or_else(String::new, |r| format!(" ({:.1}%)", r * 100.0));
            let extra = match cov.transitions_outside_reachable {
                Some(n) if n > 0 => format!(", {n} observed outside the reachable set"),
                _ => String::new(),
            };
            lines.push(format!(
                "[trace] Transition coverage: {}/{reach} reachable abstract transitions{pct}{extra}",
                cov.transitions_covered.unwrap_or(0)
            ));
        }
    }
    if cov.rejected_steps > 0 {
        lines.push(format!(
            "[trace] Negative coverage: {} rejected step(s); actions rejected: {}",
            cov.rejected_steps,
            cov.actions_rejected.join(", ")
        ));
    }
    let prem = &report.premises;
    lines.push(format!(
        "[trace] Premise: {} (mode {}, steps {}; refining traces take <= {} abstract steps)",
        prem.spec_properties, prem.spec_mode, prem.spec_steps, prem.max_abstract_depth_upper_bound
    ));
    for w in &report.assurance_warnings {
        lines.push(format!("[trace] Assurance warning: {w}"));
    }
    for r in &report.traces {
        if r.status == TraceRefineStatus::Conforms {
            lines.push(format!(
                "[trace] {}: CONFORMS ({} steps)",
                r.trace,
                r.steps.len()
            ));
        } else {
            let reason = r.reason_code.map_or("NONE", ReasonCode::as_str);
            let step_s = r
                .failed_step
                .map_or_else(|| "None".to_owned(), |s| s.to_string());
            let detail = r
                .diagnostic
                .as_ref()
                .map_or("", |d| d.detail.as_str());
            lines.push(format!(
                "[trace] {}: {} ({reason}) at step {step_s}: {detail}",
                r.trace,
                r.status.as_str()
            ));
            if let Some(d) = &r.diagnostic {
                if let Some(obs_img) = &d.observed {
                    let mut obs_s = String::new();
                    let j = btree_to_jval(obs_img);
                    j.write(&mut obs_s, None);
                    // Match json.dumps(obs_img, sort_keys=True) spacing (": ", ", ")
                    let mut pretty = String::new();
                    write_py_sorted_json_inline(obs_img, &mut pretty);
                    let _ = obs_s;
                    lines.push(format!("[trace]   observed abstract: {pretty}"));
                }
                if let Some(nm) = &d.near_miss {
                    let mut parts: Vec<String> = Vec::new();
                    for (label, vals) in [
                        ("failing_guard", &nm.failing_guard),
                        ("failing_effect", &nm.failing_effect),
                        ("frame_violations", &nm.frame_violations),
                        ("failing_trans", &nm.failing_trans),
                    ] {
                        if !vals.is_empty() {
                            parts.push(format!("{label}: {}", vals.join(", ")));
                        }
                    }
                    if nm.stutter_without_rank_decrease {
                        parts.push("stutter without rank decrease".to_owned());
                    }
                    let suffix = if parts.is_empty() {
                        String::new()
                    } else {
                        format!("; {}", parts.join("; "))
                    };
                    lines.push(format!(
                        "[trace]   near miss: `{}` ({} mismatch(es){suffix})",
                        nm.action, nm.mismatches
                    ));
                }
            }
            if let Some(cert) = &r.certificate {
                if cert.status == CertificateStatus::KernelAccepted {
                    match (cert.cnf.as_deref(), cert.drat.as_deref()) {
                        (Some(cnf), Some(drat)) => lines.push(format!(
                            "[trace]   certificate: KERNEL_ACCEPTED {cnf} {drat} (prefix of {} steps)",
                            cert.prefix_length.unwrap_or(0)
                        )),
                        _ => lines.push(format!(
                            "[trace]   certificate: KERNEL_ACCEPTED ({})",
                            cert.detail
                        )),
                    }
                } else {
                    lines.push(format!(
                        "[trace]   certificate: {} ({})",
                        cert.status.as_str(),
                        cert.detail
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
        let mut val_s = String::new();
        pyval_to_jval(v).write(&mut val_s, None);
        out.push_str(&val_s);
    }
    out.push('}');
}

enum JVal {
    Null,
    Bool(bool),
    Int(i64),
    I128(i128),
    Float(f64),
    RawNum(String),
    Str(String),
    Arr(Vec<JVal>),
    Obj(Vec<(&'static str, JVal)>),
    Map(Vec<(String, JVal)>),
}

impl JVal {
    fn opt_str(v: Option<&str>) -> Self {
        v.map_or(Self::Null, |s| Self::Str(s.to_owned()))
    }
    fn opt_usize(v: Option<usize>) -> Self {
        v.map_or(Self::Null, |n| Self::Int(n as i64))
    }
    fn opt_f64(v: Option<f64>) -> Self {
        match v {
            Some(f) if f.is_finite() => Self::Float(f),
            _ => Self::Null,
        }
    }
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
            Self::Int(n) => {
                let _ = write!(out, "{n}");
            }
            Self::I128(n) => {
                let _ = write!(out, "{n}");
            }
            Self::Float(f) => {
                if f.is_finite() {
                    let s = format!("{f}");
                    if s.contains('.') || s.contains('e') || s.contains('E') {
                        out.push_str(&s);
                    } else {
                        out.push_str(&s);
                        out.push_str(".0");
                    }
                } else {
                    out.push_str("null");
                }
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
        PyVal::Dict(ps) => {
            JVal::Map(ps.iter().map(|(k, val)| (k.clone(), pyval_to_jval(val))).collect())
        }
    }
}

fn btree_to_jval(m: &BTreeMap<String, PyVal>) -> JVal {
    JVal::Map(m.iter().map(|(k, v)| (k.clone(), pyval_to_jval(v))).collect())
}

fn btree_ordered_to_jval(m: &BTreeMap<String, PyVal>, var_order: &[String]) -> JVal {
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

fn diff_ordered_to_jval(
    m: &BTreeMap<String, (PyVal, PyVal)>,
    var_order: &[String],
) -> JVal {
    let mut entries = Vec::with_capacity(m.len());
    let mut seen: HashSet<&str> = HashSet::new();
    for k in var_order {
        if let Some((a, b)) = m.get(k) {
            entries.push((k.clone(), JVal::Arr(vec![pyval_to_jval(a), pyval_to_jval(b)])));
            seen.insert(k.as_str());
        }
    }
    for (k, (a, b)) in m {
        if !seen.contains(k.as_str()) {
            entries.push((k.clone(), JVal::Arr(vec![pyval_to_jval(a), pyval_to_jval(b)])));
        }
    }
    JVal::Map(entries)
}

fn render_report_json(report: &TraceRefineReport, compact: bool) -> String {
    let mut fields = vec![
        ("schema", JVal::Str(report.schema.clone())),
        ("status", JVal::Str(report.status.as_str().to_owned())),
        ("exit_code", JVal::Int(i64::from(report.exit_code))),
        ("assurance", JVal::Str(report.assurance.clone())),
        ("check_init", JVal::Bool(report.check_init)),
        ("hidden", JVal::str_list(&report.hidden)),
        ("ghosts", JVal::str_list(&report.ghosts)),
        ("rank", JVal::Bool(report.rank)),
        (
            "require_action_coverage",
            JVal::Bool(report.require_action_coverage),
        ),
        (
            "assurance_warnings",
            JVal::str_list(&report.assurance_warnings),
        ),
        (
            "premises",
            JVal::Obj({
                let mut pf = vec![
                    ("spec_mode", JVal::Str(report.premises.spec_mode.clone())),
                    ("spec_steps", JVal::Int(report.premises.spec_steps as i64)),
                    (
                        "spec_properties",
                        JVal::Str(report.premises.spec_properties.clone()),
                    ),
                    (
                        "max_abstract_depth_upper_bound",
                        JVal::Int(report.premises.max_abstract_depth_upper_bound as i64),
                    ),
                    (
                        "properties_checked_on_traces",
                        JVal::Bool(report.premises.properties_checked_on_traces),
                    ),
                ];
                if let Some(dn) = &report.premises.depth_note {
                    pf.push(("depth_note", JVal::Str(dn.clone())));
                }
                pf
            }),
        ),
        (
            "obs_audit",
            JVal::Obj(vec![
                (
                    "findings",
                    JVal::Arr(
                        report
                            .obs_audit
                            .findings
                            .iter()
                            .map(|f| {
                                JVal::Obj(vec![
                                    ("code", JVal::Str(f.code.clone())),
                                    (
                                        "severity",
                                        JVal::Str(f.severity.as_str().to_owned()),
                                    ),
                                    ("detail", JVal::Str(f.detail.clone())),
                                ])
                            })
                            .collect(),
                    ),
                ),
                (
                    "leaf_values",
                    JVal::Obj(vec![
                        ("read", JVal::Int(report.obs_audit.leaf_values.read as i64)),
                        (
                            "ignored",
                            JVal::Int(report.obs_audit.leaf_values.ignored as i64),
                        ),
                        (
                            "unmapped",
                            JVal::Int(report.obs_audit.leaf_values.unmapped as i64),
                        ),
                    ]),
                ),
                ("strict", JVal::Bool(report.obs_audit.strict)),
            ]),
        ),
        ("partition_by", JVal::opt_str(report.partition_by.as_deref())),
    ];
    let domain_after = report.spec_domain.clone();
    fields.extend(vec![
        (
            "coverage",
            JVal::Obj(vec![
                (
                    "actions_total",
                    JVal::Int(report.coverage.actions_total as i64),
                ),
                (
                    "actions_covered",
                    JVal::str_list(&report.coverage.actions_covered),
                ),
                (
                    "actions_possibly_covered",
                    JVal::str_list(&report.coverage.actions_possibly_covered),
                ),
                (
                    "actions_uncovered",
                    JVal::str_list(&report.coverage.actions_uncovered),
                ),
                (
                    "stutter_steps",
                    JVal::Int(report.coverage.stutter_steps as i64),
                ),
                (
                    "rejected_steps",
                    JVal::Int(report.coverage.rejected_steps as i64),
                ),
                (
                    "actions_rejected",
                    JVal::str_list(&report.coverage.actions_rejected),
                ),
                (
                    "distinct_abstract_states",
                    JVal::Int(report.coverage.distinct_abstract_states as i64),
                ),
                (
                    "distinct_abstract_transitions",
                    JVal::Int(report.coverage.distinct_abstract_transitions as i64),
                ),
                (
                    "reachable_abstract_states",
                    JVal::opt_usize(report.coverage.reachable_abstract_states),
                ),
                (
                    "reachable_transitions",
                    JVal::opt_usize(report.coverage.reachable_transitions),
                ),
                (
                    "transitions_covered",
                    JVal::opt_usize(report.coverage.transitions_covered),
                ),
                (
                    "transition_coverage_ratio",
                    JVal::opt_f64(report.coverage.transition_coverage_ratio),
                ),
                (
                    "transitions_outside_reachable",
                    JVal::opt_usize(report.coverage.transitions_outside_reachable),
                ),
                (
                    "reachable_transitions_note",
                    JVal::Str(report.coverage.reachable_transitions_note.clone()),
                ),
                (
                    "counted_over",
                    JVal::Str(report.coverage.counted_over.clone()),
                ),
            ]),
        ),
        (
            "traces",
            JVal::Arr(
                report
                    .traces
                    .iter()
                    .map(|tr| trace_to_jval(tr, &report.var_order))
                    .collect(),
            ),
        ),
    ]);
    if let Some(domain) = domain_after {
        fields.push(("spec_domain", JVal::Str(domain)));
    }
    fields.push(("scope", JVal::Str(report.scope.clone())));
    fields.push(("unmodeled", JVal::Str(report.unmodeled.clone())));
    let root = JVal::Obj(fields);
    let mut out = String::new();
    root.write(&mut out, if compact { None } else { Some(0) });
    out
}

fn trace_to_jval(tr: &TraceResult, var_order: &[String]) -> JVal {
    let early_fail = matches!(
        tr.status,
        TraceRefineStatus::InvalidTrace | TraceRefineStatus::RefinementViolated
    );
    let diag = tr.diagnostic.as_ref().map_or(JVal::Null, |d| {
        let mut df = vec![
            ("detail", JVal::Str(d.detail.clone())),
            ("item", JVal::opt_str(d.item.as_deref())),
            ("action", JVal::opt_str(d.action.as_deref())),
            (
                "observed",
                d.observed
                    .as_ref()
                    .map_or(JVal::Null, |m| btree_ordered_to_jval(m, var_order)),
            ),
            ("prev_belief_size", JVal::opt_usize(d.prev_belief_size)),
            (
                "prev_belief_sample",
                d.prev_belief_sample.as_ref().map_or(JVal::Null, |xs| {
                    JVal::Arr(
                        xs.iter()
                            .map(|m| btree_ordered_to_jval(m, var_order))
                            .collect(),
                    )
                }),
            ),
        ];
        if let Some(xs) = &d.explanation_sample {
            df.push((
                "explanation_sample",
                JVal::Arr(
                    xs.iter()
                        .map(|m| btree_ordered_to_jval(m, var_order))
                        .collect(),
                ),
            ));
        }
        df.push(("outcome", JVal::Str(d.outcome.as_str().to_owned())));
        if tr.failed_step != Some(0) && d.observed.is_some() && !d.diff.is_empty() {
            df.push(("diff", diff_ordered_to_jval(&d.diff, var_order)));
        }
        if let Some(nm) = &d.near_miss {
            df.push((
                "near_miss",
                JVal::Obj(vec![
                    ("action", JVal::Str(nm.action.clone())),
                    ("mismatches", JVal::Int(nm.mismatches as i64)),
                    ("from", btree_ordered_to_jval(&nm.from, var_order)),
                    ("to", btree_ordered_to_jval(&nm.to, var_order)),
                    ("failing_guard", JVal::str_list(&nm.failing_guard)),
                    ("failing_effect", JVal::str_list(&nm.failing_effect)),
                    ("frame_violations", JVal::str_list(&nm.frame_violations)),
                    ("failing_trans", JVal::str_list(&nm.failing_trans)),
                    (
                        "stutter_without_rank_decrease",
                        JVal::Bool(nm.stutter_without_rank_decrease),
                    ),
                    ("searched", JVal::Str(nm.searched.clone())),
                ]),
            ));
        }
        JVal::Obj(df)
    });

    let steps = JVal::Arr(
        tr.steps
            .iter()
            .map(|s| {
                let mut sf = vec![
                    ("index", JVal::Int(s.index as i64)),
                    ("action", JVal::opt_str(s.action.as_deref())),
                    ("outcome", JVal::Str(s.outcome.as_str().to_owned())),
                    ("observed", btree_ordered_to_jval(&s.observed, var_order)),
                    ("ghost", btree_to_jval(&s.ghost)),
                    ("rank", s.rank.map_or(JVal::Null, JVal::I128)),
                    ("belief_size", JVal::Int(s.belief_size as i64)),
                ];
                if early_fail {
                    sf.push((
                        "internal",
                        JVal::Obj(vec![("action", JVal::opt_str(s.internal.action.as_deref()))]),
                    ));
                } else {
                    sf.push((
                        "explained_belief_size",
                        JVal::Int(s.explained_belief_size as i64),
                    ));
                    if let Some(abs) = &s.abstract_state {
                        sf.push(("abstract", btree_ordered_to_jval(abs, var_order)));
                    }
                    sf.push(("explanations", JVal::str_list(&s.explanations)));
                    sf.push(("certain_label", JVal::opt_str(s.certain_label.as_deref())));
                    sf.push((
                        "internal",
                        JVal::Obj(vec![
                            ("action", JVal::opt_str(s.internal.action.as_deref())),
                            ("explanations", JVal::str_list(&s.internal.explanations)),
                            (
                                "certain_label",
                                JVal::opt_str(s.internal.certain_label.as_deref()),
                            ),
                        ]),
                    ));
                }
                JVal::Obj(sf)
            })
            .collect(),
    );

    let mut fields = vec![
        ("trace", JVal::Str(tr.trace.clone())),
        (
            "partition",
            tr.partition.as_ref().map_or(JVal::Null, pyval_to_jval),
        ),
        ("status", JVal::Str(tr.status.as_str().to_owned())),
        (
            "reason_code",
            JVal::opt_str(tr.reason_code.map(ReasonCode::as_str)),
        ),
        ("failed_step", JVal::opt_usize(tr.failed_step)),
        (
            "failing_prefix_length",
            JVal::opt_usize(tr.failing_prefix_length),
        ),
        ("diagnostic", diag),
    ];
    if !early_fail {
        fields.push((
            "property_warnings",
            JVal::Arr(
                tr.property_warnings
                    .iter()
                    .map(|w| {
                        JVal::Obj(vec![
                            ("step", JVal::Int(w.step as i64)),
                            ("forbid", JVal::Str(w.forbid.clone())),
                            ("detail", JVal::Str(w.detail.clone())),
                        ])
                    })
                    .collect(),
            ),
        ));
    }
    if let Some(c) = &tr.certificate {
        fields.push((
            "certificate",
            JVal::Obj(vec![
                ("status", JVal::Str(c.status.as_str().to_owned())),
                ("detail", JVal::Str(c.detail.clone())),
                ("claim", JVal::opt_str(c.claim.as_deref())),
                ("cnf", JVal::opt_str(c.cnf.as_deref())),
                ("drat", JVal::opt_str(c.drat.as_deref())),
                ("prefix_length", JVal::opt_usize(c.prefix_length)),
                ("num_vars", JVal::opt_usize(c.num_vars)),
                ("num_clauses", JVal::opt_usize(c.num_clauses)),
                ("cross_check", JVal::opt_str(c.cross_check.as_deref())),
                ("trusted", JVal::opt_str(c.trusted.as_deref())),
            ]),
        ));
    }
    fields.push(("steps", steps));
    JVal::Obj(fields)
}
