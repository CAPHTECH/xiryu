//! End-to-end BoDD conformance suite for Issue #399: declarative DSFL symbolic writes
//! verified with both Path A (`.xry`) and Path B (`SemExpr`), 1-step DRAT translation
//! validation (`xiryu-kernel`), bounded/inductive verification (`verify_spec`), and
//! Path A frame-leak mutation testing.
//!
//! All approved `[Q1]`–`[Q5]` decisions are exercised here.

use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicUsize, Ordering};

use xiryu_decl_ir::parser::{parse_declarative_spec, ParseOptions};
use xiryu_decl_ir::schema::load_declarative_schema_from_source;
use xiryu_decl_ir::{DeclErrorKind, DeclarativeSchema};
use xiryu_decl_semantics::build_semantics;
use xiryu_decl_xry::emit_xry;
use xiryu_forge_rs::json::parse_json;
use xiryu_forge_rs::solver::SolverConfig;
use xiryu_forge_rs::tv::{validate_translation, BSemantics};
use xiryu_forge_rs::verify::verify_spec;
use xiryu_forge_rs::xry_parser::parse_xry_spec;

static TMP_SEQ: AtomicUsize = AtomicUsize::new(0);

fn solver_cfg() -> SolverConfig {
    let repo = Path::new(env!("CARGO_MANIFEST_DIR"))
        .parent()
        .expect("workspace parent");
    let exe = std::env::consts::EXE_SUFFIX;
    let kernel_name = format!("xiryu-kernel{exe}");
    let kernel = std::env::var_os("XIRYU_KERNEL")
        .filter(|s| !s.is_empty())
        .map(PathBuf::from)
        .unwrap_or_else(|| {
            let rel = repo
                .join("xiryu-kernel")
                .join("target")
                .join("release")
                .join(&kernel_name);
            if rel.is_file() {
                rel
            } else {
                repo.join("xiryu-kernel")
                    .join("target")
                    .join("debug")
                    .join(&kernel_name)
            }
        });
    let cadical_name = format!("cadical{exe}");
    let cadical = std::env::var_os("XIRYU_CADICAL")
        .filter(|s| !s.is_empty())
        .map(PathBuf::from)
        .or_else(|| {
            let path_var = std::env::var_os("PATH")?;
            std::env::split_paths(&path_var)
                .map(|d| d.join(&cadical_name))
                .find(|p| p.is_file())
        })
        .expect("cadical not found in PATH or XIRYU_CADICAL");
    assert!(kernel.is_file(), "xiryu-kernel not found at {}", kernel.display());
    assert!(cadical.is_file(), "cadical not found at {}", cadical.display());
    SolverConfig {
        cadical,
        kernel,
        threads: 4,
        skip_protocol_check: false,
        cancel: None,
        parent_cancel: None,
    }
}

fn load_schema(maps: bool, max_map_cells: usize, max_int_width: usize) -> DeclarativeSchema {
    let seq = TMP_SEQ.fetch_add(1, Ordering::Relaxed);
    let schema_toml = format!(
        r#"
[domain]
name = "sym_write_tv_test_{seq}"
extends = "cluster"
default_mode = "bmc"
allowed_modes = ["bmc", "induction"]
default_steps = 1

[limits]
max_map_cells = {max_map_cells}
max_int_width = {max_int_width}
max_enum_values = {max_int_width}

[features]
maps = {maps}
pools = true
raw_trans = true
"#
    );
    let tdir = Path::new(env!("CARGO_MANIFEST_DIR")).join("../xiryu-forge/declarative_templates");
    let tmp_path = std::env::temp_dir().join(format!(
        "xiryu-sym-write-tv-{}-{seq}.toml",
        std::process::id()
    ));
    std::fs::write(&tmp_path, schema_toml).expect("write temp schema");
    let schema = load_declarative_schema_from_source(
        tmp_path.to_str().expect("utf8 path"),
        None,
        Some(&tdir),
    )
    .expect("load temp schema");
    let _ = std::fs::remove_file(&tmp_path);
    schema
}

fn check_tv_and_verify(schema: &DeclarativeSchema, source: &str) -> String {
    let cfg = solver_cfg();
    let decl = parse_declarative_spec(schema, source, &ParseOptions::default())
        .unwrap_or_else(|e| panic!("parse failed: {e}\n--- spec ---\n{source}"));
    let xry = emit_xry(&decl);
    let spec_a = parse_xry_spec(&xry)
        .unwrap_or_else(|e| panic!("Path A parse_xry_spec failed: {e}\n--- xry ---\n{xry}"));
    let sem_obj = build_semantics(&decl)
        .unwrap_or_else(|e| panic!("Path B build_semantics failed: {e}\n--- spec ---\n{source}"));
    let tv_j = parse_json(&sem_obj.to_tv_json()).expect("parse Path B json");
    let sem_b = BSemantics::from_json(&tv_j).expect("load BSemantics");
    let tv_res = validate_translation(&cfg, &sem_b, &spec_a).expect("run 1-step DRAT TV");
    assert_eq!(
        tv_res.status, "PASS",
        "1-step DRAT TV failed: {}\n--- xry ---\n{xry}",
        tv_res.reason
    );
    let vout = verify_spec(&cfg, &spec_a).expect("run verify_spec");
    vout.status.to_string()
}

/// Oracle: `[Q1]`/`[Q2]` scalar bool/enum/int `next.m[x] == ...` passes 1-step DRAT TV,
/// preserves untouched cell `m[bob]` when `x == alice`, and detects updates to `m[alice]`.
#[test]
fn tv_and_verify_scalar_map_expr_and_framing() {
    let schema = load_schema(true, 64, 64);

    // Int map: untouched cell stays 0 -> VERIFIED.
    let int_safe = r#"
mode bmc
steps 1
enum x = alice | bob | carol
map m : alice | bob | carol -> int 0..3 = 0
init x == alice
action w: true => next.m[x] == 2
forbid m[bob] != 0
"#;
    assert_eq!(check_tv_and_verify(&schema, int_safe), "VERIFIED");

    // Int map: selected cell becomes 2 -> VIOLATION.
    let int_hit = r#"
mode bmc
steps 1
enum x = alice | bob | carol
map m : alice | bob | carol -> int 0..3 = 0
init x == alice
action w: true => next.m[x] == 2
forbid m[alice] == 2
"#;
    assert_eq!(check_tv_and_verify(&schema, int_hit), "VIOLATION");

    // Bool map: untouched cell stays false -> VERIFIED.
    let bool_safe = r#"
mode bmc
steps 1
enum x = alice | bob
map f : alice | bob -> bool = false
init x == alice
action w: true => next.f[x]
forbid f[bob]
"#;
    assert_eq!(check_tv_and_verify(&schema, bool_safe), "VERIFIED");

    // Enum map: untouched cell stays idle -> VERIFIED.
    let enum_safe = r#"
mode bmc
steps 1
enum x = alice | bob
map st : alice | bob -> enum(idle, active) = idle
init x == alice
action w: true => next.st[x] == active
forbid st[bob] != idle
"#;
    assert_eq!(check_tv_and_verify(&schema, enum_safe), "VERIFIED");
}

/// Oracle: `[Q1]`/`[Q4]` structured clauses `set`/`clear`/`inc`/`dec`/`reset`/`havoc` on symbolic targets
/// pass 1-step DRAT TV, enforce pre-state bounds guards on `inc`/`dec`, and frame untouched cells.
#[test]
fn tv_and_verify_structured_clauses_set_clear_inc_dec_reset_havoc() {
    let schema = load_schema(true, 64, 64);

    let set_clr = r#"
mode bmc
steps 2
enum x = alice | bob
map f : alice | bob -> bool = false
init x == alice
action grant: set f[x]
action revoke: clear f[x]
forbid f[bob]
"#;
    assert_eq!(check_tv_and_verify(&schema, set_clr), "VERIFIED");

    // `inc` auto-guard prevents exceeding hi = 2; untouched cell stays 0.
    let inc_dec_rst = r#"
mode bmc
steps 3
enum x = alice | bob
map c : alice | bob -> int 0..2 = 0
init x == alice
action up: inc c[x]
action dn: dec c[x]
action rst: reset c[x]
forbid c[bob] != 0
"#;
    assert_eq!(check_tv_and_verify(&schema, inc_dec_rst), "VERIFIED");

    // `havoc` lets selected cell change while framing untouched cells.
    let havoc_frame = r#"
mode bmc
steps 1
enum x = alice | bob
map c : alice | bob -> int 0..2 = 0
init x == alice
action rnd: havoc c[x]
forbid c[bob] != 0
"#;
    assert_eq!(check_tv_and_verify(&schema, havoc_frame), "VERIFIED");

    let havoc_reach = r#"
mode bmc
steps 1
enum x = alice | bob
map c : alice | bob -> int 0..2 = 0
init x == alice
action rnd: havoc c[x]
forbid c[alice] == 2
"#;
    assert_eq!(check_tv_and_verify(&schema, havoc_reach), "VIOLATION");
}

/// Oracle: `[Q1]` `insert s x` / `remove s x` on `set` pass 1-step DRAT TV and frame non-selected members.
#[test]
fn tv_and_verify_set_insert_remove() {
    let schema = load_schema(true, 64, 64);

    let safe = r#"
mode bmc
steps 2
enum x = alice | bob
set members of (alice, bob) = {}
init x == alice
action add: insert members x
action del: remove members x
forbid members.has(bob)
"#;
    assert_eq!(check_tv_and_verify(&schema, safe), "VERIFIED");

    let hit = r#"
mode bmc
steps 1
enum x = alice | bob
set members of (alice, bob) = {}
init x == alice
action add: insert members x
forbid members.has(alice)
"#;
    assert_eq!(check_tv_and_verify(&schema, hit), "VIOLATION");
}

/// Oracle: `[Q1]`/`[Q2]`/`[Q3](d)` multi-key `rel`, disjoint partial-const slices, and diagonal `rel[x, x]`.
#[test]
fn tv_and_verify_multi_key_rel_and_partial_const() {
    let schema = load_schema(true, 64, 64);

    let multi_key = r#"
mode bmc
steps 1
enum u = alice | bob
enum r = r1 | r2
map rel : (alice | bob, r1 | r2) -> bool = false
init u == alice and r == r1
action allow: true => next.rel[u, r]
forbid rel[bob, r2]
"#;
    assert_eq!(check_tv_and_verify(&schema, multi_key), "VERIFIED");

    let disjoint_slices = r#"
mode bmc
steps 1
enum u = alice | bob
enum v = alice | bob
map rel : (alice | bob, r1 | r2) -> bool = false
init u == alice and v == bob
action both: true => next.rel[u, r1] and not next.rel[v, r2]
forbid rel[bob, r1]
"#;
    assert_eq!(check_tv_and_verify(&schema, disjoint_slices), "VERIFIED");

    let diagonal = r#"
mode bmc
steps 1
enum u = alice | bob
map edge : (alice | bob, alice | bob) -> bool = false
init u == alice
action self_loop: true => next.edge[u, u]
forbid edge[alice, bob] or edge[bob, bob]
"#;
    assert_eq!(check_tv_and_verify(&schema, diagonal), "VERIFIED");
}

/// Oracle: `[Q1]`/`[Q3](d)` record `map` fields and `pool` fields allow disjoint simultaneous symbolic writes.
#[test]
fn tv_and_verify_record_map_and_pool_fields() {
    let schema = load_schema(true, 64, 64);

    let record_map = r#"
mode bmc
steps 1
enum x = alice | bob
enum y = alice | bob
map acct : alice | bob -> {
    role: enum(viewer, admin) = viewer
    revoked: bool = true
}
init x == alice and y == bob
action grant: true => next.acct[x].role == admin and next.acct[y].revoked == false
forbid acct[bob].role == admin or acct[alice].revoked == false
"#;
    assert_eq!(check_tv_and_verify(&schema, record_map), "VERIFIED");

    let pool_fields = r#"
mode bmc
steps 1
int idx 0..1
pool pods 2 {
    healthy: bool = true
    restarts: int 0..3 = 0
}
init idx == 0
action crash: when true clear pods[idx].healthy inc pods[idx].restarts
forbid (not pods[1].healthy) or pods[1].restarts != 0
"#;
    assert_eq!(check_tv_and_verify(&schema, pool_fields), "VERIFIED");
}

/// Oracle: `[Q3](c)`/`[Q4]` index variable is evaluated in pre-state even when updated in the same action;
/// RHS symbolic reads and repeated same-target constraints in one expression are allowed.
#[test]
fn tv_and_verify_prestate_index_and_rhs_sym_read() {
    let schema = load_schema(true, 64, 64);

    let prestate_idx = r#"
mode bmc
steps 1
enum x = alice | bob
map m : alice | bob -> int 0..3 = 0
init x == alice
action write_and_advance: true => next.m[x] == 2 and next.x == bob
forbid m[bob] != 0
"#;
    assert_eq!(check_tv_and_verify(&schema, prestate_idx), "VERIFIED");

    let rhs_read = r#"
mode bmc
steps 1
enum x = alice | bob
enum y = alice | bob
map m : alice | bob -> int 0..3 = 0
init x == alice and y == bob and m[bob] == 3
action copy: true => next.m[x] == m[y]
forbid m[alice] == 3
"#;
    assert_eq!(check_tv_and_verify(&schema, rhs_read), "VIOLATION");

    let same_target_compound = r#"
mode bmc
steps 1
enum x = alice | bob
map m : alice | bob -> int 0..3 = 0
init x == alice
action clamp: true => next.m[x] >= 1 and next.m[x] <= 2
forbid m[bob] != 0
"#;
    assert_eq!(check_tv_and_verify(&schema, same_target_compound), "VERIFIED");
}

/// Oracle: `[Q2]` `mode induction` with conditional symbolic write (`flag -> next.m[x] == 1`)
/// passes 1-step DRAT TV.
#[test]
fn tv_and_verify_induction_mode_and_conditional_write() {
    let schema = load_schema(true, 64, 64);
    let src = r#"
mode induction
steps 1
var flag
enum x = alice | bob
map m : alice | bob -> int 0..2 = 0
init not flag
action maybe_write: true => (flag -> next.m[x] == 1)
forbid flag and false
"#;
    assert_eq!(check_tv_and_verify(&schema, src), "VERIFIED");
}

/// Oracle: `[Q2]` fault-injection calibration — dropping one cell from one branch's `unchanged(...)`
/// in Path A `.xry` MUST be caught as `FAIL` by Path B 1-step DRAT TV.
#[test]
fn fault_injection_path_a_frame_leak_caught_by_tv() {
    let cfg = solver_cfg();
    let schema = load_schema(true, 64, 64);
    let src = r#"
mode bmc
steps 1
enum x = alice | bob | carol
map m : alice | bob | carol -> int 0..3 = 0
init x == alice
action w: true => next.m[x] == 2
forbid false
"#;
    let decl = parse_declarative_spec(&schema, src, &ParseOptions::default()).expect("parse spec");
    let clean_xry = emit_xry(&decl);
    let sem_obj = build_semantics(&decl).expect("build Path B semantics");
    let tv_j = parse_json(&sem_obj.to_tv_json()).expect("parse Path B json");
    let sem_b = BSemantics::from_json(&tv_j).expect("load BSemantics");

    // Sanity: clean Path A passes TV.
    let clean_spec = parse_xry_spec(&clean_xry).expect("parse clean xry");
    let clean_tv = validate_translation(&cfg, &sem_b, &clean_spec).expect("clean TV");
    assert_eq!(clean_tv.status, "PASS", "clean TV failed: {}", clean_tv.reason);

    // Mutate Path A: leak `mp_0_k1` in the `alice` branch by removing it from `unchanged(...)`.
    let needle = "unchanged(mp_0_k1, mp_0_k2)";
    assert!(
        clean_xry.contains(needle),
        "expected `{needle}` in emitted xry:\n{clean_xry}"
    );
    let leaked_xry = clean_xry.replacen(needle, "unchanged(mp_0_k2)", 1);
    let leaked_spec = parse_xry_spec(&leaked_xry).expect("parse mutated xry");
    let leaked_tv = validate_translation(&cfg, &sem_b, &leaked_spec).expect("mutated TV");
    assert_eq!(
        leaked_tv.status, "FAIL",
        "Path A frame leak MUST be caught by 1-step DRAT TV"
    );
}

/// Oracle: `[Q1]`/`[Q3]`/`[Q4]`/`[Q5]` fail-closed rejections for forbidden constructs and frame budget overflow.
#[test]
fn fail_closed_rejections() {
    let schema = load_schema(true, 64, 64);

    let spec_err_cases = [
        (
            "raw_trans_sym_write",
            "mode bmc\nsteps 1\nenum x = a | b\nmap m : a | b -> int 0..2 = 0\ntrans next.m[x] == 1\nforbid false\n",
        ),
        (
            "concrete_and_sym_overlap",
            "mode bmc\nsteps 1\nenum x = a | b\nmap m : a | b -> int 0..2 = 0\naction clash: true => next.m[x] == 1 and next.m[a] == 2\nforbid false\n",
        ),
        (
            "distinct_sym_overlap",
            "mode bmc\nsteps 1\nenum x = a | b\nenum y = a | b\nmap m : a | b -> int 0..2 = 0\naction clash: true => next.m[x] == 1 and next.m[y] == 2\nforbid false\n",
        ),
        (
            "structured_set_and_clear_overlap",
            "mode bmc\nsteps 1\nenum x = a | b\nmap m : a | b -> bool = false\naction clash: set m[x] clear m[x]\nforbid false\n",
        ),
        (
            "structured_set_and_havoc_overlap",
            "mode bmc\nsteps 1\nenum x = a | b\nmap m : a | b -> bool = false\naction clash: set m[x] havoc m[x]\nforbid false\n",
        ),
        (
            "next_in_index",
            "mode bmc\nsteps 1\nenum x = a | b\nmap m : a | b -> int 0..2 = 0\naction bad: true => next.m[next.x] == 1\nforbid false\n",
        ),
        (
            "nested_index",
            "mode bmc\nsteps 1\nint x 0..1\nmap n : 0..1 -> int 0..1 = 0\nmap m : 0..1 -> int 0..2 = 0\naction bad: true => next.m[n[x]] == 1\nforbid false\n",
        ),
        (
            "arithmetic_index",
            "mode bmc\nsteps 1\nint x 0..1\nmap m : 0..1 -> int 0..2 = 0\naction bad: true => next.m[x + 1] == 1\nforbid false\n",
        ),
    ];

    for (label, src) in spec_err_cases {
        let err = parse_declarative_spec(&schema, src, &ParseOptions::default())
            .expect_err(&format!("{label}: expected Spec error"));
        assert_eq!(err.kind, DeclErrorKind::Spec, "{label}: {err}");
    }

    // `features.maps = false` rejects symbolic write as Spec error.
    let no_maps = load_schema(false, 64, 64);
    let err = parse_declarative_spec(
        &no_maps,
        "mode bmc\nsteps 1\nint x 0..1\npool p 2 { ok: bool = true }\naction bad: true => next.p[x].ok == false\nforbid false\n",
        &ParseOptions::default(),
    )
    .expect_err("features.maps = false must reject symbolic write");
    assert_eq!(err.kind, DeclErrorKind::Spec, "{err}");

    // `[Q5]`: 65-cell symbolic write exceeds MAX_SYM_WRITE_FRAME_TERMS (65 * 64 = 4160 > 4096) -> Limit.
    let big = load_schema(true, 128, 128);
    let err = parse_declarative_spec(
        &big,
        "mode bmc\nsteps 1\nint x 0..64\nmap m : 0..64 -> bool = false\naction w: set m[x]\nforbid false\n",
        &ParseOptions::default(),
    )
    .expect_err("65*64=4160 must trigger Limit error");
    assert_eq!(err.kind, DeclErrorKind::Limit, "{err}");
}
