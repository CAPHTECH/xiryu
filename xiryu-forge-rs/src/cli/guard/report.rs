use super::*;
const SCHEMA: &str = "xiryu-guard/v1";
const UNMODELED: &str = "properties not in the pack's checks, fields the extractor does not read (docs/guard.en.md), interactions between units (each unit is checked on its own), files not selected, excluded or skipped, the deployed system itself; not a proof that the files match what runs";
const ORDER: [&str; 11] = [
    "VERIFIED",
    "VIOLATION",
    "WAIVED",
    "WAIVER EXPIRED",
    "INCONCLUSIVE",
    "VACUOUS",
    "REJECTED",
    "SPEC ERROR",
    "DOMAIN MISMATCH",
    "ERROR",
    "NOT_APPLICABLE",
];

/// A file that an earlier run wrote for `--json-out`, `--audit-log` or `--sarif`.
pub(super) fn is_report(path: &Path) -> bool {
    let Ok(text) = fs::read_to_string(path) else { return false };
    let Ok(doc) = crate::json::parse_json(text.lines().next().filter(|l| l.len() > 1).unwrap_or(&text)) else { return false };
    let is = |value: Option<&Json>, name: &str| value.and_then(Json::as_str) == Some(name);
    let has = |keys: &[&str]| keys.iter().all(|k| doc.get(k).is_some());
    let driver = || {
        let Some(Json::Array(runs)) = doc.get("runs") else { return None };
        runs.first()?.get("tool")?.get("driver")?.get("name")
    };
    is(doc.get("schema"), SCHEMA) && has(&["exit_code", "result", "scope", "units", "results"])
        || is(doc.get("schema"), "xiryu-guard-audit/v1") && has(&["event", "waivers_file"])
        || is(driver(), "xiryu-guard")
}

pub(super) fn error(msg: &str) -> Json {
    obj! {
        "schema": s(SCHEMA),
        "exit_code": num(2),
        "result": s("ERROR"),
        "pack": Json::Null,
        "scope": s("not a proof (no verdict)"),
        "unmodeled": s("everything"),
        "summary": Json::Null,
        "waivers": Json::Null,
        "notes": strings(&[]),
        "units": strings(&[]),
        "skipped": strings(&[]),
        "results": strings(&[]),
        "error": s(msg),
    }
}

fn waiver(i: usize, w: &Waiver) -> Json {
    obj! {
        "waiver": num(i+1),
        "target": s(&w.target),
        "check": s(&w.check),
        "reason": s(&w.reason),
        "expires": opt(&w.expires),
    }
}

fn finding(f: &Finding, ws: &[Waiver]) -> Json {
    let w = |i: Option<usize>| i.map_or(Json::Null, |j| waiver(j, &ws[j]));
    obj! {
        "unit": s(&f.unit),
        "check": s(&f.check),
        "entity": opt(&f.entity),
        "status": s(&f.status),
        "exit_code": num(f.code()),
        "message": s(&f.msg),
        "hint": opt(&f.hint),
        "location": f.location.as_ref().map_or(Json::Null,|(path,line)|obj! {"path": s(path),"line": num(*line)}),
        "waiver": w(f.waived),
        "expired_waiver": w(f.expired),
    }
}

fn human_findings(out: &mut Vec<String>, fs: &[Finding], ws: &[Waiver], a: &Args) {
    let mut order = vec![];
    let mut groups = BTreeMap::new();
    for f in fs {
        groups
            .entry(&f.unit)
            .or_insert_with(|| {
                order.push(&f.unit);
                Vec::new()
            })
            .push(f)
    }
    for u in order {
        let group = &groups[u];
        for f in group {
            let ent = f.entity_label();
            match f.status.as_str() {
                "VERIFIED" | "NOT_APPLICABLE" => continue,
                "VIOLATION" => {
                    out.push(format!("[guard] FAIL {u}: {}{ent}: {}", f.check, f.msg));
                    if let Some(i) = f.expired {
                        out.push(format!(
                            "[guard]   waiver #{} for this finding expired on {}",
                            i + 1,
                            ws[i].expires
                        ))
                    }
                }
                "WAIVER EXPIRED" => out.push(format!("[guard] FAIL {}", f.msg)),
                "WAIVED" => {
                    if a.strict {
                        if let Some(i) = f.waived {
                            let w = &ws[i];
                            let expiry = if w.expires.is_empty() {
                                "no expiry".into()
                            } else {
                                format!("expires {}", w.expires)
                            };
                            out.push(format!(
                                "[guard] WAIVED {u}: {}{ent}: waiver #{}: {} ({expiry})",
                                f.check,
                                i + 1,
                                w.reason
                            ))
                        }
                    }
                    continue;
                }
                other => out.push(format!("[guard] {other} {u}: {}{ent}: {}", f.check, f.msg)),
            }
            if !f.hint.is_empty() {
                out.push(format!("[guard]   hint: {}", f.hint))
            }
        }
        if a.verbose {
            let ok = group.iter().filter(|f| f.status == "VERIFIED").count();
            if ok > 0 {
                out.push(format!("[guard] ok {u}: {ok} check(s) VERIFIED"))
            }
            for f in group.iter().filter(|f| f.status == "NOT_APPLICABLE") {
                out.push(format!("[guard] n/a {u}: {}: {}", f.check, f.msg))
            }
        }
    }
}

pub(super) fn render(
    a: &Args,
    p: &Pack,
    checks: &[&Check],
    d: &Selection,
    fs: &[Finding],
    ws: &[Waiver],
) -> (usize, String, Json) {
    let kind = if p.dir { "directory" } else { "file" };
    let ids: Vec<_> = checks.iter().map(|c| c.id.clone()).collect();
    let n = d.units.len();
    let is_sql = p.extractor == "sql_migration";
    let head = if is_sql {
        let dialect = if p.dialect.is_empty() {
            "manifest/postgres"
        } else {
            p.dialect.as_str()
        };
        format!(
            "[guard] Pack: {} ({}; extractor sql_migration, dialect {dialect}, unit {kind}; {} check(s): {})",
            p.name,
            p.source,
            ids.len(),
            ids.join(", ")
        )
    } else {
        format!(
            "[guard] Pack: {} ({}; extractor config_policy, format {}, unit {kind}; {} check(s): {})",
            p.name,
            p.source,
            p.fmt,
            ids.len(),
            ids.join(", ")
        )
    };
    let mut out = vec![head];
    out.extend(d.notes.iter().map(|v| format!("[guard] {v}")));
    human_findings(&mut out, fs, ws, a);
    let mut counts = BTreeMap::new();
    let mut by_unit = BTreeMap::new();
    let mut checked = BTreeSet::new();
    for f in fs {
        *counts.entry(f.status.as_str()).or_insert(0usize) += 1;
        by_unit.entry(&f.unit).or_insert_with(Vec::new).push(f);
        if f.status != "NOT_APPLICABLE" && !matches!(f.check.as_str(), "skipped" | "waiver") {
            checked.insert(&f.unit);
        }
    }
    let mut summary = vec![];
    let mut results = vec![];
    for st in ORDER {
        if let Some(&k) = counts.get(st) {
            summary.push(format!("{k} {st}"));
            results.push((st.into(), num(k)))
        }
    }
    let skipped = d.skipped.len();
    out.push(format!("[guard] Summary: {n} unit(s) selected, {} checked; {} file(s) excluded, {skipped} skipped; results: {}",checked.len(),d.excluded,if summary.is_empty(){"none".into()}else{summary.join(", ")}));
    let applied = counts.get("WAIVED").copied().unwrap_or(0);
    let expired = ws.iter().filter(|w| w.expired).count();
    let unused = ws.iter().filter(|w| !w.expired && w.used == 0).count();
    if !ws.is_empty() {
        out.push(format!("[guard] Waivers: {} in {}; {applied} finding(s) waived, {expired} expired, {unused} unused{}",ws.len(),a.waivers,if a.strict{""}else{" (--strict lists every waiver decision)"}));
        if a.strict {
            for (i, w) in ws
                .iter()
                .enumerate()
                .filter(|(_, w)| !w.expired && w.used == 0)
            {
                out.push(format!(
                    "[guard] UNUSED waiver #{} ({}, {}): {}",
                    i + 1,
                    w.target,
                    w.check,
                    w.reason
                ))
            }
        }
    }
    if n == 0 && skipped == 0 {
        out.push("[guard] Nothing to check: no selected unit contains a changed file".into())
    }
    let (mut verdict, mut na, mut with_skip, mut na_files, mut na_elsewhere) = (0, 0, 0, 0, 0);
    let mut nv = BTreeMap::new();
    let mut units = vec![];
    for u in &d.units {
        let group = by_unit.get(&u.name).map(Vec::as_slice).unwrap_or(&[]);
        let sk: Vec<_> = d
            .skipped
            .iter()
            .filter(|(f, _)| p.dir && select::parent(f) == u.name)
            .map(|(f, _)| f.clone())
            .collect();
        let mut code = group.iter().map(|f| f.code()).max().unwrap_or(2);
        if !sk.is_empty() {
            with_skip += 1;
            code = code.max(2)
        }
        let mut complete = !group.is_empty() && sk.is_empty();
        let mut not_app = 0;
        for f in group {
            match f.status.as_str() {
                "VERIFIED" | "VIOLATION" | "WAIVED" => {}
                "NOT_APPLICABLE" => not_app += 1,
                st => {
                    complete = false;
                    if f.check != "skipped" && st != "WAIVER EXPIRED" {
                        *nv.entry(st).or_insert(0usize) += 1
                    }
                }
            }
        }
        let outcome = if complete && not_app == group.len() {
            na += 1;
            "not_applicable"
        } else {
            na_files += u.na.len();
            na_elsewhere += not_app;
            if complete {
                verdict += 1;
                "verdict"
            } else {
                "no_verdict"
            }
        };
        units.push(obj! {
            "unit": s(&u.name),
            "files": strings(&u.files),
            "files_not_applicable": strings(&u.na),
            "files_skipped": strings(&sk),
            "outcome": s(outcome),
            "exit_code": num(code),
        })
    }
    let no = n - verdict - na;
    let mut parts: Vec<_> = ORDER
        .iter()
        .filter_map(|st| nv.get(st).map(|k| format!("{k} {st} result(s)")))
        .collect();
    if with_skip > 0 {
        parts.push(format!("{with_skip} unit(s) with a skipped file"))
    }
    let subset = if ids.len() == p.checks.len() {
        String::new()
    } else {
        format!(", --checks: {} of {}", ids.len(), p.checks.len())
    };
    let mut scope = if verdict == 0 {
        "not a proof (no unit has a verdict): ".to_owned()
    } else {
        String::new()
    };
    let bound = if is_sql {
        "on the bounded sql_migration model of the unit's migrations (DRAT-certified bmc up to the model's horizon + 1-step DRAT TV: Path A .xry == Path B BSemantics)"
    } else {
        "bounded at steps 0 (bmc) on the facts the config_policy extractor read"
    };
    scope += &format!("guard pack {} ({} check(s){subset}), per unit, each check {bound}: {verdict} of {n} selected unit(s) with a verdict on every applicable check; no verdict: {no} unit(s)",p.name,ids.len());
    if !parts.is_empty() {
        scope += &format!(" ({})", parts.join(", "))
    }
    scope += &format!("; not applicable: {na} unit(s)");
    if na_files > 0 {
        scope += &format!(", {na_files} file(s) not read in other units")
    }
    if na_elsewhere > 0 {
        scope += &format!(", {na_elsewhere} check result(s) in other units")
    }
    scope += &format!("; skipped: {skipped} selected file(s) not read (ERROR); excluded: {} file(s); waived: {applied} violation(s) (those checks do not hold)",d.excluded);
    if !a.changed.is_empty() {
        scope += if d.notes.is_empty() {
            "; selection: only units touched by --changed-files"
        } else {
            "; selection: every selected unit (--changed-files lists a file that changes the check conditions)"
        }
    }
    if a.stdin {
        scope += "; selection: one unit read from stdin"
    }
    if !d.unmodeled_kinds.is_empty() {
        let total: usize = d.unmodeled_kinds.values().sum();
        let kinds = d
            .unmodeled_kinds
            .iter()
            .map(|(k, v)| format!("{k}: {v}"))
            .collect::<Vec<_>>()
            .join(", ");
        scope += &format!(
            "; unmodeled resources skipped (not checked): {total} resource(s) ({kinds})"
        );
    }
    if d.sql_no_releases {
        scope += "; no releases manifest (0 running releases declared; app read/write and soft-delete interactions unmodeled)";
    }
    let mut unmodeled_parts = Vec::new();
    if d.sql_no_releases {
        unmodeled_parts.push(
            "no releases manifest (0 running releases declared; app read/write and soft-delete interactions unmodeled)".to_owned(),
        );
    }
    if is_sql {
        unmodeled_parts.push(
            "explicit-state BFS cross-checking (reference.py:evaluate()) and the acceptance gate are not run by native guard (use xiryu domain check sql_migration or check --domain sql_migration)".to_owned(),
        );
    }
    if !d.unmodeled_kinds.is_empty() {
        let kinds = d
            .unmodeled_kinds
            .iter()
            .map(|(k, v)| format!("{k}: {v}"))
            .collect::<Vec<_>>()
            .join(", ");
        unmodeled_parts.push(format!("unmodeled Kubernetes kinds skipped ({kinds})"));
    }
    unmodeled_parts.push(UNMODELED.to_owned());
    let unmodeled = unmodeled_parts.join(", ");
    out.push(agent::scope_line(&scope, &unmodeled));
    let nothing = n > 0 && checked.is_empty() && a.changed.is_empty();
    let mut code = fs.iter().map(Finding::code).max().unwrap_or(0);
    if nothing {
        out.push("[guard] ERROR nothing was checked: no selected input contains anything the pack's extractor models".into());
        out.push("[guard]   hint: point the targets at the configuration this pack reads, or pick another pack (-v lists the units)".into());
        code = code.max(2)
    }
    let label = ["PASS", "FAIL", "ERROR", "INCONCLUSIVE", "REJECTED"][code];
    out.push(format!("[guard] Result: {label}"));
    let pack = obj! {
        "name": s(&p.name),
        "source": s(&p.source),
        "extractor": s(&p.extractor),
        "format": if is_sql { Json::Null } else { s(&p.fmt) },
        "dialect": if is_sql { opt(&p.dialect) } else { Json::Null },
        "unit": s(kind),
        "checks": strings(&ids),
    };
    let summary = obj! {
        "units_selected": num(n),
        "units_with_verdict": num(verdict),
        "units_without_verdict": num(no),
        "units_not_applicable": num(na),
        "files_skipped": num(skipped),
        "files_excluded": num(d.excluded),
        "nothing_checked": Json::Bool(nothing),
        "results": Json::Object(results),
    };
    let waivers = if a.waivers.is_empty() {
        Json::Null
    } else {
        obj! {
            "file": s(&a.waivers),
            "total": num(ws.len()),
            "applied": num(applied),
            "expired": num(expired),
            "unused": num(unused),
        }
    };
    let skipped = Json::Array(
        d.skipped
            .iter()
            .map(|(path, why)| obj! {"path": s(path),"reason": s(why)})
            .collect(),
    );
    let doc = obj! {
        "schema": s(SCHEMA),
        "exit_code": num(code),
        "result": s(label),
        "pack": pack,
        "scope": s(scope),
        "unmodeled": s(unmodeled),
        "summary": summary,
        "waivers": waivers,
        "notes": strings(&d.notes),
        "units": Json::Array(units),
        "skipped": skipped,
        "results": Json::Array(fs.iter().map(|f|finding(f,ws)).collect()),
        "error": Json::Null,
    };
    (code, out.join("\n"), doc)
}

pub(super) fn audit(a: &Args, p: &Pack, fs: &[Finding], ws: &[Waiver]) -> Result<(), String> {
    let time = pack::now();
    let mut records = vec![];
    let mut event = |i: usize, kind: &str, f: Option<&Finding>| {
        let Json::Object(mut fields) = waiver(i, &ws[i]) else {
            unreachable!()
        };
        fields.extend([
            ("schema".into(), s("xiryu-guard-audit/v1")),
            ("time".into(), s(&time)),
            ("pack".into(), s(&p.name)),
            ("waivers_file".into(), s(&a.waivers)),
            ("event".into(), s(kind)),
        ]);
        if let Some(f) = f {
            fields.extend([
                ("unit".into(), s(&f.unit)),
                ("finding_check".into(), s(&f.check)),
                ("entity".into(), opt(&f.entity)),
            ])
        }
        fields.sort_by(|a, b| a.0.cmp(&b.0));
        records.push(format!(
            "{{{}}}",
            fields
                .into_iter()
                .map(|(k, v)| format!("\"{k}\": {}", v.to_json_string()))
                .collect::<Vec<_>>()
                .join(", ")
        ));
    };
    for f in fs {
        if let Some(i) = f.waived {
            event(i, "applied", Some(f))
        } else if let Some(i) = f.expired {
            event(i, "expired_not_applied", Some(f))
        }
    }
    for (i, w) in ws.iter().enumerate() {
        if w.expired {
            event(i, "expired", None)
        } else if w.used == 0 {
            event(i, "unused", None)
        }
    }
    if a.audit.is_empty() {
        for r in records {
            eprintln!("[guard] AUDIT {r}")
        }
    } else {
        let err = |e: std::io::Error| {
            format!("cannot write --audit-log {}: {}", a.audit, py_strerror(&e))
        };
        let mut file = fs::OpenOptions::new()
            .create(true)
            .append(true)
            .open(&a.audit)
            .map_err(err)?;
        for r in records {
            writeln!(file, "{r}").map_err(err)?
        }
    }
    Ok(())
}
