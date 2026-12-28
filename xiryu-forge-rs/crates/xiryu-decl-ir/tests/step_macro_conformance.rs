//! Persistent BoDD conformance tests for `[steps.<macro>]` validation, capture-avoiding
//! expansion, `#421`-compatible linkage metadata, and `domain check` observability (Issue #424).
//!
//! Every assertion cites an approved decision from `[Q1]`–`[Q12]` in `step_macro_spec.rs`.
//! Zero `todo!()` placeholders.

use std::collections::HashSet;

use xiryu_decl_ir::ast::{DeclErrorKind, PropertyParam};
use xiryu_decl_ir::step_macro_impl::DefaultStepMacroPlanner;
use xiryu_decl_ir::step_macro_spec::{
    StepMacroCallRequest, StepMacroDef, StepMacroDefValidationInput, StepMacroExampleSummary,
    StepMacroGateFailureKind, StepMacroLimits, StepMacroObservabilityInput, StepMacroPlanner,
    StepMacroProbeKind, StepMacroProbeResult, StepMacroRole, StepMacroStepBody,
    StepMacroStepTemplate, MAX_STEP_MACRO_EXPANDED_BYTES,
};

fn param(name: &str, kind: &str) -> PropertyParam {
    PropertyParam {
        name: name.to_string(),
        kind: kind.to_string(),
    }
}

fn leaf(suffix: &str, clauses: &str) -> StepMacroStepTemplate {
    StepMacroStepTemplate {
        suffix: suffix.to_string(),
        body: StepMacroStepBody::Leaf {
            clauses: clauses.to_string(),
        },
        role: StepMacroRole::User,
    }
}

fn leaf_with_role(suffix: &str, clauses: &str, role: StepMacroRole) -> StepMacroStepTemplate {
    StepMacroStepTemplate {
        suffix: suffix.to_string(),
        body: StepMacroStepBody::Leaf {
            clauses: clauses.to_string(),
        },
        role,
    }
}

fn call_step(suffix: &str, target: &str, args: &[&str]) -> StepMacroStepTemplate {
    StepMacroStepTemplate {
        suffix: suffix.to_string(),
        body: StepMacroStepBody::MacroCall {
            target: target.to_string(),
            args: args.iter().map(|s| (*s).to_string()).collect(),
        },
        role: StepMacroRole::User,
    }
}

fn def(
    name: &str,
    params: Vec<PropertyParam>,
    distinct_params: Vec<(&str, &str)>,
    steps: Vec<StepMacroStepTemplate>,
) -> StepMacroDef {
    StepMacroDef {
        name: name.to_string(),
        params,
        distinct_params: distinct_params
            .into_iter()
            .map(|(a, b)| (a.to_string(), b.to_string()))
            .collect(),
        steps,
    }
}

fn val_input(definitions: Vec<StepMacroDef>) -> StepMacroDefValidationInput {
    StepMacroDefValidationInput {
        definitions,
        forbidden_names: HashSet::new(),
        limits: StepMacroLimits::default(),
    }
}

fn call_req(
    sequence_name: &str,
    call_label: &str,
    macro_name: &str,
    args: &[&str],
) -> StepMacroCallRequest {
    StepMacroCallRequest {
        sequence_name: sequence_name.to_string(),
        call_label: call_label.to_string(),
        macro_name: macro_name.to_string(),
        args: args.iter().map(|s| (*s).to_string()).collect(),
        sequence_enabled: true,
        existing_step_labels: HashSet::new(),
        source_file: Some("migration.dsl".to_string()),
        source_line: Some(18),
        frontend_origin: None,
    }
}

fn fresh_alloc() -> impl FnMut() -> String {
    let mut counter = 0usize;
    move || {
        let name = format!("__bv_{counter}");
        counter += 1;
        name
    }
}

/// Oracle: `[Q2]`/`[Q3]` valid multi-step macro definitions (including `distinct_params`,
/// typed params matching `[effects.*]`/`[properties.*]`, and acyclic nested calls) pass validation.
#[test]
fn validate_accepts_valid_macro_definitions_and_nested_calls() {
    let planner = DefaultStepMacroPlanner;
    let d1 = def(
        "flip_pair",
        vec![param("src", "flag"), param("dst", "flag")],
        vec![("src", "dst")],
        vec![
            leaf("clear_src", "when {src} clear {src}"),
            leaf_with_role("set_dst", "when not {dst} set {dst}", StepMacroRole::Synthetic),
        ],
    );
    let d2 = def(
        "handoff",
        vec![param("a", "flag"), param("b", "flag")],
        vec![],
        vec![call_step("pair", "flip_pair", &["{a}", "{b}"])],
    );
    assert!(planner.validate_definitions(&val_input(vec![d1, d2])).is_ok());
}

/// Oracle: `[Q2]` invalid macro/param/suffix identifiers, `__` substrings, forbidden name
/// collisions, duplicate macro names, unknown param types, duplicate param names, unknown
/// `distinct_params`, empty `steps`, duplicate step suffixes, and empty leaf clauses all return
/// `DeclErrorKind::Schema`.
#[test]
fn validate_rejects_invalid_definition_shapes_as_schema_error() {
    let planner = DefaultStepMacroPlanner;

    // Invalid macro name & `__` substring
    for bad_name in ["", "1abc", "bad-name", "has__double"] {
        let d = def(bad_name, vec![], vec![], vec![leaf("s1", "set done")]);
        let err = planner
            .validate_definitions(&val_input(vec![d]))
            .expect_err("bad macro name must fail");
        assert_eq!(err.kind, DeclErrorKind::Schema, "name={bad_name:?}");
    }

    // Collides with forbidden_names
    let mut inp = val_input(vec![def("action", vec![], vec![], vec![leaf("s1", "set done")])]);
    inp.forbidden_names.insert("action".to_string());
    assert_eq!(
        planner.validate_definitions(&inp).expect_err("forbidden name").kind,
        DeclErrorKind::Schema
    );

    // Duplicate macro name
    let dup = vec![
        def("m", vec![], vec![], vec![leaf("s1", "set a")]),
        def("m", vec![], vec![], vec![leaf("s2", "set b")]),
    ];
    assert_eq!(
        planner.validate_definitions(&val_input(dup)).expect_err("dup macro").kind,
        DeclErrorKind::Schema
    );

    // Unknown param type
    let bad_type = def(
        "m",
        vec![param("x", "unknown_type")],
        vec![],
        vec![leaf("s1", "set {x}")],
    );
    assert_eq!(
        planner
            .validate_definitions(&val_input(vec![bad_type]))
            .expect_err("bad param type")
            .kind,
        DeclErrorKind::Schema
    );

    // Duplicate param name
    let dup_param = def(
        "m",
        vec![param("x", "flag"), param("x", "flag")],
        vec![],
        vec![leaf("s1", "set {x}")],
    );
    assert_eq!(
        planner
            .validate_definitions(&val_input(vec![dup_param]))
            .expect_err("dup param")
            .kind,
        DeclErrorKind::Schema
    );

    // distinct_params references unknown param
    let bad_dist = def(
        "m",
        vec![param("x", "flag")],
        vec![("x", "y")],
        vec![leaf("s1", "set {x}")],
    );
    assert_eq!(
        planner
            .validate_definitions(&val_input(vec![bad_dist]))
            .expect_err("unknown distinct param")
            .kind,
        DeclErrorKind::Schema
    );

    // Empty steps
    let empty_steps = def("m", vec![], vec![], vec![]);
    assert_eq!(
        planner
            .validate_definitions(&val_input(vec![empty_steps]))
            .expect_err("empty steps")
            .kind,
        DeclErrorKind::Schema
    );

    // Duplicate suffix / invalid suffix / `__` in suffix
    let dup_suf = def(
        "m",
        vec![],
        vec![],
        vec![leaf("s1", "set a"), leaf("s1", "set b")],
    );
    assert_eq!(
        planner
            .validate_definitions(&val_input(vec![dup_suf]))
            .expect_err("dup suffix")
            .kind,
        DeclErrorKind::Schema
    );
    for bad_suf in ["", "9s", "a-b", "a__b"] {
        let d = def("m", vec![], vec![], vec![leaf(bad_suf, "set a")]);
        assert_eq!(
            planner.validate_definitions(&val_input(vec![d])).expect_err("bad suffix").kind,
            DeclErrorKind::Schema,
            "suffix={bad_suf:?}"
        );
    }

    // Empty leaf clauses
    let empty_cl = def("m", vec![], vec![], vec![leaf("s1", "   ")]);
    assert_eq!(
        planner
            .validate_definitions(&val_input(vec![empty_cl]))
            .expect_err("empty clauses")
            .kind,
        DeclErrorKind::Schema
    );
}

/// Oracle: `[Q3]` undeclared `{placeholder}`, malformed braces, unmatched parens/brackets, and
/// unused declared parameters all return `DeclErrorKind::Schema`.
#[test]
fn validate_rejects_placeholder_and_template_hygiene_errors() {
    let planner = DefaultStepMacroPlanner;

    for (params, tmpl) in [
        (vec![param("a", "flag")], "when {missing} set {a}"),
        (vec![param("a", "flag")], "when {a set {a}"),
        (vec![param("a", "flag")], "when {{a}} set {a}"),
        (vec![param("a", "flag")], "when {} set {a}"),
        (vec![param("a", "flag")], "when ({a} set {a}"),
        (vec![param("a", "flag")], "when {a}[0 set {a}"),
        (vec![param("a", "flag"), param("unused", "flag")], "when {a} set {a}"),
    ] {
        let d = def("m", params, vec![], vec![leaf("s1", tmpl)]);
        let err = planner
            .validate_definitions(&val_input(vec![d]))
            .expect_err("bad template must fail");
        assert_eq!(err.kind, DeclErrorKind::Schema, "tmpl={tmpl:?}");
    }
}

/// Oracle: `[Q4]` unknown nested target, arity mismatch, self-recursion, and mutual recursion
/// return `DeclErrorKind::Schema`.
#[test]
fn validate_rejects_cycles_unknown_targets_and_arity_mismatch() {
    let planner = DefaultStepMacroPlanner;

    // Unknown nested target
    let unknown = def("m", vec![], vec![], vec![call_step("s1", "ghost", &[])]);
    assert_eq!(
        planner
            .validate_definitions(&val_input(vec![unknown]))
            .expect_err("unknown target")
            .kind,
        DeclErrorKind::Schema
    );

    // Nested arity mismatch
    let inner = def("inner", vec![param("x", "flag")], vec![], vec![leaf("s", "set {x}")]);
    let outer = def("outer", vec![], vec![], vec![call_step("c", "inner", &[])]);
    assert_eq!(
        planner
            .validate_definitions(&val_input(vec![inner, outer]))
            .expect_err("arity mismatch")
            .kind,
        DeclErrorKind::Schema
    );

    // Self cycle
    let self_cyc = def("a", vec![], vec![], vec![call_step("rec", "a", &[])]);
    let err = planner
        .validate_definitions(&val_input(vec![self_cyc]))
        .expect_err("self cycle");
    assert_eq!(err.kind, DeclErrorKind::Schema);

    // Mutual cycle: a -> b -> a
    let a = def("a", vec![], vec![], vec![call_step("to_b", "b", &[])]);
    let b = def("b", vec![], vec![], vec![call_step("to_a", "a", &[])]);
    let err = planner
        .validate_definitions(&val_input(vec![a, b]))
        .expect_err("mutual cycle");
    assert_eq!(err.kind, DeclErrorKind::Schema);
}

/// Oracle: `[Q8]` exceeding `max_step_macros`, `max_steps_per_macro`, or `max_step_macro_depth`
/// returns `DeclErrorKind::Limit`.
#[test]
fn validate_enforces_macro_limits() {
    let planner = DefaultStepMacroPlanner;

    // Too many macros
    let mut inp = val_input(vec![
        def("m1", vec![], vec![], vec![leaf("s", "set a")]),
        def("m2", vec![], vec![], vec![leaf("s", "set b")]),
    ]);
    inp.limits.max_step_macros = 1;
    assert_eq!(
        planner.validate_definitions(&inp).expect_err("max_step_macros").kind,
        DeclErrorKind::Limit
    );

    // Too many steps in one macro
    let mut inp = val_input(vec![def(
        "m1",
        vec![],
        vec![],
        vec![leaf("s1", "set a"), leaf("s2", "set b")],
    )]);
    inp.limits.max_steps_per_macro = 1;
    assert_eq!(
        planner
            .validate_definitions(&inp)
            .expect_err("max_steps_per_macro")
            .kind,
        DeclErrorKind::Limit
    );

    // Depth 2 > max_step_macro_depth 1
    let mut inp = val_input(vec![
        def("d0", vec![], vec![], vec![leaf("s", "set a")]),
        def("d1", vec![], vec![], vec![call_step("c", "d0", &[])]),
        def("d2", vec![], vec![], vec![call_step("c", "d1", &[])]),
    ]);
    inp.limits.max_step_macro_depth = 1;
    assert_eq!(
        planner
            .validate_definitions(&inp)
            .expect_err("max_step_macro_depth")
            .kind,
        DeclErrorKind::Limit
    );
}

/// Oracle: `[Q5]`/`[Q7]` expanding a multi-step macro (including nested call) produces
/// deterministic `<call_label>_<suffix>` / `<call_label>_<outer>_<inner>` step labels,
/// top-level `step_macro:<seq>:<call_label>` `group_id`, exact `#421` `role` strings,
/// populated `SequenceOriginMeta`, and deduplicated `used_macros` / `source_macros`.
#[test]
fn expand_emits_named_steps_with_meta_group_and_role_linkage() {
    let planner = DefaultStepMacroPlanner;
    let defs = vec![
        def(
            "mark_and_notify",
            vec![param("flag_v", "flag")],
            vec![],
            vec![
                leaf("mark", "when not {flag_v} set {flag_v}"),
                leaf_with_role("ack", "when {flag_v} set acked", StepMacroRole::Synthetic),
            ],
        ),
        def(
            "phase",
            vec![param("f", "flag")],
            vec![],
            vec![
                leaf("begin", "when not started set started"),
                call_step("inner", "mark_and_notify", &["{f}"]),
            ],
        ),
    ];
    let mut alloc = fresh_alloc();
    let exp = planner
        .expand_call(
            &defs,
            &call_req("migrate", "cutover", "phase", &["reads_new"]),
            &StepMacroLimits::default(),
            &mut alloc,
        )
        .expect("expansion must succeed");

    assert_eq!(exp.used_macros, vec!["phase", "mark_and_notify"]);
    assert_eq!(exp.steps.len(), 3);

    assert_eq!(exp.steps[0].label, "cutover_begin");
    assert_eq!(exp.steps[0].clauses, "when not started set started");
    assert_eq!(exp.steps[0].group_id, "step_macro:migrate:cutover");
    assert_eq!(exp.steps[0].role, StepMacroRole::User);
    assert_eq!(
        exp.steps[0].origin.group_id.as_deref(),
        Some("step_macro:migrate:cutover")
    );
    assert_eq!(exp.steps[0].origin.synthetic_role.as_deref(), Some("user"));
    assert_eq!(exp.steps[0].origin.source_file.as_deref(), Some("migration.dsl"));
    assert_eq!(exp.steps[0].origin.source_line, Some(18));
    assert_eq!(exp.steps[0].source_macros, vec!["phase"]);

    assert_eq!(exp.steps[1].label, "cutover_inner_mark");
    assert_eq!(exp.steps[1].clauses, "when not reads_new set reads_new");
    assert_eq!(exp.steps[1].group_id, "step_macro:migrate:cutover");
    assert_eq!(exp.steps[1].role, StepMacroRole::User);
    assert_eq!(exp.steps[1].source_macros, vec!["phase", "mark_and_notify"]);

    assert_eq!(exp.steps[2].label, "cutover_inner_ack");
    assert_eq!(exp.steps[2].clauses, "when reads_new set acked");
    assert_eq!(exp.steps[2].group_id, "step_macro:migrate:cutover");
    assert_eq!(exp.steps[2].role, StepMacroRole::Synthetic);
    assert_eq!(
        exp.steps[2].origin.synthetic_role.as_deref(),
        Some("synthetic")
    );

    // Enclosing MacroCall with StepMacroRole::Synthetic overrides nested User leaves to Synthetic.
    let mut syn_call = call_step("syn", "mark_and_notify", &["reads_new"]);
    syn_call.role = StepMacroRole::Synthetic;
    let syn_defs = vec![
        defs[0].clone(),
        def("syn_wrap", vec![], vec![], vec![syn_call]),
    ];
    let syn_exp = planner
        .expand_call(
            &syn_defs,
            &call_req("migrate", "wrap", "syn_wrap", &[]),
            &StepMacroLimits::default(),
            &mut fresh_alloc(),
        )
        .expect("synthetic override expansion");
    assert_eq!(syn_exp.steps.len(), 2);
    assert_eq!(syn_exp.steps[0].role, StepMacroRole::Synthetic);
    assert_eq!(
        syn_exp.steps[0].origin.synthetic_role.as_deref(),
        Some("synthetic")
    );
    assert_eq!(syn_exp.steps[1].role, StepMacroRole::Synthetic);
}

/// Oracle: `[Q5]` bound variables inside `forall`/`exists`/`count` are alpha-renamed BEFORE
/// single-pass placeholder substitution so caller identifiers cannot be captured, and distinct
/// steps receive fresh bound variable names.
#[test]
fn expand_alpha_renames_bound_vars_without_capturing_caller_arg() {
    let planner = DefaultStepMacroPlanner;
    let defs = vec![def(
        "check_all",
        vec![param("target", "pool"), param("cond", "expr")],
        vec![],
        vec![
            leaf("pre", "when forall(p in {target}: p.healthy and {cond}) set ok"),
            leaf("post", "when exists(p in {target}: p.ready and {cond}) set done"),
        ],
    )];
    let mut alloc = fresh_alloc();
    let exp = planner
        .expand_call(
            &defs,
            &call_req("seq", "run", "check_all", &["p", "p.active"]),
            &StepMacroLimits::default(),
            &mut alloc,
        )
        .expect("alpha-renamed expansion must succeed");

    assert_eq!(
        exp.steps[0].clauses,
        "when forall(__bv_0 in p: __bv_0.healthy and (p.active)) set ok"
    );
    assert_eq!(
        exp.steps[1].clauses,
        "when exists(__bv_1 in p: __bv_1.ready and (p.active)) set done"
    );

    // Single-pass substitution: a caller argument containing `{target}` must NOT be re-scanned.
    let defs_once = vec![def(
        "pass_two",
        vec![param("a", "expr"), param("b", "expr")],
        vec![],
        vec![leaf("s", "when ({a}) and ({b}) set ok")],
    )];
    let mut alloc2 = fresh_alloc();
    let exp2 = planner
        .expand_call(
            &defs_once,
            &call_req("seq", "run", "pass_two", &["{b}", "ready"]),
            &StepMacroLimits::default(),
            &mut alloc2,
        )
        .expect("single-pass substitution must not re-scan arg");
    assert_eq!(exp2.steps[0].clauses, "when (({b})) and ((ready)) set ok");
}

/// Oracle: `[Q5]` bound variables inside quantifiers within nested `MacroCall` argument
/// templates are alpha-renamed BEFORE placeholder substitution so caller identifiers cannot be
/// captured while substituted free variables remain untouched.
#[test]
fn expand_alpha_renames_quantifiers_in_nested_macro_call_args() {
    let planner = DefaultStepMacroPlanner;
    let defs = vec![
        def(
            "inner",
            vec![param("p", "expr")],
            vec![],
            vec![leaf("s", "when {p} set ok")],
        ),
        def(
            "outer",
            vec![param("cond", "expr")],
            vec![],
            vec![call_step(
                "in",
                "inner",
                &["forall(n in workers: n.ready and {cond})"],
            )],
        ),
    ];
    let mut alloc = fresh_alloc();
    let exp = planner
        .expand_call(
            &defs,
            &call_req("seq", "c", "outer", &["n"]),
            &StepMacroLimits::default(),
            &mut alloc,
        )
        .expect("nested macro call arg alpha-renaming expansion must succeed");

    assert_eq!(exp.steps.len(), 1);
    let clauses = &exp.steps[0].clauses;
    assert!(
        !clauses.contains("forall(n in"),
        "quantifier binder `n` was not alpha-renamed: {clauses:?}"
    );
    assert!(
        !clauses.contains("n.ready"),
        "quantifier body reference `n.ready` was not alpha-renamed: {clauses:?}"
    );
    assert!(
        clauses.contains("forall(__"),
        "expected fresh alpha-renamed binder in clauses: {clauses:?}"
    );

    let after_forall = clauses
        .split_once("forall(")
        .map(|(_, rest)| rest)
        .expect("clauses must contain `forall(`");
    let fresh_binder = after_forall
        .split_once(" in ")
        .map(|(b, _)| b)
        .expect("clauses must contain ` in ` after quantifier binder");
    assert!(
        fresh_binder.starts_with("__bv_"),
        "expected fresh binder from fresh_alloc(), got {fresh_binder:?} in {clauses:?}"
    );
    assert_eq!(
        clauses,
        &format!("when (forall({fresh_binder} in workers: {fresh_binder}.ready and (n))) set ok"),
        "expected fresh binder to rename only bound occurrences while preserving substituted free `n`"
    );
}

/// Oracle: `[Q5]` every `param.kind == "expr"` value substituted at top-level or nested
/// `MacroCall` is wrapped in `(...)` unless already enclosed by a single balanced outer `(...)`
/// pair spanning the full string.
#[test]
fn expand_preserves_expr_precedence_top_level_and_nested() {
    let planner = DefaultStepMacroPlanner;
    let leaf_defs = vec![def(
        "guard_not",
        vec![param("cond", "expr")],
        vec![],
        vec![leaf("s", "when not {cond} set bad")],
    )];

    for (arg, expected) in [
        ("a or b", "when not (a or b) set bad"),
        ("(a) or (b)", "when not ((a) or (b)) set bad"),
        ("(a or b)", "when not (a or b) set bad"),
    ] {
        let exp = planner
            .expand_call(
                &leaf_defs,
                &call_req("seq", "c", "guard_not", &[arg]),
                &StepMacroLimits::default(),
                &mut fresh_alloc(),
            )
            .expect("expr expansion must succeed");
        assert_eq!(exp.steps[0].clauses, expected, "arg={arg:?}");
    }

    // Nested: outer(a or b) -> inner(not {cond}) -> "when not (not (a or b)) set bad"
    let nested_not = vec![
        leaf_defs[0].clone(),
        def(
            "outer_not",
            vec![param("cond", "expr")],
            vec![],
            vec![call_step("in", "guard_not", &["not {cond}"])],
        ),
    ];
    let exp_nested_not = planner
        .expand_call(
            &nested_not,
            &call_req("seq", "c", "outer_not", &["a or b"]),
            &StepMacroLimits::default(),
            &mut fresh_alloc(),
        )
        .expect("nested not expr expansion must succeed");
    assert_eq!(
        exp_nested_not.steps[0].clauses,
        "when not (not (a or b)) set bad"
    );

    // Nested: outer(a or b) -> inner({cond} and c) -> "when not ((a or b) and c) set bad"
    let nested_and = vec![
        leaf_defs[0].clone(),
        def(
            "outer_and",
            vec![param("cond", "expr")],
            vec![],
            vec![call_step("in", "guard_not", &["{cond} and c"])],
        ),
    ];
    let exp_nested_and = planner
        .expand_call(
            &nested_and,
            &call_req("seq", "c", "outer_and", &["a or b"]),
            &StepMacroLimits::default(),
            &mut fresh_alloc(),
        )
        .expect("nested and expr expansion must succeed");
    assert_eq!(
        exp_nested_and.steps[0].clauses,
        "when not ((a or b) and c) set bad"
    );
}

/// Oracle: `[Q5b]` built-in fail-closed syntactic hygiene rejects empty args, control chars in
/// `expr`, clause injection (`"a set bad"`), and invalid shapes per `param.kind` with
/// `DeclErrorKind::Spec` (while allowing valid slot refs like `nodes[n1].healthy` and
/// `state:idle`); `expand_call_validated` invokes `validate_arg` at top-level and nested levels,
/// fails closed on validator `Err(Spec)`, and runs `distinct_params` on validator-resolved
/// values.
#[test]
fn expand_validates_typed_args_and_rejects_clause_injection() {
    let planner = DefaultStepMacroPlanner;

    // Ident-only param kinds reject empty args, whitespace/operators, and clause injection.
    for kind in [
        "state", "record", "role", "user", "map", "set", "struct", "queue", "bag",
    ] {
        let defs = vec![def(
            "m",
            vec![param("x", kind)],
            vec![],
            vec![leaf("s", "when {x} set ok")],
        )];
        for bad in ["", "   ", "a set bad", "a.b", "p[k]", "a+b", "1bad"] {
            let err = planner
                .expand_call(
                    &defs,
                    &call_req("seq", "c", "m", &[bad]),
                    &StepMacroLimits::default(),
                    &mut fresh_alloc(),
                )
                .expect_err("invalid ident arg must fail");
            assert_eq!(err.kind, DeclErrorKind::Spec, "kind={kind} bad={bad:?}");
        }
        assert!(planner
            .expand_call(
                &defs,
                &call_req("seq", "c", "m", &["valid_id"]),
                &StepMacroLimits::default(),
                &mut fresh_alloc(),
            )
            .is_ok());
    }

    // Slot-ref-capable kinds reject empty args, clause injection, unbalanced brackets, whitespace
    // or `__` outside `[...]`, while allowing valid idents and balanced slot refs.
    for kind in ["flag", "int", "enum", "pool"] {
        let defs = vec![def(
            "m",
            vec![param("x", kind)],
            vec![],
            vec![leaf("s", "when {x} set ok")],
        )];
        for bad in ["", "   ", "a set bad", "p[k", "p]k[", "a . b", "a__b", "1bad"] {
            let err = planner
                .expand_call(
                    &defs,
                    &call_req("seq", "c", "m", &[bad]),
                    &StepMacroLimits::default(),
                    &mut fresh_alloc(),
                )
                .expect_err("invalid slot/ident arg must fail");
            assert_eq!(err.kind, DeclErrorKind::Spec, "kind={kind} bad={bad:?}");
        }
        for good in ["ready", "a.b", "p[k]", "nodes[n1].healthy"] {
            assert!(
                planner
                    .expand_call(
                        &defs,
                        &call_req("seq", "c", "m", &[good]),
                        &StepMacroLimits::default(),
                        &mut fresh_alloc(),
                    )
                    .is_ok(),
                "kind={kind} good={good:?}"
            );
        }
    }

    // state_or_flag accepts state:<ident>, flag:<ident>, <ident>, and balanced slot refs, and
    // rejects empty args, clause injection, and malformed prefixes/brackets.
    let sof_defs = vec![def(
        "m",
        vec![param("x", "state_or_flag")],
        vec![],
        vec![leaf("s", "when {x} set ok")],
    )];
    for bad in [
        "",
        "   ",
        "a set bad",
        "state:",
        "flag:",
        "state:a b",
        "flag:1bad",
        "nodes[n1",
    ] {
        let err = planner
            .expand_call(
                &sof_defs,
                &call_req("seq", "c", "m", &[bad]),
                &StepMacroLimits::default(),
                &mut fresh_alloc(),
            )
            .expect_err("invalid state_or_flag arg must fail");
        assert_eq!(err.kind, DeclErrorKind::Spec, "bad={bad:?}");
    }
    for good in ["state:idle", "flag:ready", "idle", "nodes[n1].healthy"] {
        assert!(
            planner
                .expand_call(
                    &sof_defs,
                    &call_req("seq", "c", "m", &[good]),
                    &StepMacroLimits::default(),
                    &mut fresh_alloc(),
                )
                .is_ok(),
            "good={good:?}"
        );
    }

    // expr rejects empty args and ASCII control characters.
    let expr_defs = vec![def(
        "m",
        vec![param("e", "expr")],
        vec![],
        vec![leaf("s", "when {e} set ok")],
    )];
    for bad in ["", "   ", "a\nset bad", "a\rset bad", "a\0b"] {
        let err = planner
            .expand_call(
                &expr_defs,
                &call_req("seq", "c", "m", &[bad]),
                &StepMacroLimits::default(),
                &mut fresh_alloc(),
            )
            .expect_err("invalid expr arg must fail");
        assert_eq!(err.kind, DeclErrorKind::Spec, "bad={bad:?}");
    }

    // expand_call_validated invokes validate_arg at both top-level and nested levels (with
    // trimmed raw args) and propagates validator Err(Spec) immediately before emission.
    let nested_defs = vec![
        def(
            "inner",
            vec![param("target", "expr")],
            vec![],
            vec![leaf("s", "when {target} set ok")],
        ),
        def(
            "outer",
            vec![param("t", "state_or_flag")],
            vec![],
            vec![call_step("in", "inner", &["{t}"])],
        ),
    ];
    let mut calls: Vec<(String, String, String, String)> = Vec::new();
    let exp = planner
        .expand_call_validated(
            &nested_defs,
            &call_req("seq", "c", "outer", &["  state:idle  "]),
            &StepMacroLimits::default(),
            &mut fresh_alloc(),
            &mut |macro_name, p, raw| {
                calls.push((
                    macro_name.to_string(),
                    p.name.clone(),
                    p.kind.clone(),
                    raw.to_string(),
                ));
                if raw == "state:idle" {
                    Ok("(state == idle)".to_string())
                } else {
                    Ok(raw.to_string())
                }
            },
        )
        .expect("validated nested expansion must succeed");
    assert_eq!(
        calls,
        vec![
            (
                "outer".to_string(),
                "t".to_string(),
                "state_or_flag".to_string(),
                "state:idle".to_string(),
            ),
            (
                "inner".to_string(),
                "target".to_string(),
                "expr".to_string(),
                "(state == idle)".to_string(),
            ),
        ]
    );
    assert_eq!(exp.steps[0].clauses, "when (state == idle) set ok");

    // Validator Err(Spec) stops before alpha-renaming / emission.
    let quant_defs = vec![def(
        "quant_outer",
        vec![param("target", "expr")],
        vec![],
        vec![leaf("s", "when forall(p in nodes: p.healthy and {target}) set ok")],
    )];
    let mut alloc_called = false;
    let err = planner
        .expand_call_validated(
            &quant_defs,
            &call_req("seq", "c", "quant_outer", &["p.bad"]),
            &StepMacroLimits::default(),
            &mut || {
                alloc_called = true;
                "__bv_0".to_string()
            },
            &mut |_macro_name, _p, raw| {
                Err(xiryu_decl_ir::ast::DeclError::spec(format!(
                    "unknown arg {raw}"
                )))
            },
        )
        .expect_err("validator error must propagate");
    assert_eq!(err.kind, DeclErrorKind::Spec);
    assert!(!alloc_called);

    // distinct_params runs on validator-resolved values (e.g. state:idle and idle both
    // resolving to `(state == idle)` are caught as identical).
    let dist_sof = vec![def(
        "same_target",
        vec![
            param("a", "state_or_flag"),
            param("b", "state_or_flag"),
        ],
        vec![("a", "b")],
        vec![leaf("s", "when {a} and {b} set ok")],
    )];
    let err = planner
        .expand_call_validated(
            &dist_sof,
            &call_req("seq", "c", "same_target", &["state:idle", "idle"]),
            &StepMacroLimits::default(),
            &mut fresh_alloc(),
            &mut |_macro_name, _p, raw| match raw {
                "state:idle" | "idle" => Ok("(state == idle)".to_string()),
                other => Ok(other.to_string()),
            },
        )
        .expect_err("resolved distinct_params collision must fail");
    assert_eq!(err.kind, DeclErrorKind::Spec);

    // distinct_params also catches `(a or b)` vs `a or b` after expr wrapping.
    let dist_expr = vec![def(
        "same_expr",
        vec![param("a", "expr"), param("b", "expr")],
        vec![("a", "b")],
        vec![leaf("s", "when {a} and {b} set ok")],
    )];
    let err = planner
        .expand_call_validated(
            &dist_expr,
            &call_req("seq", "c", "same_expr", &["(a or b)", "a or b"]),
            &StepMacroLimits::default(),
            &mut fresh_alloc(),
            &mut |_macro_name, _p, raw| Ok(raw.to_string()),
        )
        .expect_err("wrapped distinct expr collision must fail");
    assert_eq!(err.kind, DeclErrorKind::Spec);
}

/// Oracle: `[Q5b]`/`[Q6]` nested `MacroCall` arguments targeting a `state_or_flag` parameter
/// preserve the outer `state_or_flag` placeholder's validated typed source representation
/// (`trimmed`, e.g. `"state:ready"`, `"ready"`, `"flag:f"`) across arbitrary nesting depth, while
/// leaf `clauses`, `distinct_params` checks, and nested arguments targeting non-`state_or_flag`
/// parameters (such as `expr` or `flag`) continue to substitute the validator-rendered value.
#[test]
fn expand_preserves_state_or_flag_across_nested_calls() {
    let planner = DefaultStepMacroPlanner;

    let resolve_sof = |raw: &str| -> String {
        match raw {
            "state:ready" | "ready" => "(state == ready)".to_string(),
            "flag:f" => "f".to_string(),
            other => other.to_string(),
        }
    };

    // 1a. 2-level forwarding: outer -> inner (state_or_flag -> state_or_flag)
    let defs_2lvl = vec![
        def(
            "inner",
            vec![param("x", "state_or_flag")],
            vec![],
            vec![leaf("s", "when {x} set ok")],
        ),
        def(
            "outer",
            vec![param("c", "state_or_flag")],
            vec![],
            vec![call_step("in", "inner", &["{c}"])],
        ),
    ];
    for (raw_in, expected_forwarded, expected_leaf) in [
        ("state:ready", "state:ready", "when (state == ready) set ok"),
        ("  state:ready  ", "state:ready", "when (state == ready) set ok"),
        ("ready", "ready", "when (state == ready) set ok"),
        ("flag:f", "flag:f", "when f set ok"),
    ] {
        let mut calls: Vec<(String, String, String, String)> = Vec::new();
        let exp = planner
            .expand_call_validated(
                &defs_2lvl,
                &call_req("seq", "c", "outer", &[raw_in]),
                &StepMacroLimits::default(),
                &mut fresh_alloc(),
                &mut |macro_name, p, raw| {
                    calls.push((
                        macro_name.to_string(),
                        p.name.clone(),
                        p.kind.clone(),
                        raw.to_string(),
                    ));
                    Ok(resolve_sof(raw))
                },
            )
            .unwrap_or_else(|e| panic!("2-level forwarding failed for {raw_in:?}: {e:?}"));
        assert_eq!(
            calls,
            vec![
                (
                    "outer".to_string(),
                    "c".to_string(),
                    "state_or_flag".to_string(),
                    expected_forwarded.to_string(),
                ),
                (
                    "inner".to_string(),
                    "x".to_string(),
                    "state_or_flag".to_string(),
                    expected_forwarded.to_string(),
                ),
            ],
            "raw_in={raw_in:?}"
        );
        assert_ne!(calls[1].3, "(state == ready)");
        assert_eq!(exp.steps[0].clauses, expected_leaf, "raw_in={raw_in:?}");
    }

    // 1b. 3-level forwarding: l1 -> l2 -> l3 (state_or_flag -> state_or_flag -> state_or_flag)
    let defs_3lvl = vec![
        def(
            "l3",
            vec![param("z", "state_or_flag")],
            vec![],
            vec![leaf("s", "when {z} set ok")],
        ),
        def(
            "l2",
            vec![param("y", "state_or_flag")],
            vec![],
            vec![call_step("to_l3", "l3", &["{y}"])],
        ),
        def(
            "l1",
            vec![param("x", "state_or_flag")],
            vec![],
            vec![call_step("to_l2", "l2", &["{x}"])],
        ),
    ];
    for (raw_in, expected_leaf) in [
        ("state:ready", "when (state == ready) set ok"),
        ("ready", "when (state == ready) set ok"),
        ("flag:f", "when f set ok"),
    ] {
        let mut calls: Vec<(String, String, String, String)> = Vec::new();
        let exp = planner
            .expand_call_validated(
                &defs_3lvl,
                &call_req("seq", "c", "l1", &[raw_in]),
                &StepMacroLimits::default(),
                &mut fresh_alloc(),
                &mut |macro_name, p, raw| {
                    calls.push((
                        macro_name.to_string(),
                        p.name.clone(),
                        p.kind.clone(),
                        raw.to_string(),
                    ));
                    Ok(resolve_sof(raw))
                },
            )
            .unwrap_or_else(|e| panic!("3-level forwarding failed for {raw_in:?}: {e:?}"));
        assert_eq!(
            calls,
            vec![
                (
                    "l1".to_string(),
                    "x".to_string(),
                    "state_or_flag".to_string(),
                    raw_in.to_string(),
                ),
                (
                    "l2".to_string(),
                    "y".to_string(),
                    "state_or_flag".to_string(),
                    raw_in.to_string(),
                ),
                (
                    "l3".to_string(),
                    "z".to_string(),
                    "state_or_flag".to_string(),
                    raw_in.to_string(),
                ),
            ],
            "raw_in={raw_in:?}"
        );
        assert_eq!(exp.steps[0].clauses, expected_leaf, "raw_in={raw_in:?}");
    }

    // 2. state_or_flag -> expr forwarding (call = "inner(not {c})") uses rendered value.
    let defs_to_expr = vec![
        def(
            "inner",
            vec![param("cond", "expr")],
            vec![],
            vec![leaf("s", "when {cond} set ok")],
        ),
        def(
            "outer",
            vec![param("c", "state_or_flag")],
            vec![],
            vec![call_step("in", "inner", &["not {c}"])],
        ),
    ];
    let mut expr_calls: Vec<(String, String, String, String)> = Vec::new();
    let exp_expr = planner
        .expand_call_validated(
            &defs_to_expr,
            &call_req("seq", "c", "outer", &["state:ready"]),
            &StepMacroLimits::default(),
            &mut fresh_alloc(),
            &mut |macro_name, p, raw| {
                expr_calls.push((
                    macro_name.to_string(),
                    p.name.clone(),
                    p.kind.clone(),
                    raw.to_string(),
                ));
                Ok(resolve_sof(raw))
            },
        )
        .expect("state_or_flag -> expr forwarding must succeed");
    assert_eq!(
        expr_calls,
        vec![
            (
                "outer".to_string(),
                "c".to_string(),
                "state_or_flag".to_string(),
                "state:ready".to_string(),
            ),
            (
                "inner".to_string(),
                "cond".to_string(),
                "expr".to_string(),
                "not (state == ready)".to_string(),
            ),
        ]
    );
    assert_eq!(exp_expr.steps[0].clauses, "when (not (state == ready)) set ok");

    // 3. state_or_flag -> flag forwarding uses rendered value: "flag:f" resolves to "f" (valid
    // flag), while "state:ready" resolves to "(state == ready)" and fails flag syntax validation.
    let defs_to_flag = vec![
        def(
            "inner",
            vec![param("fl", "flag")],
            vec![],
            vec![leaf("s", "when {fl} set ok")],
        ),
        def(
            "outer",
            vec![param("c", "state_or_flag")],
            vec![],
            vec![call_step("in", "inner", &["{c}"])],
        ),
    ];
    let mut flag_ok_calls: Vec<(String, String, String, String)> = Vec::new();
    let exp_flag = planner
        .expand_call_validated(
            &defs_to_flag,
            &call_req("seq", "c", "outer", &["flag:f"]),
            &StepMacroLimits::default(),
            &mut fresh_alloc(),
            &mut |macro_name, p, raw| {
                flag_ok_calls.push((
                    macro_name.to_string(),
                    p.name.clone(),
                    p.kind.clone(),
                    raw.to_string(),
                ));
                Ok(resolve_sof(raw))
            },
        )
        .expect("flag:f forwarded to flag param must succeed");
    assert_eq!(
        flag_ok_calls,
        vec![
            (
                "outer".to_string(),
                "c".to_string(),
                "state_or_flag".to_string(),
                "flag:f".to_string(),
            ),
            (
                "inner".to_string(),
                "fl".to_string(),
                "flag".to_string(),
                "f".to_string(),
            ),
        ]
    );
    assert_eq!(exp_flag.steps[0].clauses, "when f set ok");

    let mut flag_err_calls: Vec<(String, String, String, String)> = Vec::new();
    let err_flag = planner
        .expand_call_validated(
            &defs_to_flag,
            &call_req("seq", "c", "outer", &["state:ready"]),
            &StepMacroLimits::default(),
            &mut fresh_alloc(),
            &mut |macro_name, p, raw| {
                flag_err_calls.push((
                    macro_name.to_string(),
                    p.name.clone(),
                    p.kind.clone(),
                    raw.to_string(),
                ));
                Ok(resolve_sof(raw))
            },
        )
        .expect_err("state:ready forwarded to flag param must fail");
    assert_eq!(err_flag.kind, DeclErrorKind::Spec);
    assert_eq!(
        flag_err_calls,
        vec![(
            "outer".to_string(),
            "c".to_string(),
            "state_or_flag".to_string(),
            "state:ready".to_string(),
        )]
    );

    // 4. Nested distinct_params on state_or_flag: outer(a, b) forwards inner({a}, {b}) with
    // typed source representations, and inner's distinct_params rejects ("state:ready", "ready")
    // after resolving both to "(state == ready)".
    let defs_nested_distinct = vec![
        def(
            "inner",
            vec![param("x", "state_or_flag"), param("y", "state_or_flag")],
            vec![("x", "y")],
            vec![leaf("s", "when {x} and {y} set ok")],
        ),
        def(
            "outer",
            vec![param("a", "state_or_flag"), param("b", "state_or_flag")],
            vec![],
            vec![call_step("in", "inner", &["{a}", "{b}"])],
        ),
    ];
    let mut dist_calls: Vec<(String, String, String, String)> = Vec::new();
    let err_dist = planner
        .expand_call_validated(
            &defs_nested_distinct,
            &call_req("seq", "c", "outer", &["state:ready", "ready"]),
            &StepMacroLimits::default(),
            &mut fresh_alloc(),
            &mut |macro_name, p, raw| {
                dist_calls.push((
                    macro_name.to_string(),
                    p.name.clone(),
                    p.kind.clone(),
                    raw.to_string(),
                ));
                Ok(resolve_sof(raw))
            },
        )
        .expect_err("nested distinct_params must reject equivalent state_or_flag args");
    assert_eq!(err_dist.kind, DeclErrorKind::Spec);
    assert_eq!(
        dist_calls,
        vec![
            (
                "outer".to_string(),
                "a".to_string(),
                "state_or_flag".to_string(),
                "state:ready".to_string(),
            ),
            (
                "outer".to_string(),
                "b".to_string(),
                "state_or_flag".to_string(),
                "ready".to_string(),
            ),
            (
                "inner".to_string(),
                "x".to_string(),
                "state_or_flag".to_string(),
                "state:ready".to_string(),
            ),
            (
                "inner".to_string(),
                "y".to_string(),
                "state_or_flag".to_string(),
                "ready".to_string(),
            ),
        ]
    );

    // Distinct state_or_flag values still expand cleanly.
    let exp_dist_ok = planner
        .expand_call_validated(
            &defs_nested_distinct,
            &call_req("seq", "c", "outer", &["state:ready", "flag:f"]),
            &StepMacroLimits::default(),
            &mut fresh_alloc(),
            &mut |_macro_name, _p, raw| Ok(resolve_sof(raw)),
        )
        .expect("distinct state_or_flag args must succeed");
    assert_eq!(
        exp_dist_ok.steps[0].clauses,
        "when (state == ready) and f set ok"
    );
}

/// Oracle: `[Q5c]` `plan_call_labels` matches `expand_call` `(label, source_macros)` in exact
/// order and enforces gate, `call_label`, unknown macro, arity, collision, cycle, depth, and
/// step count limits WITHOUT validating, checking `distinct_params`, or substituting arg values.
#[test]
fn plan_call_labels_matches_expand_call_labels_and_limits() {
    let planner = DefaultStepMacroPlanner;
    let defs = vec![
        def(
            "mark_and_notify",
            vec![param("flag_v", "flag")],
            vec![],
            vec![
                leaf("mark", "when not {flag_v} set {flag_v}"),
                leaf_with_role("ack", "when {flag_v} set acked", StepMacroRole::Synthetic),
            ],
        ),
        def(
            "phase",
            vec![param("f", "flag")],
            vec![],
            vec![
                leaf("begin", "when not started set started"),
                call_step("inner", "mark_and_notify", &["{f}"]),
            ],
        ),
    ];

    let exp = planner
        .expand_call(
            &defs,
            &call_req("migrate", "cutover", "phase", &["reads_new"]),
            &StepMacroLimits::default(),
            &mut fresh_alloc(),
        )
        .expect("expand_call must succeed");
    let expected_labels: Vec<(String, Vec<String>)> = exp
        .steps
        .iter()
        .map(|s| (s.label.clone(), s.source_macros.clone()))
        .collect();

    // Must match even with raw unvalidated / injection-like / empty arg strings.
    let planned = planner
        .plan_call_labels(
            &defs,
            &call_req("migrate", "cutover", "phase", &["a set bad"]),
            &StepMacroLimits::default(),
        )
        .expect("plan_call_labels must ignore arg contents");
    assert_eq!(planned, expected_labels);

    // distinct_params is NOT evaluated during label pre-planning.
    let dist_defs = vec![def(
        "pair",
        vec![param("a", "state"), param("b", "state")],
        vec![("a", "b")],
        vec![leaf("s", "when {a} and {b} set ok")],
    )];
    let planned_dist = planner
        .plan_call_labels(
            &dist_defs,
            &call_req("migrate", "p", "pair", &["", ""]),
            &StepMacroLimits::default(),
        )
        .expect("plan_call_labels must skip arg validation and distinct_params");
    assert_eq!(planned_dist, vec![("p_s".to_string(), vec!["pair".to_string()])]);

    // Feature gate disabled
    let mut req = call_req("s", "c", "phase", &["x"]);
    req.sequence_enabled = false;
    assert_eq!(
        planner
            .plan_call_labels(&defs, &req, &StepMacroLimits::default())
            .expect_err("sequence disabled")
            .kind,
        DeclErrorKind::Spec
    );

    // Invalid call_label
    for bad_label in ["", "1bad", "a-b", "a__b"] {
        let req = call_req("s", bad_label, "phase", &["x"]);
        assert_eq!(
            planner
                .plan_call_labels(&defs, &req, &StepMacroLimits::default())
                .expect_err("bad call_label")
                .kind,
            DeclErrorKind::Spec
        );
    }

    // Unknown macro
    assert_eq!(
        planner
            .plan_call_labels(
                &defs,
                &call_req("s", "c", "nope", &["x"]),
                &StepMacroLimits::default(),
            )
            .expect_err("unknown macro")
            .kind,
        DeclErrorKind::Spec
    );

    // Arity mismatch
    assert_eq!(
        planner
            .plan_call_labels(
                &defs,
                &call_req("s", "c", "phase", &["x", "y"]),
                &StepMacroLimits::default(),
            )
            .expect_err("arity mismatch")
            .kind,
        DeclErrorKind::Spec
    );

    // Label collision with existing step
    let mut req = call_req("s", "c", "phase", &["x"]);
    req.existing_step_labels.insert("c_begin".to_string());
    assert_eq!(
        planner
            .plan_call_labels(&defs, &req, &StepMacroLimits::default())
            .expect_err("label collision")
            .kind,
        DeclErrorKind::Spec
    );

    // Internal sibling collision
    let collide_defs = vec![
        def("inner", vec![], vec![], vec![leaf("b", "set x")]),
        def(
            "outer",
            vec![],
            vec![],
            vec![leaf("a_b", "set y"), call_step("a", "inner", &[])],
        ),
    ];
    assert_eq!(
        planner
            .plan_call_labels(
                &collide_defs,
                &call_req("s", "c", "outer", &[]),
                &StepMacroLimits::default(),
            )
            .expect_err("internal label collision")
            .kind,
        DeclErrorKind::Spec
    );

    // Defensive cycle check
    let cyc_defs = vec![def("cyc", vec![], vec![], vec![call_step("r", "cyc", &[])])];
    assert_eq!(
        planner
            .plan_call_labels(
                &cyc_defs,
                &call_req("s", "c", "cyc", &[]),
                &StepMacroLimits::default(),
            )
            .expect_err("cycle")
            .kind,
        DeclErrorKind::Schema
    );

    // Depth limit
    let depth_defs = vec![
        def("d0", vec![], vec![], vec![leaf("s", "set a")]),
        def("d1", vec![], vec![], vec![call_step("c", "d0", &[])]),
        def("d2", vec![], vec![], vec![call_step("c", "d1", &[])]),
    ];
    let mut lim = StepMacroLimits::default();
    lim.max_step_macro_depth = 1;
    assert_eq!(
        planner
            .plan_call_labels(&depth_defs, &call_req("s", "c", "d2", &[]), &lim)
            .expect_err("depth limit")
            .kind,
        DeclErrorKind::Limit
    );

    // Expanded step limit
    let mut req = call_req("s", "c", "phase", &["x"]);
    req.existing_step_labels.insert("prev".to_string());
    let mut lim = StepMacroLimits::default();
    lim.max_expanded_steps_per_sequence = 3; // 1 existing + 3 expanded = 4 > 3
    assert_eq!(
        planner
            .plan_call_labels(&defs, &req, &lim)
            .expect_err("expanded step limit")
            .kind,
        DeclErrorKind::Limit
    );
}

/// Oracle: `[Q6]` `distinct_params` canonicalizes whitespace, balanced outer parentheses, and
/// integer leading zeros (matching `expr.rs::validate_macro_args`), rejecting equivalent args
/// with `DeclErrorKind::Spec` while accepting distinct args.
#[test]
fn expand_enforces_whitespace_canonicalized_distinct_params() {
    let planner = DefaultStepMacroPlanner;
    let defs = vec![def(
        "guard_pair",
        vec![param("lhs", "expr"), param("rhs", "expr")],
        vec![("lhs", "rhs")],
        vec![leaf("check", "when ({lhs}) and ({rhs}) set ok")],
    )];

    for (a, b) in [
        ("x + 1", "x+1"),
        ("(x  +  01)", "x + 1"),
        ("((a and b))", "a   and   b"),
    ] {
        let mut alloc = fresh_alloc();
        let err = planner
            .expand_call(
                &defs,
                &call_req("s", "c", "guard_pair", &[a, b]),
                &StepMacroLimits::default(),
                &mut alloc,
            )
            .expect_err("equivalent distinct_params must fail");
        assert_eq!(err.kind, DeclErrorKind::Spec, "a={a:?}, b={b:?}");
    }

    let mut alloc = fresh_alloc();
    assert!(planner
        .expand_call(
            &defs,
            &call_req("s", "c", "guard_pair", &["x + 1", "x + 2"]),
            &StepMacroLimits::default(),
            &mut alloc,
        )
        .is_ok());

    // Nested macro distinct_params enforced after substituting parent args.
    let nested_defs = vec![
        def(
            "inner_distinct",
            vec![param("a", "expr"), param("b", "expr")],
            vec![("a", "b")],
            vec![leaf("ok", "when ({a}) and ({b}) set ok")],
        ),
        def(
            "outer_wrap",
            vec![param("x", "expr"), param("y", "expr")],
            vec![],
            vec![call_step("in", "inner_distinct", &["{x}", "{y}"])],
        ),
    ];
    let err = planner
        .expand_call(
            &nested_defs,
            &call_req("s", "c", "outer_wrap", &["flag_a", "( flag_a )"]),
            &StepMacroLimits::default(),
            &mut fresh_alloc(),
        )
        .expect_err("nested distinct_params must fail");
    assert_eq!(err.kind, DeclErrorKind::Spec);
}

/// Oracle: `[Q1]`/`[Q5]`/`[Q8]`/`[Q9]` expansion fails closed when `sequence_enabled == false`,
/// on invalid `call_label`, unknown macro, arity mismatch, step label collision, or expanded
/// sequence step limit overflow.
#[test]
fn expand_fails_closed_on_gate_collisions_and_limits() {
    let planner = DefaultStepMacroPlanner;
    let defs = vec![def(
        "two_step",
        vec![param("f", "flag")],
        vec![],
        vec![
            leaf("a", "when not {f} set {f}"),
            leaf("b", "when {f} set done"),
        ],
    )];

    // Feature gate disabled
    let mut req = call_req("s", "c", "two_step", &["x"]);
    req.sequence_enabled = false;
    assert_eq!(
        planner
            .expand_call(&defs, &req, &StepMacroLimits::default(), &mut fresh_alloc())
            .expect_err("sequence disabled")
            .kind,
        DeclErrorKind::Spec
    );

    // Invalid call_label
    for bad_label in ["", "1bad", "a-b", "a__b"] {
        let req = call_req("s", bad_label, "two_step", &["x"]);
        assert_eq!(
            planner
                .expand_call(&defs, &req, &StepMacroLimits::default(), &mut fresh_alloc())
                .expect_err("bad call_label")
                .kind,
            DeclErrorKind::Spec
        );
    }

    // Unknown macro
    let req = call_req("s", "c", "nope", &["x"]);
    assert_eq!(
        planner
            .expand_call(&defs, &req, &StepMacroLimits::default(), &mut fresh_alloc())
            .expect_err("unknown macro")
            .kind,
        DeclErrorKind::Spec
    );

    // Arity mismatch
    let req = call_req("s", "c", "two_step", &["x", "y"]);
    assert_eq!(
        planner
            .expand_call(&defs, &req, &StepMacroLimits::default(), &mut fresh_alloc())
            .expect_err("arity mismatch")
            .kind,
        DeclErrorKind::Spec
    );

    // Step label collision with existing step
    let mut req = call_req("s", "c", "two_step", &["x"]);
    req.existing_step_labels.insert("c_a".to_string());
    assert_eq!(
        planner
            .expand_call(&defs, &req, &StepMacroLimits::default(), &mut fresh_alloc())
            .expect_err("label collision")
            .kind,
        DeclErrorKind::Spec
    );

    // Expanded step limit overflow
    let mut req = call_req("s", "c", "two_step", &["x"]);
    req.existing_step_labels.insert("prev".to_string());
    let mut lim = StepMacroLimits::default();
    lim.max_expanded_steps_per_sequence = 2; // 1 existing + 2 expanded = 3 > 2
    assert_eq!(
        planner
            .expand_call(&defs, &req, &lim, &mut fresh_alloc())
            .expect_err("expanded step limit")
            .kind,
        DeclErrorKind::Limit
    );

    // Internal expanded label collision across sibling steps: `c_a_b` vs `c_a` + `_b`
    let collide_defs = vec![
        def("inner", vec![], vec![], vec![leaf("b", "set x")]),
        def(
            "outer",
            vec![],
            vec![],
            vec![leaf("a_b", "set y"), call_step("a", "inner", &[])],
        ),
    ];
    assert_eq!(
        planner
            .expand_call(
                &collide_defs,
                &call_req("s", "c", "outer", &[]),
                &StepMacroLimits::default(),
                &mut fresh_alloc(),
            )
            .expect_err("internal expanded label collision")
            .kind,
        DeclErrorKind::Spec
    );

    // Defensive cycle check if unvalidated cyclic defs are passed directly to expand_call
    let cyc_defs = vec![def("cyc", vec![], vec![], vec![call_step("r", "cyc", &[])])];
    assert_eq!(
        planner
            .expand_call(
                &cyc_defs,
                &call_req("s", "c", "cyc", &[]),
                &StepMacroLimits::default(),
                &mut fresh_alloc(),
            )
            .expect_err("defensive cycle check")
            .kind,
        DeclErrorKind::Schema
    );

    // Dynamic depth limit on expand_call
    let depth_defs = vec![
        def("d0", vec![], vec![], vec![leaf("s", "set a")]),
        def("d1", vec![], vec![], vec![call_step("c", "d0", &[])]),
        def("d2", vec![], vec![], vec![call_step("c", "d1", &[])]),
    ];
    let mut lim = StepMacroLimits::default();
    lim.max_step_macro_depth = 1;
    assert_eq!(
        planner
            .expand_call(
                &depth_defs,
                &call_req("s", "c", "d2", &[]),
                &lim,
                &mut fresh_alloc(),
            )
            .expect_err("dynamic depth limit")
            .kind,
        DeclErrorKind::Limit
    );
}

/// Oracle: `[Q8]` every single `substitute_placeholders` output (for both leaf `clauses` and
/// nested `MacroCall` `args`) and the cumulative bytes of emitted leaf `clauses` in one
/// expansion must stay `<= MAX_STEP_MACRO_EXPANDED_BYTES` (1 MiB), checked via `checked_add`
/// before appending each slice so exponential substitution bombs fail immediately with
/// `DeclErrorKind::Limit` without allocating oversized strings.
#[test]
fn expand_rejects_exponential_substitution_bomb_with_limit() {
    assert_eq!(MAX_STEP_MACRO_EXPANDED_BYTES, 1024 * 1024);

    let planner = DefaultStepMacroPlanner;
    let repeat_100 = vec!["{x}"; 100].join(" and ");
    let bomb_defs = vec![
        def(
            "l3",
            vec![param("x", "expr")],
            vec![],
            vec![leaf("s", "when {x} set ok")],
        ),
        def(
            "l2",
            vec![param("x", "expr")],
            vec![],
            vec![call_step("c", "l3", &[&repeat_100])],
        ),
        def(
            "l1",
            vec![param("x", "expr")],
            vec![],
            vec![call_step("c", "l2", &[&repeat_100])],
        ),
        def(
            "l0",
            vec![param("x", "expr")],
            vec![],
            vec![call_step("c", "l1", &[&repeat_100])],
        ),
    ];

    // All 4 macros satisfy every default definition limit (count 4 <= 32, steps 1 <= 16, depth 3 <= 4).
    planner
        .validate_definitions(&val_input(bomb_defs.clone()))
        .expect("4-level chain must satisfy default definition limits");

    // 4-level chain repeating `{x}` 100x per nested call (100^3 = 1M copies of "ready",
    // > 12 MiB in 1 leaf step) must be rejected cleanly with DeclErrorKind::Limit once the
    // 1 MiB byte budget is exceeded.
    let err = planner
        .expand_call(
            &bomb_defs,
            &call_req("seq", "bomb", "l0", &["ready"]),
            &StepMacroLimits::default(),
            &mut fresh_alloc(),
        )
        .expect_err("exponential substitution bomb must fail with Limit");
    assert_eq!(err.kind, DeclErrorKind::Limit);

    // Normal small macro well under 1 MiB continues to succeed.
    let small = planner
        .expand_call(
            &bomb_defs,
            &call_req("seq", "ok", "l3", &["ready"]),
            &StepMacroLimits::default(),
            &mut fresh_alloc(),
        )
        .expect("small macro well under byte budget must succeed");
    assert_eq!(small.steps.len(), 1);
    assert_eq!(small.steps[0].clauses, "when (ready) set ok");
    assert!(small.steps[0].clauses.len() <= MAX_STEP_MACRO_EXPANDED_BYTES);
}

/// Oracle: `[Q8]` cumulative bytes of emitted leaf `clauses` across a single expansion must
/// stay `<= MAX_STEP_MACRO_EXPANDED_BYTES` (1 MiB) independently of the per-substitution
/// single-output limit: multiple leaves that each fit comfortably under 1 MiB fail with
/// `DeclErrorKind::Limit` when their sum exceeds 1 MiB, exact equality succeeds, and +1 byte
/// fails with `DeclErrorKind::Limit`.
#[test]
fn expand_enforces_cumulative_leaf_byte_budget_independently_of_single_output_limit() {
    assert_eq!(MAX_STEP_MACRO_EXPANDED_BYTES, 1024 * 1024);

    let planner = DefaultStepMacroPlanner;
    let limits = StepMacroLimits::default();
    let overhead = "set ()".len(); // "set {x}" with unparenthesized expr arg wraps arg in `(...)`

    // 1. Multi-leaf cumulative overflow: 3 leaves (~400 KiB each, ~1.2 MiB combined).
    let triple_defs = vec![def(
        "triple",
        vec![param("a", "expr"), param("b", "expr"), param("c", "expr")],
        vec![],
        vec![
            leaf("s1", "set {a}"),
            leaf("s2", "set {b}"),
            leaf("s3", "set {c}"),
        ],
    )];
    planner
        .validate_definitions(&val_input(triple_defs.clone()))
        .expect("triple leaf macro must satisfy default definition limits");

    let chunk_len = 400 * 1024;
    let arg_a = "a".repeat(chunk_len);
    let arg_b = "b".repeat(chunk_len);
    let arg_c = "c".repeat(chunk_len);
    let single_leaf_len = chunk_len + overhead;
    assert!(chunk_len < MAX_STEP_MACRO_EXPANDED_BYTES);
    assert!(single_leaf_len < MAX_STEP_MACRO_EXPANDED_BYTES);
    assert!(3 * single_leaf_len > MAX_STEP_MACRO_EXPANDED_BYTES);

    let overflow_err = planner
        .expand_call(
            &triple_defs,
            &call_req("seq", "overflow", "triple", &[&arg_a, &arg_b, &arg_c]),
            &limits,
            &mut fresh_alloc(),
        )
        .expect_err("cumulative leaf output exceeding 1 MiB must fail with Limit");
    assert_eq!(overflow_err.kind, DeclErrorKind::Limit);

    // 2. Exact-at-budget success: 2 leaves summing to exact MAX_STEP_MACRO_EXPANDED_BYTES.
    let pair_defs = vec![def(
        "pair",
        vec![param("a", "expr"), param("b", "expr")],
        vec![],
        vec![leaf("s1", "set {a}"), leaf("s2", "set {b}")],
    )];
    planner
        .validate_definitions(&val_input(pair_defs.clone()))
        .expect("pair leaf macro must satisfy default definition limits");

    let half = MAX_STEP_MACRO_EXPANDED_BYTES / 2;
    let exact_arg = "a".repeat(half - overhead);
    assert_eq!(exact_arg.len() + overhead, half);

    let exact_ok = planner
        .expand_call(
            &pair_defs,
            &call_req("seq", "exact", "pair", &[&exact_arg, &exact_arg]),
            &limits,
            &mut fresh_alloc(),
        )
        .expect("cumulative leaf output at exact 1 MiB budget must succeed");
    assert_eq!(exact_ok.steps.len(), 2);
    assert_eq!(exact_ok.steps[0].clauses.len(), half);
    assert_eq!(exact_ok.steps[1].clauses.len(), half);
    let exact_total: usize = exact_ok.steps.iter().map(|s| s.clauses.len()).sum();
    assert_eq!(exact_total, MAX_STEP_MACRO_EXPANDED_BYTES);

    // 3. 1-byte over budget failure: leaf 1 = 524_288, leaf 2 = 524_289 (total = 1 MiB + 1).
    let over_arg = "b".repeat(half - overhead + 1);
    assert_eq!(over_arg.len() + overhead, half + 1);

    let over_err = planner
        .expand_call(
            &pair_defs,
            &call_req("seq", "over", "pair", &[&exact_arg, &over_arg]),
            &limits,
            &mut fresh_alloc(),
        )
        .expect_err("cumulative leaf output 1 byte over 1 MiB must fail with Limit");
    assert_eq!(over_err.kind, DeclErrorKind::Limit);
}

/// Oracle: `[Q10]` empty `own_step_macros` is a passing no-op; each own macro must be
/// exercised in a passing non-`SPEC ERROR` example AND dropping/mutating it must flip at least
/// one verdict strictly between `VERIFIED` and `VIOLATION`.
#[test]
fn observability_gate_requires_exercise_and_verified_violation_flip() {
    let planner = DefaultStepMacroPlanner;

    // Empty own_step_macros -> no-op pass
    let empty = planner.evaluate_observability(&StepMacroObservabilityInput {
        own_step_macros: Vec::new(),
        examples: Vec::new(),
        probes: Vec::new(),
    });
    assert!(empty.passed);
    assert!(empty.checked_macros.is_empty());
    assert!(empty.failures.is_empty());

    // Passing case: m_drop flips VERIFIED -> VIOLATION via Drop; m_mut flips VIOLATION -> VERIFIED via Mutate
    let ok = planner.evaluate_observability(&StepMacroObservabilityInput {
        own_step_macros: vec![
            "m_drop".to_string(),
            "m_mut".to_string(),
            "m_drop".to_string(), // duplicate deduplicated
        ],
        examples: vec![
            StepMacroExampleSummary {
                name: "ex_safe".to_string(),
                expect: "VERIFIED".to_string(),
                passed: true,
                used_step_macros: vec!["m_drop".to_string()],
            },
            StepMacroExampleSummary {
                name: "ex_bad".to_string(),
                expect: "VIOLATION".to_string(),
                passed: true,
                used_step_macros: vec!["m_mut".to_string()],
            },
        ],
        probes: vec![
            StepMacroProbeResult {
                example_name: "ex_safe".to_string(),
                macro_name: "m_drop".to_string(),
                probe_kind: StepMacroProbeKind::Drop,
                original_expect: "VERIFIED".to_string(),
                mutated_status: "VIOLATION".to_string(),
            },
            StepMacroProbeResult {
                example_name: "ex_bad".to_string(),
                macro_name: "m_mut".to_string(),
                probe_kind: StepMacroProbeKind::Mutate,
                original_expect: "VIOLATION".to_string(),
                mutated_status: "VERIFIED".to_string(),
            },
        ],
    });
    assert!(ok.passed);
    assert_eq!(ok.checked_macros, vec!["m_drop", "m_mut"]);
    assert!(ok.failures.is_empty());

    // Failing cases: unexercised (SPEC ERROR ignored), unobservable (unchanged / SPEC ERROR / INCONCLUSIVE)
    let bad = planner.evaluate_observability(&StepMacroObservabilityInput {
        own_step_macros: vec!["m_unused".to_string(), "m_dead".to_string()],
        examples: vec![
            StepMacroExampleSummary {
                name: "ex_spec_err".to_string(),
                expect: "SPEC ERROR".to_string(),
                passed: true,
                used_step_macros: vec!["m_unused".to_string()],
            },
            StepMacroExampleSummary {
                name: "ex_dead".to_string(),
                expect: "VERIFIED".to_string(),
                passed: true,
                used_step_macros: vec!["m_dead".to_string()],
            },
        ],
        probes: vec![
            StepMacroProbeResult {
                example_name: "ex_dead".to_string(),
                macro_name: "m_dead".to_string(),
                probe_kind: StepMacroProbeKind::Drop,
                original_expect: "VERIFIED".to_string(),
                mutated_status: "SPEC ERROR".to_string(),
            },
            StepMacroProbeResult {
                example_name: "ex_dead".to_string(),
                macro_name: "m_dead".to_string(),
                probe_kind: StepMacroProbeKind::Mutate,
                original_expect: "VERIFIED".to_string(),
                mutated_status: "INCONCLUSIVE".to_string(),
            },
            StepMacroProbeResult {
                example_name: "ex_dead".to_string(),
                macro_name: "m_dead".to_string(),
                probe_kind: StepMacroProbeKind::Drop,
                original_expect: "VERIFIED".to_string(),
                mutated_status: "VERIFIED".to_string(),
            },
        ],
    });
    assert!(!bad.passed);
    assert_eq!(bad.failures.len(), 2);
    assert_eq!(bad.failures[0].macro_name, "m_unused");
    assert_eq!(bad.failures[0].kind, StepMacroGateFailureKind::Unexercised);
    assert_eq!(bad.failures[1].macro_name, "m_dead");
    assert_eq!(bad.failures[1].kind, StepMacroGateFailureKind::Unobservable);
}

/// Oracle: `[Q5]`/`[Q5c]` joining `label_prefix` and `step.suffix` with `"_"` must never
/// produce a composed step label containing `"__"`; both `expand_call` and `plan_call_labels`
/// must reject such boundary underscores with `DeclErrorKind::Spec` (while valid single-`_`
/// joins succeed).
#[test]
fn expand_and_plan_reject_composed_label_with_double_underscore() {
    let planner = DefaultStepMacroPlanner;
    let limits = StepMacroLimits::default();

    // 1. Trailing underscore on call_label + leaf suffix "go" -> "roll__go"
    let simple_defs = vec![def("m", vec![], vec![], vec![leaf("go", "set ok")])];
    let req_trailing = call_req("seq", "roll_", "m", &[]);
    assert_eq!(
        planner
            .expand_call(&simple_defs, &req_trailing, &limits, &mut fresh_alloc())
            .expect_err("trailing underscore call_label composing roll__go must fail")
            .kind,
        DeclErrorKind::Spec
    );
    assert_eq!(
        planner
            .plan_call_labels(&simple_defs, &req_trailing, &limits)
            .expect_err("plan_call_labels must reject roll__go")
            .kind,
        DeclErrorKind::Spec
    );

    // 2. Leading underscore on leaf suffix + call_label "roll" -> "roll__go"
    let leading_defs = vec![def("m", vec![], vec![], vec![leaf("_go", "set ok")])];
    let req_leading = call_req("seq", "roll", "m", &[]);
    assert_eq!(
        planner
            .expand_call(&leading_defs, &req_leading, &limits, &mut fresh_alloc())
            .expect_err("leading underscore leaf suffix composing roll__go must fail")
            .kind,
        DeclErrorKind::Spec
    );
    assert_eq!(
        planner
            .plan_call_labels(&leading_defs, &req_leading, &limits)
            .expect_err("plan_call_labels must reject roll__go from leading suffix underscore")
            .kind,
        DeclErrorKind::Spec
    );

    // 3. Nested macro step trailing underscore: "roll" + "mid_" + "go" -> "roll_mid__go"
    let nested_defs = vec![
        def("inner", vec![], vec![], vec![leaf("go", "set ok")]),
        def(
            "outer",
            vec![],
            vec![],
            vec![call_step("mid_", "inner", &[])],
        ),
    ];
    let req_nested = call_req("seq", "roll", "outer", &[]);
    assert_eq!(
        planner
            .expand_call(&nested_defs, &req_nested, &limits, &mut fresh_alloc())
            .expect_err("nested step suffix trailing underscore composing roll_mid__go must fail")
            .kind,
        DeclErrorKind::Spec
    );
    assert_eq!(
        planner
            .plan_call_labels(&nested_defs, &req_nested, &limits)
            .expect_err("plan_call_labels must reject roll_mid__go")
            .kind,
        DeclErrorKind::Spec
    );

    // 4. Control case: "roll" + "go" succeeds with "roll_go" in both APIs.
    let req_ok = call_req("seq", "roll", "m", &[]);
    let expanded = planner
        .expand_call(&simple_defs, &req_ok, &limits, &mut fresh_alloc())
        .expect("control roll_go expansion must succeed");
    assert_eq!(expanded.steps.len(), 1);
    assert_eq!(expanded.steps[0].label, "roll_go");

    let planned = planner
        .plan_call_labels(&simple_defs, &req_ok, &limits)
        .expect("control roll_go plan_call_labels must succeed");
    assert_eq!(planned, vec![("roll_go".to_string(), vec!["m".to_string()])]);
}

#[test]
fn enum_value_param_validates_ident_no_double_underscore_and_distinct() {
    let planner = DefaultStepMacroPlanner;
    let defs = vec![def(
        "set_pair",
        vec![param("from_val", "enum_value"), param("to_val", "enum_value")],
        vec![("from_val", "to_val")],
        vec![leaf(
            "move",
            "when report == {from_val} => next.report == {to_val}",
        )],
    )];
    let limits = StepMacroLimits::default();
    assert!(planner
        .validate_definitions(&StepMacroDefValidationInput {
            definitions: defs.clone(),
            forbidden_names: HashSet::new(),
            limits: limits.clone(),
        })
        .is_ok());

    let ok = planner
        .expand_call(
            &defs,
            &call_req("seq", "tamper", "set_pair", &["genuine", "wrong_status"]),
            &limits,
            &mut fresh_alloc(),
        )
        .expect("valid enum_value args must expand");
    assert_eq!(
        ok.steps[0].clauses,
        "when report == genuine => next.report == wrong_status"
    );

    for bad in ["done set bad", "a__b", ""] {
        assert_eq!(
            planner
                .expand_call(
                    &defs,
                    &call_req("seq", "tamper", "set_pair", &["genuine", bad]),
                    &limits,
                    &mut fresh_alloc(),
                )
                .expect_err("invalid enum_value arg must fail closed")
                .kind,
            DeclErrorKind::Spec
        );
    }

    assert_eq!(
        planner
            .expand_call(
                &defs,
                &call_req("seq", "tamper", "set_pair", &["genuine", "genuine"]),
                &limits,
                &mut fresh_alloc(),
            )
            .expect_err("distinct_params must reject identical enum_value args")
            .kind,
        DeclErrorKind::Spec
    );
}
