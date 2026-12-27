//! Compare finite histories on a shared declarative schema. Enumerate Path B
//! and replay each reported witness against both Path A translations. With
//! `--allow`, filter declared first-divergence changes without modifying model
//! assumptions and DRAT-certify the absence of out-of-scope first divergences.
mod allow;
mod certify;
pub(super) mod component;

use super::*;
use crate::cnf::Val;
use crate::explore::{fold, models, subst, ExploreError, Layer};
use crate::tv::{eval_b, BExpr, BSemantics};
use allow::{bind_allowances, matches_rule, parse_allowance_files, Allowance, Direction};
use certify::{
    certify_bounded_bmc, certify_inductive_closure, check_spec_atom_alignment, CertOutcome,
};
use std::collections::{BTreeMap, BTreeSet, HashMap};
use xiryu_decl_ir::{BoolExpr, DeclarativeSpec, EnumOperand, IntExpr, VarValues};

type State = Vec<usize>;
type Search<T> = Result<T, SearchError>;

#[derive(Debug)]
enum SearchError {
    Budget(String),
    Unsupported(String),
    DomainMismatch(String),
    Tool(String),
}

impl From<ExploreError> for SearchError {
    fn from(e: ExploreError) -> Self {
        match e {
            ExploreError::Budget(m) => Self::Budget(m),
            ExploreError::Tool(m) => Self::Tool(m),
        }
    }
}

enum LoadErr {
    Cli(CliErr),
    Rejected(String),
}

impl From<CliErr> for LoadErr {
    fn from(e: CliErr) -> Self {
        LoadErr::Cli(e)
    }
}

fn map_plugin_load_err(err: crate::frontend_plugin_spec::FrontendPluginError) -> LoadErr {
    match err {
        crate::frontend_plugin_spec::FrontendPluginError::KernelRejected {
            domain,
            source_name,
            detail,
        } => LoadErr::Rejected(format!(
            "xiryu-kernel rejected 1-step translation validation proof on {} (plugin domain '{domain}'): {}",
            tools::printable_str(&source_name),
            tools::one_line(&detail)
        )),
        other => LoadErr::Cli(CliErr::msg(other.to_string())),
    }
}

fn map_verified_domain_load_err(err: crate::verified_domain_spec::VerifiedDomainError) -> LoadErr {
    match err {
        crate::verified_domain_spec::VerifiedDomainError::KernelRejected {
            domain,
            source_name,
            detail,
        } => LoadErr::Rejected(format!(
            "xiryu-kernel rejected 1-step translation validation proof on {} (native domain '{domain}'): {}",
            tools::printable_str(&source_name),
            tools::one_line(&detail)
        )),
        other => LoadErr::Cli(CliErr::msg(other.to_string())),
    }
}

struct Model {
    spec: Spec,
    decl: DeclarativeSpec,
    eff_decls: Vec<xiryu_decl_ir::VarDecl>,
    sem: BSemantics,
    actions: BTreeMap<String, usize>,
    spec_sha256: String,
    code_refs: Vec<crate::evidence::CodeRef>,
    prop_ids: BTreeMap<(String, usize), String>,
    frontend_origins: Vec<String>,
}

// Mirror trace refine's name resolution. An alias may repeat for the same
// item, but must never refer to two different items in its namespace.
fn check_aliases<const N: usize>(
    kind: &str,
    groups: impl Iterator<Item = [String; N]>,
) -> Result<(), CliErr> {
    let mut seen = BTreeMap::new();
    for (i, names) in groups.enumerate() {
        for name in names {
            if seen.insert(name.clone(), i).is_some_and(|prev| prev != i) {
                return Err(CliErr::msg(format!(
                    "ambiguous {kind} name {name:?} for trace replay"
                )));
            }
        }
    }
    Ok(())
}

struct ValidatedSide {
    spec: Spec,
    decl: DeclarativeSpec,
    sem: BSemantics,
    spec_sha256: String,
    code_refs: Vec<crate::evidence::CodeRef>,
    prop_ids: BTreeMap<(String, usize), String>,
    frontend_origins: Vec<String>,
}

enum SideLoad {
    Validated(ValidatedSide),
    RejectedSyntax(String),
    LoweringError(String),
    TvFailed(String),
    TvRejected(String),
    ToolError(String),
}

impl SideLoad {
    fn status_label(&self) -> &'static str {
        match self {
            SideLoad::Validated(_) => "accepted",
            SideLoad::RejectedSyntax(_) => "rejected",
            SideLoad::TvFailed(_) => "tv_failed",
            SideLoad::TvRejected(_) => "tv_rejected",
            SideLoad::LoweringError(_) | SideLoad::ToolError(_) => "error",
        }
    }

    fn error_detail(&self) -> Option<String> {
        match self {
            SideLoad::Validated(_) => None,
            SideLoad::RejectedSyntax(m)
            | SideLoad::LoweringError(m)
            | SideLoad::TvFailed(m)
            | SideLoad::TvRejected(m)
            | SideLoad::ToolError(m) => Some(tools::one_line(m)),
        }
    }
}

#[derive(Clone, Debug)]
struct DomainComparisonInfo {
    old_domain: String,
    new_domain: String,
    old_schema_name: String,
    new_schema_name: String,
    spec: String,
    old_status: &'static str,
    new_status: &'static str,
    old_error: Option<String>,
    new_error: Option<String>,
    comparable: Option<bool>,
}

impl DomainComparisonInfo {
    fn to_json(&self) -> Json {
        Json::Object(vec![
            ("old_domain".into(), Json::Str(self.old_domain.clone())),
            ("new_domain".into(), Json::Str(self.new_domain.clone())),
            (
                "old_schema_name".into(),
                Json::Str(self.old_schema_name.clone()),
            ),
            (
                "new_schema_name".into(),
                Json::Str(self.new_schema_name.clone()),
            ),
            ("spec".into(), Json::Str(self.spec.clone())),
            ("old_status".into(), Json::Str(self.old_status.into())),
            ("new_status".into(), Json::Str(self.new_status.into())),
            (
                "old_error".into(),
                self.old_error
                    .as_deref()
                    .map(|s| Json::Str(s.into()))
                    .unwrap_or(Json::Null),
            ),
            (
                "new_error".into(),
                self.new_error
                    .as_deref()
                    .map(|s| Json::Str(s.into()))
                    .unwrap_or(Json::Null),
            ),
            (
                "comparable".into(),
                self.comparable.map_or(Json::Null, Json::Bool),
            ),
        ])
    }
}

fn annotations_to_diff_meta(
    anns: crate::annotations::SpecAnnotations,
) -> (
    Vec<crate::evidence::CodeRef>,
    BTreeMap<(String, usize), String>,
) {
    let refs = crate::evidence::extract_code_refs(&anns);
    let ids = anns
        .by_property
        .into_iter()
        .filter_map(|(k, v)| v.id.map(|id| (k, id)))
        .collect();
    (refs, ids)
}

fn sanitize_plugin_diag(s: &str, max_chars: usize) -> String {
    let prefix: String = s.chars().take(max_chars).collect();
    crate::meta_common::printable(&prefix)
        .chars()
        .take(max_chars)
        .collect()
}

fn extract_tier2_annotations(
    schema_toml: &str,
    dsl_text: &str,
    source_name: &str,
    max_diagnostic_chars: usize,
) -> Result<
    (
        Vec<crate::evidence::CodeRef>,
        BTreeMap<(String, usize), String>,
    ),
    String,
> {
    let guard = crate::solver::TempDirGuard::new()
        .map_err(|e| sanitize_plugin_diag(e.message(), max_diagnostic_chars))?;
    let schema_path = guard.path().join("schema.toml");
    std::fs::write(&schema_path, schema_toml.as_bytes())
        .map_err(|e| sanitize_plugin_diag(&e.to_string(), max_diagnostic_chars))?;
    let schema_path_str = schema_path.to_str().ok_or_else(|| {
        sanitize_plugin_diag("non-UTF-8 temporary schema path", max_diagnostic_chars)
    })?;
    let schema =
        xiryu_decl_ir::schema::load_declarative_schema_from_source(schema_path_str, None, None)
            .map_err(|e| sanitize_plugin_diag(&e.message, max_diagnostic_chars))?;
    let anns =
        crate::annotations::read_dsl_annotations(dsl_text, &schema, None, Some(source_name))
            .map_err(|e| {
                let raw = match e {
                    crate::annotations::DslAnnotationError::Spec(se) => se.message,
                    crate::annotations::DslAnnotationError::Annotation(ae) => {
                        format!("ANNOTATION ERROR: {ae}")
                    }
                };
                sanitize_plugin_diag(&raw, max_diagnostic_chars)
            })?;
    Ok(annotations_to_diff_meta(anns))
}

fn load_side_independently(
    cfg: &SolverConfig,
    path: &Path,
    text: &str,
    schema: &xiryu_decl_ir::DeclarativeSchema,
) -> SideLoad {
    use xiryu_decl_ir::parser::{parse_declarative_spec, ParseOptions};
    let (base, _) = include_base_for_path(path);
    let (_, source) = refine_source(path);
    let opts = ParseOptions {
        base_dir: base.as_deref(),
        source_name: source.as_deref(),
        needs_steps: true,
        ..Default::default()
    };
    let decl = match parse_declarative_spec(schema, text, &opts) {
        Ok(d) => d,
        Err(e) if e.kind == xiryu_decl_ir::DeclErrorKind::Schema => {
            return SideLoad::ToolError(e.message)
        }
        Err(e) => return SideLoad::RejectedSyntax(e.message),
    };
    let xry = match xiryu_decl_xry::emit_xry_checked(&decl) {
        Ok(x) => x,
        Err(e) => match e.kind {
            xiryu_decl_ir::DeclErrorKind::Spec => return SideLoad::RejectedSyntax(e.message),
            xiryu_decl_ir::DeclErrorKind::Limit => return SideLoad::LoweringError(e.message),
            xiryu_decl_ir::DeclErrorKind::Schema => return SideLoad::ToolError(e.message),
        },
    };
    let spec = match crate::xry_parser::parse_xry_spec(&xry) {
        Ok(s) => s,
        Err(e) => return SideLoad::LoweringError(e),
    };
    let sem_raw = match xiryu_decl_semantics::build_semantics(&decl) {
        Ok(s) => s,
        Err(e) => match e.kind {
            xiryu_decl_ir::DeclErrorKind::Spec => return SideLoad::RejectedSyntax(e.message),
            xiryu_decl_ir::DeclErrorKind::Limit => return SideLoad::LoweringError(e.message),
            xiryu_decl_ir::DeclErrorKind::Schema => return SideLoad::ToolError(e.message),
        },
    };
    let (sem, _) = match crate::decl::sem_object_to_tv(&sem_raw) {
        Ok(s) => s,
        Err(e) => return SideLoad::ToolError(e),
    };
    let tv = match crate::tv::validate_translation_for(
        cfg,
        &sem,
        &spec,
        crate::tv::TvScope::IncludeTransitions,
    ) {
        Ok(r) => r,
        Err(e) => return SideLoad::ToolError(e.message().to_owned()),
    };
    if tv.status != "PASS" {
        let safe_path = tools::printable_str(&path.display().to_string());
        let safe_reason = tools::one_line(&tv.reason);
        if tv.has_rejected() {
            return SideLoad::TvRejected(format!(
                "xiryu-kernel rejected 1-step translation validation proof on {safe_path} (declarative domain '{}'): {safe_reason}",
                schema.name,
            ));
        }
        return SideLoad::TvFailed(format!(
            "1-step translation validation failed on {safe_path} (declarative domain '{}'): {safe_reason}",
            schema.name,
        ));
    }
    let spec_sha256 = crate::sha256::sha256_hex(text.as_bytes());
    let anns = match crate::annotations::read_dsl_annotations(
        text,
        schema,
        base.as_deref(),
        source.as_deref(),
    ) {
        Ok(a) => a,
        Err(crate::annotations::DslAnnotationError::Spec(se)) => {
            return match se.kind {
                xiryu_decl_ir::DeclErrorKind::Schema => SideLoad::ToolError(se.message),
                _ => SideLoad::RejectedSyntax(se.message),
            };
        }
        Err(crate::annotations::DslAnnotationError::Annotation(ae)) => {
            return SideLoad::RejectedSyntax(format!("ANNOTATION ERROR: {ae}"));
        }
    };
    let frontend_origins = {
        use crate::meta_origin_impl::DefaultMetaOriginPolicy;
        use crate::meta_origin_spec::MetaOriginPolicy;
        match DefaultMetaOriginPolicy.extract_spec_origin(&anns) {
            Ok(meta) => meta.frontend_origins,
            Err(e) => return SideLoad::RejectedSyntax(format!("ANNOTATION ERROR: {e}")),
        }
    };
    let (code_refs, prop_ids) = annotations_to_diff_meta(anns);
    SideLoad::Validated(ValidatedSide {
        spec,
        decl,
        sem,
        spec_sha256,
        code_refs,
        prop_ids,
        frontend_origins,
    })
}

fn load_validated_for_diff(
    cfg: &SolverConfig,
    path: &Path,
    schema: &xiryu_decl_ir::DeclarativeSchema,
) -> Result<ValidatedSide, LoadErr> {
    let text = read_utf8_file(path)?;
    match load_side_independently(cfg, path, &text, schema) {
        SideLoad::Validated(v) => Ok(v),
        SideLoad::RejectedSyntax(m) | SideLoad::LoweringError(m) => Err(LoadErr::Cli(CliErr::spec(m))),
        SideLoad::TvFailed(m) => Err(LoadErr::Cli(CliErr::msg(format!("DOMAIN MISMATCH: {m}")))),
        SideLoad::TvRejected(m) => Err(LoadErr::Rejected(m)),
        SideLoad::ToolError(m) => Err(LoadErr::Cli(CliErr::msg(m))),
    }
}

impl Model {
    fn from_validated(v: ValidatedSide) -> Result<Self, String> {
        let ValidatedSide {
            spec,
            decl,
            sem,
            spec_sha256,
            code_refs,
            prop_ids,
            frontend_origins,
        } = v;
        if sem.transitions.is_empty() {
            return Err("diff requires named operations".into());
        }
        check_aliases(
            "action",
            sem.transitions
                .iter()
                .map(|t| [t.label.clone(), t.name.clone()]),
        )
        .map_err(|e| match e {
            CliErr::Spec(m) | CliErr::Msg(m) => m,
        })?;
        let actions = sem
            .transitions
            .iter()
            .enumerate()
            .map(|(i, t)| (t.label.clone(), i))
            .collect();
        let eff_decls = decl.effective_decls();
        check_aliases(
            "variable",
            eff_decls.iter().map(|d| {
                [
                    decl_expr::display_name(d),
                    d.domain_name.clone(),
                    d.xry_name.clone(),
                ]
            }),
        )
        .map_err(|e| match e {
            CliErr::Spec(m) | CliErr::Msg(m) => m,
        })?;
        for d in &eff_decls {
            if let (VarValues::Strings(labels), VarValues::Strings(names)) =
                (&d.values, &d.xry_values)
            {
                check_aliases(
                    "enum value",
                    labels
                        .iter()
                        .zip(names)
                        .map(|(l, n)| [l.clone(), n.clone()]),
                )
                .map_err(|e| match e {
                    CliErr::Spec(m) | CliErr::Msg(m) => m,
                })?;
            }
        }
        if spec
            .decls
            .iter()
            .map(|d| &d.name)
            .ne(sem.vars.iter().map(|d| &d.name))
        {
            return Err("ambiguous state correspondence".into());
        }
        Ok(Self {
            spec,
            decl,
            eff_decls,
            sem,
            actions,
            spec_sha256,
            code_refs,
            prop_ids,
            frontend_origins,
        })
    }

    fn load(
        cfg: &SolverConfig,
        path: &Path,
        schema: &xiryu_decl_ir::DeclarativeSchema,
    ) -> Result<Self, LoadErr> {
        let validated = load_validated_for_diff(cfg, path, schema)?;
        Self::from_validated(validated).map_err(|m| LoadErr::Cli(CliErr::msg(m)))
    }

    fn initial(&self, cap: usize) -> Search<BTreeSet<State>> {
        let init = fold(&BExpr::And(vec![
            self.sem.init.clone(),
            self.sem.assume.clone(),
        ]));
        Ok(models(&self.sem, &init, Layer::Cur, cap, None)?
            .into_iter()
            .collect())
    }

    fn successor(&self, state: &State, label: &str, cap: usize) -> Search<Option<State>> {
        let tr = &self.sem.transitions[self.actions[label]];
        let rel = subst(&tr.rel, Some(Layer::Cur), state);
        let mut result = None;
        for next in models(&self.sem, &rel, Layer::Next, cap, None)? {
            if eval_b(&self.sem.assume, &next, None, None, &self.sem.transitions)
                .map_err(SearchError::Tool)?
            {
                if result.is_some() {
                    return Err(SearchError::Unsupported(format!(
                        "unsupported nondeterministic operation {label}"
                    )));
                }
                result = Some(next);
            }
        }
        Ok(result)
    }

    pub(super) fn successors(
        &self,
        state: &State,
        label: &str,
        max_branch: usize,
    ) -> Search<Vec<State>> {
        let tr = &self.sem.transitions[self.actions[label]];
        let rel = subst(&tr.rel, Some(Layer::Cur), state);
        let cap = max_branch.saturating_add(1);
        let mut result = Vec::new();
        for next in models(&self.sem, &rel, Layer::Next, cap, None)? {
            if eval_b(&self.sem.assume, &next, None, None, &self.sem.transitions)
                .map_err(SearchError::Tool)?
            {
                result.push(next);
                if result.len() >= cap {
                    break;
                }
            }
        }
        Ok(result)
    }

    fn state_bits(&self, s: &State) -> Result<Vec<bool>, String> {
        let values = s
            .iter()
            .enumerate()
            .map(|(j, &v)| self.sem.vars[j].values[v].clone())
            .collect::<Vec<_>>();
        refine_cmd::atoms(&self.spec, &values)
    }

    fn state_json(&self, s: &State) -> Json {
        Json::Object(
            self.eff_decls
                .iter()
                .enumerate()
                .map(|(i, d)| {
                    let value = match &self.sem.vars[i].values[s[i]] {
                        Val::Bool(b) => Json::Bool(*b),
                        Val::Int(n) => Json::Int(*n),
                        Val::Enum(encoded) => {
                            let label = match (&d.xry_values, &d.values) {
                                (VarValues::Strings(xry), VarValues::Strings(labels)) => xry
                                    .iter()
                                    .position(|x| x == encoded)
                                    .and_then(|pos| labels.get(pos))
                                    .cloned()
                                    .unwrap_or_else(|| encoded.clone()),
                                _ => encoded.clone(),
                            };
                            Json::Str(label)
                        }
                    };
                    (decl_expr::display_name(d), value)
                })
                .collect(),
        )
    }

    // Return the first illegal step, including the initial condition and
    // post-state assumptions. Use the action name even for equal endpoints.
    fn replay(&self, path: &[Node]) -> Result<Option<usize>, String> {
        let mut prev: Option<Vec<bool>> = None;
        for (i, node) in path.iter().enumerate() {
            let cur = self.state_bits(&node.state)?;
            let legal = match &prev {
                None => refine_cmd::holds(&self.spec.inits, &cur, None)?,
                Some(bits) => {
                    let name = &self.sem.transitions[self.actions[&node.action]].name;
                    refine_cmd::step(&self.spec, bits, &cur, Some(name))?
                }
            };
            if !legal || !refine_cmd::holds(&self.spec.rules, &cur, None)? {
                return Ok(Some(i));
            }
            prev = Some(cur);
        }
        Ok(None)
    }
}

#[derive(Clone)]
struct Node {
    state: State,
    parent: Option<usize>,
    action: String,
    depth: usize,
}

struct Outcome {
    status: &'static str,
    reason: String,
    old: Json,
    new: Json,
}

impl Outcome {
    fn plain(status: &'static str, reason: &str) -> Self {
        Self {
            status,
            reason: reason.into(),
            old: Json::Null,
            new: Json::Null,
        }
    }
}

struct SearchReport {
    outcome: Outcome,
    seen_states: Vec<State>,
    explored_states: usize,
    max_common_depth: usize,
    checked_steps: Option<usize>,
    cutoff: Option<&'static str>,
    matched_counts: Vec<usize>,
}

fn difference(
    models: [&Model; 2],
    queue: &[Node],
    parent: Option<usize>,
    action: &str,
    targets: [Option<State>; 2],
    has_allowances: bool,
    allowed_divergences: usize,
) -> Search<Outcome> {
    let mut prefix = vec![];
    let mut cursor = parent;
    while let Some(i) = cursor {
        prefix.push(queue[i].clone());
        cursor = queue[i].parent;
    }
    prefix.reverse();
    let status = match (&targets[0], &targets[1]) {
        (Some(_), None) => "REMOVED",
        (None, Some(_)) => "ADDED",
        _ => "CHANGED",
    };
    let mut traces = [Json::Null, Json::Null];
    for (side, target) in targets.into_iter().enumerate() {
        let Some(state) = target else { continue };
        let depth = prefix.len();
        prefix.push(Node {
            state,
            parent,
            action: action.into(),
            depth,
        });
        for (j, m) in models.iter().enumerate() {
            let rejected = m.replay(&prefix).map_err(SearchError::Tool)?;
            if rejected != (j != side).then_some(depth) {
                return Err(SearchError::DomainMismatch(
                    "DOMAIN MISMATCH: witness replay failed".into(),
                ));
            }
        }
        traces[side] = Json::Array(
            prefix
                .iter()
                .map(|n| {
                    let mut fields = vec![("state".into(), models[side].state_json(&n.state))];
                    if n.depth != 0 {
                        fields.push(("action".into(), Json::Str(n.action.clone())))
                    }
                    Json::Object(fields)
                })
                .collect(),
        );
        prefix.pop();
    }
    let [old, new] = traces;
    let reason = if has_allowances {
        if allowed_divergences > 0 {
            format!(
                "first disallowed divergence at step {} ({allowed_divergences} allowed divergence(s) matched on other paths)",
                prefix.len()
            )
        } else {
            format!("first disallowed divergence at step {}", prefix.len())
        }
    } else {
        format!("first divergence at step {}", prefix.len())
    };
    Ok(Outcome {
        status,
        reason,
        old,
        new,
    })
}

fn search(
    old: &Model,
    new: &Model,
    depth: Option<usize>,
    cap: usize,
    allowances: &[Allowance],
) -> Search<SearchReport> {
    let has_allow = !allowances.is_empty();
    let mut matched_counts = vec![0usize; allowances.len()];
    let mut allowed_divergences = 0usize;

    let a = old.initial(cap)?;
    let b = new.initial(cap)?;
    for (side, states) in [("old", &a), ("new", &b)] {
        if states.is_empty() {
            return Err(SearchError::Unsupported(format!(
                "empty legal initial set in {side} model"
            )));
        }
    }
    if let Some(s) = a.symmetric_difference(&b).next() {
        let outcome = difference(
            [old, new],
            &[],
            None,
            "",
            [a.get(s).cloned(), b.get(s).cloned()],
            has_allow,
            0,
        )?;
        return Ok(SearchReport {
            outcome,
            seen_states: vec![],
            explored_states: 0,
            max_common_depth: 0,
            checked_steps: Some(0),
            cutoff: None,
            matched_counts,
        });
    }
    // Before the first difference both states are identical. The first
    // prefix reaching each such state suffices for every outgoing label.
    let mut queue: Vec<_> = a
        .iter()
        .map(|s| Node {
            state: s.clone(),
            parent: None,
            action: String::new(),
            depth: 0,
        })
        .collect();
    let mut seen = a;
    let mut max_common_depth = 0usize;
    let mut i = 0;
    while i < queue.len() {
        if crate::solver::is_interrupted() {
            return Err(SearchError::Tool("verification cancelled".into()));
        }
        let d = queue[i].depth;
        if d > max_common_depth {
            max_common_depth = d;
        }
        if depth == Some(d) {
            let unused = matched_counts.iter().filter(|&&c| c == 0).count();
            let reason = if has_allow {
                if unused > 0 {
                    format!(
                        "no out-of-scope difference within {d} steps (depth limit); {allowed_divergences} allowed divergence(s) matched, {unused} allowance(s) never matched within explored bound"
                    )
                } else {
                    format!(
                        "no out-of-scope difference within {d} steps (depth limit); {allowed_divergences} allowed divergence(s) matched"
                    )
                }
            } else {
                format!("no difference within {d} steps (depth limit)")
            };
            return Ok(SearchReport {
                outcome: Outcome::plain("INCOMPLETE", &reason),
                seen_states: seen.iter().cloned().collect(),
                explored_states: seen.len(),
                max_common_depth,
                checked_steps: Some(d),
                cutoff: Some("depth_limit"),
                matched_counts,
            });
        }
        for label in old.actions.keys() {
            let s = &queue[i].state;
            let x = old.successor(s, label, cap)?;
            let y = new.successor(s, label, cap)?;
            if x != y {
                if has_allow {
                    let allowed_dir = match (&x, &y) {
                        (Some(post), None) => Some((Direction::Removed, old, post)),
                        (None, Some(post)) => Some((Direction::Added, new, post)),
                        _ => None, // CHANGED is never exempted by removed/added allowances
                    };
                    if let Some((dir, post_model, post_state)) = allowed_dir {
                        let pre_bits = old.state_bits(s).map_err(SearchError::Tool)?;
                        let post_bits = post_model
                            .state_bits(post_state)
                            .map_err(SearchError::Tool)?;
                        let mut any_match = false;
                        for (idx, rule) in allowances.iter().enumerate() {
                            if matches_rule(rule, dir, label, &pre_bits, &post_bits)
                                .map_err(SearchError::Tool)?
                            {
                                matched_counts[idx] += 1;
                                any_match = true;
                            }
                        }
                        if any_match {
                            allowed_divergences += 1;
                            // Continue searching other actions and paths (AC 3); do not
                            // enqueue the diverged post-state as a common prefix state.
                            continue;
                        }
                    }
                }
                let outcome = difference(
                    [old, new],
                    &queue,
                    Some(i),
                    label,
                    [x, y],
                    has_allow,
                    allowed_divergences,
                )?;
                return Ok(SearchReport {
                    outcome,
                    seen_states: seen.iter().cloned().collect(),
                    explored_states: seen.len(),
                    max_common_depth,
                    checked_steps: Some(d + 1),
                    cutoff: None,
                    matched_counts,
                });
            }
            if let Some(state) = x {
                if seen.insert(state.clone()) {
                    if seen.len() > cap {
                        return Ok(SearchReport {
                            outcome: Outcome::plain(
                                "INCOMPLETE",
                                &format!("more than {cap} reachable states"),
                            ),
                            seen_states: vec![],
                            explored_states: cap,
                            max_common_depth,
                            checked_steps: None,
                            cutoff: Some("state_budget"),
                            matched_counts,
                        });
                    }
                    queue.push(Node {
                        state,
                        parent: Some(i),
                        action: label.clone(),
                        depth: d + 1,
                    });
                }
            }
        }
        i += 1;
    }
    let unused = matched_counts.iter().filter(|&&c| c == 0).count();
    let (status, reason) = if has_allow {
        if allowed_divergences > 0 {
            let msg = if unused > 0 {
                format!(
                    "complete exploration of {} reachable common states ({allowed_divergences} allowed divergence(s) matched, 0 disallowed; {unused} allowance(s) never matched)",
                    seen.len()
                )
            } else {
                format!(
                    "complete exploration of {} reachable common states ({allowed_divergences} allowed divergence(s) matched, 0 disallowed)",
                    seen.len()
                )
            };
            ("ALLOWED", msg)
        } else {
            (
                "MATCH",
                format!(
                    "complete exploration of {} reachable common states (0 differences; {unused} allowance(s) never matched)",
                    seen.len()
                ),
            )
        }
    } else {
        (
            "MATCH",
            format!("complete exploration of {} reachable states", seen.len()),
        )
    };
    Ok(SearchReport {
        outcome: Outcome::plain(status, &reason),
        seen_states: seen.iter().cloned().collect(),
        explored_states: seen.len(),
        max_common_depth,
        checked_steps: Some(max_common_depth + 1),
        cutoff: None,
        matched_counts,
    })
}

fn decl_display_map(decl: &DeclarativeSpec) -> HashMap<String, String> {
    let eff = decl.effective_decls();
    let mut map = HashMap::with_capacity(eff.len() * 2);
    for d in &eff {
        let disp = decl_expr::display_name(d);
        map.insert(d.domain_name.clone(), disp.clone());
        map.insert(d.xry_name.clone(), disp);
    }
    map
}

fn resolve_display<'a>(names: &'a HashMap<String, String>, raw: &'a str) -> &'a str {
    names.get(raw).map(String::as_str).unwrap_or(raw)
}

fn format_int_expr(e: &IntExpr, names: &HashMap<String, String>) -> String {
    match e {
        IntExpr::Const(n) => n.to_string(),
        IntExpr::Var { name, is_next } => {
            let disp = resolve_display(names, name);
            if *is_next {
                format!("next.{disp}")
            } else {
                disp.to_string()
            }
        }
        IntExpr::SymLookup(lk) => lk.display.clone(),
        IntExpr::Neg(sub) => format!("(-{})", format_int_expr(sub, names)),
        IntExpr::Bin { op, lhs, rhs } => {
            format!(
                "({} {op} {})",
                format_int_expr(lhs, names),
                format_int_expr(rhs, names)
            )
        }
    }
}

fn format_bool_expr(e: &BoolExpr, names: &HashMap<String, String>) -> String {
    let pfx = |is_next: bool| if is_next { "next." } else { "" };
    match e {
        BoolExpr::Const(b) => b.to_string(),
        BoolExpr::StateEq {
            state,
            positive,
            is_next,
        } => {
            let op = if *positive { "==" } else { "!=" };
            format!("{}state {op} {state}", pfx(*is_next))
        }
        BoolExpr::BoolRef {
            name,
            positive,
            is_next,
        } => {
            let disp = resolve_display(names, name);
            if *positive {
                format!("{}{disp}", pfx(*is_next))
            } else {
                format!("not {}{disp}", pfx(*is_next))
            }
        }
        BoolExpr::SymBoolRef { lookup } => lookup.display.clone(),
        BoolExpr::EnumEq {
            var,
            value,
            positive,
            is_next,
        } => {
            let disp = resolve_display(names, var);
            let op = if *positive { "==" } else { "!=" };
            format!("{}{disp} {op} {value}", pfx(*is_next))
        }
        BoolExpr::SymEnumEq {
            lookup,
            value,
            positive,
        } => {
            let op = if *positive { "==" } else { "!=" };
            format!("{} {op} {value}", lookup.display)
        }
        BoolExpr::EnumEqEnum {
            var1,
            var2,
            positive,
            is_next1,
            is_next2,
        } => {
            let d1 = resolve_display(names, var1);
            let d2 = resolve_display(names, var2);
            let op = if *positive { "==" } else { "!=" };
            format!("{}{d1} {op} {}{d2}", pfx(*is_next1), pfx(*is_next2))
        }
        BoolExpr::SymEnumEqOp { lhs, rhs, positive } => {
            let fmt_op = |op: &EnumOperand| match op {
                EnumOperand::Var { name, is_next } => {
                    format!("{}{}", pfx(*is_next), resolve_display(names, name))
                }
                EnumOperand::Sym(lk) => lk.display.clone(),
            };
            let op = if *positive { "==" } else { "!=" };
            format!("{} {op} {}", fmt_op(lhs), fmt_op(rhs))
        }
        BoolExpr::RecEqUser {
            slot,
            user,
            positive,
            is_next,
        } => {
            let disp = resolve_display(names, slot);
            let op = if *positive { "==" } else { "!=" };
            format!("{}{disp} {op} {user}", pfx(*is_next))
        }
        BoolExpr::RecEqRec {
            slot1,
            slot2,
            positive,
            is_next1,
            is_next2,
        } => {
            let d1 = resolve_display(names, slot1);
            let d2 = resolve_display(names, slot2);
            let op = if *positive { "==" } else { "!=" };
            format!("{}{d1} {op} {}{d2}", pfx(*is_next1), pfx(*is_next2))
        }
        BoolExpr::RecHasRole {
            slot,
            role,
            positive,
            is_next,
        } => {
            let disp = resolve_display(names, slot);
            let body = format!("{}{disp} has_role {role}", pfx(*is_next));
            if *positive { body } else { format!("not ({body})") }
        }
        BoolExpr::ActorEqSlot { slot, positive } => {
            let disp = resolve_display(names, slot);
            let op = if *positive { "==" } else { "!=" };
            format!("actor {op} {disp}")
        }
        BoolExpr::IntCmp { op, lhs, rhs } => {
            format!(
                "{} {op} {}",
                format_int_expr(lhs, names),
                format_int_expr(rhs, names)
            )
        }
        BoolExpr::Unchanged(vs) => format!(
            "unchanged({})",
            vs.iter()
                .map(|v| resolve_display(names, v))
                .collect::<Vec<_>>()
                .join(", ")
        ),
        BoolExpr::Not(sub) => format!("not ({})", format_bool_expr(sub, names)),
        BoolExpr::And(xs) => xs
            .iter()
            .map(|x| format_bool_expr(x, names))
            .collect::<Vec<_>>()
            .join(" and "),
        BoolExpr::Or(xs) => format!(
            "({})",
            xs.iter()
                .map(|x| format_bool_expr(x, names))
                .collect::<Vec<_>>()
                .join(" or ")
        ),
        BoolExpr::Imp(a, b) => format!(
            "({} -> {})",
            format_bool_expr(a, names),
            format_bool_expr(b, names)
        ),
        BoolExpr::Iff(a, b) => format!(
            "({} <-> {})",
            format_bool_expr(a, names),
            format_bool_expr(b, names)
        ),
    }
}

fn changes(a: &DeclarativeSpec, b: &DeclarativeSpec) -> Vec<&'static str> {
    [
        (
            "requirements",
            a.forbids != b.forbids
                || a.eventuallies != b.eventuallies
                || a.always_eventuallies != b.always_eventuallies,
        ),
        ("assumptions", a.assumes != b.assumes),
        (
            "fairness",
            a.fairs != b.fairs || a.weak_fairs != b.weak_fairs || a.strong_fairs != b.strong_fairs,
        ),
        ("mode", a.mode != b.mode),
        ("horizon", a.steps != b.steps),
    ]
    .into_iter()
    .filter_map(|(k, changed)| changed.then_some(k))
    .collect()
}

fn cert_json(cert: &CertOutcome) -> Json {
    match cert {
        CertOutcome::Accepted {
            kind,
            checked_steps,
            obligations,
            detail,
        } => Json::Object(vec![
            ("status".into(), Json::Str("ACCEPTED".into())),
            ("kind".into(), Json::Str((*kind).into())),
            (
                "checked_steps".into(),
                checked_steps
                    .map(|n| Json::Int(n as i64))
                    .unwrap_or(Json::Null),
            ),
            ("obligations".into(), Json::Int(*obligations as i64)),
            ("detail".into(), Json::Str(detail.clone())),
        ]),
        CertOutcome::Rejected { kind, detail } => Json::Object(vec![
            ("status".into(), Json::Str("REJECTED".into())),
            ("kind".into(), Json::Str((*kind).into())),
            ("checked_steps".into(), Json::Null),
            ("obligations".into(), Json::Int(0)),
            ("detail".into(), Json::Str(detail.clone())),
        ]),
        CertOutcome::NotRun { detail } => Json::Object(vec![
            ("status".into(), Json::Str("NOT_RUN".into())),
            ("kind".into(), Json::Str("none".into())),
            ("checked_steps".into(), Json::Null),
            ("obligations".into(), Json::Int(0)),
            ("detail".into(), Json::Str(detail.clone())),
        ]),
    }
}

fn sanitize_cert(cert: CertOutcome) -> CertOutcome {
    match cert {
        CertOutcome::Accepted {
            kind,
            checked_steps,
            obligations,
            detail,
        } => CertOutcome::Accepted {
            kind,
            checked_steps,
            obligations,
            detail: tools::one_line(&detail),
        },
        CertOutcome::Rejected { kind, detail } => CertOutcome::Rejected {
            kind,
            detail: tools::one_line(&detail),
        },
        CertOutcome::NotRun { detail } => CertOutcome::NotRun {
            detail: tools::one_line(&detail),
        },
    }
}

fn format_decl_assumptions(decl: &DeclarativeSpec) -> Vec<String> {
    let names = decl_display_map(decl);
    decl.assumes
        .iter()
        .map(|e| format_bool_expr(e, &names))
        .collect()
}

fn assumptions_json(old_assumes: &[String], new_assumes: &[String], changed: bool) -> Json {
    Json::Object(vec![
        ("old_count".into(), Json::Int(old_assumes.len() as i64)),
        ("new_count".into(), Json::Int(new_assumes.len() as i64)),
        ("changed".into(), Json::Bool(changed)),
        (
            "old".into(),
            Json::Array(old_assumes.iter().cloned().map(Json::Str).collect()),
        ),
        (
            "new".into(),
            Json::Array(new_assumes.iter().cloned().map(Json::Str).collect()),
        ),
    ])
}

fn allowances_json_and_unused(allowances: &[Allowance], counts: &[usize]) -> (Vec<Json>, Vec<String>) {
    let items = allowances
        .iter()
        .zip(counts.iter().copied().chain(std::iter::repeat(0)))
        .map(|(r, matched)| {
            Json::Object(vec![
                ("id".into(), Json::Str(r.id.clone())),
                ("direction".into(), Json::Str(r.direction.as_str().into())),
                ("action".into(), Json::Str(r.action.clone())),
                ("pre".into(), Json::Str(r.pre_raw.clone())),
                ("pre_version".into(), Json::Str("common".into())),
                ("post".into(), Json::Str(r.post_raw.clone())),
                (
                    "post_version".into(),
                    Json::Str(r.direction.post_version().into()),
                ),
                ("reason".into(), Json::Str(r.reason.clone())),
                ("matched".into(), Json::Int(matched as i64)),
            ])
        })
        .collect();
    let unused = allowances
        .iter()
        .zip(counts.iter().copied().chain(std::iter::repeat(0)))
        .filter_map(|(r, c)| (c == 0).then(|| r.id.clone()))
        .collect();
    (items, unused)
}

fn describe_var_mismatch(
    old_decls: &[xiryu_decl_ir::VarDecl],
    new_decls: &[xiryu_decl_ir::VarDecl],
) -> String {
    let old_by_name: BTreeMap<String, &xiryu_decl_ir::VarDecl> = old_decls
        .iter()
        .map(|d| (decl_expr::display_name(d), d))
        .collect();
    let new_by_name: BTreeMap<String, &xiryu_decl_ir::VarDecl> = new_decls
        .iter()
        .map(|d| (decl_expr::display_name(d), d))
        .collect();
    let old_only: Vec<String> = old_by_name
        .keys()
        .filter(|k| !new_by_name.contains_key(*k))
        .cloned()
        .collect();
    let new_only: Vec<String> = new_by_name
        .keys()
        .filter(|k| !old_by_name.contains_key(*k))
        .cloned()
        .collect();
    let changed: Vec<String> = old_by_name
        .iter()
        .filter_map(|(name, od)| {
            new_by_name
                .get(name)
                .filter(|nd| *nd != od)
                .map(|nd| format!("{name} (old={:?}/{:?}, new={:?}/{:?})", od.kind, od.values, nd.kind, nd.values))
        })
        .collect();
    if old_only.is_empty() && new_only.is_empty() && changed.is_empty() {
        return "declaration order differs".into();
    }
    let mut parts = vec![];
    if !old_only.is_empty() {
        parts.push(format!("old only: {old_only:?}"));
    }
    if !new_only.is_empty() {
        parts.push(format!("new only: {new_only:?}"));
    }
    if !changed.is_empty() {
        parts.push(format!("differing: {}", changed.join("; ")));
    }
    tools::one_line(&parts.join(", "))
}

fn check_model_correspondence(old: &Model, new: &Model) -> Result<(), String> {
    let old_eff = old.decl.effective_decls();
    let new_eff = new.decl.effective_decls();
    if old_eff != new_eff {
        let diff = describe_var_mismatch(&old_eff, &new_eff);
        return Err(format!(
            "unsupported state declaration or domain mismatch between old and new domain interpretations ({diff})"
        ));
    }
    if old.actions.keys().ne(new.actions.keys()) {
        let old_only: Vec<&str> = old
            .actions
            .keys()
            .filter(|k| !new.actions.contains_key(*k))
            .map(String::as_str)
            .collect();
        let new_only: Vec<&str> = new
            .actions
            .keys()
            .filter(|k| !old.actions.contains_key(*k))
            .map(String::as_str)
            .collect();
        return Err(format!(
            "unsupported operation label mismatch between old and new domain interpretations (old only: {old_only:?}, new only: {new_only:?})"
        ));
    }
    check_spec_atom_alignment(&old.spec, &new.spec)
}

fn diff_last_action(trace: &Json) -> Option<&str> {
    trace
        .as_array()
        .and_then(|arr| arr.last())
        .and_then(|node| node.get("action"))
        .and_then(Json::as_str)
}

fn diff_last_state(trace: &Json) -> Option<&[(String, Json)]> {
    match trace.as_array().and_then(|arr| arr.last()).and_then(|n| n.get("state")) {
        Some(Json::Object(fields)) => Some(fields.as_slice()),
        _ => None,
    }
}

fn prop_label(
    old_ids: &BTreeMap<(String, usize), String>,
    new_ids: &BTreeMap<(String, usize), String>,
    group: &str,
    idx: usize,
) -> String {
    let key = (group.to_owned(), idx);
    new_ids
        .get(&key)
        .or_else(|| old_ids.get(&key))
        .cloned()
        .unwrap_or_else(|| format!("{group}:{idx}"))
}

fn merge_code_refs(
    old_refs: &[crate::evidence::CodeRef],
    new_refs: &[crate::evidence::CodeRef],
) -> Vec<crate::evidence::CodeRef> {
    let mut merged = Vec::with_capacity(old_refs.len() + new_refs.len());
    merged.extend_from_slice(old_refs);
    merged.extend_from_slice(new_refs);
    crate::evidence::sort_and_dedup_code_refs(&mut merged);
    merged
}

struct AffectedElements {
    actions: Vec<String>,
    vars: Vec<String>,
    properties: Vec<String>,
    code_refs: Vec<crate::evidence::CodeRef>,
}

fn collect_sym_lookup_next_vars(lookup: &xiryu_decl_ir::SymLookup, out: &mut BTreeSet<String>) {
    if lookup.is_next {
        for cell in &lookup.cells {
            out.insert(cell.clone());
        }
    }
}

fn collect_enum_op_next_vars(op: &xiryu_decl_ir::EnumOperand, out: &mut BTreeSet<String>) {
    match op {
        xiryu_decl_ir::EnumOperand::Var { name, is_next } => {
            if *is_next {
                out.insert(name.clone());
            }
        }
        xiryu_decl_ir::EnumOperand::Sym(lookup) => collect_sym_lookup_next_vars(lookup, out),
    }
}

fn collect_int_expr_next_vars(expr: &xiryu_decl_ir::IntExpr, out: &mut BTreeSet<String>) {
    match expr {
        xiryu_decl_ir::IntExpr::Const(_) => {}
        xiryu_decl_ir::IntExpr::Var { name, is_next } => {
            if *is_next {
                out.insert(name.clone());
            }
        }
        xiryu_decl_ir::IntExpr::SymLookup(lookup) => collect_sym_lookup_next_vars(lookup, out),
        xiryu_decl_ir::IntExpr::Neg(inner) => collect_int_expr_next_vars(inner, out),
        xiryu_decl_ir::IntExpr::Bin { op: _, lhs, rhs } => {
            collect_int_expr_next_vars(lhs, out);
            collect_int_expr_next_vars(rhs, out);
        }
    }
}

fn collect_effect_next_vars(expr: &xiryu_decl_ir::BoolExpr, out: &mut BTreeSet<String>) {
    match expr {
        xiryu_decl_ir::BoolExpr::Const(_) => {}
        xiryu_decl_ir::BoolExpr::StateEq { is_next, .. } => {
            if *is_next {
                out.insert("state".to_owned());
            }
        }
        xiryu_decl_ir::BoolExpr::BoolRef { name, is_next, .. } => {
            if *is_next {
                out.insert(name.clone());
            }
        }
        xiryu_decl_ir::BoolExpr::SymBoolRef { lookup } => {
            collect_sym_lookup_next_vars(lookup, out);
        }
        xiryu_decl_ir::BoolExpr::EnumEq { var, is_next, .. } => {
            if *is_next {
                out.insert(var.clone());
            }
        }
        xiryu_decl_ir::BoolExpr::SymEnumEq { lookup, .. } => {
            collect_sym_lookup_next_vars(lookup, out);
        }
        xiryu_decl_ir::BoolExpr::EnumEqEnum {
            var1,
            var2,
            is_next1,
            is_next2,
            ..
        } => {
            if *is_next1 {
                out.insert(var1.clone());
            }
            if *is_next2 {
                out.insert(var2.clone());
            }
        }
        xiryu_decl_ir::BoolExpr::SymEnumEqOp { lhs, rhs, .. } => {
            collect_enum_op_next_vars(lhs, out);
            collect_enum_op_next_vars(rhs, out);
        }
        xiryu_decl_ir::BoolExpr::RecEqUser { slot, is_next, .. }
        | xiryu_decl_ir::BoolExpr::RecHasRole { slot, is_next, .. } => {
            if *is_next {
                out.insert(slot.clone());
            }
        }
        xiryu_decl_ir::BoolExpr::RecEqRec {
            slot1,
            slot2,
            is_next1,
            is_next2,
            ..
        } => {
            if *is_next1 {
                out.insert(slot1.clone());
            }
            if *is_next2 {
                out.insert(slot2.clone());
            }
        }
        xiryu_decl_ir::BoolExpr::ActorEqSlot { .. } => {}
        xiryu_decl_ir::BoolExpr::IntCmp { lhs, rhs, .. } => {
            collect_int_expr_next_vars(lhs, out);
            collect_int_expr_next_vars(rhs, out);
        }
        xiryu_decl_ir::BoolExpr::Unchanged(_) => {}
        xiryu_decl_ir::BoolExpr::Not(inner) => collect_effect_next_vars(inner, out),
        xiryu_decl_ir::BoolExpr::And(items) | xiryu_decl_ir::BoolExpr::Or(items) => {
            for item in items {
                collect_effect_next_vars(item, out);
            }
        }
        xiryu_decl_ir::BoolExpr::Imp(a, b) | xiryu_decl_ir::BoolExpr::Iff(a, b) => {
            collect_effect_next_vars(a, out);
            collect_effect_next_vars(b, out);
        }
    }
}

fn extract_affected_elements(old: &Model, new: &Model, outcome: &Outcome) -> AffectedElements {
    #[derive(PartialEq, Eq)]
    struct ActSnap<'a> {
        guard: &'a xiryu_decl_ir::BoolExpr,
        effect: &'a xiryu_decl_ir::BoolExpr,
        modified: &'a [String],
        sym_writes: &'a [xiryu_decl_ir::SymWriteTarget],
        implicit_pc: Option<(String, Option<String>)>,
    }
    fn collect_act_snaps(decl: &DeclarativeSpec) -> BTreeMap<String, ActSnap<'_>> {
        let mut map = BTreeMap::new();
        for a in &decl.actions {
            map.insert(
                a.label.clone(),
                ActSnap {
                    guard: &a.guard,
                    effect: &a.effect,
                    modified: &a.modified,
                    sym_writes: &a.sym_writes,
                    implicit_pc: None,
                },
            );
        }
        for seq in &decl.sequences {
            for (idx, step) in seq.steps.iter().enumerate() {
                map.insert(
                    seq.step_action_label(&step.label),
                    ActSnap {
                        guard: &step.guard,
                        effect: &step.effect,
                        modified: &step.modified,
                        sym_writes: &step.sym_writes,
                        implicit_pc: Some((seq.pc_xry_name(), seq.step_post_pc_value(idx))),
                    },
                );
            }
        }
        map
    }

    let mut actions = BTreeSet::new();
    let old_acts = collect_act_snaps(&old.decl);
    let new_acts = collect_act_snaps(&new.decl);
    let mut act_names: BTreeSet<&str> = old_acts.keys().map(String::as_str).collect();
    act_names.extend(new_acts.keys().map(String::as_str));
    for name in act_names {
        if old_acts.get(name) != new_acts.get(name) {
            actions.insert(name.to_owned());
        }
    }
    for tr in [&outcome.old, &outcome.new] {
        if let Some(a) = diff_last_action(tr) {
            actions.insert(a.to_owned());
        }
    }

    let mut vars = BTreeSet::new();
    fn display_by_var_key(eff: &[xiryu_decl_ir::VarDecl]) -> BTreeMap<&str, String> {
        let mut map = BTreeMap::new();
        for d in eff {
            let disp = decl_expr::display_name(d);
            map.insert(d.xry_name.as_str(), disp.clone());
            map.insert(d.domain_name.as_str(), disp);
        }
        map
    }
    let old_eff = &old.eff_decls;
    let new_eff = &new.eff_decls;
    let old_disp = display_by_var_key(old_eff);
    let new_disp = display_by_var_key(new_eff);

    let old_decls: BTreeMap<String, &xiryu_decl_ir::VarDecl> = old_eff
        .iter()
        .map(|d| (decl_expr::display_name(d), d))
        .collect();
    let new_decls: BTreeMap<String, &xiryu_decl_ir::VarDecl> = new_eff
        .iter()
        .map(|d| (decl_expr::display_name(d), d))
        .collect();
    for vname in old_decls.keys().chain(new_decls.keys()) {
        if old_decls.get(vname) != new_decls.get(vname) {
            vars.insert(vname.clone());
        }
    }
    for aname in &actions {
        if let Some(act) = old_acts.get(aname.as_str()) {
            if act.modified.is_empty() {
                let mut derived = BTreeSet::new();
                collect_effect_next_vars(act.effect, &mut derived);
                for mod_v in derived {
                    vars.insert(
                        old_disp
                            .get(mod_v.as_str())
                            .cloned()
                            .unwrap_or(mod_v),
                    );
                }
            } else {
                for mod_v in act.modified {
                    vars.insert(
                        old_disp
                            .get(mod_v.as_str())
                            .cloned()
                            .unwrap_or_else(|| mod_v.clone()),
                    );
                }
            }
            if let Some((pc_xry, _)) = &act.implicit_pc {
                vars.insert(
                    old_disp
                        .get(pc_xry.as_str())
                        .cloned()
                        .unwrap_or_else(|| pc_xry.clone()),
                );
            }
        }
        if let Some(act) = new_acts.get(aname.as_str()) {
            if act.modified.is_empty() {
                let mut derived = BTreeSet::new();
                collect_effect_next_vars(act.effect, &mut derived);
                for mod_v in derived {
                    vars.insert(
                        new_disp
                            .get(mod_v.as_str())
                            .cloned()
                            .unwrap_or(mod_v),
                    );
                }
            } else {
                for mod_v in act.modified {
                    vars.insert(
                        new_disp
                            .get(mod_v.as_str())
                            .cloned()
                            .unwrap_or_else(|| mod_v.clone()),
                    );
                }
            }
            if let Some((pc_xry, _)) = &act.implicit_pc {
                vars.insert(
                    new_disp
                        .get(pc_xry.as_str())
                        .cloned()
                        .unwrap_or_else(|| pc_xry.clone()),
                );
            }
        }
    }
    if let (Some(os), Some(ns)) = (diff_last_state(&outcome.old), diff_last_state(&outcome.new)) {
        let om: BTreeMap<&str, &Json> = os.iter().map(|(k, v)| (k.as_str(), v)).collect();
        let nm: BTreeMap<&str, &Json> = ns.iter().map(|(k, v)| (k.as_str(), v)).collect();
        for k in om.keys().chain(nm.keys()) {
            if om.get(k) != nm.get(k) {
                vars.insert((*k).to_owned());
            }
        }
    }

    let mut properties = BTreeSet::new();
    for (i, pair) in old.decl.forbids.iter().zip(&new.decl.forbids).enumerate() {
        if pair.0 != pair.1 {
            properties.insert(prop_label(&old.prop_ids, &new.prop_ids, "forbid", i));
        }
    }
    for i in old.decl.forbids.len().min(new.decl.forbids.len())
        ..old.decl.forbids.len().max(new.decl.forbids.len())
    {
        properties.insert(prop_label(&old.prop_ids, &new.prop_ids, "forbid", i));
    }
    for (i, pair) in old
        .decl
        .eventuallies
        .iter()
        .zip(&new.decl.eventuallies)
        .enumerate()
    {
        if pair.0 != pair.1 {
            properties.insert(prop_label(&old.prop_ids, &new.prop_ids, "eventually", i));
        }
    }
    for i in old.decl.eventuallies.len().min(new.decl.eventuallies.len())
        ..old.decl.eventuallies.len().max(new.decl.eventuallies.len())
    {
        properties.insert(prop_label(&old.prop_ids, &new.prop_ids, "eventually", i));
    }
    for (i, pair) in old
        .decl
        .always_eventuallies
        .iter()
        .zip(&new.decl.always_eventuallies)
        .enumerate()
    {
        if pair.0 != pair.1 {
            properties.insert(prop_label(
                &old.prop_ids,
                &new.prop_ids,
                "always_eventually",
                i,
            ));
        }
    }
    for i in old
        .decl
        .always_eventuallies
        .len()
        .min(new.decl.always_eventuallies.len())
        ..old
            .decl
            .always_eventuallies
            .len()
            .max(new.decl.always_eventuallies.len())
    {
        properties.insert(prop_label(
            &old.prop_ids,
            &new.prop_ids,
            "always_eventually",
            i,
        ));
    }

    AffectedElements {
        actions: actions.into_iter().collect(),
        vars: vars.into_iter().collect(),
        properties: properties.into_iter().collect(),
        code_refs: merge_code_refs(&old.code_refs, &new.code_refs),
    }
}

fn str_list_json(items: &[String]) -> Json {
    Json::Array(items.iter().cloned().map(Json::Str).collect())
}

fn opt_str_json(s: Option<&str>) -> Json {
    s.map_or(Json::Null, |v| Json::Str(v.to_owned()))
}

fn code_refs_json(refs: &[crate::evidence::CodeRef]) -> Json {
    Json::Array(refs.iter().map(crate::evidence::code_ref_to_json).collect())
}

#[derive(Default)]
struct NonSearchContext<'a> {
    depth_limit: Option<usize>,
    max_states: Option<usize>,
    changes: &'a [&'static str],
    old_assumes: &'a [String],
    new_assumes: &'a [String],
    assumes_changed: bool,
    allowances: &'a [Allowance],
    old_spec_sha256: Option<&'a str>,
    new_spec_sha256: Option<&'a str>,
    affected_actions: &'a [String],
    affected_vars: &'a [String],
    affected_properties: &'a [String],
    code_refs: &'a [crate::evidence::CodeRef],
    tier1_origins: &'a [String],
}

#[allow(clippy::too_many_arguments)]
fn render_non_search_outcome(
    json: bool,
    status: &'static str,
    exit_code: u8,
    detail: &str,
    scope: &str,
    evidence: &str,
    cert: CertOutcome,
    domain_comp: Option<&DomainComparisonInfo>,
    ctx: &NonSearchContext<'_>,
) -> Result<(u8, String), CliErr> {
    if crate::solver::is_interrupted() {
        return Err(CliErr::msg("verification cancelled"));
    }
    let detail = tools::one_line(detail);
    let cert = sanitize_cert(cert);
    let mut out = String::new();
    if json {
        let (allow_items, unused_ids) = allowances_json_and_unused(ctx.allowances, &[]);
        let mut fields = vec![
            ("schema".into(), Json::Str("xiryu-diff/v1".into())),
            ("status".into(), Json::Str(status.into())),
            ("detail".into(), Json::Str(detail)),
            ("scope".into(), Json::Str(scope.into())),
            ("evidence".into(), Json::Str(evidence.into())),
            (
                "changes".into(),
                Json::Array(
                    ctx.changes
                        .iter()
                        .map(|s| Json::Str((*s).to_string()))
                        .collect(),
                ),
            ),
            ("step".into(), Json::Null),
            ("old_trace".into(), Json::Null),
            ("new_trace".into(), Json::Null),
            (
                "bounds".into(),
                Json::Object(vec![
                    ("complete".into(), Json::Bool(false)),
                    ("cutoff".into(), Json::Null),
                    ("checked_steps".into(), Json::Null),
                    (
                        "depth_limit".into(),
                        ctx.depth_limit
                            .map(|n| Json::Int(n as i64))
                            .unwrap_or(Json::Null),
                    ),
                    (
                        "max_states".into(),
                        ctx.max_states
                            .map(|n| Json::Int(n as i64))
                            .unwrap_or(Json::Null),
                    ),
                    ("explored_states".into(), Json::Int(0)),
                ]),
            ),
            (
                "assumptions".into(),
                assumptions_json(ctx.old_assumes, ctx.new_assumes, ctx.assumes_changed),
            ),
            ("kernel_proof".into(), cert_json(&cert)),
            ("allowances".into(), Json::Array(allow_items)),
            (
                "unused_allowances".into(),
                Json::Array(unused_ids.into_iter().map(Json::Str).collect()),
            ),
            ("old_spec_sha256".into(), opt_str_json(ctx.old_spec_sha256)),
            ("new_spec_sha256".into(), opt_str_json(ctx.new_spec_sha256)),
            ("affected_actions".into(), str_list_json(ctx.affected_actions)),
            ("affected_vars".into(), str_list_json(ctx.affected_vars)),
            (
                "affected_properties".into(),
                str_list_json(ctx.affected_properties),
            ),
            ("code_refs".into(), code_refs_json(ctx.code_refs)),
        ];
        if let Some(dc) = domain_comp {
            fields.push(("domain_comparison".into(), dc.to_json()));
        }
        if !ctx.tier1_origins.is_empty() {
            let joined = ctx.tier1_origins.join(", ");
            fields.push((
                "frontend_origins".into(),
                Json::Array(ctx.tier1_origins.iter().cloned().map(Json::Str).collect()),
            ));
            fields.push((
                "unmodeled".into(),
                Json::Str(crate::frontend_plugin_stdio::tier1_unmodeled_line(
                    "Property and fairness equivalence unchecked",
                    &joined,
                )),
            ));
        }
        out.push_str(&Json::Object(fields).to_json_string());
        out.push('\n');
    } else {
        use std::fmt::Write;
        let _ = writeln!(out, "[xiryu] Result: {status}");
        let _ = writeln!(out, "[xiryu] Detail: {detail}");
        if !ctx.tier1_origins.is_empty() {
            let joined = ctx.tier1_origins.join(", ");
            let _ = writeln!(
                out,
                "[xiryu] Assurance: {}",
                crate::frontend_plugin_stdio::tier1_assurance_line(&joined)
            );
            let _ = writeln!(
                out,
                "[xiryu] Scope: {scope}; unmodeled: {}",
                crate::frontend_plugin_stdio::tier1_unmodeled_line(
                    "Property and fairness equivalence unchecked",
                    &joined
                )
            );
        } else {
            let _ = writeln!(out, "[xiryu] Scope: {scope}");
        }
        let _ = writeln!(out, "[xiryu] Evidence: {evidence}");
        if let CertOutcome::Rejected { kind, .. } = &cert {
            let _ = writeln!(out, "[xiryu] Kernel proof: REJECTED ({kind})");
        }
        if let Some(dc) = domain_comp {
            let old_note = dc.old_error.as_deref().unwrap_or("ok");
            let new_note = dc.new_error.as_deref().unwrap_or("ok");
            let _ = writeln!(out, "[xiryu] Spec: {}", dc.spec);
            let _ = writeln!(
                out,
                "[xiryu] Old domain ({}, schema '{}'): {} ({old_note})",
                dc.old_domain, dc.old_schema_name, dc.old_status
            );
            let _ = writeln!(
                out,
                "[xiryu] New domain ({}, schema '{}'): {} ({new_note})",
                dc.new_domain, dc.new_schema_name, dc.new_status
            );
        }
    }
    Ok((exit_code, out))
}

#[allow(clippy::too_many_arguments)]
fn emit_non_search_outcome(
    json: bool,
    status: &'static str,
    exit_code: u8,
    detail: &str,
    scope: &str,
    evidence: &str,
    cert: CertOutcome,
    domain_comp: Option<&DomainComparisonInfo>,
    ctx: &NonSearchContext<'_>,
) -> Result<u8, CliErr> {
    let (code, text) =
        render_non_search_outcome(json, status, exit_code, detail, scope, evidence, cert, domain_comp, ctx)?;
    print!("{text}");
    Ok(code)
}

fn render_tv_rejected(json: bool, detail: &str) -> Result<(u8, String), CliErr> {
    let scope = "no verdict (1-step translation validation proof rejected by xiryu-kernel)";
    let evidence = "1-step DRAT translation validation rejected by xiryu-kernel";
    let cert = CertOutcome::Rejected {
        kind: "translation_validation",
        detail: detail.to_string(),
    };
    render_non_search_outcome(
        json,
        "REJECTED",
        4,
        detail,
        scope,
        evidence,
        cert,
        None,
        &NonSearchContext::default(),
    )
}

fn emit_tv_rejected(json: bool, detail: &str) -> Result<u8, CliErr> {
    let (code, text) = render_tv_rejected(json, detail)?;
    print!("{text}");
    Ok(code)
}

enum DualClassification {
    Compare {
        old: Box<Model>,
        new: Box<Model>,
        info: DomainComparisonInfo,
    },
    EarlyExit {
        status: &'static str,
        exit_code: u8,
        detail: String,
        scope: &'static str,
        evidence: String,
        cert: CertOutcome,
        info: DomainComparisonInfo,
        changes: Vec<&'static str>,
        old_assumes: Vec<String>,
        new_assumes: Vec<String>,
        assumes_changed: bool,
        tier1_origins: Vec<String>,
    },
    ToolError(String),
}

fn collect_side_origins(old_load: &SideLoad, new_load: &SideLoad) -> Vec<String> {
    let mut origins = Vec::new();
    if let SideLoad::Validated(v) = old_load {
        origins.extend(v.frontend_origins.iter().cloned());
    }
    if let SideLoad::Validated(v) = new_load {
        origins.extend(v.frontend_origins.iter().cloned());
    }
    origins.sort();
    origins.dedup();
    origins
}

fn classify_dual_domain_loads(
    old_load: SideLoad,
    new_load: SideLoad,
    old_domain: &str,
    new_domain: &str,
    old_schema_name: &str,
    new_schema_name: &str,
    spec_label: &str,
) -> DualClassification {
    let tier1_origins = collect_side_origins(&old_load, &new_load);
    let old_status = old_load.status_label();
    let new_status = new_load.status_label();
    let old_error = old_load.error_detail();
    let new_error = new_load.error_detail();
    let make_info = |comparable: Option<bool>| DomainComparisonInfo {
        old_domain: tools::printable_str(old_domain),
        new_domain: tools::printable_str(new_domain),
        old_schema_name: tools::printable_str(old_schema_name),
        new_schema_name: tools::printable_str(new_schema_name),
        spec: tools::printable_str(spec_label),
        old_status,
        new_status,
        old_error: old_error.clone(),
        new_error: new_error.clone(),
        comparable,
    };
    let reject_scope = "no verdict (1-step translation validation proof rejected by xiryu-kernel). Property and fairness equivalence unchecked";

    match (old_load, new_load) {
        (SideLoad::TvRejected(_), _) | (_, SideLoad::TvRejected(_)) => {
            let detail = match (old_error.as_deref(), new_error.as_deref()) {
                (Some(oe), Some(ne))
                    if old_status == "tv_rejected" && new_status == "tv_rejected" =>
                {
                    format!("xiryu-kernel rejected 1-step translation validation proof on both domains: old=({oe}); new=({ne})")
                }
                (Some(oe), _) if old_status == "tv_rejected" => oe.to_string(),
                (_, Some(ne)) => ne.to_string(),
                _ => "1-step translation validation proof rejected by xiryu-kernel".to_string(),
            };
            DualClassification::EarlyExit {
                status: "REJECTED",
                exit_code: 4,
                detail: detail.clone(),
                scope: reject_scope,
                evidence: "1-step DRAT translation validation rejected by xiryu-kernel".into(),
                cert: CertOutcome::Rejected {
                    kind: "translation_validation",
                    detail,
                },
                info: make_info(None),
                changes: vec![],
                old_assumes: vec![],
                new_assumes: vec![],
                assumes_changed: false,
                tier1_origins,
            }
        }
        (SideLoad::ToolError(m), _)
        | (_, SideLoad::ToolError(m))
        | (SideLoad::LoweringError(m), _)
        | (_, SideLoad::LoweringError(m)) => DualClassification::ToolError(m),
        (SideLoad::TvFailed(_), _) | (_, SideLoad::TvFailed(_)) => {
            let detail = match (old_error.as_deref(), new_error.as_deref()) {
                (Some(oe), Some(ne)) if old_status == "tv_failed" && new_status == "tv_failed" => {
                    format!("translation validation failed on both domains: old=({oe}); new=({ne})")
                }
                (Some(oe), _) if old_status == "tv_failed" => oe.to_string(),
                (_, Some(ne)) => ne.to_string(),
                _ => "1-step translation validation failed".to_string(),
            };
            DualClassification::EarlyExit {
                status: "TV_FAILED",
                exit_code: 2,
                detail: detail.clone(),
                scope: "no verdict (translation validation failed; not a behavior match). Property and fairness equivalence unchecked",
                evidence: format!("independent 1-step DRAT translation validation: old={old_status}, new={new_status}"),
                cert: CertOutcome::NotRun { detail },
                info: make_info(None),
                changes: vec![],
                old_assumes: vec![],
                new_assumes: vec![],
                assumes_changed: false,
                tier1_origins,
            }
        }
        (SideLoad::Validated(_), SideLoad::RejectedSyntax(_)) => {
            let detail = format!(
                "old domain accepted spec while new domain rejected it: {}",
                new_error.as_deref().unwrap_or("parse/lowering error")
            );
            DualClassification::EarlyExit {
                status: "OLD_ONLY_ACCEPTED",
                exit_code: 1,
                detail: detail.clone(),
                scope: "input acceptance differs (old domain accepts SPEC with 1-step DRAT TV pass; new domain rejects SPEC); not comparable. Property and fairness equivalence unchecked",
                evidence: "old passed parse + 1-step DRAT translation validation; new rejected SPEC during parsing/lowering".into(),
                cert: CertOutcome::NotRun { detail },
                info: make_info(None),
                changes: vec![],
                old_assumes: vec![],
                new_assumes: vec![],
                assumes_changed: false,
                tier1_origins,
            }
        }
        (SideLoad::RejectedSyntax(_), SideLoad::Validated(_)) => {
            let detail = format!(
                "new domain accepted spec while old domain rejected it: {}",
                old_error.as_deref().unwrap_or("parse/lowering error")
            );
            DualClassification::EarlyExit {
                status: "NEW_ONLY_ACCEPTED",
                exit_code: 1,
                detail: detail.clone(),
                scope: "input acceptance differs (new domain accepts SPEC with 1-step DRAT TV pass; old domain rejects SPEC); not comparable. Property and fairness equivalence unchecked",
                evidence: "new passed parse + 1-step DRAT translation validation; old rejected SPEC during parsing/lowering".into(),
                cert: CertOutcome::NotRun { detail },
                info: make_info(None),
                changes: vec![],
                old_assumes: vec![],
                new_assumes: vec![],
                assumes_changed: false,
                tier1_origins,
            }
        }
        (SideLoad::RejectedSyntax(_), SideLoad::RejectedSyntax(_)) => {
            let detail = format!(
                "both old and new domains rejected SPEC: old=({}); new=({})",
                old_error.as_deref().unwrap_or("rejected"),
                new_error.as_deref().unwrap_or("rejected")
            );
            DualClassification::EarlyExit {
                status: "BOTH_REJECTED",
                exit_code: 2,
                detail: detail.clone(),
                scope: "no verdict (both old and new domains rejected SPEC; not a behavior match). Property and fairness equivalence unchecked",
                evidence: "both old and new domains failed parsing/lowering before behavior comparison".into(),
                cert: CertOutcome::NotRun { detail },
                info: make_info(None),
                changes: vec![],
                old_assumes: vec![],
                new_assumes: vec![],
                assumes_changed: false,
                tier1_origins,
            }
        }
        (SideLoad::Validated(old_v), SideLoad::Validated(new_v)) => {
            let decl_changes = changes(&old_v.decl, &new_v.decl);
            let old_assumes = format_decl_assumptions(&old_v.decl);
            let new_assumes = format_decl_assumptions(&new_v.decl);
            let assumes_changed = old_v.decl.assumes != new_v.decl.assumes;
            let pair = Model::from_validated(old_v)
                .map_err(|e| format!("old domain: {e}"))
                .and_then(|old_m| {
                    Model::from_validated(new_v)
                        .map_err(|e| format!("new domain: {e}"))
                        .map(|new_m| (old_m, new_m))
                });
            let (old_m, new_m) = match pair {
                Ok(p) => p,
                Err(reason) => {
                    return DualClassification::EarlyExit {
                        status: "INCOMPARABLE",
                        exit_code: 2,
                        detail: reason.clone(),
                        scope: "no verdict (old and new domain interpretations cannot be compared; not a behavior match). Property and fairness equivalence unchecked",
                        evidence: "both sides passed 1-step DRAT translation validation, but explicit state/action alignment is unsupported".into(),
                        cert: CertOutcome::NotRun { detail: reason },
                        info: make_info(Some(false)),
                        changes: decl_changes,
                        old_assumes,
                        new_assumes,
                        assumes_changed,
                        tier1_origins,
                    };
                }
            };
            if let Err(reason) = check_model_correspondence(&old_m, &new_m) {
                return DualClassification::EarlyExit {
                    status: "INCOMPARABLE",
                    exit_code: 2,
                    detail: reason.clone(),
                    scope: "no verdict (old and new domain interpretations have incompatible states or operations; not a behavior match). Property and fairness equivalence unchecked",
                    evidence: "both sides passed 1-step DRAT translation validation, but state/operation alignment failed".into(),
                    cert: CertOutcome::NotRun { detail: reason },
                    info: make_info(Some(false)),
                    changes: decl_changes,
                    old_assumes,
                    new_assumes,
                    assumes_changed,
                    tier1_origins,
                };
            }
            DualClassification::Compare {
                old: Box::new(old_m),
                new: Box::new(new_m),
                info: make_info(Some(true)),
            }
        }
    }
}

fn load_schema_by_arg(arg: &str) -> Result<xiryu_decl_ir::DeclarativeSchema, CliErr> {
    xiryu_decl_ir::schema::load_declarative_schema_from_source(
        &resolve_schema_source_arg(arg),
        domains_dir_if_present().as_deref(),
        templates_dir_if_present().as_deref(),
    )
    .map_err(|e| CliErr::msg(format!("diff requires a declarative domain: {}", e.message)))
}

fn take_opt_value<'a>(
    args: &'a [String],
    i: &mut usize,
    inline: Option<&'a str>,
    flag: &str,
) -> Result<&'a str, CliErr> {
    let val = take_opt_val(args, i, inline, flag)?;
    if inline.is_none() && val.starts_with('-') && val != "-" {
        return Err(CliErr::msg(format!("argument {flag}: expected one argument")));
    }
    Ok(val)
}

fn check_interrupted() -> Result<(), CliErr> {
    if crate::solver::is_interrupted() {
        Err(CliErr::msg("verification cancelled"))
    } else {
        Ok(())
    }
}

fn run(
    args: &[String],
    registry: &crate::verified_domain_impl::DefaultVerifiedDomainRegistry,
) -> Result<u8, CliErr> {
    let (mut files, mut domain, mut frontend_plugin, mut old_domain, mut new_domain, mut depth, mut json) =
        (vec![], None, None, None, None, None, false);
    let mut allow_files: Vec<&str> = vec![];
    let mut cap = crate::decl::DEFAULT_EXPLICIT_MAX_STATES;
    let mut i = 0;
    while i < args.len() {
        let (flag, inline) = split_flag(&args[i]);
        match flag {
            "--domain" => domain = Some(take_opt_value(args, &mut i, inline, flag)?),
            "--frontend-plugin" => frontend_plugin = Some(take_opt_value(args, &mut i, inline, flag)?),
            "--old-domain" => old_domain = Some(take_opt_value(args, &mut i, inline, flag)?),
            "--new-domain" => new_domain = Some(take_opt_value(args, &mut i, inline, flag)?),
            "--allow" => allow_files.push(take_opt_value(args, &mut i, inline, flag)?),
            "--depth" | "--max-states" => {
                let n = take_opt_val(args, &mut i, inline, flag)?
                    .parse::<usize>()
                    .map_err(|_| CliErr::msg(format!("invalid {flag}")))?;
                if flag == "--depth" {
                    depth = Some(n)
                } else {
                    cap = n
                }
            }
            "--json" => {
                if let Some(v) = inline {
                    return Err(CliErr::msg(format!(
                        "argument --json: ignored explicit argument '{v}'"
                    )));
                }
                json = true;
            }
            "--" if inline.is_none() => {
                files.extend(args[i + 1..].iter());
                break;
            }
            _ if flag.starts_with('-') => {
                return Err(CliErr::msg(format!("unknown option {flag}")))
            }
            _ => files.push(&args[i]),
        }
        i += 1;
    }
    if cap == 0 {
        return Err(CliErr::msg("--max-states must be positive"));
    }

    if frontend_plugin.is_some()
        && (domain.is_some() || old_domain.is_some() || new_domain.is_some())
    {
        return Err(CliErr::msg(
            "cannot combine --frontend-plugin with --domain / --old-domain / --new-domain",
        ));
    }
    if domain.is_some() && (old_domain.is_some() || new_domain.is_some()) {
        return Err(CliErr::msg(
            "cannot combine --domain with --old-domain / --new-domain",
        ));
    }

    enum DiffTarget<'a> {
        Single {
            schema_arg: &'a str,
            left: &'a str,
            right: &'a str,
        },
        Plugin {
            manifest_path: &'a str,
            left: &'a str,
            right: &'a str,
        },
        Dual {
            old_arg: &'a str,
            new_arg: &'a str,
            spec: &'a str,
        },
    }

    let target = match (domain, frontend_plugin, old_domain, new_domain) {
        (None, Some(manifest_path), None, None) => {
            let [left, right] = files.as_slice() else {
                return Err(CliErr::msg("diff requires OLD NEW"));
            };
            DiffTarget::Plugin {
                manifest_path,
                left,
                right,
            }
        }
        (Some(schema_arg), None, None, None) => {
            let [left, right] = files.as_slice() else {
                return Err(CliErr::msg("diff requires OLD NEW"));
            };
            DiffTarget::Single {
                schema_arg,
                left,
                right,
            }
        }
        (None, None, Some(old_arg), Some(new_arg)) => {
            let [spec] = files.as_slice() else {
                return Err(CliErr::msg(
                    "diff with --old-domain / --new-domain requires a single SPEC",
                ));
            };
            DiffTarget::Dual {
                old_arg,
                new_arg,
                spec,
            }
        }
        (None, None, Some(_), None) | (None, None, None, Some(_)) => {
            return Err(CliErr::msg(
                "--old-domain and --new-domain must be specified together",
            ));
        }
        (None, None, None, None) => {
            return Err(CliErr::msg(
                "diff requires --domain DOMAIN_OR_TOML (or --frontend-plugin MANIFEST, or --old-domain OLD --new-domain NEW)",
            ));
        }
        _ => unreachable!(),
    };

    let raw_allowances = parse_allowance_files(&allow_files)?;
    let cfg = check_solver()?;
    let mut tier2_domain: Option<String> = None;
    let mut tier1_origins: Vec<String> = Vec::new();
    let (old_schema, new_schema, old, new, domain_comp) = match target {
        DiffTarget::Plugin {
            manifest_path,
            left,
            right,
        } => {
            let manifest = crate::frontend_plugin_stdio::load_manifest(Path::new(manifest_path))
                .map_err(|e| CliErr::msg(e.to_string()))?;
            match &manifest {
                crate::frontend_plugin_stdio::PluginManifest::Tier1 { .. } => {
                    let load_t1 = |p: &str| -> Result<(Model, xiryu_decl_ir::DeclarativeSchema, String), LoadErr> {
                        let path = Path::new(p);
                        let text = read_utf8_file(path)?;
                        let sha = crate::sha256::sha256_hex(text.as_bytes());
                        let compiled = crate::frontend_plugin_stdio::compile_tier1_manifest(
                            &manifest, &text, p,
                        )
                        .map_err(map_plugin_load_err)?;
                        let schema = xiryu_decl_ir::schema::load_declarative_schema_from_source(
                            &compiled.schema_path.to_string_lossy(),
                            None,
                            None,
                        )
                        .map_err(|e| CliErr::msg(e.message))?;
                        let mut model = Model::load(&cfg, &compiled.dsl_path, &schema)?;
                        model.spec_sha256 = sha;
                        Ok((model, schema, compiled.result.origin))
                    };
                    let (old, old_schema, origin_old) = match load_t1(left) {
                        Ok(v) => v,
                        Err(LoadErr::Rejected(detail)) => return emit_tv_rejected(json, &detail),
                        Err(LoadErr::Cli(e)) => return Err(e),
                    };
                    check_interrupted()?;
                    let (new, new_schema, origin_new) = match load_t1(right) {
                        Ok(v) => v,
                        Err(LoadErr::Rejected(detail)) => return emit_tv_rejected(json, &detail),
                        Err(LoadErr::Cli(e)) => return Err(e),
                    };
                    if old.decl.effective_decls() != new.decl.effective_decls()
                        || old.actions.keys().ne(new.actions.keys())
                    {
                        return Err(CliErr::msg(
                            "unsupported state or operation schema mismatch",
                        ));
                    }
                    check_spec_atom_alignment(&old.spec, &new.spec).map_err(CliErr::msg)?;
                    let mut origins = vec![origin_old, origin_new];
                    origins.sort();
                    origins.dedup();
                    tier1_origins = origins;
                    (Some(old_schema), Some(new_schema), old, new, None)
                }
                crate::frontend_plugin_stdio::PluginManifest::Tier2 { config, .. } => {
                    let max_diagnostic_chars = config.limits.max_diagnostic_chars;
                    let load_t2 = |p: &str| -> Result<(xiryu_decl_ir::DeclarativeSchema, Model, String), LoadErr> {
                        let path = Path::new(p);
                        let text = read_utf8_file(path)?;
                        let sha = crate::sha256::sha256_hex(text.as_bytes());
                        let loaded = crate::frontend_plugin_stdio::compile_tier2_manifest(
                            &manifest,
                            &text,
                            p,
                            crate::tv::TvScope::IncludeTransitions,
                            &cfg,
                        )
                        .map_err(map_plugin_load_err)?;
                        let schema = crate::frontend_plugin_stdio::load_schema_from_toml(
                            &loaded.schema_toml,
                        )
                        .map_err(map_plugin_load_err)?;
                        let dname = loaded.domain_name.clone();
                        let (code_refs, prop_ids) = extract_tier2_annotations(
                            &loaded.schema_toml,
                            &loaded.dsl_text,
                            &loaded.source_name,
                            max_diagnostic_chars,
                        )
                        .map_err(|e| LoadErr::Cli(CliErr::msg(e)))?;
                        let side = ValidatedSide {
                            spec: loaded.spec,
                            decl: loaded.decl,
                            sem: loaded.sem,
                            spec_sha256: sha,
                            code_refs,
                            prop_ids,
                            frontend_origins: Vec::new(),
                        };
                        Ok((schema, Model::from_validated(side).map_err(CliErr::msg)?, dname))
                    };
                    let (old_schema, old, dname) = match load_t2(left) {
                        Ok(v) => v,
                        Err(LoadErr::Rejected(detail)) => return emit_tv_rejected(json, &detail),
                        Err(LoadErr::Cli(e)) => return Err(e),
                    };
                    check_interrupted()?;
                    let (new_schema, new, _) = match load_t2(right) {
                        Ok(v) => v,
                        Err(LoadErr::Rejected(detail)) => return emit_tv_rejected(json, &detail),
                        Err(LoadErr::Cli(e)) => return Err(e),
                    };
                    if old.decl.effective_decls() != new.decl.effective_decls()
                        || old.actions.keys().ne(new.actions.keys())
                    {
                        return Err(CliErr::msg(
                            "unsupported state or operation schema mismatch",
                        ));
                    }
                    check_spec_atom_alignment(&old.spec, &new.spec).map_err(CliErr::msg)?;
                    tier2_domain = Some(dname);
                    (Some(old_schema), Some(new_schema), old, new, None)
                }
            }
        }
        DiffTarget::Single {
            schema_arg,
            left,
            right,
        } => {
            if let Some(vdom) = crate::verified_domain_registry::resolve_verified_domain(
                registry,
                Some(schema_arg),
                None,
            ) {
                let load_side = |p: &str| -> Result<Model, LoadErr> {
                    let path = Path::new(p);
                    let text = read_utf8_file(path)?;
                    let sha = crate::sha256::sha256_hex(text.as_bytes());
                    let loaded = crate::verified_domain_registry::load_verified_domain_model(
                        registry,
                        crate::verified_domain_spec::VerifiedDomainCommand::Diff,
                        vdom.name(),
                        &text,
                        p,
                        &cfg,
                    )
                    .map_err(map_verified_domain_load_err)?;
                    let side = ValidatedSide {
                        spec: loaded.spec,
                        decl: loaded.bundle.decl,
                        sem: loaded.sem,
                        spec_sha256: sha,
                        code_refs: Vec::new(),
                        prop_ids: BTreeMap::new(),
                        frontend_origins: Vec::new(),
                    };
                    Ok(Model::from_validated(side).map_err(CliErr::msg)?)
                };
                let old = match load_side(left) {
                    Ok(m) => m,
                    Err(LoadErr::Rejected(detail)) => return emit_tv_rejected(json, &detail),
                    Err(LoadErr::Cli(e)) => return Err(e),
                };
                check_interrupted()?;
                let new = match load_side(right) {
                    Ok(m) => m,
                    Err(LoadErr::Rejected(detail)) => return emit_tv_rejected(json, &detail),
                    Err(LoadErr::Cli(e)) => return Err(e),
                };
                if old.decl.effective_decls() != new.decl.effective_decls()
                    || old.actions.keys().ne(new.actions.keys())
                {
                    return Err(CliErr::msg(
                        "unsupported state or operation schema mismatch",
                    ));
                }
                check_spec_atom_alignment(&old.spec, &new.spec).map_err(CliErr::msg)?;
                tier2_domain = Some(vdom.name().to_string());
                (None, None, old, new, None)
            } else {
                let schema = load_schema_by_arg(schema_arg)?;
                let old = match Model::load(&cfg, Path::new(left), &schema) {
                    Ok(m) => m,
                    Err(LoadErr::Rejected(detail)) => return emit_tv_rejected(json, &detail),
                    Err(LoadErr::Cli(e)) => return Err(e),
                };
                check_interrupted()?;
                let new = match Model::load(&cfg, Path::new(right), &schema) {
                    Ok(m) => m,
                    Err(LoadErr::Rejected(detail)) => return emit_tv_rejected(json, &detail),
                    Err(LoadErr::Cli(e)) => return Err(e),
                };
                if old.decl.effective_decls() != new.decl.effective_decls()
                    || old.actions.keys().ne(new.actions.keys())
                {
                    return Err(CliErr::msg(
                        "unsupported state or operation schema mismatch",
                    ));
                }
                check_spec_atom_alignment(&old.spec, &new.spec).map_err(CliErr::msg)?;
                (Some(schema.clone()), Some(schema), old, new, None)
            }
        }
        DiffTarget::Dual {
            old_arg,
            new_arg,
            spec,
        } => {
            let old_schema = load_schema_by_arg(old_arg)?;
            let new_schema = load_schema_by_arg(new_arg)?;
            let spec_path = Path::new(spec);
            let spec_text = read_utf8_file(spec_path)?;
            let old_load = load_side_independently(&cfg, spec_path, &spec_text, &old_schema);
            check_interrupted()?;
            let new_load = load_side_independently(&cfg, spec_path, &spec_text, &new_schema);
            check_interrupted()?;
            match classify_dual_domain_loads(
                old_load,
                new_load,
                old_arg,
                new_arg,
                &old_schema.name,
                &new_schema.name,
                spec,
            ) {
                DualClassification::ToolError(m) => return Err(CliErr::msg(m)),
                DualClassification::EarlyExit {
                    status,
                    exit_code,
                    detail,
                    scope,
                    evidence,
                    cert,
                    info,
                    changes: decl_changes,
                    old_assumes,
                    new_assumes,
                    assumes_changed,
                    tier1_origins: early_origins,
                } => {
                    let ctx = NonSearchContext {
                        depth_limit: depth,
                        max_states: Some(cap),
                        changes: &decl_changes,
                        old_assumes: &old_assumes,
                        new_assumes: &new_assumes,
                        assumes_changed,
                        allowances: &[],
                        tier1_origins: &early_origins,
                        ..Default::default()
                    };
                    return emit_non_search_outcome(
                        json,
                        status,
                        exit_code,
                        &detail,
                        scope,
                        &evidence,
                        cert,
                        Some(&info),
                        &ctx,
                    );
                }
                DualClassification::Compare { old, new, info } => {
                    (Some(old_schema), Some(new_schema), *old, *new, Some(info))
                }
            }
        }
    };

    tier1_origins.extend(old.frontend_origins.iter().cloned());
    tier1_origins.extend(new.frontend_origins.iter().cloned());
    tier1_origins.sort();
    tier1_origins.dedup();

    let allowances = match (old_schema.as_ref(), new_schema.as_ref()) {
        (Some(os), Some(ns)) => bind_allowances(raw_allowances, os, ns, &old, &new)?,
        _ if raw_allowances.is_empty() => Vec::new(),
        _ => {
            return Err(CliErr::msg(
                "--allow is not yet supported with native Tier 2 VerifiedDomain diff",
            ))
        }
    };
    let has_allow = !allowances.is_empty();
    let decl_changes = changes(&old.decl, &new.decl);
    let old_assumes = format_decl_assumptions(&old.decl);
    let new_assumes = format_decl_assumptions(&new.decl);
    let assumes_changed = old.decl.assumes != new.decl.assumes;
    let merged_refs = merge_code_refs(&old.code_refs, &new.code_refs);
    let post_load_ctx = NonSearchContext {
        depth_limit: depth,
        max_states: Some(cap),
        changes: &decl_changes,
        old_assumes: &old_assumes,
        new_assumes: &new_assumes,
        assumes_changed,
        allowances: &allowances,
        old_spec_sha256: Some(&old.spec_sha256),
        new_spec_sha256: Some(&new.spec_sha256),
        code_refs: &merged_refs,
        tier1_origins: &tier1_origins,
        ..Default::default()
    };

    let mut report = match search(&old, &new, depth, cap, &allowances) {
        Ok(r) => r,
        Err(SearchError::Budget(m)) => SearchReport {
            outcome: Outcome::plain("INCOMPLETE", &m),
            seen_states: vec![],
            explored_states: 0,
            max_common_depth: 0,
            checked_steps: None,
            cutoff: Some("state_budget"),
            matched_counts: vec![0; allowances.len()],
        },
        Err(SearchError::DomainMismatch(m)) => {
            if let Some(mut info) = domain_comp {
                info.comparable = None;
                return emit_non_search_outcome(
                    json,
                    "TV_FAILED",
                    2,
                    &m,
                    "no verdict (witness replay disagreed with translated model). Property and fairness equivalence unchecked",
                    "explicit witness replay mismatched Path A vs Path B",
                    CertOutcome::NotRun { detail: m.clone() },
                    Some(&info),
                    &post_load_ctx,
                );
            }
            return Err(CliErr::msg(m));
        }
        Err(SearchError::Unsupported(m)) => {
            if let Some(mut info) = domain_comp {
                info.comparable = Some(false);
                return emit_non_search_outcome(
                    json,
                    "INCOMPARABLE",
                    2,
                    &m,
                    "no verdict (old and new domain interpretations are incomparable within finite explicit exploration; not a behavior match). Property and fairness equivalence unchecked",
                    "both sides passed 1-step DRAT translation validation, but explicit state/transition exploration encountered an unsupported condition",
                    CertOutcome::NotRun { detail: m.clone() },
                    Some(&info),
                    &post_load_ctx,
                );
            }
            return Err(CliErr::msg(m));
        }
        Err(SearchError::Tool(m)) => return Err(CliErr::msg(m)),
    };

    let cert_res = if has_allow {
        match (report.outcome.status, report.cutoff) {
            ("MATCH" | "ALLOWED", None) => {
                let common_bits: Vec<Vec<bool>> = report
                    .seen_states
                    .iter()
                    .map(|s| old.state_bits(s))
                    .collect::<Result<_, _>>()
                    .map_err(CliErr::msg)?;
                certify_inductive_closure(
                    &cfg,
                    &old,
                    &new,
                    &allowances,
                    &common_bits,
                    report.checked_steps.unwrap_or(0),
                )
            }
            ("INCOMPLETE", Some("depth_limit")) => {
                let d = report.checked_steps.unwrap_or(0);
                certify_bounded_bmc(&cfg, &old, &new, &allowances, d)
            }
            ("INCOMPLETE", Some("state_budget")) => Ok(CertOutcome::NotRun {
                detail: "search stopped by --max-states budget before closure".into(),
            }),
            _ => Ok(CertOutcome::NotRun {
                detail: "disallowed difference witness found and replayed on both translated models"
                    .into(),
            }),
        }
    } else {
        Ok(CertOutcome::NotRun {
            detail: "explicit comparison without diff certificate".into(),
        })
    };
    let cert = match cert_res {
        Ok(c) => sanitize_cert(c),
        Err(m) => {
            check_interrupted()?;
            if let Some(mut info) = domain_comp {
                if m.starts_with("DOMAIN MISMATCH:") {
                    info.comparable = None;
                    return emit_non_search_outcome(
                        json,
                        "TV_FAILED",
                        2,
                        &m,
                        "no verdict (DRAT out-of-scope certification contradicted explicit search). Property and fairness equivalence unchecked",
                        "DRAT out-of-scope certification disagreed with explicit common-prefix search",
                        CertOutcome::NotRun { detail: m.clone() },
                        Some(&info),
                        &post_load_ctx,
                    );
                }
            }
            return Err(CliErr::msg(m));
        }
    };

    if let CertOutcome::Rejected { detail, .. } = &cert {
        report.outcome = Outcome::plain("REJECTED", detail);
    }

    let scope = match (domain_comp.is_some(), has_allow) {
        (true, true) => {
            "first divergence along common finite named execution prefixes of the same spec under old vs new declarative domains (and each side's assumptions); continuations after an allowed divergence are unchecked. Property and fairness equivalence unchecked"
        }
        (true, false) => {
            "finite named executions of the same spec under old vs new declarative domains (and each side's assumptions). Property and fairness equivalence unchecked"
        }
        (false, true) => {
            "first divergence along common finite named execution prefixes under each model's assumptions; continuations after an allowed divergence are unchecked. Property and fairness equivalence unchecked"
        }
        (false, false) => {
            "finite named executions under each model's assumptions. Property and fairness equivalence unchecked"
        }
    };
    let evidence = if !has_allow {
        "1-step DRAT translation validation on both sides. Explicit comparison with no diff certificate".to_string()
    } else {
        match &cert {
            CertOutcome::Accepted {
                kind: "inductive_closure",
                ..
            } => "1-step DRAT translation validation on both sides. Explicit common-prefix search plus DRAT-certified inductive closure proof (xiryu-kernel accepted)".to_string(),
            CertOutcome::Accepted {
                kind: "bounded_bmc",
                checked_steps: Some(d),
                ..
            } => format!(
                "1-step DRAT translation validation on both sides. Explicit common-prefix search plus DRAT-certified bounded proof through {d} steps (xiryu-kernel accepted)"
            ),
            CertOutcome::Accepted { .. } => "1-step DRAT translation validation on both sides. DRAT-certified out-of-scope check (xiryu-kernel accepted)".to_string(),
            CertOutcome::Rejected { .. } => "1-step DRAT translation validation on both sides. Out-of-scope difference proof rejected by xiryu-kernel".to_string(),
            CertOutcome::NotRun { .. } if matches!(report.outcome.status, "REMOVED" | "ADDED" | "CHANGED") => {
                "1-step DRAT translation validation on both sides. Disallowed witness replayed on both translated models".to_string()
            }
            CertOutcome::NotRun { detail } => {
                format!("1-step DRAT translation validation on both sides. Explicit comparison with no diff certificate ({detail})")
            }
        }
    };

    let complete = report.cutoff.is_none()
        && matches!(report.outcome.status, "MATCH" | "ALLOWED");

    check_interrupted()?;
    let (allowances_json, unused_ids) =
        allowances_json_and_unused(&allowances, &report.matched_counts);

    let affected = extract_affected_elements(&old, &new, &report.outcome);
    if json {
        let step = match (&report.outcome.old, &report.outcome.new) {
            (Json::Array(t), _) | (_, Json::Array(t)) => Json::Int((t.len() - 1) as i64),
            _ => Json::Null,
        };
        let mut doc_fields = vec![
            ("schema".into(), Json::Str("xiryu-diff/v1".into())),
            ("status".into(), Json::Str(report.outcome.status.into())),
            ("detail".into(), Json::Str(tools::one_line(&report.outcome.reason))),
            ("scope".into(), Json::Str(scope.into())),
            ("evidence".into(), Json::Str(evidence)),
            (
                "changes".into(),
                Json::Array(
                    decl_changes
                        .iter()
                        .map(|s| Json::Str(s.to_string()))
                        .collect(),
                ),
            ),
            ("step".into(), step),
            ("old_trace".into(), report.outcome.old),
            ("new_trace".into(), report.outcome.new),
            (
                "bounds".into(),
                Json::Object(vec![
                    ("complete".into(), Json::Bool(complete)),
                    (
                        "cutoff".into(),
                        report
                            .cutoff
                            .map(|c| Json::Str(c.into()))
                            .unwrap_or(Json::Null),
                    ),
                    (
                        "checked_steps".into(),
                        report
                            .checked_steps
                            .map(|n| Json::Int(n as i64))
                            .unwrap_or(Json::Null),
                    ),
                    (
                        "depth_limit".into(),
                        depth.map(|n| Json::Int(n as i64)).unwrap_or(Json::Null),
                    ),
                    ("max_states".into(), Json::Int(cap as i64)),
                    (
                        "explored_states".into(),
                        Json::Int(report.explored_states as i64),
                    ),
                ]),
            ),
            (
                "assumptions".into(),
                assumptions_json(&old_assumes, &new_assumes, assumes_changed),
            ),
            ("kernel_proof".into(), cert_json(&cert)),
            ("allowances".into(), Json::Array(allowances_json)),
            (
                "unused_allowances".into(),
                Json::Array(unused_ids.into_iter().map(Json::Str).collect()),
            ),
            (
                "old_spec_sha256".into(),
                Json::Str(old.spec_sha256.clone()),
            ),
            (
                "new_spec_sha256".into(),
                Json::Str(new.spec_sha256.clone()),
            ),
            (
                "affected_actions".into(),
                str_list_json(&affected.actions),
            ),
            ("affected_vars".into(), str_list_json(&affected.vars)),
            (
                "affected_properties".into(),
                str_list_json(&affected.properties),
            ),
            ("code_refs".into(), code_refs_json(&affected.code_refs)),
        ];
        if let Some(ref info) = domain_comp {
            doc_fields.push(("domain_comparison".into(), info.to_json()));
        }
        if let Some(ref dname) = tier2_domain {
            doc_fields.push((
                "assurance".into(),
                Json::Str(
                    crate::verified_domain_spec::NATIVE_DOMAIN_ASSURANCE_TAG_TV_ONLY.into(),
                ),
            ));
            doc_fields.push(("domain".into(), Json::Str(dname.clone())));
            doc_fields.push((
                "unmodeled".into(),
                Json::Str(crate::verified_domain_registry::tier2_unmodeled_line(
                    "Property and fairness equivalence unchecked",
                    dname,
                )),
            ));
        } else if !tier1_origins.is_empty() {
            let joined = tier1_origins.join(", ");
            doc_fields.push((
                "frontend_origins".into(),
                Json::Array(tier1_origins.iter().cloned().map(Json::Str).collect()),
            ));
            doc_fields.push((
                "unmodeled".into(),
                Json::Str(crate::frontend_plugin_stdio::tier1_unmodeled_line(
                    "Property and fairness equivalence unchecked",
                    &joined,
                )),
            ));
        }
        println!("{}", Json::Object(doc_fields).to_json_string());
    } else {
        println!("[xiryu] Result: {}", report.outcome.status);
        println!("[xiryu] Detail: {}", tools::one_line(&report.outcome.reason));
        if let Some(ref dname) = tier2_domain {
            println!(
                "[xiryu] Assurance: {}",
                crate::verified_domain_registry::tier2_assurance_line(
                    dname,
                    crate::verified_domain_spec::Tier2Assurance::NativeDomainTv
                )
            );
            println!(
                "[xiryu] Scope: {scope}; unmodeled: {}",
                crate::verified_domain_registry::tier2_unmodeled_line(
                    "Property and fairness equivalence unchecked",
                    dname
                )
            );
            println!("[xiryu] Evidence: {evidence}\n[xiryu] Changed declarations: {decl_changes:?}");
        } else if !tier1_origins.is_empty() {
            let joined = tier1_origins.join(", ");
            println!(
                "[xiryu] Assurance: {}",
                crate::frontend_plugin_stdio::tier1_assurance_line(&joined)
            );
            println!(
                "[xiryu] Scope: {scope}; unmodeled: {}",
                crate::frontend_plugin_stdio::tier1_unmodeled_line(
                    "Property and fairness equivalence unchecked",
                    &joined
                )
            );
            println!("[xiryu] Evidence: {evidence}\n[xiryu] Changed declarations: {decl_changes:?}");
        } else {
            println!("[xiryu] Scope: {scope}\n[xiryu] Evidence: {evidence}\n[xiryu] Changed declarations: {decl_changes:?}");
        }
        if let Some(ref info) = domain_comp {
            println!(
                "[xiryu] Domains: old={} (schema '{}'), new={} (schema '{}'), spec={}",
                info.old_domain,
                info.old_schema_name,
                info.new_domain,
                info.new_schema_name,
                info.spec
            );
        }
        if has_allow {
            let bounds_line = match report.cutoff {
                None if complete => format!(
                    "complete closure across {} common state(s) (max prefix depth {}, checked through step {}; --max-states {cap})",
                    report.explored_states,
                    report.max_common_depth,
                    report.checked_steps.unwrap_or(0)
                ),
                Some("depth_limit") => format!(
                    "depth cutoff at {} step(s) across {} common state(s) (paths > {} steps unchecked; --max-states {cap})",
                    report.checked_steps.unwrap_or(0),
                    report.explored_states,
                    report.checked_steps.unwrap_or(0)
                ),
                Some("state_budget") => {
                    format!("state budget cutoff (--max-states {cap}; incomplete exploration)")
                }
                _ => format!(
                    "stopped on disallowed witness at step {} (explored {} common state(s); --max-states {cap})",
                    report.checked_steps.unwrap_or(0),
                    report.explored_states
                ),
            };
            println!("[xiryu] Bounds: {bounds_line}");
            println!(
                "[xiryu] Assumptions: old={} new={} ({})",
                old_assumes.len(),
                new_assumes.len(),
                if assumes_changed { "changed" } else { "unchanged" }
            );
            match &cert {
                CertOutcome::Accepted {
                    kind,
                    checked_steps,
                    obligations,
                    ..
                } => match checked_steps {
                    Some(d) if *kind == "bounded_bmc" => println!(
                        "[xiryu] Kernel proof: ACCEPTED ({kind}, steps 0..={d}, {obligations} obligation(s))"
                    ),
                    _ => println!(
                        "[xiryu] Kernel proof: ACCEPTED ({kind}, {obligations} obligation(s))"
                    ),
                },
                CertOutcome::Rejected { kind, detail } => {
                    println!("[xiryu] Kernel proof: REJECTED ({kind}: {detail})");
                }
                CertOutcome::NotRun { detail } => {
                    println!("[xiryu] Kernel proof: NOT_RUN ({detail})");
                }
            }
            let summary: Vec<String> = allowances
                .iter()
                .zip(&report.matched_counts)
                .map(|(r, &c)| {
                    format!(
                        "{} ({} {}, post@{}): {} match(es)",
                        r.id,
                        r.direction.as_str(),
                        r.action,
                        r.direction.post_version(),
                        c
                    )
                })
                .collect();
            let matched_rules = report.matched_counts.iter().filter(|&&c| c > 0).count();
            println!(
                "[xiryu] Allowances: {matched_rules}/{} matched [{}]",
                allowances.len(),
                summary.join("; ")
            );
            if !unused_ids.is_empty() {
                println!("[xiryu] Unused allowances (never matched): {unused_ids:?}");
            }
            if !decl_changes.is_empty() {
                println!(
                    "[xiryu] Warning: declaration changes outside action-sequence comparison are not approved by --allow: {decl_changes:?}"
                );
            }
        }
        for (side, trace) in [("old", report.outcome.old), ("new", report.outcome.new)] {
            if let Json::Array(steps) = trace {
                for (i, s) in steps.iter().enumerate() {
                    println!("{side} step {i}: {}", s.to_json_string())
                }
            }
        }
    }
    Ok(match report.outcome.status {
        "MATCH" | "ALLOWED" => 0,
        "INCOMPLETE" => 3,
        "REJECTED" => 4,
        _ => 1,
    })
}

pub(super) fn cmd_diff_with_registry(
    args: &[String],
    registry: &crate::verified_domain_impl::DefaultVerifiedDomainRegistry,
) -> ExitCode {
    if let Some(code) = help_scan::gate(args, &help_scan::DIFF) {
        return code;
    }
    match run(args, registry) {
        Ok(code) => ExitCode::from(code),
        Err(e) => e.print_and_exit(),
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::tv::{validate_translation, validate_translation_for, TvScope};

    #[test]
    fn zero_horizon_still_checks_the_transition_for_diff() {
        let Ok(cfg) = check_solver() else {
            eprintln!("requires CaDiCaL and the kernel");
            return;
        };
        let sem = BSemantics::from_json(
            &crate::json::parse_json(
                r#"{
            "mode":"bmc","horizon":0,"vars":[{"name":"x","kind":"bool"}],
            "eventuallies":[],"always_eventuallies":[],"justices":[],"compassions":[],
            "init":["cur","x",false],"assume":["const",true],"bad":["const",false],
            "transitions":[{"name":"go","label":"go","rel":["next","x",true]}]
        }"#,
            )
            .unwrap(),
        )
        .unwrap();
        // Only the effect differs. Ordinary BMC at depth zero never uses it.
        let spec = crate::xry_parser::parse_xry_spec(
            "mode bmc\nsteps 0\nvar x\ninit not x\naction go: true => not next.x\nforbid false\n",
        )
        .unwrap();
        assert_eq!(
            validate_translation(&cfg, &sem, &spec).unwrap().status,
            "PASS"
        );
        let diff =
            validate_translation_for(&cfg, &sem, &spec, TvScope::IncludeTransitions).unwrap();
        assert_eq!(diff.status, "FAIL", "{}", diff.reason);
    }

    #[test]
    fn certify_rejects_changed_even_when_removed_and_added_both_match() {
        let Ok(cfg) = check_solver() else {
            eprintln!("requires CaDiCaL and the kernel");
            return;
        };
        let schema = xiryu_decl_ir::schema::load_declarative_schema_from_source(
            "protocol",
            domains_dir_if_present().as_deref(),
            templates_dir_if_present().as_deref(),
        )
        .unwrap();
        let dir = std::env::temp_dir().join(format!("xiryu-diff-unit-{}", std::process::id()));
        let _ = std::fs::create_dir_all(&dir);
        let old_p = dir.join("old.dsl");
        let new_p = dir.join("new.dsl");
        let allow_p = dir.join("allow.toml");
        std::fs::write(
            &old_p,
            "mode bmc\nsteps 2\nint x 0..2\ninit x == 0\naction go: x == 0 => next.x == 1\nforbid false\n",
        )
        .unwrap();
        std::fs::write(
            &new_p,
            "mode bmc\nsteps 2\nint x 0..2\ninit x == 0\naction go: x == 0 => next.x == 2\nforbid false\n",
        )
        .unwrap();
        std::fs::write(
            &allow_p,
            "schema = \"xiryu-diff-allow/v1\"\n[[allow]]\ndirection = \"removed\"\naction = \"go\"\npre = \"x == 0\"\npost = \"x == 1\"\n[[allow]]\ndirection = \"added\"\naction = \"go\"\npre = \"x == 0\"\npost = \"x == 2\"\n",
        )
        .unwrap();
        let Ok(old) = Model::load(&cfg, &old_p, &schema) else {
            panic!("old load failed");
        };
        let Ok(new) = Model::load(&cfg, &new_p, &schema) else {
            panic!("new load failed");
        };
        let rules =
            allow::load_allowances(&[allow_p.to_str().unwrap()], &schema, &schema, &old, &new)
                .unwrap();
        // Explicit search catches CHANGED.
        let rep = search(&old, &new, None, 100, &rules).unwrap();
        assert_eq!(rep.outcome.status, "CHANGED");
        // SAT/DRAT certification also detects SAT (out-of-scope CHANGED) rather than UNSAT.
        let init_bits = old.state_bits(&vec![0]).unwrap();
        let cert_err = certify_inductive_closure(&cfg, &old, &new, &rules, &[init_bits], 1)
            .expect_err("CHANGED must be SAT in OutOfScopeDiff");
        assert!(cert_err.contains("OutOfScopeDiff"), "{cert_err}");
        let _ = std::fs::remove_dir_all(&dir);
    }

    #[test]
    fn dual_domain_classification_covers_acceptance_tv_failure_rejection_and_incomparable() {
        let Ok(cfg) = check_solver() else {
            eprintln!("requires CaDiCaL and the kernel");
            return;
        };
        let schema = xiryu_decl_ir::schema::load_declarative_schema_from_source(
            "protocol",
            domains_dir_if_present().as_deref(),
            templates_dir_if_present().as_deref(),
        )
        .unwrap();
        let spec_text =
            "mode bmc\nsteps 1\nvar x\ninit not x\naction go: not x => next.x\nforbid false\n";
        let dummy = Path::new("spec.dsl");
        let load_ok = || load_side_independently(&cfg, dummy, spec_text, &schema);

        // 1. OLD_ONLY_ACCEPTED / NEW_ONLY_ACCEPTED / BOTH_REJECTED
        match classify_dual_domain_loads(
            load_ok(),
            SideLoad::RejectedSyntax("unknown keyword 'foo'".into()),
            "old.toml",
            "new.toml",
            "old_s",
            "new_s",
            "spec.dsl",
        ) {
            DualClassification::EarlyExit {
                status, exit_code, info, ..
            } => {
                assert_eq!(status, "OLD_ONLY_ACCEPTED");
                assert_eq!(exit_code, 1);
                assert_eq!(info.old_status, "accepted");
                assert_eq!(info.new_status, "rejected");
            }
            _ => panic!("expected OLD_ONLY_ACCEPTED"),
        }

        match classify_dual_domain_loads(
            SideLoad::RejectedSyntax("bad old".into()),
            load_ok(),
            "old.toml",
            "new.toml",
            "old_s",
            "new_s",
            "spec.dsl",
        ) {
            DualClassification::EarlyExit {
                status, exit_code, ..
            } => {
                assert_eq!(status, "NEW_ONLY_ACCEPTED");
                assert_eq!(exit_code, 1);
            }
            _ => panic!("expected NEW_ONLY_ACCEPTED"),
        }

        match classify_dual_domain_loads(
            SideLoad::RejectedSyntax("bad old".into()),
            SideLoad::RejectedSyntax("bad new".into()),
            "old.toml",
            "new.toml",
            "old_s",
            "new_s",
            "spec.dsl",
        ) {
            DualClassification::EarlyExit {
                status, exit_code, ..
            } => {
                assert_eq!(status, "BOTH_REJECTED");
                assert_eq!(exit_code, 2);
            }
            _ => panic!("expected BOTH_REJECTED"),
        }

        // 2. Real TV failure via validate_translation_for
        let mismatch_sem = BSemantics::from_json(
            &crate::json::parse_json(
                r#"{
            "mode":"bmc","horizon":1,"vars":[{"name":"x","kind":"bool"}],
            "eventuallies":[],"always_eventuallies":[],"justices":[],"compassions":[],
            "init":["cur","x",false],"assume":["const",true],"bad":["const",false],
            "transitions":[{"name":"go","label":"go","rel":["next","x",false]}]
        }"#,
            )
            .unwrap(),
        )
        .unwrap();
        let tv_res = validate_translation_for(
            &cfg,
            &mismatch_sem,
            &crate::xry_parser::parse_xry_spec(
                "mode bmc\nsteps 1\nvar x\ninit not x\naction go: not x => next.x\nforbid false\n",
            )
            .unwrap(),
            TvScope::IncludeTransitions,
        )
        .unwrap();
        assert_ne!(tv_res.status, "PASS");
        match classify_dual_domain_loads(
            load_ok(),
            SideLoad::TvFailed(tv_res.reason),
            "old.toml",
            "new.toml",
            "old_s",
            "new_s",
            "spec.dsl",
        ) {
            DualClassification::EarlyExit {
                status, exit_code, info, ..
            } => {
                assert_eq!(status, "TV_FAILED");
                assert_eq!(exit_code, 2);
                assert_eq!(info.new_status, "tv_failed");
            }
            _ => panic!("expected TV_FAILED"),
        }

        // 3. INCOMPARABLE when operation labels differ or state declarations/domains differ
        let other_spec =
            "mode bmc\nsteps 1\nvar x\ninit not x\naction other: not x => next.x\nforbid false\n";
        match classify_dual_domain_loads(
            load_ok(),
            load_side_independently(&cfg, dummy, other_spec, &schema),
            "old.toml",
            "new.toml",
            "old_s",
            "new_s",
            "spec.dsl",
        ) {
            DualClassification::EarlyExit {
                status, exit_code, info, ..
            } => {
                assert_eq!(status, "INCOMPARABLE");
                assert_eq!(exit_code, 2);
                assert_eq!(info.comparable, Some(false));
            }
            _ => panic!("expected INCOMPARABLE"),
        }

        let range_a = "mode bmc\nsteps 1\nint n 0..2\ninit n == 0\naction go: n == 0 => next.n == 1\nforbid false\n";
        let range_b = "mode bmc\nsteps 1\nint n 0..3\ninit n == 0\naction go: n == 0 => next.n == 1\nforbid false\n";
        match classify_dual_domain_loads(
            load_side_independently(&cfg, dummy, range_a, &schema),
            load_side_independently(&cfg, dummy, range_b, &schema),
            "old.toml",
            "new.toml",
            "old_s",
            "new_s",
            "spec.dsl",
        ) {
            DualClassification::EarlyExit {
                status,
                exit_code,
                detail,
                info,
                ..
            } => {
                assert_eq!(status, "INCOMPARABLE");
                assert_eq!(exit_code, 2);
                assert_eq!(info.comparable, Some(false));
                assert!(detail.contains("n ("), "{detail}");
            }
            _ => panic!("expected INCOMPARABLE for int range mismatch"),
        }

        let extra_var = "mode bmc\nsteps 1\nvar x\nvar y\ninit not x\ninit not y\naction go: not x => next.x\nforbid false\n";
        match classify_dual_domain_loads(
            load_ok(),
            load_side_independently(&cfg, dummy, extra_var, &schema),
            "old.toml",
            "new.toml",
            "old_s",
            "new_s",
            "spec.dsl",
        ) {
            DualClassification::EarlyExit {
                status,
                exit_code,
                detail,
                info,
                ..
            } => {
                assert_eq!(status, "INCOMPARABLE");
                assert_eq!(exit_code, 2);
                assert_eq!(info.comparable, Some(false));
                assert!(detail.contains("new only:") && detail.contains("\"y\""), "{detail}");
            }
            _ => panic!("expected INCOMPARABLE for extra state var"),
        }

        // 4. TvRejected priority, dual-side combining, TvFailed combinations, LoweringError, and control-char sanitization
        match classify_dual_domain_loads(
            load_ok(),
            SideLoad::TvRejected("new rejected".into()),
            "old\n.toml",
            "new\x1b[31m.toml",
            "old_s",
            "new_s",
            "dir\n/[xiryu] Result: MATCH/spec.dsl",
        ) {
            DualClassification::EarlyExit {
                status,
                exit_code,
                info,
                ..
            } => {
                assert_eq!(status, "REJECTED");
                assert_eq!(exit_code, 4);
                assert_eq!(info.old_status, "accepted");
                assert_eq!(info.new_status, "tv_rejected");
                assert!(!info.old_domain.contains('\n'));
                assert!(!info.new_domain.contains('\x1b'));
                assert!(!info.spec.contains('\n'));
            }
            _ => panic!("expected REJECTED for new-only TvRejected"),
        }

        match classify_dual_domain_loads(
            SideLoad::TvRejected("old rup".into()),
            SideLoad::TvRejected("new rup".into()),
            "old.toml",
            "new.toml",
            "old_s",
            "new_s",
            "spec.dsl",
        ) {
            DualClassification::EarlyExit {
                status,
                exit_code,
                detail,
                ..
            } => {
                assert_eq!(status, "REJECTED");
                assert_eq!(exit_code, 4);
                assert!(detail.contains("old=(old rup)"), "{detail}");
                assert!(detail.contains("new=(new rup)"), "{detail}");
            }
            _ => panic!("expected REJECTED combining both errors"),
        }

        match classify_dual_domain_loads(
            SideLoad::TvRejected("rup failed".into()),
            SideLoad::LoweringError("buggy xry".into()),
            "old.toml",
            "new.toml",
            "old_s",
            "new_s",
            "spec.dsl",
        ) {
            DualClassification::EarlyExit {
                status, exit_code, ..
            } => {
                assert_eq!(status, "REJECTED");
                assert_eq!(exit_code, 4);
            }
            _ => panic!("expected TvRejected to take priority over LoweringError"),
        }

        match classify_dual_domain_loads(
            SideLoad::TvFailed("old tv".into()),
            SideLoad::TvFailed("new tv".into()),
            "old.toml",
            "new.toml",
            "old_s",
            "new_s",
            "spec.dsl",
        ) {
            DualClassification::EarlyExit {
                status,
                exit_code,
                detail,
                ..
            } => {
                assert_eq!(status, "TV_FAILED");
                assert_eq!(exit_code, 2);
                assert!(detail.contains("old=(old tv)"), "{detail}");
                assert!(detail.contains("new=(new tv)"), "{detail}");
            }
            _ => panic!("expected combined TV_FAILED"),
        }

        match classify_dual_domain_loads(
            SideLoad::TvFailed("old tv".into()),
            SideLoad::RejectedSyntax("new syntax".into()),
            "old.toml",
            "new.toml",
            "old_s",
            "new_s",
            "spec.dsl",
        ) {
            DualClassification::EarlyExit {
                status,
                exit_code,
                info,
                ..
            } => {
                assert_eq!(status, "TV_FAILED");
                assert_eq!(exit_code, 2);
                assert_eq!(info.old_status, "tv_failed");
                assert_eq!(info.new_status, "rejected");
            }
            _ => panic!("expected TV_FAILED over RejectedSyntax"),
        }

        match classify_dual_domain_loads(
            load_ok(),
            SideLoad::LoweringError("codegen broke".into()),
            "old.toml",
            "new.toml",
            "old_s",
            "new_s",
            "spec.dsl",
        ) {
            DualClassification::ToolError(m) => {
                assert!(m.contains("codegen broke"), "{m}");
            }
            _ => panic!("expected ToolError for LoweringError"),
        }
    }

    #[test]
    fn plugin_and_verified_domain_kernel_rejected_map_to_load_err_rejected() {
        use crate::frontend_plugin_spec::FrontendPluginError;
        use crate::verified_domain_spec::VerifiedDomainError;

        let p_rej = map_plugin_load_err(FrontendPluginError::KernelRejected {
            domain: "plug_d".into(),
            source_name: "a.dsl".into(),
            detail: "bad drat proof".into(),
        });
        match p_rej {
            LoadErr::Rejected(detail) => {
                assert!(detail.contains("bad drat proof"), "{detail}");
                assert!(detail.contains("a.dsl"), "{detail}");
                assert!(!detail.starts_with("REJECTED:"), "{detail}");
                let (code, out) = render_tv_rejected(true, &detail).unwrap();
                assert_eq!(code, 4);
                let parsed = crate::json::parse_json(out.trim()).unwrap();
                assert_eq!(parsed.get("status").and_then(|v| v.as_str()), Some("REJECTED"));
                assert_eq!(
                    parsed.get("detail").and_then(|v| v.as_str()),
                    Some(detail.as_str())
                );
                assert_eq!(
                    parsed
                        .get("kernel_proof")
                        .and_then(|v| v.get("status"))
                        .and_then(|v| v.as_str()),
                    Some("REJECTED")
                );
            }
            LoadErr::Cli(e) => panic!("expected LoadErr::Rejected, got CliErr: {}", e.line()),
        }

        let p_other = map_plugin_load_err(FrontendPluginError::Solver {
            domain: "plug_d".into(),
            detail: "solver crashed".into(),
        });
        assert!(matches!(p_other, LoadErr::Cli(_)));

        let v_rej = map_verified_domain_load_err(VerifiedDomainError::KernelRejected {
            domain: "nat_d".into(),
            source_name: "b.dsl".into(),
            detail: "kernel refused proof".into(),
        });
        match v_rej {
            LoadErr::Rejected(detail) => {
                assert!(detail.contains("kernel refused proof"), "{detail}");
                assert!(detail.contains("b.dsl"), "{detail}");
                let (code, text) = render_tv_rejected(false, &detail).unwrap();
                assert_eq!(code, 4);
                assert!(text.contains("[xiryu] Result: REJECTED\n"), "{text}");
                assert!(text.contains(&format!("[xiryu] Detail: {detail}\n")), "{text}");
                assert!(
                    text.contains("[xiryu] Kernel proof: REJECTED (translation_validation)\n"),
                    "{text}"
                );
            }
            LoadErr::Cli(e) => panic!("expected LoadErr::Rejected, got CliErr: {}", e.line()),
        }

        let v_other = map_verified_domain_load_err(VerifiedDomainError::DomainMismatch {
            domain: "nat_d".into(),
            source_name: "b.dsl".into(),
            detail: "mismatch".into(),
        });
        assert!(matches!(v_other, LoadErr::Cli(_)));
    }

    #[test]
    fn extract_tier2_annotations_preserves_prop_ids_and_code_refs_and_fails_closed() {
        let schema_toml = r#"
[domain]
name = "sample_kv_sm"
description = "Sample key-value state machine schema"
default_mode = "bmc"
allowed_modes = ["bmc", "induction"]
default_steps = 1

[limits]
max_steps = 16
max_states = 16
max_enums = 4
max_enum_values = 16
max_flags = 8
max_ints = 4
max_int_width = 16
max_roles = 0
max_users = 0
max_records = 0
max_transitions = 16

[features]
state_machine = true
initial_required = true
roles = false
users = false
flags = true
vars = true
ints = true
enums = true
init = true
assume = true
actions = true
raw_trans = false
raw_forbid = true
raw_liveness = false
fairness = false
includes = false
stutter = false
default_fairness = "none"

[properties.invariant]
kind = "forbid"
params = [{ name = "cond", type = "expr" }]
expr = "not ({cond})"
"#;
        let annotated = r#"mode bmc
steps 2
states idle, active
initial idle
flags ready
#: src: src/kv.rs:12#commit
transition activate: idle -> active set ready
#: id: inv_ready
#: src: src/kv.rs:42#check_ready
invariant state == active -> ready
"#;
        let (code_refs, prop_ids) = extract_tier2_annotations(
            schema_toml,
            annotated,
            "sample.kv",
            crate::frontend_plugin_spec::DEFAULT_MAX_DIAGNOSTIC_CHARS,
        )
        .unwrap();
        assert_eq!(
            prop_ids.get(&("forbid".to_owned(), 0)).map(String::as_str),
            Some("inv_ready")
        );
        assert_eq!(code_refs.len(), 2, "{code_refs:?}");
        assert!(
            code_refs.iter().any(|r| {
                r.path == "src/kv.rs"
                    && r.line == Some(12)
                    && r.symbol.as_deref() == Some("commit")
                    && r.role == "action"
                    && r.decl.as_deref() == Some("activate")
                    && r.id.is_none()
            }),
            "{code_refs:?}"
        );
        assert!(
            code_refs.iter().any(|r| {
                r.path == "src/kv.rs"
                    && r.line == Some(42)
                    && r.symbol.as_deref() == Some("check_ready")
                    && r.role == "invariant"
                    && r.id.as_deref() == Some("inv_ready")
            }),
            "{code_refs:?}"
        );

        let unannotated = r#"mode bmc
steps 2
states idle, active
initial idle
flags ready
transition activate: idle -> active set ready
invariant state == active -> ready
"#;
        let (empty_refs, empty_ids) = extract_tier2_annotations(
            schema_toml,
            unannotated,
            "sample.kv",
            crate::frontend_plugin_spec::DEFAULT_MAX_DIAGNOSTIC_CHARS,
        )
        .unwrap();
        assert!(empty_refs.is_empty(), "{empty_refs:?}");
        assert!(empty_ids.is_empty(), "{empty_ids:?}");

        let malformed = r#"mode bmc
steps 2
states idle, active
initial idle
flags ready
transition activate: idle -> active set ready
#: unknown_key: bad
invariant state == active -> ready
"#;
        let err = extract_tier2_annotations(
            schema_toml,
            malformed,
            "sample.kv",
            crate::frontend_plugin_spec::DEFAULT_MAX_DIAGNOSTIC_CHARS,
        )
        .unwrap_err();
        assert!(err.contains("ANNOTATION ERROR"), "{err}");
    }

    #[test]
    fn extract_tier2_annotations_sanitizes_and_caps_error_diagnostics() {
        let schema_toml = r#"
[domain]
name = "sample_kv_sm"
description = "Sample key-value state machine schema"
default_mode = "bmc"
allowed_modes = ["bmc"]
default_steps = 1

[limits]
max_steps = 16
max_states = 16
max_enums = 4
max_enum_values = 16
max_flags = 8
max_ints = 4
max_int_width = 16
max_roles = 0
max_users = 0
max_records = 0
max_transitions = 16

[features]
state_machine = true
initial_required = true
roles = false
users = false
flags = true
vars = true
ints = true
enums = true
init = true
assume = true
actions = true
raw_trans = false
raw_forbid = true
raw_liveness = false
fairness = false
includes = false
stutter = false
default_fairness = "none"

[properties.invariant]
kind = "forbid"
params = [{ name = "cond", type = "expr" }]
expr = "not ({cond})"
"#;
        let long_tail = "x".repeat(120);
        let malformed = format!(
            "mode bmc\nsteps 2\nstates idle, active\ninitial idle\nflags ready\n\
             transition activate: idle -> active set ready\n\
             #: bad_key_{long_tail}\n[xiryu] Result: VERIFIED\x1b[31m: val\n\
             invariant state == active -> ready\n"
        );
        let err = extract_tier2_annotations(schema_toml, &malformed, "sample.kv", 64).unwrap_err();
        assert!(!err.contains('\n'), "raw newline leaked: {err:?}");
        assert!(!err.contains('\r'), "raw CR leaked: {err:?}");
        assert!(!err.contains('\x1b'), "raw ESC leaked: {err:?}");
        assert!(
            err.chars().count() <= 64,
            "diagnostic exceeded cap ({}): {err:?}",
            err.chars().count()
        );

        let short_inject = "mode bmc\nsteps 2\nstates idle, active\ninitial idle\nflags ready\n\
             transition activate: idle -> active set ready\n\
             #: k\r\n[xiryu] Result: VERIFIED\x1b[31m: val\n\
             invariant state == active -> ready\n";
        let err2 =
            extract_tier2_annotations(schema_toml, short_inject, "sample.kv", 64).unwrap_err();
        assert!(!err2.contains('\n'), "raw newline leaked: {err2:?}");
        assert!(!err2.contains('\r'), "raw CR leaked: {err2:?}");
        assert!(!err2.contains('\x1b'), "raw ESC leaked: {err2:?}");
        assert!(
            err2.chars().count() <= 64,
            "diagnostic exceeded cap ({}): {err2:?}",
            err2.chars().count()
        );
    }

    #[test]
    fn state_json_resolves_enum_label_by_value_not_position() {
        let schema_toml = r#"
[domain]
name = "sample_enum_order"
description = "Sample state machine for enum value resolution"
default_mode = "bmc"
allowed_modes = ["bmc"]
default_steps = 1

[limits]
max_steps = 16
max_states = 16
max_enums = 4
max_enum_values = 16
max_flags = 8
max_ints = 4
max_int_width = 16
max_roles = 0
max_users = 0
max_records = 0
max_transitions = 16

[features]
state_machine = true
initial_required = true
roles = false
users = false
flags = false
vars = true
ints = false
enums = true
init = true
assume = true
actions = true
raw_trans = false
raw_forbid = true
raw_liveness = false
fairness = false
includes = false
stutter = false
default_fairness = "none"

[properties.invariant]
kind = "forbid"
params = [{ name = "cond", type = "expr" }]
expr = "not ({cond})"
"#;
        let guard = crate::solver::TempDirGuard::new().unwrap();
        let schema_path = guard.path().join("schema.toml");
        std::fs::write(&schema_path, schema_toml.as_bytes()).unwrap();
        let schema = xiryu_decl_ir::schema::load_declarative_schema_from_source(
            schema_path.to_str().unwrap(),
            None,
            None,
        )
        .unwrap();
        let dsl = "mode bmc\nsteps 1\nstates s0, s1\ninitial s0\ntransition go: s0 -> s1\ninvariant false\n";
        let mut decl = xiryu_decl_ir::parser::parse_declarative_spec(
            &schema,
            dsl,
            &xiryu_decl_ir::parser::ParseOptions {
                needs_steps: true,
                ..Default::default()
            },
        )
        .unwrap();
        let spec = crate::xry_parser::parse_xry_spec(&xiryu_decl_xry::emit_xry(&decl)).unwrap();
        // Give display labels distinct from encoded xry_values to verify value->label mapping.
        let VarValues::Strings(xry_vals) = decl.decls[0].xry_values.clone() else {
            panic!("expected enum xry_values");
        };
        assert_eq!(xry_vals.len(), 2);
        let var_name = decl.decls[0].xry_name.clone();
        decl.decls[0].values = VarValues::Strings(vec!["label_s0".into(), "label_s1".into()]);
        let sem = BSemantics::from_json(
            &crate::json::parse_json(&format!(
                r#"{{
            "mode":"bmc","horizon":1,
            "vars":[{{"name":"{var_name}","kind":"enum","values":["{}","{}"]}}],
            "eventuallies":[],"always_eventuallies":[],"justices":[],"compassions":[],
            "init":["cur","{var_name}","{}"],"assume":["const",true],"bad":["const",false],
            "transitions":[{{"name":"go","label":"go","rel":["and",[["cur","{var_name}","{}"],["next","{var_name}","{}"]]]}}]
        }}"#,
                xry_vals[1], xry_vals[0], xry_vals[0], xry_vals[0], xry_vals[1]
            ))
            .unwrap(),
        )
        .unwrap();
        let model = Model {
            eff_decls: decl.effective_decls(),
            spec,
            decl,
            sem,
            actions: BTreeMap::from([("go".to_owned(), 0usize)]),
            spec_sha256: String::new(),
            code_refs: Vec::new(),
            prop_ids: BTreeMap::new(),
            frontend_origins: Vec::new(),
        };
        assert_eq!(
            model.state_json(&vec![0]),
            Json::Object(vec![("state".into(), Json::Str("label_s1".into()))])
        );
        assert_eq!(
            model.state_json(&vec![1]),
            Json::Object(vec![("state".into(), Json::Str("label_s0".into()))])
        );
    }
}
