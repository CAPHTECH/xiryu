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
    StepMacroStepTemplate,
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
        "when forall(__bv_0 in p: __bv_0.healthy and p.active) set ok"
    );
    assert_eq!(
        exp.steps[1].clauses,
        "when exists(__bv_1 in p: __bv_1.ready and p.active) set done"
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
    assert_eq!(exp2.steps[0].clauses, "when ({b}) and (ready) set ok");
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
