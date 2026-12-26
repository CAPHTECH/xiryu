use super::*;
use crate::config_extract::{
    compose_k8s::extract_k8s_with_options, detect_format, extract_aws_iam_with_options,
    extract_config_with_warnings, extract_k8s_rbac_with_options,
};
use crate::solver::SolverConfig;
use crate::sql_extract::{extract_sql_migration, StdinSource};
use crate::sql_migration::verify_sqlm;
use std::cell::OnceCell;
type Solver = OnceCell<Result<SolverConfig, tools::CliErr>>;

fn hint_for(msg: &str, is_sql: bool) -> String {
    let m = msg.to_lowercase();
    let hint = if m.contains("yaml parse error") || m.contains("json") && m.contains("parse") {
        "fix the syntax, or exclude the file (--exclude) if it is a template; render templates first and pipe them with --from-stdin"
    } else if m.contains("unsupported kubernetes kind") {
        "the extractor does not model this kind: render/split the manifests, exclude the file, or (passive metadata/RBAC/storage kinds only) list it in `ignore_kinds` of a custom pack"
    } else if m.contains("collides with") {
        "the unit mixes objects whose names collide: split the manifests into one directory per application, or use a custom pack with unit = \"file\""
    } else if m.contains("undeclared table") {
        "declare the table in the releases manifest (`tables`) next to the migrations, or include the migration that creates it"
    } else if m.contains("limit") && (m.contains("sql_migration") || m.contains("exceed")) {
        "the sql_migration model is bounded: limit the unit to the migrations of this change with --include (e.g. --include 'db/migrations/0042_*.sql') or move them into a directory of their own, and declare the tables they touch in the releases manifest"
    } else if m.contains("after_unknown") {
        "a value is only known after apply, so the plan cannot be decided: make it known in the plan (literal or resolved reference) or check the applied state's plan; errors cannot be waived"
    } else if m.contains("not found on path") || m.contains("kernel binary") {
        "install the solver/kernels (see README Install) or set XIRYU_CADICAL / XIRYU_KERNEL"
    } else if is_sql {
        "guard fails closed on SQL it cannot model; see docs/guard.en.md (SQL migrations) for the supported statements"
    } else {
        "guard fails closed on input it cannot model; see docs/guard.en.md for what each extractor reads"
    };
    hint.into()
}

fn read(label: &str) -> Result<String, String> {
    let raw = fs::read(label).map_err(|e| format!("cannot read {label}: {}", py_strerror(&e)))?;
    let text = if raw.starts_with(&[255, 254]) || raw.starts_with(&[254, 255]) {
        let mut pairs = raw[2..].chunks_exact(2);
        let words: Vec<_> = pairs
            .by_ref()
            .map(|p| {
                if raw[0] == 255 {
                    u16::from_le_bytes([p[0], p[1]])
                } else {
                    u16::from_be_bytes([p[0], p[1]])
                }
            })
            .collect();
        if !pairs.remainder().is_empty() {
            return Err(format!("{label} is not UTF-8 text: truncated UTF-16"));
        }
        String::from_utf16(&words).map_err(|e| format!("{label} is not UTF-8 text: {e}"))?
    } else {
        String::from_utf8(raw).map_err(|e| format!("{label} is not UTF-8 text: {e}"))?
    };
    Ok(text.trim_start_matches('\u{feff}').to_string())
}

fn error(unit: &str, path: &str, msg: String, help: &str, is_sql: bool) -> Finding {
    Finding {
        unit: unit.into(),
        check: "extract".into(),
        status: "ERROR".into(),
        hint: if help.is_empty() {
            hint_for(&msg, is_sql)
        } else {
            help.into()
        },
        msg,
        location: Some((path.into(), 1)),
        ..Finding::default()
    }
}

fn na(unit: &str, check: &str, msg: String) -> Finding {
    Finding {
        unit: unit.into(),
        check: check.into(),
        msg,
        status: "NOT_APPLICABLE".into(),
        ..Finding::default()
    }
}

enum ExtractOutcome {
    Facts {
        facts: String,
        unmodeled: BTreeMap<String, usize>,
    },
    NotApplicable {
        reason: String,
        unmodeled: BTreeMap<String, usize>,
    },
}

fn extract_unit(text: &str, fmt: &str, label: &str, p: &Pack) -> Result<ExtractOutcome, String> {
    if fmt == "k8s" {
        let out = extract_k8s_with_options(
            text,
            p.replicas,
            false,
            &p.ignore,
            p.skip_unmodeled,
            true,
        )
        .map_err(|e| one_line(&e.0))?;
        for w in out.warnings {
            eprintln!("{w}")
        }
        return if let Some(reason) = out.empty_reason {
            Ok(ExtractOutcome::NotApplicable {
                reason,
                unmodeled: out.unmodeled_kinds,
            })
        } else {
            Ok(ExtractOutcome::Facts {
                facts: out.dsl,
                unmodeled: out.unmodeled_kinds,
            })
        };
    }
    let name = Path::new(label)
        .file_name()
        .and_then(|s| s.to_str())
        .unwrap_or("");
    if fmt == "k8s_rbac" {
        let out = extract_k8s_rbac_with_options(text, name, p.skip_unmodeled)
            .map_err(|e| one_line(&e.0))?;
        for w in out.warnings {
            eprintln!("{w}")
        }
        return if let Some(reason) = out.empty_reason {
            Ok(ExtractOutcome::NotApplicable {
                reason,
                unmodeled: out.unmodeled_kinds,
            })
        } else {
            Ok(ExtractOutcome::Facts {
                facts: out.dsl,
                unmodeled: out.unmodeled_kinds,
            })
        };
    }
    if fmt == "aws_iam" {
        let out = extract_aws_iam_with_options(text, name).map_err(|e| one_line(&e.0))?;
        for w in out.warnings {
            eprintln!("{w}")
        }
        return if let Some(reason) = out.empty_reason {
            Ok(ExtractOutcome::NotApplicable {
                reason,
                unmodeled: out.unmodeled_kinds,
            })
        } else {
            Ok(ExtractOutcome::Facts {
                facts: out.dsl,
                unmodeled: out.unmodeled_kinds,
            })
        };
    }
    let (facts, warnings) = extract_config_with_warnings(text, fmt, name, p.replicas, false, &[])
        .map_err(|e| one_line(&e.0))?;
    for w in warnings {
        eprintln!("{w}")
    }
    Ok(ExtractOutcome::Facts {
        facts,
        unmodeled: BTreeMap::new(),
    })
}

fn format_unmodeled_summary(counts: &BTreeMap<String, usize>) -> (usize, String) {
    let total: usize = counts.values().sum();
    let summary = counts
        .iter()
        .map(|(k, v)| format!("{k}: {v}"))
        .collect::<Vec<_>>()
        .join(", ");
    (total, summary)
}

fn verify(solver: &Solver, spec: String) -> (String, String) {
    if crate::solver::is_interrupted() {
        return ("ERROR".into(), "verification cancelled".into());
    }
    let cfg = match solver.get_or_init(check_solver) {
        Ok(c) => c,
        Err(tools::CliErr::Msg(m) | tools::CliErr::Spec(m)) => {
            return ("ERROR".into(), one_line(m))
        }
    };
    let payload = obj! {
        "schema_source": s("config_policy"),
        "spec_text": s(spec),
        "source_name": s("<generated spec>"),
        "reference_timeout_s": Json::Float(60.0),
    };
    let (ok, r) = handle_decl_check(cfg, &payload);
    let field = |key| r.get(key).and_then(Json::as_str).unwrap_or("");
    if !ok {
        let st = match field("error_kind") {
            "spec" => "SPEC ERROR",
            "domain_mismatch" => "DOMAIN MISMATCH",
            _ => "ERROR",
        };
        return (st.into(), one_line(field("message")));
    }
    (field("status").into(), one_line(field("detail")))
}

fn locate_sql(u: &Unit, needle: &str) -> (String, usize) {
    if let Some(text) = &u.stdin {
        if !needle.is_empty() {
            if let Some(pos) = text.lines().position(|ln| ln.contains(needle)) {
                return (u.name.clone(), pos + 1);
            }
        }
        return (u.name.clone(), 1);
    }
    if !needle.is_empty() {
        for label in &u.files {
            if let Ok(text) = fs::read_to_string(label) {
                if let Some(pos) = text.lines().position(|ln| ln.contains(needle)) {
                    return (label.clone(), pos + 1);
                }
            }
        }
    }
    (
        u.files.first().cloned().unwrap_or_else(|| u.name.clone()),
        1,
    )
}

fn sql_unit(
    a: &Args,
    p: &Pack,
    u: &Unit,
    checks: &[&Check],
    solver: &Solver,
    notes: &mut Vec<String>,
    sql_no_releases: &mut bool,
) -> Vec<Finding> {
    let name = &u.name;
    let first = u.files.first().map(String::as_str).unwrap_or(name.as_str());
    let (inputs, stdin_src, releases_path): (Vec<String>, StdinSource<'_>, Option<PathBuf>) =
        if let Some(text) = &u.stdin {
            let rel = if a.releases.is_empty() {
                None
            } else {
                let cand = PathBuf::from(&a.releases);
                match cand.symlink_metadata() {
                    Ok(m) if m.is_symlink() => {
                        return vec![error(
                            name,
                            first,
                            format!("{} is a symbolic link (not followed)", a.releases),
                            "replace it with a regular file",
                            true,
                        )];
                    }
                    Ok(m) if m.file_type().is_file() => Some(cand),
                    Ok(_) => {
                        return vec![error(
                            name,
                            first,
                            format!("{} is not a regular file", a.releases),
                            "replace it with a regular file",
                            true,
                        )];
                    }
                    Err(e) => {
                        return vec![error(
                            name,
                            first,
                            format!("cannot inspect {}: {}", a.releases, py_strerror(&e)),
                            "pass a readable regular releases manifest file",
                            true,
                        )];
                    }
                }
            };
            (vec!["-".into()], StdinSource::Provided(text.as_str()), rel)
        } else {
            let mut rel = None;
            if !p.releases.is_empty() {
                let parent_dir = Path::new(first)
                    .parent()
                    .filter(|d| !d.as_os_str().is_empty())
                    .unwrap_or_else(|| Path::new("."));
                let cand = parent_dir.join(&p.releases);
                match cand.symlink_metadata() {
                    Ok(m) if m.is_symlink() => {
                        return vec![error(
                            name,
                            first,
                            format!("{} is a symbolic link (not followed)", p.releases),
                            "replace it with a regular file",
                            true,
                        )];
                    }
                    Ok(m) if m.file_type().is_file() => {
                        rel = Some(cand);
                    }
                    Ok(_) => {
                        return vec![error(
                            name,
                            first,
                            format!("{} is not a regular file", p.releases),
                            "replace it with a regular file",
                            true,
                        )];
                    }
                    Err(e) if e.kind() == std::io::ErrorKind::NotFound => {}
                    Err(e) => {
                        return vec![error(
                            name,
                            first,
                            format!("cannot inspect {}: {}", p.releases, py_strerror(&e)),
                            "check permissions or replace it with a regular file",
                            true,
                        )];
                    }
                }
            }
            (u.files.clone(), StdinSource::Forbidden, rel)
        };
    if releases_path.is_none() {
        *sql_no_releases = true;
        notes.push(format!(
            "NOTE {name}: no releases manifest (0 running releases declared; app read/write and soft-delete interactions unmodeled)"
        ));
    }
    let dialect = if p.dialect.is_empty() {
        None
    } else {
        Some(p.dialect.as_str())
    };
    let all_props: Vec<String> = checks.iter().map(|c| c.prop.clone()).collect();
    if let Err(e) = extract_sql_migration(
        &inputs,
        stdin_src,
        dialect,
        releases_path.as_deref(),
        p.allow_rollback,
        p.horizon,
        Some(&all_props),
        None,
    ) {
        return vec![error(name, first, one_line(&e.0), "", true)];
    }

    let mut sqlms = Vec::with_capacity(checks.len());
    for c in checks {
        match extract_sql_migration(
            &inputs,
            stdin_src,
            dialect,
            releases_path.as_deref(),
            p.allow_rollback,
            p.horizon,
            Some(std::slice::from_ref(&c.prop)),
            None,
        ) {
            Ok(s) => sqlms.push(s),
            Err(e) => return vec![error(name, first, one_line(&e.0), "", true)],
        }
    }

    let cfg = match solver.get_or_init(check_solver) {
        Ok(c) => c,
        Err(tools::CliErr::Msg(m) | tools::CliErr::Spec(m)) => {
            let msg = one_line(m);
            let h = hint_for(&msg, true);
            return checks
                .iter()
                .map(|c| Finding {
                    unit: name.clone(),
                    check: c.id.clone(),
                    status: "ERROR".into(),
                    msg: msg.clone(),
                    hint: h.clone(),
                    location: Some(locate_sql(u, &c.locate)),
                    ..Finding::default()
                })
                .collect();
        }
    };

    let mut results = Vec::with_capacity(checks.len());
    for (c, sqlm) in checks.iter().zip(sqlms.iter()) {
        if crate::solver::is_interrupted() {
            break;
        }
        let res = verify_sqlm(cfg, sqlm, "<generated spec>");
        if crate::solver::is_interrupted() {
            break;
        }
        let status = res.status.to_string();
        let (msg, hint) = match res.status {
            "VIOLATION" => (c.msg.clone(), c.hint.clone()),
            "ERROR" | "SPEC ERROR" | "DOMAIN MISMATCH" => (
                one_line(&res.detail),
                "the extracted spec was refused by the checker: check that the pack (dialect, format) matches the input, or report it".into(),
            ),
            _ => (format!("{}: {}", res.status, one_line(&res.detail)), String::new()),
        };
        results.push(Finding {
            unit: name.clone(),
            check: c.id.clone(),
            status,
            msg,
            hint,
            location: Some(locate_sql(u, &c.locate)),
            ..Finding::default()
        });
    }
    results
}

fn unit(
    a: &Args,
    p: &Pack,
    u: &mut Unit,
    checks: &[&Check],
    solver: &Solver,
    unmodeled_total: &mut BTreeMap<String, usize>,
    notes: &mut Vec<String>,
) -> Vec<Finding> {
    let name = &u.name;
    let mut inputs = vec![];
    let mut detected = String::new();
    for label in &u.files {
        if crate::solver::is_interrupted() {
            return vec![];
        }
        let filename = if a.stdin && a.name.is_empty() {
            ""
        } else {
            Path::new(label)
                .file_name()
                .and_then(|s| s.to_str())
                .unwrap_or("")
        };
        let r = u
            .stdin
            .clone()
            .map_or_else(|| read(label), Ok)
            .and_then(|text| {
                detect_format(&text, filename)
                    .map(|fmt| (text, fmt))
                    .map_err(|e| one_line(&e.0))
            });
        let (text, fmt) = match r {
            Ok(v) => v,
            Err(m) if !a.stdin && m.contains("cannot detect config format") => {
                u.na.push(label.clone());
                continue;
            }
            Err(m) => {
                return vec![error(
                    name,
                    label,
                    if name == label {
                        m
                    } else {
                        format!("{label}: {m}")
                    },
                    "",
                    false,
                )]
            }
        };
        let fmt = if p.fmt == "k8s_rbac" && matches!(fmt.as_str(), "k8s" | "k8s_rbac") {
            "k8s_rbac".to_string()
        } else if p.fmt == "aws_iam" && matches!(fmt.as_str(), "aws_iam" | "terraform") {
            "aws_iam".to_string()
        } else {
            fmt
        };
        if p.fmt != "auto" && fmt != p.fmt {
            if a.stdin {
                return vec![error(
                    name,
                    label,
                    format!("stdin is {fmt}, but pack '{}' reads {}", p.name, p.fmt),
                    "pipe the input the pack expects",
                    false,
                )];
            }
            u.na.push(label.clone());
            continue;
        }
        if !detected.is_empty() && fmt != detected {
            return vec![error(
                name,
                label,
                format!("{label}: mixes {detected} and {fmt} in one unit"),
                "use a pack with an explicit `format` or `unit = \"file\"`",
                false,
            )];
        }
        detected = fmt;
        inputs.push((label, text));
    }
    if inputs.is_empty() {
        return vec![na(
            name,
            "*",
            format!(
                "no {} documents",
                if p.fmt == "auto" {
                    "supported config"
                } else {
                    &p.fmt
                }
            ),
        )];
    }
    let first = inputs[0].0;
    if inputs.len() > 1 && !matches!(detected.as_str(), "k8s" | "k8s_rbac") {
        return vec![error(
            name,
            first,
            format!(
                "{} {detected} files in one unit; only Kubernetes manifests can be combined",
                inputs.len()
            ),
            "use `unit = \"file\"` for this format",
            false,
        )];
    }
    let joined = if inputs.len() == 1 {
        inputs[0].1.clone()
    } else {
        inputs
            .iter()
            .map(|(_, t)| {
                if t.ends_with('\n') {
                    t.clone()
                } else {
                    format!("{t}\n")
                }
            })
            .collect::<Vec<_>>()
            .join("\n---\n")
    };
    let (facts, unit_unmodeled) = match extract_unit(&joined, &detected, if a.stdin { &a.name } else { first }, p) {
        Ok(ExtractOutcome::Facts { facts, unmodeled }) => (facts, unmodeled),
        Ok(ExtractOutcome::NotApplicable { reason, unmodeled }) => {
            if !unmodeled.is_empty() {
                let (cnt, summary) = format_unmodeled_summary(&unmodeled);
                notes.push(format!(
                    "NOTE {name}: skipped {cnt} unmodeled Kubernetes resource(s) (not checked): {summary}"
                ));
                for (k, v) in unmodeled {
                    *unmodeled_total.entry(k).or_insert(0) += v;
                }
            }
            return vec![na(name, "*", reason)];
        }
        Err(m)
            if m.contains("contains no modeled resources after ignoring kinds")
                || m.contains("Terraform plan contains no managed resources") =>
        {
            return vec![na(name, "*", m)]
        }
        Err(m) => {
            if inputs.len() == 1 && first != name {
                return vec![error(name, first, format!("{first}: {m}"), "", false)];
            }
            if inputs.len() > 1 {
                for (label, text) in &inputs {
                    if extract_unit(text, &detected, label, p).is_err_and(|msg| msg == m) {
                        return vec![error(name, label, format!("{label}: {m}"), "", false)];
                    }
                }
            }
            return vec![error(name, first, m, "", false)];
        }
    };
    if !unit_unmodeled.is_empty() {
        let (cnt, summary) = format_unmodeled_summary(&unit_unmodeled);
        notes.push(format!(
            "NOTE {name}: skipped {cnt} unmodeled Kubernetes resource(s) (not checked): {summary}"
        ));
        for (k, v) in unit_unmodeled {
            *unmodeled_total.entry(k).or_insert(0) += v;
        }
    }
    let vars: Vec<_> = facts
        .lines()
        .filter_map(|line| {
            let mut fields = line.split_whitespace();
            if !matches!(fields.next(), Some("var" | "int")) {
                return None;
            }
            fields
                .next()?
                .split(|c: char| !c.is_ascii_alphanumeric() && c != '_')
                .next()
        })
        .collect();
    let mut results = vec![];
    let mut instances = vec![];
    for &c in checks {
        if !c.requires.is_empty() && !vars.iter().any(|v| select::wild(&c.requires, v)) {
            results.push(na(name, &c.id, format!("no fact matches {}", c.requires)));
            continue;
        }
        if c.each.is_empty() {
            instances.push((c, ""));
            continue;
        }
        let before = instances.len();
        instances.extend(
            vars.iter()
                .filter(|v| select::wild(&c.each, v))
                .map(|&v| (c, v)),
        );
        if instances.len() == before {
            results.push(na(name, &c.id, format!("no fact matches {}", c.each)))
        }
    }
    for (c, entity) in instances {
        if crate::solver::is_interrupted() {
            break;
        }
        let spec = format!(
            "# xiryu guard: pack {}, check {}\nmode bmc\nsteps 0\n{facts}\n{} {}\n",
            p.name,
            c.id,
            c.prop,
            c.expr.replace("{var}", entity)
        );
        let (status, detail) = verify(solver, spec);
        if crate::solver::is_interrupted() {
            break;
        }
        let (msg, hint) = match status.as_str() {
            "VIOLATION" => (c.msg.clone(), c.hint.clone()),
            "ERROR" | "SPEC ERROR" | "DOMAIN MISMATCH" => (
                detail,
                "the extracted spec was refused by the checker: check that the pack (dialect, format) matches the input, or report it".into(),
            ),
            _ => (format!("{status}: {detail}"), String::new()),
        };
        let loc = inputs
            .iter()
            .find_map(|(path, t)| {
                t.lines()
                    .position(|ln| !c.locate.is_empty() && ln.contains(&c.locate))
                    .map(|i| ((*path).clone(), i + 1))
            })
            .unwrap_or((first.clone(), 1));
        results.push(Finding {
            unit: name.clone(),
            check: c.id.clone(),
            entity: entity.into(),
            status,
            msg,
            hint,
            location: Some(loc),
            ..Finding::default()
        })
    }
    results
}

pub(super) fn run(
    a: &Args,
    p: &Pack,
    checks: &[&Check],
    d: &mut Selection,
    waivers: &mut [Waiver],
    cwd: &Path,
) -> Vec<Finding> {
    let solver = OnceCell::new();
    let mut findings = vec![];
    for u in &mut d.units {
        if crate::solver::is_interrupted() {
            return findings;
        }
        if p.extractor == "sql_migration" {
            findings.extend(sql_unit(
                a,
                p,
                u,
                checks,
                &solver,
                &mut d.notes,
                &mut d.sql_no_releases,
            ));
        } else {
            findings.extend(unit(
                a,
                p,
                u,
                checks,
                &solver,
                &mut d.unmodeled_kinds,
                &mut d.notes,
            ));
        }
        if crate::solver::is_interrupted() {
            return findings;
        }
    }
    for (rel, why) in &d.skipped {
        let hint = if d.unreadable.contains(rel) {
            "make it readable to the user running guard, or exclude it explicitly (--exclude) to accept that it is not checked"
        } else {
            "exclude it explicitly (--exclude or the pack's exclude) to accept that it is not checked, or render it and pipe it with --from-stdin"
        };
        findings.push(Finding {
            unit: rel.clone(),
            check: "skipped".into(),
            status: "ERROR".into(),
            msg: format!("not checked: {why}"),
            hint: hint.into(),
            location: Some((rel.clone(), 1)),
            ..Finding::default()
        })
    }
    for f in findings.iter_mut().filter(|f| f.status == "VIOLATION") {
        for (i, w) in waivers.iter_mut().enumerate() {
            if (!w.pack.is_empty() && w.pack != p.name)
                || (w.check != "*" && w.check != f.check)
                || !select::glob(&w.target, &f.unit)
            {
                continue;
            }
            if w.expired {
                f.expired.get_or_insert(i);
                continue;
            }
            w.used += 1;
            f.waived = Some(i);
            f.status = "WAIVED".into();
            break;
        }
    }
    for (i, w) in waivers.iter().enumerate().filter(|(_, w)| w.expired) {
        let label = format!("waiver #{}", i + 1);
        findings.push(Finding {
            msg: format!(
                "{label} ({}, {}) expired on {}: {}",
                w.target, w.check, w.expires, w.reason
            ),
            unit: label,
            check: "waiver".into(),
            status: "WAIVER EXPIRED".into(),
            hint: "fix the finding or renew the waiver with a new reason and expiry date".into(),
            location: Some((select::relative(Path::new(&a.waivers), cwd), 1)),
            ..Finding::default()
        })
    }
    findings
}
