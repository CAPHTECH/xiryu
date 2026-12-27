//! Regression tests for sequence parser performance and early limit enforcement (R44).

use std::path::PathBuf;
use std::sync::atomic::{AtomicUsize, Ordering};
use std::time::{Duration, Instant};

use xiryu_decl_ir::parser::{parse_declarative_spec, ParseOptions};
use xiryu_decl_ir::schema::load_declarative_schema_from_source;
use xiryu_decl_ir::{DeclErrorKind, DeclarativeSchema};

static TMP_SEQ: AtomicUsize = AtomicUsize::new(0);

struct TempDir(PathBuf);

impl TempDir {
    fn new(prefix: &str) -> Self {
        let seq = TMP_SEQ.fetch_add(1, Ordering::Relaxed);
        let dir = std::env::temp_dir().join(format!("{prefix}-{}-{seq}", std::process::id()));
        std::fs::create_dir_all(&dir).expect("create temp dir");
        Self(dir)
    }

    fn write(&self, name: &str, body: &str) -> PathBuf {
        let p = self.0.join(name);
        std::fs::write(&p, body).expect("write temp file");
        p
    }
}

impl Drop for TempDir {
    fn drop(&mut self) {
        let _ = std::fs::remove_dir_all(&self.0);
    }
}

fn load_schema_with_limits(
    tmp: &TempDir,
    file_name: &str,
    sequences: bool,
    max_sequences: Option<usize>,
    max_sequence_steps: Option<usize>,
) -> DeclarativeSchema {
    let mut s = format!(
        r#"[domain]
name = "seq_r44_test"
default_mode = "bmc"
allowed_modes = ["bmc"]
default_steps = 4

[features]
state_machine = false
sequences = {sequences}
"#
    );
    if max_sequences.is_some() || max_sequence_steps.is_some() {
        s.push_str("\n[limits]\n");
        if let Some(ms) = max_sequences {
            s.push_str(&format!("max_sequences = {ms}\n"));
        }
        if let Some(mss) = max_sequence_steps {
            s.push_str(&format!("max_sequence_steps = {mss}\n"));
        }
    }
    let path = tmp.write(file_name, &s);
    load_declarative_schema_from_source(path.to_str().unwrap(), None, None).expect("load schema")
}

#[test]
fn oversized_sequence_block_fails_fast_with_limit_error() {
    let tmp = TempDir::new("xiryu-r44-seq-limit");

    // 1. 5,000-step sequence against default max_sequence_steps = 32 must fail fast with Limit.
    let default_schema = load_schema_with_limits(&tmp, "default.toml", true, None, None);

    let mut huge_spec = String::from("mode bmc\nsteps 4\nvar ok\ninit not ok\nsequence huge {\n");
    for i in 0..5_000 {
        huge_spec.push_str(&format!("  step s{i}: set ok\n"));
    }
    huge_spec.push_str("}\nforbid false\n");

    let started = Instant::now();
    let err = parse_declarative_spec(&default_schema, &huge_spec, &ParseOptions::default())
        .expect_err("5,000-step sequence must fail with Limit");
    let elapsed = started.elapsed();
    eprintln!("oversized_sequence_block (5000 steps) elapsed: {elapsed:?}");
    assert_eq!(err.kind, DeclErrorKind::Limit, "unexpected error: {err:?}");
    assert!(
        err.message.contains("`huge`") && err.message.contains("33") && err.message.contains("32"),
        "unexpected error message: {}",
        err.message
    );
    assert!(
        elapsed < Duration::from_secs(2),
        "5,000-step sequence took too long ({elapsed:?}); expected fast linear/fail-fast rejection"
    );

    // 2. Exact boundary (4 steps with max_sequence_steps = 4) succeeds; 5 steps fails with Limit.
    let bounded_schema = load_schema_with_limits(&tmp, "bounded.toml", true, None, Some(4));

    let exact_spec = "\
mode bmc
steps 4
var ok
init not ok
sequence ok_seq {
  step s0: set ok
  step s1: set ok
  step s2: set ok
  step s3: set ok
}
forbid false
";
    parse_declarative_spec(&bounded_schema, exact_spec, &ParseOptions::default())
        .expect("exact max_sequence_steps boundary must succeed");

    let over_spec = "\
mode bmc
steps 4
var ok
init not ok
sequence over_seq {
  step s0: set ok
  step s1: set ok
  step s2: set ok
  step s3: set ok
  step s4: set ok
}
forbid false
";
    let over_err = parse_declarative_spec(&bounded_schema, over_spec, &ParseOptions::default())
        .expect_err("max_sequence_steps + 1 must fail");
    assert_eq!(over_err.kind, DeclErrorKind::Limit, "unexpected error: {over_err:?}");

    // Also cover steps on the opening and closing lines.
    let inline_over_spec = "\
mode bmc
steps 4
var ok
init not ok
sequence inline_seq { step s0: set ok
  step s1: set ok
  step s2: set ok
  step s3: set ok
  step s4: set ok }
forbid false
";
    let inline_err =
        parse_declarative_spec(&bounded_schema, inline_over_spec, &ParseOptions::default())
            .expect_err("inline opening/closing step overflow must fail");
    assert_eq!(inline_err.kind, DeclErrorKind::Limit, "unexpected error: {inline_err:?}");

    // 3. Small sequence with forbidden construct (`while` or nested `{`) still fails with Spec.
    let while_spec = "\
mode bmc
steps 4
var ok
init not ok
sequence bad_while {
  while true
  step s0: set ok
}
forbid false
";
    let while_err = parse_declarative_spec(&default_schema, while_spec, &ParseOptions::default())
        .expect_err("while inside sequence must fail with Spec");
    assert_eq!(while_err.kind, DeclErrorKind::Spec, "unexpected error: {while_err:?}");

    let nested_brace_spec = "\
mode bmc
steps 4
var ok
init not ok
sequence bad_brace {
  step s0: { set ok }
}
forbid false
";
    let brace_err =
        parse_declarative_spec(&default_schema, nested_brace_spec, &ParseOptions::default())
            .expect_err("nested brace inside sequence must fail with Spec");
    assert_eq!(brace_err.kind, DeclErrorKind::Spec, "unexpected error: {brace_err:?}");

    // 4. Disabled feature (`sequences = false`) still reports Spec even when over step/count limits.
    let disabled_schema = load_schema_with_limits(&tmp, "disabled.toml", false, Some(1), Some(2));
    let disabled_err = parse_declarative_spec(&disabled_schema, over_spec, &ParseOptions::default())
        .expect_err("disabled sequences must fail with Spec");
    assert_eq!(disabled_err.kind, DeclErrorKind::Spec, "unexpected error: {disabled_err:?}");

    // 5. Sequence count exceeding max_sequences fails fast with Limit.
    let one_seq_schema = load_schema_with_limits(&tmp, "one_seq.toml", true, Some(1), Some(4));
    let two_seq_spec = "\
mode bmc
steps 4
var ok
init not ok
sequence s1 {
  step a: set ok
}
sequence s2 {
  step b: set ok
}
forbid false
";
    let count_err = parse_declarative_spec(&one_seq_schema, two_seq_spec, &ParseOptions::default())
        .expect_err("sequence count > max_sequences must fail with Limit");
    assert_eq!(count_err.kind, DeclErrorKind::Limit, "unexpected error: {count_err:?}");
    assert_eq!(count_err.message, "sequence count (2) exceeds limit (1)");
}

#[test]
fn forbidden_sequence_step_preserves_spec_error_under_tight_step_limit() {
    let tmp = TempDir::new("xiryu-r45-seq-spec-precedence");
    let tight_schema = load_schema_with_limits(&tmp, "tight.toml", true, None, Some(1));

    // 1. Forbidden step first, then 1 valid step (within max_sequence_steps = 1).
    let forbidden_first = "\
mode bmc
steps 4
var ok
init not ok
sequence s_first {
  step a: while true
  step b: set ok
}
forbid false
";
    let err1 = parse_declarative_spec(&tight_schema, forbidden_first, &ParseOptions::default())
        .expect_err("forbidden step followed by valid step must fail with Spec");
    assert_eq!(err1.kind, DeclErrorKind::Spec, "unexpected error: {err1:?}");

    // 2. Valid step first, then forbidden step (within max_sequence_steps = 1).
    let forbidden_second = "\
mode bmc
steps 4
var ok
init not ok
sequence s_second {
  step a: set ok
  step b: while true
}
forbid false
";
    let err2 = parse_declarative_spec(&tight_schema, forbidden_second, &ParseOptions::default())
        .expect_err("valid step followed by forbidden step must fail with Spec");
    assert_eq!(err2.kind, DeclErrorKind::Spec, "unexpected error: {err2:?}");

    // 3. Forbidden step followed by steps exceeding max_sequence_steps = 1 still reports Spec.
    let forbidden_then_overflow = "\
mode bmc
steps 4
var ok
init not ok
sequence s_overflow {
  step a: while true
  step b: set ok
  step c: set ok
}
forbid false
";
    let err3 =
        parse_declarative_spec(&tight_schema, forbidden_then_overflow, &ParseOptions::default())
            .expect_err("forbidden step before step limit overflow must fail with Spec");
    assert_eq!(err3.kind, DeclErrorKind::Spec, "unexpected error: {err3:?}");
}

#[test]
fn forbidden_sequence_preserves_spec_error_across_blocks_and_fails_fast() {
    let tmp = TempDir::new("xiryu-r46-seq-spec-precedence");

    // 1. Cross-block precedence: sequence 1 has a forbidden step, sequence 2 overflows max_sequence_steps.
    let tight_schema = load_schema_with_limits(&tmp, "cross_block.toml", true, Some(2), Some(1));
    let cross_block_spec = "\
mode bmc
steps 4
var ok
init not ok
sequence s1 {
  step a: while true
}
sequence s2 {
  step x: set ok
  step y: set ok
}
forbid false
";
    let cross_err =
        parse_declarative_spec(&tight_schema, cross_block_spec, &ParseOptions::default())
            .expect_err("forbidden step in earlier sequence block must take precedence over later step limit");
    assert_eq!(cross_err.kind, DeclErrorKind::Spec, "unexpected error: {cross_err:?}");
    assert!(
        cross_err.message.contains("line 6:"),
        "expected error attributed to forbidden step on line 6 of s1, got: {}",
        cross_err.message
    );
    assert!(
        !cross_err.message.contains("line 10:"),
        "must not report overflow line 10 of s2, got: {}",
        cross_err.message
    );

    // 2. Repeated forbidden steps fail fast (5,000 lines with default max_sequence_steps = 32).
    let default_schema = load_schema_with_limits(&tmp, "default_r46.toml", true, None, None);
    let mut repeated_forbidden =
        String::from("mode bmc\nsteps 4\nvar ok\ninit not ok\nsequence huge_forbidden {\n");
    for i in 0..5_000 {
        repeated_forbidden.push_str(&format!("  step s{i}: while true\n"));
    }
    repeated_forbidden.push_str("}\nforbid false\n");

    let started = Instant::now();
    let rep_err =
        parse_declarative_spec(&default_schema, &repeated_forbidden, &ParseOptions::default())
            .expect_err("5,000 repeated forbidden steps must fail with Spec");
    let elapsed = started.elapsed();
    eprintln!("repeated_forbidden_steps (5000 lines) elapsed: {elapsed:?}");
    assert_eq!(rep_err.kind, DeclErrorKind::Spec, "unexpected error: {rep_err:?}");
    assert!(
        rep_err.message.contains("line 6:"),
        "expected error attributed to first forbidden step on line 6, got: {}",
        rep_err.message
    );
    assert!(
        elapsed < Duration::from_secs(2),
        "5,000 repeated forbidden steps took too long ({elapsed:?}); expected fail-fast rejection"
    );

    // 3. Intra-block forbidden step followed by valid step overflow attributes to the forbidden line.
    let intra_block_spec = "\
mode bmc
steps 4
var ok
init not ok
sequence s_intra {
  step a: while true
  step b: set ok
}
forbid false
";
    let intra_err =
        parse_declarative_spec(&tight_schema, intra_block_spec, &ParseOptions::default())
            .expect_err("intra-block forbidden step followed by overflow must fail with Spec");
    assert_eq!(intra_err.kind, DeclErrorKind::Spec, "unexpected error: {intra_err:?}");
    assert!(
        intra_err.message.contains("line 6:"),
        "expected error attributed to forbidden step on line 6, got: {}",
        intra_err.message
    );

    // 4. Forbidden step on the opening line followed by overflow attributes to the opening line.
    let opening_line_spec = "\
mode bmc
steps 4
var ok
init not ok
sequence s_open { step a: while true
  step b: set ok
}
forbid false
";
    let open_err =
        parse_declarative_spec(&tight_schema, opening_line_spec, &ParseOptions::default())
            .expect_err("opening-line forbidden step followed by overflow must fail with Spec");
    assert_eq!(open_err.kind, DeclErrorKind::Spec, "unexpected error: {open_err:?}");
    assert!(
        open_err.message.contains("line 5:"),
        "expected error attributed to opening line 5, got: {}",
        open_err.message
    );

    // 5. Cross-block forbidden construct inside an included file preserves the included file and line.
    let inc_path = tmp.write("inc_forbidden.dsl", "sequence s_inc {\n  step a: while true\n}\n");
    let main_spec = format!(
        "\
mode bmc
steps 4
var ok
init not ok
include {}
sequence s2 {{
  step x: set ok
  step y: set ok
}}
forbid false
",
        inc_path.display()
    );
    let inc_err = parse_declarative_spec(
        &tight_schema,
        &main_spec,
        &ParseOptions {
            source_name: Some("main.dsl"),
            base_dir: Some(tmp.0.as_path()),
            ..ParseOptions::default()
        },
    )
    .expect_err("forbidden step in included file must take precedence over later overflow");
    assert_eq!(inc_err.kind, DeclErrorKind::Spec, "unexpected error: {inc_err:?}");
    assert!(
        inc_err.message.contains("inc_forbidden.dsl:2:"),
        "expected included file and line 2, got: {}",
        inc_err.message
    );
}

#[test]
fn sequence_keyword_only_reserved_when_feature_enabled() {
    let tmp = TempDir::new("xiryu-r54-seq-kw");

    // 1. Schema extending protocol with `[keywords] steps = "sequence"` and sequences omitted loads
    //    and parses a spec using `sequence 2`.
    let alias_schema_src = r#"[domain]
name = "seq_kw_alias_test"
extends = "protocol"

[keywords]
steps = "sequence"
"#;
    let alias_schema_path = tmp.write("alias_steps.toml", alias_schema_src);
    let alias_schema = load_declarative_schema_from_source(alias_schema_path.to_str().unwrap(), None, None)
        .expect("steps = \"sequence\" must load when features.sequences is false/omitted");
    assert!(!alias_schema.features.sequences);

    let alias_spec = "\
mode bmc
sequence 2
var ok
init not ok
action flip: true => next.ok
never ok
";
    let decl = parse_declarative_spec(&alias_schema, alias_spec, &ParseOptions::default())
        .expect("spec using aliased `sequence 2` must parse");
    assert_eq!(decl.steps, 2);

    // 2. Schema extending protocol with `[properties.sequence]` and `features.sequences = false` loads cleanly.
    let prop_schema_src = r#"[domain]
name = "seq_prop_test"
extends = "protocol"

[features]
sequences = false

[properties.sequence]
kind = "forbid"
params = [{ name = "cond", type = "expr" }]
expr = "{cond}"
"#;
    let prop_schema_path = tmp.write("prop_sequence.toml", prop_schema_src);
    let prop_schema = load_declarative_schema_from_source(prop_schema_path.to_str().unwrap(), None, None)
        .expect("[properties.sequence] must load when features.sequences = false");
    assert!(!prop_schema.features.sequences);

    // 3. Schema with `features.sequences = true` and `[keywords] steps = "sequence"` is rejected with Schema error.
    let enabled_alias_src = r#"[domain]
name = "seq_kw_enabled_alias_test"
extends = "protocol"

[features]
sequences = true

[keywords]
steps = "sequence"
"#;
    let enabled_alias_path = tmp.write("enabled_alias.toml", enabled_alias_src);
    let enabled_alias_err =
        load_declarative_schema_from_source(enabled_alias_path.to_str().unwrap(), None, None)
            .expect_err("steps = \"sequence\" must be rejected when features.sequences = true");
    assert_eq!(
        enabled_alias_err.kind,
        DeclErrorKind::Schema,
        "unexpected error: {enabled_alias_err:?}"
    );

    // 4. Schema with `features.sequences = false` (no alias) still rejects `sequence s { step a: set ok }`
    //    with Spec error ("is not enabled").
    let disabled_schema = load_schema_with_limits(&tmp, "disabled_no_alias.toml", false, None, None);
    let seq_spec = "\
mode bmc
steps 4
var ok
init not ok
sequence s {
  step a: set ok
}
forbid false
";
    let disabled_err = parse_declarative_spec(&disabled_schema, seq_spec, &ParseOptions::default())
        .expect_err("unaliased `sequence` block must fail when features.sequences = false");
    assert_eq!(disabled_err.kind, DeclErrorKind::Spec, "unexpected error: {disabled_err:?}");
    assert!(
        disabled_err.message.contains("is not enabled"),
        "expected 'is not enabled' message, got: {}",
        disabled_err.message
    );
}
