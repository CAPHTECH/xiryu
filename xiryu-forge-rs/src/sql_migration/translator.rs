//! Path A: Untrusted compiler lowering `.sqlm` (`sql_migration` DSFL) specs into `.xry` IR.
//!
//! Strictly isolated from `reference.rs` (Path B): shares NO AST, IR, parser, or helper code.
//! Ports `domains/sql_migration/translator.py` faithfully.

use std::collections::{BTreeMap, BTreeSet, HashMap, HashSet};

pub const SUPPORTED_DIALECTS: [&str; 2] = ["postgres", "mysql"];
pub const ALL_POLICIES: [&str; 5] = [
    "read_write_safety",
    "backfill_safety",
    "zero_downtime_lock",
    "fk_integrity",
    "soft_delete_integrity",
];

fn policy_to_err(pol: &str) -> &'static str {
    match pol {
        "read_write_safety" => "err_rw",
        "backfill_safety" => "err_null_constraint",
        "zero_downtime_lock" => "err_blocking_lock",
        "fk_integrity" => "err_fk_integrity",
        "soft_delete_integrity" => "err_soft_delete",
        _ => unreachable!("unknown policy {pol}"),
    }
}

const MAX_HORIZON: usize = 32;
const MAX_TABLES: usize = 4;
const MAX_COLS_PER_TABLE: usize = 6;
const MAX_TOTAL_COLS: usize = 12;
const MAX_RELEASES: usize = 4;
const MAX_RAW_MIG_STMTS: usize = 12;
const MAX_TOTAL_FKS: usize = 6;
const MAX_FK_UNIVERSE: usize = 12;

const COL_MODS: [&str; 6] = ["pk", "not_null", "nullable", "default", "unique", "soft_delete"];
const ADD_COL_MODS: [&str; 4] = ["nullable", "not_null", "default", "unique"];
const ON_DELETE_MODES: [&str; 3] = ["cascade", "restrict", "set_null"];
const MIG_OPS: [&str; 17] = [
    "add_column",
    "drop_column",
    "rename_column",
    "backfill",
    "set_default",
    "drop_default",
    "add_check_not_null",
    "validate_check",
    "set_not_null",
    "drop_not_null",
    "create_index",
    "add_fk",
    "validate_fk",
    "drop_fk",
    "rolling_deploy",
    "start_deploy",
    "complete_deploy",
];
const ASSUME_COL_PREDS: [&str; 9] = [
    "col_exists",
    "has_null",
    "not_null",
    "has_default",
    "is_unique",
    "check_nn",
    "check_valid",
    "fk_active",
    "fk_valid",
];

#[derive(Debug, Clone, PartialEq, Eq)]
enum TokKind {
    Arrow,
    LBrace,
    RBrace,
    LBrack,
    RBrack,
    LParen,
    RParen,
    Comma,
    Colon,
    Dot,
    Bang,
    Semi,
    Int(usize),
    Ident(String),
    Nl,
}

impl TokKind {
    fn display(&self) -> String {
        match self {
            TokKind::Arrow => "'->'".into(),
            TokKind::LBrace => "'{'".into(),
            TokKind::RBrace => "'}'".into(),
            TokKind::LBrack => "'['".into(),
            TokKind::RBrack => "']'".into(),
            TokKind::LParen => "'('".into(),
            TokKind::RParen => "')'".into(),
            TokKind::Comma => "','".into(),
            TokKind::Colon => "':'".into(),
            TokKind::Dot => "'.'".into(),
            TokKind::Bang => "'!'".into(),
            TokKind::Semi => "';'".into(),
            TokKind::Int(n) => n.to_string(),
            TokKind::Ident(s) => format!("'{s}'"),
            TokKind::Nl => "'\\n'".into(),
        }
    }
}

#[derive(Debug, Clone)]
struct Tok {
    kind: TokKind,
    line: usize,
}

fn err(line_no: usize, msg: impl std::fmt::Display) -> String {
    format!("sql_migration line {line_no}: {msg}")
}

fn strip_line_comment(raw: &str) -> &str {
    let bytes = raw.as_bytes();
    for i in 0..bytes.len() {
        if bytes[i] == b'#' {
            return &raw[..i];
        }
        if bytes[i] == b'-' && i + 1 < bytes.len() && bytes[i + 1] == b'-' {
            return &raw[..i];
        }
    }
    raw
}

fn lex_sqlm(text: &str) -> Result<Vec<Tok>, String> {
    let mut tokens = Vec::new();
    for (idx, mut raw) in text.split('\n').enumerate() {
        let line_no = idx + 1;
        if let Some(stripped) = raw.strip_suffix('\r') {
            raw = stripped;
        }
        for ch in raw.chars() {
            let code = ch as u32;
            if (code < 32 && ch != '\t')
                || matches!(ch, '\x7f' | '\u{0085}' | '\u{2028}' | '\u{2029}')
            {
                return Err(err(
                    line_no,
                    format!("disallowed control character U+{code:04X}"),
                ));
            }
        }
        let clean = strip_line_comment(raw);
        let bytes = clean.as_bytes();
        let mut i = 0;
        let mut had_tok = false;
        while i < bytes.len() {
            let b = bytes[i];
            if b == b' ' || b == b'\t' {
                i += 1;
                continue;
            }
            let kind = if b == b'-' && i + 1 < bytes.len() && bytes[i + 1] == b'>' {
                i += 2;
                TokKind::Arrow
            } else {
                match b {
                    b'{' => {
                        i += 1;
                        TokKind::LBrace
                    }
                    b'}' => {
                        i += 1;
                        TokKind::RBrace
                    }
                    b'[' => {
                        i += 1;
                        TokKind::LBrack
                    }
                    b']' => {
                        i += 1;
                        TokKind::RBrack
                    }
                    b'(' => {
                        i += 1;
                        TokKind::LParen
                    }
                    b')' => {
                        i += 1;
                        TokKind::RParen
                    }
                    b',' => {
                        i += 1;
                        TokKind::Comma
                    }
                    b':' => {
                        i += 1;
                        TokKind::Colon
                    }
                    b'.' => {
                        i += 1;
                        TokKind::Dot
                    }
                    b'!' => {
                        i += 1;
                        TokKind::Bang
                    }
                    b';' => {
                        i += 1;
                        TokKind::Semi
                    }
                    b'0'..=b'9' => {
                        let start = i;
                        while i < bytes.len() && bytes[i].is_ascii_digit() {
                            i += 1;
                        }
                        let lex = &clean[start..i];
                        if lex.len() > 1 && lex.starts_with('0') {
                            return Err(err(
                                line_no,
                                format!("leading zeros in integer literal '{lex}'"),
                            ));
                        }
                        let val: usize = lex
                            .parse()
                            .map_err(|_| err(line_no, format!("integer literal overflow '{lex}'")))?;
                        TokKind::Int(val)
                    }
                    b'A'..=b'Z' | b'a'..=b'z' | b'_' => {
                        let start = i;
                        while i < bytes.len()
                            && (bytes[i].is_ascii_alphanumeric() || bytes[i] == b'_')
                        {
                            i += 1;
                        }
                        TokKind::Ident(clean[start..i].to_owned())
                    }
                    _ => {
                        let ch = clean[i..].chars().next().unwrap_or('?');
                        return Err(err(line_no, format!("unexpected character {ch:?}")));
                    }
                }
            };
            tokens.push(Tok { kind, line: line_no });
            had_tok = true;
        }
        if had_tok {
            tokens.push(Tok {
                kind: TokKind::Nl,
                line: line_no,
            });
        }
    }
    Ok(tokens)
}

struct Stream {
    tokens: Vec<Tok>,
    pos: usize,
}

impl Stream {
    fn line(&self) -> usize {
        if let Some(t) = self.tokens.get(self.pos) {
            t.line
        } else {
            self.tokens.last().map_or(1, |t| t.line)
        }
    }

    fn peek(&self) -> Option<&Tok> {
        self.tokens.get(self.pos)
    }

    fn take(&mut self) -> Result<Tok, String> {
        if self.pos >= self.tokens.len() {
            return Err(err(self.line(), "unexpected end of file"));
        }
        let tok = self.tokens[self.pos].clone();
        self.pos += 1;
        Ok(tok)
    }

    fn skip_nls(&mut self) {
        while matches!(self.peek().map(|t| &t.kind), Some(TokKind::Nl)) {
            self.pos += 1;
        }
    }

    fn skip_seps(&mut self) {
        while matches!(
            self.peek().map(|t| &t.kind),
            Some(TokKind::Nl | TokKind::Semi)
        ) {
            self.pos += 1;
        }
    }

    fn at_stmt_end(&self) -> bool {
        matches!(
            self.peek().map(|t| &t.kind),
            None | Some(TokKind::Nl | TokKind::Semi | TokKind::RBrace)
        )
    }

    fn expect_stmt_end(&mut self) -> Result<(), String> {
        match self.peek() {
            None | Some(Tok { kind: TokKind::RBrace, .. }) => Ok(()),
            Some(Tok {
                kind: TokKind::Nl | TokKind::Semi,
                ..
            }) => {
                self.pos += 1;
                Ok(())
            }
            Some(tok) => Err(err(
                tok.line,
                format!("unexpected token {} at end of directive", tok.kind.display()),
            )),
        }
    }

    fn expect_kind(&mut self, want: &TokKind, what: &str) -> Result<usize, String> {
        let tok = self.take()?;
        if &tok.kind != want {
            return Err(err(
                tok.line,
                format!("expected {what}, got {}", tok.kind.display()),
            ));
        }
        Ok(tok.line)
    }

    fn expect_ident(&mut self, what: &str) -> Result<(String, usize), String> {
        let tok = self.take()?;
        match tok.kind {
            TokKind::Ident(s) => Ok((s, tok.line)),
            other => Err(err(
                tok.line,
                format!("expected {what} identifier, got {}", other.display()),
            )),
        }
    }

    fn expect_int(&mut self, what: &str) -> Result<(usize, usize), String> {
        let tok = self.take()?;
        match tok.kind {
            TokKind::Int(n) => Ok((n, tok.line)),
            other => Err(err(
                tok.line,
                format!("expected {what} integer, got {}", other.display()),
            )),
        }
    }

    fn expect_col_ref(&mut self, what: &str) -> Result<(String, String, usize), String> {
        let (tname, ln) = self.expect_ident(&format!("{what} table"))?;
        self.expect_kind(&TokKind::Dot, "'.'")?;
        let (cname, _) = self.expect_ident(&format!("{what} column"))?;
        Ok((tname, cname, ln))
    }
}

#[derive(Debug, Clone)]
struct InitialCol {
    name: String,
    is_nn: bool,
    has_def: bool,
    is_uq: bool,
    is_sd: bool,
}

#[derive(Debug, Clone, PartialEq, Eq, Hash)]
struct FkEdge {
    ct: String,
    fkc: String,
    pt: String,
    pc: String,
    on_delete: String,
}

#[derive(Debug, Clone)]
struct TableDecl {
    name: String,
    soft_delete_col: Option<String>,
}

#[derive(Debug, Clone)]
struct ReleaseDecl {
    name: String,
    reads: Vec<(String, String)>,
    writes: Vec<(String, String)>,
    soft_deletes: Vec<String>,
    hard_deletes: Vec<String>,
}

#[derive(Debug, Clone, Default)]
struct MigStep {
    op: &'static str,
    table: String,
    col: String,
    new_col: String,
    parent_table: String,
    parent_col: String,
    on_delete: String,
    is_nn: bool,
    has_def: bool,
    is_uq: bool,
    not_valid: bool,
    lock_none: bool,
    concurrently: bool,
    r1: String,
    r2: String,
}

#[derive(Debug, Clone)]
struct AssumeAtom {
    pred: String,
    negated: bool,
    table: String,
    col: String,
    release: String,
}

struct SqlMigSpec {
    dialect: String,
    horizon: usize,
    table_by_name: BTreeMap<String, TableDecl>,
    releases: Vec<ReleaseDecl>,
    initial_release: Option<String>,
    allow_rollback: bool,
    steps: Vec<MigStep>,
    col_universe: Vec<(String, String)>,
    init_col_map: HashMap<(String, String), InitialCol>,
    fk_universe: Vec<FkEdge>,
    init_fk_indices: HashSet<usize>,
    sd_tables: Vec<String>,
    assumes: Vec<Vec<AssumeAtom>>,
    checks: Vec<&'static str>,
}

fn parse_one_mig_stmt(st: &mut Stream, op: &str, ln: usize) -> Result<Vec<(usize, MigStep)>, String> {
    match op {
        "add_column" => {
            let (tn, cn, _) = st.expect_col_ref(op)?;
            let mut mods = BTreeSet::new();
            while !st.at_stmt_end() {
                let (m, mln) = st.expect_ident("add_column modifier")?;
                if !ADD_COL_MODS.contains(&m.as_str()) {
                    return Err(err(mln, format!("unknown `add_column` modifier '{m}'")));
                }
                if !mods.insert(m.clone()) {
                    return Err(err(mln, format!("duplicate `add_column` modifier '{m}'")));
                }
            }
            if mods.contains("nullable") && mods.contains("not_null") {
                return Err(err(
                    ln,
                    "`add_column` cannot specify both `nullable` and `not_null`",
                ));
            }
            Ok(vec![(
                ln,
                MigStep {
                    op: "add_column",
                    table: tn,
                    col: cn,
                    is_nn: mods.contains("not_null"),
                    has_def: mods.contains("default"),
                    is_uq: mods.contains("unique"),
                    ..Default::default()
                },
            )])
        }
        "drop_column" | "backfill" | "set_default" | "drop_default" | "validate_check"
        | "drop_not_null" | "validate_fk" | "drop_fk" => {
            let op_s: &'static str = *MIG_OPS.iter().find(|&&x| x == op).unwrap();
            let (tn, cn, _) = st.expect_col_ref(op)?;
            Ok(vec![(
                ln,
                MigStep {
                    op: op_s,
                    table: tn,
                    col: cn,
                    ..Default::default()
                },
            )])
        }
        "rename_column" => {
            let (tn, old_c, _) = st.expect_col_ref(op)?;
            st.expect_kind(&TokKind::Arrow, "'->'")?;
            let (rhs1, rln) = st.expect_ident("new column")?;
            let new_c = if matches!(st.peek().map(|t| &t.kind), Some(TokKind::Dot)) {
                st.take()?;
                let (nc, _) = st.expect_ident("new column")?;
                if rhs1 != tn {
                    return Err(err(
                        rln,
                        format!("`rename_column` target table '{rhs1}' must match '{tn}'"),
                    ));
                }
                nc
            } else {
                rhs1
            };
            if old_c == new_c {
                return Err(err(
                    rln,
                    format!("`rename_column` old and new column names must differ ('{old_c}')"),
                ));
            }
            Ok(vec![(
                ln,
                MigStep {
                    op: "rename_column",
                    table: tn,
                    col: old_c,
                    new_col: new_c,
                    ..Default::default()
                },
            )])
        }
        "add_check_not_null" => {
            let (tn, cn, _) = st.expect_col_ref(op)?;
            let mut nv = false;
            if !st.at_stmt_end() {
                let (m, mln) = st.expect_ident("not_valid")?;
                if m != "not_valid" {
                    return Err(err(mln, format!("expected `not_valid`, got '{m}'")));
                }
                nv = true;
            }
            Ok(vec![(
                ln,
                MigStep {
                    op: "add_check_not_null",
                    table: tn,
                    col: cn,
                    not_valid: nv,
                    ..Default::default()
                },
            )])
        }
        "set_not_null" => {
            let (tn, cn, _) = st.expect_col_ref(op)?;
            let mut lnone = false;
            if !st.at_stmt_end() {
                let (m, mln) = st.expect_ident("lock_none")?;
                if m != "lock_none" {
                    return Err(err(mln, format!("expected `lock_none`, got '{m}'")));
                }
                lnone = true;
            }
            Ok(vec![(
                ln,
                MigStep {
                    op: "set_not_null",
                    table: tn,
                    col: cn,
                    lock_none: lnone,
                    ..Default::default()
                },
            )])
        }
        "create_index" => {
            let (tn, cn, _) = st.expect_col_ref(op)?;
            let mut mods = BTreeSet::new();
            while !st.at_stmt_end() {
                let (m, mln) = st.expect_ident("create_index modifier")?;
                if !matches!(m.as_str(), "unique" | "concurrently" | "lock_none") {
                    return Err(err(mln, format!("unknown `create_index` modifier '{m}'")));
                }
                if !mods.insert(m.clone()) {
                    return Err(err(mln, format!("duplicate `create_index` modifier '{m}'")));
                }
            }
            Ok(vec![(
                ln,
                MigStep {
                    op: "create_index",
                    table: tn,
                    col: cn,
                    is_uq: mods.contains("unique"),
                    concurrently: mods.contains("concurrently"),
                    lock_none: mods.contains("lock_none"),
                    ..Default::default()
                },
            )])
        }
        "add_fk" => {
            let (tn, cn, _) = st.expect_col_ref(op)?;
            st.expect_kind(&TokKind::Arrow, "'->'")?;
            let (pt, pc, _) = st.expect_col_ref("parent")?;
            let mut od = "restrict".to_owned();
            let mut seen_od = false;
            let mut nv = false;
            let mut lnone = false;
            while !st.at_stmt_end() {
                let (m, mln) = st.expect_ident("add_fk modifier")?;
                match m.as_str() {
                    "on_delete" => {
                        if seen_od {
                            return Err(err(mln, "duplicate `on_delete` in `add_fk`"));
                        }
                        let (od_v, ovln) = st.expect_ident("on_delete mode")?;
                        if !ON_DELETE_MODES.contains(&od_v.as_str()) {
                            return Err(err(ovln, format!("invalid on_delete mode '{od_v}'")));
                        }
                        od = od_v;
                        seen_od = true;
                    }
                    "not_valid" => {
                        if nv {
                            return Err(err(mln, "duplicate `not_valid` in `add_fk`"));
                        }
                        nv = true;
                    }
                    "lock_none" => {
                        if lnone {
                            return Err(err(mln, "duplicate `lock_none` in `add_fk`"));
                        }
                        lnone = true;
                    }
                    _ => return Err(err(mln, format!("unknown `add_fk` modifier '{m}'"))),
                }
            }
            Ok(vec![(
                ln,
                MigStep {
                    op: "add_fk",
                    table: tn,
                    col: cn,
                    parent_table: pt,
                    parent_col: pc,
                    on_delete: od,
                    not_valid: nv,
                    lock_none: lnone,
                    ..Default::default()
                },
            )])
        }
        "rolling_deploy" | "start_deploy" | "complete_deploy" => {
            let (r1, _) = st.expect_ident("source release")?;
            st.expect_kind(&TokKind::Arrow, "'->'")?;
            let (r2, _) = st.expect_ident("target release")?;
            if op == "rolling_deploy" && matches!(st.peek().map(|t| &t.kind), Some(TokKind::LParen))
            {
                st.take()?;
                let mut seen_opts: BTreeMap<String, usize> = BTreeMap::new();
                loop {
                    st.skip_nls();
                    match st.peek() {
                        None => return Err(err(ln, "unclosed '(' in `rolling_deploy`")),
                        Some(Tok {
                            kind: TokKind::RParen,
                            ..
                        }) => {
                            st.take()?;
                            break;
                        }
                        _ => {}
                    }
                    let (okw, oln) = st.expect_ident("rolling_deploy option")?;
                    if !matches!(okw.as_str(), "pods" | "min_ready") {
                        return Err(err(
                            oln,
                            format!(
                                "unknown `rolling_deploy` option '{okw}' (expected 'pods' or 'min_ready')"
                            ),
                        ));
                    }
                    if seen_opts.contains_key(&okw) {
                        return Err(err(oln, format!("duplicate `{okw}` in `rolling_deploy`")));
                    }
                    st.skip_nls();
                    st.expect_kind(&TokKind::Colon, "':'")?;
                    st.skip_nls();
                    let (oval, vln) = st.expect_int(&okw)?;
                    if okw == "pods" && oval < 1 {
                        return Err(err(vln, "`pods` must be >= 1"));
                    }
                    seen_opts.insert(okw, oval);
                    st.skip_nls();
                    if matches!(st.peek().map(|t| &t.kind), Some(TokKind::Comma)) {
                        st.take()?;
                    }
                }
                if let (Some(&pods), Some(&min_ready)) =
                    (seen_opts.get("pods"), seen_opts.get("min_ready"))
                {
                    if min_ready > pods {
                        return Err(err(ln, "`min_ready` cannot exceed `pods`"));
                    }
                }
            }
            if op == "rolling_deploy" {
                Ok(vec![
                    (
                        ln,
                        MigStep {
                            op: "start_deploy",
                            r1: r1.clone(),
                            r2: r2.clone(),
                            ..Default::default()
                        },
                    ),
                    (
                        ln,
                        MigStep {
                            op: "complete_deploy",
                            r1,
                            r2,
                            ..Default::default()
                        },
                    ),
                ])
            } else {
                let op_s = if op == "start_deploy" {
                    "start_deploy"
                } else {
                    "complete_deploy"
                };
                Ok(vec![(
                    ln,
                    MigStep {
                        op: op_s,
                        r1,
                        r2,
                        ..Default::default()
                    },
                )])
            }
        }
        _ => Err(err(ln, format!("unsupported migration op '{op}'"))),
    }
}

type RawTable = (
    usize,
    String,
    Vec<InitialCol>,
    Vec<(usize, String)>,
    Vec<(usize, FkEdge)>,
);
type RawRelease = (
    usize,
    String,
    Vec<(usize, String, String)>,
    Vec<(usize, String, String)>,
    Vec<(usize, String)>,
    Vec<(usize, String)>,
);

fn parse_sqlm(text: &str) -> Result<SqlMigSpec, String> {
    let mut st = Stream {
        tokens: lex_sqlm(text)?,
        pos: 0,
    };

    let mut dialect = "postgres".to_owned();
    let mut dialect_seen = false;
    let mut horizon: Option<usize> = None;
    let mut horizon_line = 0;

    let mut raw_tables: Vec<RawTable> = Vec::new();
    let mut seen_table_names = HashSet::new();
    let mut raw_rel_ast: Vec<RawRelease> = Vec::new();
    let mut seen_rel_names = HashSet::new();

    let mut initial_release: Option<String> = None;
    let mut init_rel_line = 0;

    let mut migration_seen = false;
    let mut allow_rollback = false;
    let mut raw_mig_steps: Vec<(usize, MigStep)> = Vec::new();

    let mut raw_assumes: Vec<Vec<(usize, AssumeAtom)>> = Vec::new();
    let mut raw_checks: Vec<(usize, &'static str)> = Vec::new();

    st.skip_seps();
    while st.peek().is_some() {
        let (kw, ln) = st.expect_ident("top-level directive")?;
        match kw.as_str() {
            "dialect" => {
                if dialect_seen {
                    return Err(err(ln, "duplicate `dialect` directive"));
                }
                let (dval, dln) = st.expect_ident("dialect")?;
                if !SUPPORTED_DIALECTS.contains(&dval.as_str()) {
                    return Err(err(
                        dln,
                        format!("unsupported dialect '{dval}' (expected 'postgres' or 'mysql')"),
                    ));
                }
                dialect = dval;
                dialect_seen = true;
                st.expect_stmt_end()?;
            }
            "horizon" => {
                if horizon.is_some() {
                    return Err(err(ln, "duplicate `horizon` directive"));
                }
                let (hval, hln) = st.expect_int("horizon")?;
                if hval > MAX_HORIZON {
                    return Err(err(hln, format!("horizon must be in 0..{MAX_HORIZON}, got {hval}")));
                }
                horizon = Some(hval);
                horizon_line = hln;
                st.expect_stmt_end()?;
            }
            "table" => {
                let (tname, tln) = st.expect_ident("table")?;
                if !seen_table_names.insert(tname.clone()) {
                    return Err(err(tln, format!("duplicate table '{tname}'")));
                }
                if raw_tables.len() >= MAX_TABLES {
                    return Err(err(tln, format!("table count exceeds maximum {MAX_TABLES}")));
                }
                st.skip_nls();
                st.expect_kind(&TokKind::LBrace, "'{'")?;
                let mut cols = Vec::new();
                let mut col_names = HashSet::new();
                let mut sd_directives = Vec::new();
                let mut fks = Vec::new();
                let mut fk_cols = HashSet::new();

                st.skip_seps();
                loop {
                    match st.peek() {
                        None => return Err(err(tln, format!("unclosed `table {tname}` block"))),
                        Some(Tok {
                            kind: TokKind::RBrace,
                            ..
                        }) => {
                            st.take()?;
                            break;
                        }
                        _ => {}
                    }
                    let (tkw, kln) = st.expect_ident("table directive")?;
                    match tkw.as_str() {
                        "col" => {
                            let (cname, cln) = st.expect_ident("column")?;
                            if col_names.contains(&cname) {
                                return Err(err(
                                    cln,
                                    format!("duplicate column '{cname}' in table '{tname}'"),
                                ));
                            }
                            if cols.len() >= MAX_COLS_PER_TABLE {
                                return Err(err(
                                    cln,
                                    format!(
                                        "table '{tname}' exceeds maximum {MAX_COLS_PER_TABLE} columns"
                                    ),
                                ));
                            }
                            let mut mods = BTreeSet::new();
                            while !st.at_stmt_end() {
                                let (m, mln) = st.expect_ident("column modifier")?;
                                if !COL_MODS.contains(&m.as_str()) {
                                    return Err(err(mln, format!("unknown column modifier '{m}'")));
                                }
                                if !mods.insert(m.clone()) {
                                    return Err(err(mln, format!("duplicate column modifier '{m}'")));
                                }
                            }
                            if mods.contains("not_null") && mods.contains("nullable") {
                                return Err(err(
                                    cln,
                                    format!(
                                        "column {tname}.{cname} cannot be both `not_null` and `nullable`"
                                    ),
                                ));
                            }
                            if mods.contains("pk") && mods.contains("nullable") {
                                return Err(err(
                                    cln,
                                    format!(
                                        "primary key column {tname}.{cname} cannot be `nullable`"
                                    ),
                                ));
                            }
                            let is_pk = mods.contains("pk");
                            cols.push(InitialCol {
                                name: cname.clone(),
                                is_nn: is_pk || mods.contains("not_null"),
                                has_def: mods.contains("default"),
                                is_uq: is_pk || mods.contains("unique"),
                                is_sd: mods.contains("soft_delete"),
                            });
                            col_names.insert(cname);
                            st.expect_stmt_end()?;
                        }
                        "soft_delete" => {
                            let (sdc, sln) = st.expect_ident("soft_delete column")?;
                            sd_directives.push((sln, sdc));
                            st.expect_stmt_end()?;
                        }
                        "fk" => {
                            let (fkc, fln) = st.expect_ident("fk column")?;
                            st.expect_kind(&TokKind::Arrow, "'->'")?;
                            let (pt, pc, _) = st.expect_col_ref("fk parent")?;
                            let mut od = "restrict".to_owned();
                            if !st.at_stmt_end() {
                                let (od_kw, oln) = st.expect_ident("on_delete")?;
                                if od_kw != "on_delete" {
                                    return Err(err(oln, format!("expected `on_delete`, got '{od_kw}'")));
                                }
                                let (od_val, ovln) = st.expect_ident("on_delete mode")?;
                                if !ON_DELETE_MODES.contains(&od_val.as_str()) {
                                    return Err(err(
                                        ovln,
                                        format!(
                                            "invalid on_delete mode '{od_val}' (expected cascade, restrict, or set_null)"
                                        ),
                                    ));
                                }
                                od = od_val;
                            }
                            if !fk_cols.insert(fkc.clone()) {
                                return Err(err(fln, format!("duplicate `fk` on column {tname}.{fkc}")));
                            }
                            fks.push((
                                fln,
                                FkEdge {
                                    ct: tname.clone(),
                                    fkc,
                                    pt,
                                    pc,
                                    on_delete: od,
                                },
                            ));
                            st.expect_stmt_end()?;
                        }
                        _ => return Err(err(kln, format!("unknown table directive '{tkw}'"))),
                    }
                    st.skip_seps();
                }
                if cols.is_empty() {
                    return Err(err(tln, format!("table '{tname}' must declare at least 1 column")));
                }
                raw_tables.push((tln, tname, cols, sd_directives, fks));
                st.expect_stmt_end()?;
            }
            "release" => {
                let (rname, rln) = st.expect_ident("release")?;
                if !seen_rel_names.insert(rname.clone()) {
                    return Err(err(rln, format!("duplicate release '{rname}'")));
                }
                if raw_rel_ast.len() >= MAX_RELEASES {
                    return Err(err(
                        rln,
                        format!("release count exceeds maximum {MAX_RELEASES}"),
                    ));
                }
                st.skip_nls();
                st.expect_kind(&TokKind::LBrace, "'{'")?;
                let mut seen_fields = HashSet::new();
                let mut r_reads = Vec::new();
                let mut r_writes = Vec::new();
                let mut r_sdel = Vec::new();
                let mut r_hdel = Vec::new();

                st.skip_seps();
                loop {
                    match st.peek() {
                        None => return Err(err(rln, format!("unclosed `release {rname}` block"))),
                        Some(Tok {
                            kind: TokKind::RBrace,
                            ..
                        }) => {
                            st.take()?;
                            break;
                        }
                        _ => {}
                    }
                    let (fkw, fln) = st.expect_ident("release clause")?;
                    if !matches!(
                        fkw.as_str(),
                        "reads" | "writes" | "soft_deletes" | "hard_deletes"
                    ) {
                        return Err(err(fln, format!("unknown release clause '{fkw}'")));
                    }
                    if !seen_fields.insert(fkw.clone()) {
                        return Err(err(
                            fln,
                            format!("duplicate `{fkw}` in release '{rname}'"),
                        ));
                    }
                    st.skip_nls();
                    st.expect_kind(&TokKind::Colon, "':'")?;
                    st.skip_nls();
                    st.expect_kind(&TokKind::LBrack, "'['")?;
                    if fkw == "reads" || fkw == "writes" {
                        let target = if fkw == "reads" {
                            &mut r_reads
                        } else {
                            &mut r_writes
                        };
                        let mut seen_pairs = HashSet::new();
                        loop {
                            st.skip_nls();
                            match st.peek() {
                                None => return Err(err(fln, format!("unclosed '[' in `{fkw}`"))),
                                Some(Tok {
                                    kind: TokKind::RBrack,
                                    ..
                                }) => {
                                    st.take()?;
                                    break;
                                }
                                _ => {}
                            }
                            let (tn, cn, cln) = st.expect_col_ref(&fkw)?;
                            if seen_pairs.insert((tn.clone(), cn.clone())) {
                                target.push((cln, tn, cn));
                            }
                            st.skip_nls();
                            if matches!(st.peek().map(|t| &t.kind), Some(TokKind::Comma)) {
                                st.take()?;
                            }
                        }
                    } else {
                        let target = if fkw == "soft_deletes" {
                            &mut r_sdel
                        } else {
                            &mut r_hdel
                        };
                        let mut seen_ts = HashSet::new();
                        loop {
                            st.skip_nls();
                            match st.peek() {
                                None => return Err(err(fln, format!("unclosed '[' in `{fkw}`"))),
                                Some(Tok {
                                    kind: TokKind::RBrack,
                                    ..
                                }) => {
                                    st.take()?;
                                    break;
                                }
                                _ => {}
                            }
                            let (tn, t_ln) = st.expect_ident(&fkw)?;
                            if seen_ts.insert(tn.clone()) {
                                target.push((t_ln, tn));
                            }
                            st.skip_nls();
                            if matches!(st.peek().map(|t| &t.kind), Some(TokKind::Comma)) {
                                st.take()?;
                            }
                        }
                    }
                    st.skip_seps();
                }
                raw_rel_ast.push((rln, rname, r_reads, r_writes, r_sdel, r_hdel));
                st.expect_stmt_end()?;
            }
            "initial_release" => {
                if initial_release.is_some() {
                    return Err(err(ln, "duplicate `initial_release` directive"));
                }
                let (ir_name, ir_ln) = st.expect_ident("initial_release")?;
                initial_release = Some(ir_name);
                init_rel_line = ir_ln;
                st.expect_stmt_end()?;
            }
            "migration" => {
                if migration_seen {
                    return Err(err(ln, "duplicate `migration` block"));
                }
                migration_seen = true;
                st.skip_nls();
                if matches!(st.peek().map(|t| &t.kind), Some(TokKind::Ident(_))) {
                    let (opt_kw, oln) = st.expect_ident("migration modifier")?;
                    if opt_kw != "allow_rollback" {
                        return Err(err(
                            oln,
                            format!("expected `allow_rollback` or '{{', got '{opt_kw}'"),
                        ));
                    }
                    allow_rollback = true;
                    st.skip_nls();
                }
                st.expect_kind(&TokKind::LBrace, "'{'")?;
                let mut raw_count = 0;
                st.skip_seps();
                loop {
                    match st.peek() {
                        None => return Err(err(ln, "unclosed `migration` block")),
                        Some(Tok {
                            kind: TokKind::RBrace,
                            ..
                        }) => {
                            st.take()?;
                            break;
                        }
                        _ => {}
                    }
                    let (op, oln) = st.expect_ident("migration statement")?;
                    if !MIG_OPS.contains(&op.as_str()) {
                        return Err(err(oln, format!("unknown migration statement '{op}'")));
                    }
                    raw_count += 1;
                    if raw_count > MAX_RAW_MIG_STMTS {
                        return Err(err(
                            oln,
                            format!("migration exceeds maximum {MAX_RAW_MIG_STMTS} statements"),
                        ));
                    }
                    raw_mig_steps.extend(parse_one_mig_stmt(&mut st, &op, oln)?);
                    st.expect_stmt_end()?;
                    st.skip_seps();
                }
                st.expect_stmt_end()?;
            }
            "assume" => {
                let mut conj = Vec::new();
                loop {
                    let neg = if matches!(st.peek().map(|t| &t.kind), Some(TokKind::Bang)) {
                        st.take()?;
                        true
                    } else {
                        false
                    };
                    let (pred, pln) = st.expect_ident("assume predicate")?;
                    st.expect_kind(&TokKind::LParen, "'('")?;
                    st.skip_nls();
                    let atom = if ASSUME_COL_PREDS.contains(&pred.as_str()) {
                        let (tn, cn, _) = st.expect_col_ref(&pred)?;
                        AssumeAtom {
                            pred,
                            negated: neg,
                            table: tn,
                            col: cn,
                            release: String::new(),
                        }
                    } else if pred == "active" {
                        let (rn, _) = st.expect_ident("release")?;
                        AssumeAtom {
                            pred,
                            negated: neg,
                            table: String::new(),
                            col: String::new(),
                            release: rn,
                        }
                    } else if pred == "soft_deleted" {
                        let (tn, _) = st.expect_ident("table")?;
                        AssumeAtom {
                            pred,
                            negated: neg,
                            table: tn,
                            col: String::new(),
                            release: String::new(),
                        }
                    } else {
                        return Err(err(pln, format!("unknown assume predicate '{pred}'")));
                    };
                    st.skip_nls();
                    st.expect_kind(&TokKind::RParen, "')'")?;
                    conj.push((pln, atom));
                    if matches!(st.peek(), Some(Tok { kind: TokKind::Ident(s), .. }) if s == "and")
                    {
                        st.take()?;
                        st.skip_nls();
                        continue;
                    }
                    break;
                }
                st.expect_stmt_end()?;
                raw_assumes.push(conj);
            }
            "check" => {
                loop {
                    let (pol, pln) = st.expect_ident("policy")?;
                    let Some(&pol_s) = ALL_POLICIES.iter().find(|&&p| p == pol) else {
                        return Err(err(pln, format!("unknown check policy '{pol}'")));
                    };
                    raw_checks.push((pln, pol_s));
                    if matches!(st.peek().map(|t| &t.kind), Some(TokKind::Comma)) {
                        st.take()?;
                        st.skip_nls();
                        continue;
                    }
                    break;
                }
                st.expect_stmt_end()?;
            }
            _ => return Err(err(ln, format!("unknown directive '{kw}'"))),
        }
        st.skip_seps();
    }

    if raw_tables.is_empty() {
        return Err("sql_migration: spec must declare at least 1 `table`".into());
    }

    // 1. Finalize tables and initial columns / FKs.
    let mut table_map_cols: HashMap<String, HashMap<String, InitialCol>> = HashMap::new();
    let mut table_sd_col: HashMap<String, Option<String>> = HashMap::new();
    for (tln, tname, cols, sd_dirs, _fks) in &raw_tables {
        let cmap: HashMap<String, InitialCol> =
            cols.iter().map(|c| (c.name.clone(), c.clone())).collect();
        let mut sd_chosen: Option<String> = None;
        for c in cols {
            if c.is_sd {
                if let Some(prev) = &sd_chosen {
                    if prev != &c.name {
                        return Err(err(
                            *tln,
                            format!(
                                "table '{tname}' marks multiple `soft_delete` columns ('{prev}', '{}')",
                                c.name
                            ),
                        ));
                    }
                }
                sd_chosen = Some(c.name.clone());
            }
        }
        let mut seen_sd_dir = HashSet::new();
        for (sln, sdc) in sd_dirs {
            if !cmap.contains_key(sdc) {
                return Err(err(
                    *sln,
                    format!("undeclared column '{sdc}' in `soft_delete` of table '{tname}'"),
                ));
            }
            if !seen_sd_dir.insert(sdc.clone()) {
                return Err(err(
                    *sln,
                    format!("duplicate `soft_delete {sdc}` directive in table '{tname}'"),
                ));
            }
            if let Some(prev) = &sd_chosen {
                if prev != sdc {
                    return Err(err(
                        *tln,
                        format!(
                            "table '{tname}' marks multiple `soft_delete` columns ('{prev}', '{sdc}')"
                        ),
                    ));
                }
            }
            sd_chosen = Some(sdc.clone());
        }
        table_map_cols.insert(tname.clone(), cmap);
        table_sd_col.insert(tname.clone(), sd_chosen);
    }

    let mut tables_list = Vec::new();
    let mut col_universe_list: Vec<(String, String)> = Vec::new();
    let mut init_col_map: HashMap<(String, String), InitialCol> = HashMap::new();
    let mut fk_universe_list: Vec<FkEdge> = Vec::new();
    let mut init_fk_indices: HashSet<usize> = HashSet::new();

    for (_tln, tname, cols, _sd_dirs, fks) in &raw_tables {
        let sd_c = table_sd_col[tname].clone();
        for c in cols {
            let nc = InitialCol {
                name: c.name.clone(),
                is_nn: c.is_nn,
                has_def: c.has_def,
                is_uq: c.is_uq,
                is_sd: sd_c.as_deref() == Some(c.name.as_str()),
            };
            col_universe_list.push((tname.clone(), c.name.clone()));
            init_col_map.insert((tname.clone(), c.name.clone()), nc);
        }
        for (fln, edge) in fks {
            if !table_map_cols[tname].contains_key(&edge.fkc) {
                return Err(err(
                    *fln,
                    format!("undeclared fk column '{}' in table '{tname}'", edge.fkc),
                ));
            }
            let Some(pt_cols) = table_map_cols.get(&edge.pt) else {
                return Err(err(
                    *fln,
                    format!("undeclared parent table '{}' in `fk`", edge.pt),
                ));
            };
            let Some(pc_info) = pt_cols.get(&edge.pc) else {
                return Err(err(
                    *fln,
                    format!("undeclared parent column {}.{} in `fk`", edge.pt, edge.pc),
                ));
            };
            if (edge.ct.as_str(), edge.fkc.as_str()) == (edge.pt.as_str(), edge.pc.as_str()) {
                return Err(err(
                    *fln,
                    format!(
                        "self-column foreign key {tname}.{} -> {}.{} is invalid",
                        edge.fkc, edge.pt, edge.pc
                    ),
                ));
            }
            if !pc_info.is_uq {
                return Err(err(
                    *fln,
                    format!(
                        "foreign key parent column {}.{} must be `pk` or `unique`",
                        edge.pt, edge.pc
                    ),
                ));
            }
            let idx = if let Some(pos) = fk_universe_list.iter().position(|e| e == edge) {
                pos
            } else {
                if fk_universe_list.len() >= MAX_TOTAL_FKS {
                    return Err(err(
                        *fln,
                        format!("total foreign keys exceed maximum {MAX_TOTAL_FKS}"),
                    ));
                }
                fk_universe_list.push(edge.clone());
                fk_universe_list.len() - 1
            };
            init_fk_indices.insert(idx);
        }
        tables_list.push(TableDecl {
            name: tname.clone(),
            soft_delete_col: sd_c,
        });
    }

    let table_by_name: BTreeMap<String, TableDecl> = tables_list
        .iter()
        .map(|t| (t.name.clone(), t.clone()))
        .collect();

    let add_col = |ln_ref: usize,
                   tn: &str,
                   cn: &str,
                   col_u: &mut Vec<(String, String)>|
     -> Result<(), String> {
        if !table_by_name.contains_key(tn) {
            return Err(err(ln_ref, format!("undeclared table '{tn}'")));
        }
        if !col_u.iter().any(|(t, c)| t == tn && c == cn) {
            if col_u.len() >= MAX_TOTAL_COLS {
                return Err(err(
                    ln_ref,
                    format!("total distinct columns across spec exceed maximum {MAX_TOTAL_COLS}"),
                ));
            }
            col_u.push((tn.to_owned(), cn.to_owned()));
        }
        Ok(())
    };

    // 2. Finalize releases & initial_release.
    let mut releases_list = Vec::new();
    for (_rln, rname, r_reads, r_writes, r_sdel, r_hdel) in raw_rel_ast {
        for (cln, tn, cn) in &r_reads {
            add_col(*cln, tn, cn, &mut col_universe_list)?;
        }
        for (cln, tn, cn) in &r_writes {
            add_col(*cln, tn, cn, &mut col_universe_list)?;
        }
        for (t_ln, tn) in &r_sdel {
            if !table_by_name.contains_key(tn) {
                return Err(err(
                    *t_ln,
                    format!("undeclared table '{tn}' in `soft_deletes`"),
                ));
            }
        }
        for (t_ln, tn) in &r_hdel {
            if !table_by_name.contains_key(tn) {
                return Err(err(
                    *t_ln,
                    format!("undeclared table '{tn}' in `hard_deletes`"),
                ));
            }
        }
        releases_list.push(ReleaseDecl {
            name: rname,
            reads: r_reads.into_iter().map(|(_, t, c)| (t, c)).collect(),
            writes: r_writes.into_iter().map(|(_, t, c)| (t, c)).collect(),
            soft_deletes: r_sdel.into_iter().map(|(_, t)| t).collect(),
            hard_deletes: r_hdel.into_iter().map(|(_, t)| t).collect(),
        });
    }

    let rel_names: HashSet<&str> = releases_list.iter().map(|r| r.name.as_str()).collect();
    let eff_init_rel = if releases_list.is_empty() {
        if initial_release.is_some() {
            return Err(err(
                init_rel_line,
                "`initial_release` cannot be specified when no `release` is declared",
            ));
        }
        None
    } else if let Some(ir) = initial_release {
        if !rel_names.contains(ir.as_str()) {
            return Err(err(
                init_rel_line,
                format!("undeclared initial_release '{ir}'"),
            ));
        }
        Some(ir)
    } else {
        Some(releases_list[0].name.clone())
    };

    // 3. Validate migration steps and expand column / FK universes.
    let mut steps_list = Vec::new();
    let mut step_lines = Vec::new();
    for (sln, step) in raw_mig_steps {
        if dialect == "mysql" {
            if step.op == "create_index" && step.concurrently {
                return Err(err(
                    sln,
                    "MySQL does not support `concurrently` in `create_index`",
                ));
            }
            if step.op == "add_fk" && step.lock_none {
                return Err(err(
                    sln,
                    "MySQL `add_fk` does not support `lock_none` (requires shared lock)",
                ));
            }
            if step.op == "add_fk" && step.not_valid {
                return Err(err(
                    sln,
                    "MySQL `add_fk` does not support `not_valid` (`NOT VALID` is PostgreSQL-only)",
                ));
            }
        } else if dialect == "postgres"
            && matches!(step.op, "set_not_null" | "create_index" | "add_fk")
            && step.lock_none
        {
            return Err(err(
                sln,
                format!(
                    "PostgreSQL `{}` does not support `lock_none` (`lock_none` is MySQL-only)",
                    step.op
                ),
            ));
        }

        match step.op {
            "start_deploy" | "complete_deploy" => {
                if !rel_names.contains(step.r1.as_str()) {
                    return Err(err(
                        sln,
                        format!("undeclared release '{}' in `{}`", step.r1, step.op),
                    ));
                }
                if !rel_names.contains(step.r2.as_str()) {
                    return Err(err(
                        sln,
                        format!("undeclared release '{}' in `{}`", step.r2, step.op),
                    ));
                }
                if step.r1 == step.r2 {
                    return Err(err(
                        sln,
                        format!(
                            "`{}` source and target release must be distinct ('{}')",
                            step.op, step.r1
                        ),
                    ));
                }
            }
            "rename_column" => {
                add_col(sln, &step.table, &step.col, &mut col_universe_list)?;
                add_col(sln, &step.table, &step.new_col, &mut col_universe_list)?;
            }
            "add_fk" => {
                add_col(sln, &step.table, &step.col, &mut col_universe_list)?;
                add_col(
                    sln,
                    &step.parent_table,
                    &step.parent_col,
                    &mut col_universe_list,
                )?;
                if (step.table.as_str(), step.col.as_str())
                    == (step.parent_table.as_str(), step.parent_col.as_str())
                {
                    return Err(err(
                        sln,
                        format!("self-column foreign key {}.{} is invalid", step.table, step.col),
                    ));
                }
                let edge = FkEdge {
                    ct: step.table.clone(),
                    fkc: step.col.clone(),
                    pt: step.parent_table.clone(),
                    pc: step.parent_col.clone(),
                    on_delete: step.on_delete.clone(),
                };
                if !fk_universe_list.contains(&edge) {
                    if fk_universe_list.len() >= MAX_TOTAL_FKS {
                        return Err(err(
                            sln,
                            format!("total foreign keys exceed maximum {MAX_TOTAL_FKS}"),
                        ));
                    }
                    fk_universe_list.push(edge);
                }
            }
            _ => {
                add_col(sln, &step.table, &step.col, &mut col_universe_list)?;
            }
        }
        steps_list.push(step);
        step_lines.push(sln);
    }

    // Fixpoint over `rename_column` steps so child FKs remain tracked under renamed column names.
    let mut fk_changed = true;
    while fk_changed {
        fk_changed = false;
        for (&sln, step) in step_lines.iter().zip(steps_list.iter()) {
            if step.op != "rename_column" {
                continue;
            }
            let snap = fk_universe_list.clone();
            for e in snap {
                if e.ct == step.table && e.fkc == step.col {
                    let derived = FkEdge {
                        ct: step.table.clone(),
                        fkc: step.new_col.clone(),
                        pt: e.pt,
                        pc: e.pc,
                        on_delete: e.on_delete,
                    };
                    if !fk_universe_list.contains(&derived) {
                        if fk_universe_list.len() >= MAX_FK_UNIVERSE {
                            return Err(err(
                                sln,
                                format!(
                                    "derived foreign key universe exceeds maximum {MAX_FK_UNIVERSE}"
                                ),
                            ));
                        }
                        fk_universe_list.push(derived);
                        fk_changed = true;
                    }
                }
            }
        }
    }

    let col_set: HashSet<(&str, &str)> = col_universe_list
        .iter()
        .map(|(t, c)| (t.as_str(), c.as_str()))
        .collect();

    // 4. Validate assumes.
    let mut assumes_list = Vec::new();
    let mut assume_sd_tables = HashSet::new();
    for conj in raw_assumes {
        let mut atoms_out = Vec::new();
        for (aln, atom) in conj {
            if ASSUME_COL_PREDS.contains(&atom.pred.as_str()) {
                if !table_by_name.contains_key(&atom.table) {
                    return Err(err(
                        aln,
                        format!("undeclared table '{}' in `assume`", atom.table),
                    ));
                }
                if !col_set.contains(&(atom.table.as_str(), atom.col.as_str())) {
                    return Err(err(
                        aln,
                        format!("unknown column {}.{} in `assume`", atom.table, atom.col),
                    ));
                }
            } else if atom.pred == "active" {
                if !rel_names.contains(atom.release.as_str()) {
                    return Err(err(
                        aln,
                        format!(
                            "undeclared release '{}' in `assume active(...)`",
                            atom.release
                        ),
                    ));
                }
            } else if atom.pred == "soft_deleted" {
                if !table_by_name.contains_key(&atom.table) {
                    return Err(err(
                        aln,
                        format!(
                            "undeclared table '{}' in `assume soft_deleted(...)`",
                            atom.table
                        ),
                    ));
                }
                assume_sd_tables.insert(atom.table.clone());
            }
            atoms_out.push(atom);
        }
        assumes_list.push(atoms_out);
    }

    // 5. Validate checks.
    let checks: Vec<&'static str> = if raw_checks.is_empty() {
        ALL_POLICIES.to_vec()
    } else {
        let mut seen_pols = HashSet::new();
        for (cln, pol) in raw_checks {
            if !seen_pols.insert(pol) {
                return Err(err(cln, format!("duplicate policy '{pol}' in `check`")));
            }
        }
        ALL_POLICIES
            .iter()
            .copied()
            .filter(|p| seen_pols.contains(p))
            .collect()
    };

    // 6. Soft-delete tables universe.
    let rel_sdel_tables: HashSet<&str> = releases_list
        .iter()
        .flat_map(|r| r.soft_deletes.iter().map(String::as_str))
        .collect();
    let sd_tables: Vec<String> = tables_list
        .iter()
        .filter(|t| {
            t.soft_delete_col.is_some()
                || rel_sdel_tables.contains(t.name.as_str())
                || assume_sd_tables.contains(&t.name)
        })
        .map(|t| t.name.clone())
        .collect();

    let has_sdel_traffic = releases_list.iter().any(|r| !r.soft_deletes.is_empty());
    let extra_post = if !releases_list.is_empty() && (allow_rollback || has_sdel_traffic) {
        2
    } else if !releases_list.is_empty() {
        1
    } else {
        0
    };
    let min_horizon = steps_list.len() + extra_post;
    let eff_horizon = if let Some(h) = horizon {
        if h < min_horizon {
            let mut detail_parts = Vec::new();
            if !releases_list.is_empty() {
                detail_parts.push("post-migration release traffic");
                if allow_rollback {
                    detail_parts.push("rollback");
                }
                if has_sdel_traffic {
                    detail_parts.push("soft-delete traffic");
                }
            }
            let extra_desc = if detail_parts.is_empty() {
                String::new()
            } else {
                format!(" plus {}", detail_parts.join(" + "))
            };
            return Err(err(
                horizon_line,
                format!(
                    "horizon {h} is too short for {} migration step(s){extra_desc}: \
                     minimum execution lower bound is {min_horizon} \
                     (deeper interleavings may require a larger horizon, or omit `horizon` to use default {})",
                    steps_list.len(),
                    steps_list.len() + 4
                ),
            ));
        }
        h
    } else {
        steps_list.len() + 4
    };

    Ok(SqlMigSpec {
        dialect,
        horizon: eff_horizon,
        table_by_name,
        releases: releases_list,
        initial_release: eff_init_rel,
        allow_rollback,
        steps: steps_list,
        col_universe: col_universe_list,
        init_col_map,
        fk_universe: fk_universe_list,
        init_fk_indices,
        sd_tables,
        assumes: assumes_list,
        checks,
    })
}

fn col_suf(t: &str, c: &str) -> String {
    format!("{}_{}__{}", t.len(), t, c)
}

fn iff(next_var: &str, expr: &str) -> String {
    format!("(next.{next_var} <-> ({expr}))")
}

fn ite_const(cond_var: &str, cur_var: &str, new_const: bool) -> String {
    if new_const {
        format!("({cur_var} or not {cond_var})")
    } else {
        format!("({cond_var} and {cur_var})")
    }
}

fn disj(terms: &[String]) -> String {
    match terms {
        [] => "false".into(),
        [one] => one.clone(),
        many => format!("({})", many.join(" or ")),
    }
}

fn xry_assume_atom(atom: &AssumeAtom, fk_universe: &[FkEdge]) -> String {
    let base = match atom.pred.as_str() {
        "active" => format!("rel_active_{}", atom.release),
        "soft_deleted" => format!("tbl_sd_{}", atom.table),
        "fk_active" | "fk_valid" => {
            let prefix = if atom.pred == "fk_active" {
                "fk_act"
            } else {
                "fk_val"
            };
            let terms: Vec<String> = fk_universe
                .iter()
                .enumerate()
                .filter(|(_, e)| e.ct == atom.table && e.fkc == atom.col)
                .map(|(k, _)| format!("{prefix}_{k}"))
                .collect();
            disj(&terms)
        }
        other => {
            let s = col_suf(&atom.table, &atom.col);
            let p = match other {
                "col_exists" => "col_ex",
                "has_null" => "col_null",
                "not_null" => "col_nn",
                "has_default" => "col_def",
                "is_unique" => "col_uq",
                "check_nn" => "col_chknn",
                "check_valid" => "col_chkval",
                _ => unreachable!("unknown assume pred {other}"),
            };
            format!("{p}_{s}")
        }
    };
    if atom.negated {
        format!("(not {base})")
    } else {
        base
    }
}

/// Lower a `.sqlm` specification into `.xry` IR (`mode bmc`).
pub fn translate(text: &str) -> Result<String, String> {
    let spec = parse_sqlm(text)?;
    let num_mig = spec.steps.len();
    let has_rb_var = spec.allow_rollback && !spec.releases.is_empty();

    let mut lines: Vec<String> = vec![
        "mode bmc".into(),
        format!("steps {}", spec.horizon),
        format!("int mig_pc 0..{num_mig}"),
    ];
    if has_rb_var {
        let mut vals = vec!["rel_none".to_owned()];
        vals.extend(spec.releases.iter().map(|r| format!("rel_{}", r.name)));
        lines.push(format!("enum prev_rel = {}", vals.join(" | ")));
    }

    for pol in ALL_POLICIES {
        lines.push(format!("var {}", policy_to_err(pol)));
    }
    for r in &spec.releases {
        lines.push(format!("var rel_active_{}", r.name));
    }
    for tn in &spec.sd_tables {
        lines.push(format!("var tbl_sd_{tn}"));
    }
    for (tn, cn) in &spec.col_universe {
        let s = col_suf(tn, cn);
        for pref in [
            "col_ex",
            "col_nn",
            "col_def",
            "col_uq",
            "col_null",
            "col_chknn",
            "col_chkval",
        ] {
            lines.push(format!("var {pref}_{s}"));
        }
    }
    for k in 0..spec.fk_universe.len() {
        lines.push(format!("var fk_act_{k}"));
        lines.push(format!("var fk_val_{k}"));
    }

    // Initial state
    lines.push("init mig_pc==0".into());
    if has_rb_var {
        lines.push("init prev_rel==rel_none".into());
    }
    for pol in ALL_POLICIES {
        lines.push(format!("init not {}", policy_to_err(pol)));
    }
    for r in &spec.releases {
        if spec.initial_release.as_deref() == Some(r.name.as_str()) {
            lines.push(format!("init rel_active_{}", r.name));
        } else {
            lines.push(format!("init not rel_active_{}", r.name));
        }
    }
    for tn in &spec.sd_tables {
        lines.push(format!("init not tbl_sd_{tn}"));
    }
    for (tn, cn) in &spec.col_universe {
        let s = col_suf(tn, cn);
        if let Some(ic) = spec.init_col_map.get(&(tn.clone(), cn.clone())) {
            lines.push(format!("init col_ex_{s}"));
            lines.push(if ic.is_nn {
                format!("init col_nn_{s}")
            } else {
                format!("init not col_nn_{s}")
            });
            lines.push(if ic.has_def {
                format!("init col_def_{s}")
            } else {
                format!("init not col_def_{s}")
            });
            lines.push(if ic.is_uq {
                format!("init col_uq_{s}")
            } else {
                format!("init not col_uq_{s}")
            });
            let has_init_null = !ic.is_nn && !ic.has_def;
            lines.push(if has_init_null {
                format!("init col_null_{s}")
            } else {
                format!("init not col_null_{s}")
            });
        } else {
            for pref in ["col_ex", "col_nn", "col_def", "col_uq", "col_null"] {
                lines.push(format!("init not {pref}_{s}"));
            }
        }
        lines.push(format!("init not col_chknn_{s}"));
        lines.push(format!("init not col_chkval_{s}"));
    }
    for k in 0..spec.fk_universe.len() {
        if spec.init_fk_indices.contains(&k) {
            lines.push(format!("init fk_act_{k}"));
            lines.push(format!("init fk_val_{k}"));
        } else {
            lines.push(format!("init not fk_act_{k}"));
            lines.push(format!("init not fk_val_{k}"));
        }
    }

    // Assumptions
    for conj in &spec.assumes {
        let expr = conj
            .iter()
            .map(|a| xry_assume_atom(a, &spec.fk_universe))
            .collect::<Vec<_>>()
            .join(" and ");
        lines.push(format!("rule {expr}"));
    }

    // Actions
    let mut action_lines = Vec::new();
    for (idx, step) in spec.steps.iter().enumerate() {
        let mut guard = format!("mig_pc=={idx}");
        let mut eff = vec![format!("next.mig_pc=={}", idx + 1)];
        match step.op {
            "add_column" => {
                let s = col_suf(&step.table, &step.col);
                let ex = format!("col_ex_{s}");
                eff.push(iff("err_rw", &format!("err_rw or {ex}")));
                if step.is_nn && !step.has_def {
                    eff.push(iff(
                        "err_null_constraint",
                        &format!("err_null_constraint or not {ex}"),
                    ));
                }
                if step.is_uq {
                    eff.push(iff(
                        "err_blocking_lock",
                        &format!("err_blocking_lock or not {ex}"),
                    ));
                }
                eff.push(format!("next.col_ex_{s}"));
                eff.push(iff(
                    &format!("col_nn_{s}"),
                    &ite_const(&ex, &format!("col_nn_{s}"), step.is_nn),
                ));
                eff.push(iff(
                    &format!("col_def_{s}"),
                    &ite_const(&ex, &format!("col_def_{s}"), step.has_def),
                ));
                eff.push(iff(
                    &format!("col_uq_{s}"),
                    &ite_const(&ex, &format!("col_uq_{s}"), step.is_uq),
                ));
                eff.push(iff(
                    &format!("col_null_{s}"),
                    &ite_const(&ex, &format!("col_null_{s}"), !step.has_def),
                ));
                eff.push(iff(
                    &format!("col_chknn_{s}"),
                    &ite_const(&ex, &format!("col_chknn_{s}"), false),
                ));
                eff.push(iff(
                    &format!("col_chkval_{s}"),
                    &ite_const(&ex, &format!("col_chkval_{s}"), false),
                ));
            }
            "drop_column" => {
                let s = col_suf(&step.table, &step.col);
                eff.push(iff("err_rw", &format!("err_rw or not col_ex_{s}")));
                let pfks: Vec<String> = spec
                    .fk_universe
                    .iter()
                    .enumerate()
                    .filter(|(_, e)| e.pt == step.table && e.pc == step.col)
                    .map(|(k, _)| format!("fk_act_{k}"))
                    .collect();
                if !pfks.is_empty() {
                    eff.push(iff(
                        "err_fk_integrity",
                        &format!("err_fk_integrity or {}", disj(&pfks)),
                    ));
                }
                for attr in [
                    "col_ex",
                    "col_nn",
                    "col_def",
                    "col_uq",
                    "col_null",
                    "col_chknn",
                    "col_chkval",
                ] {
                    eff.push(format!("not next.{attr}_{s}"));
                }
                for (k, e) in spec.fk_universe.iter().enumerate() {
                    if e.ct == step.table && e.fkc == step.col {
                        eff.push(format!("not next.fk_act_{k}"));
                        eff.push(format!("not next.fk_val_{k}"));
                    }
                }
            }
            "rename_column" => {
                let s_old = col_suf(&step.table, &step.col);
                let s_new = col_suf(&step.table, &step.new_col);
                let ok = format!("(col_ex_{s_old} and not col_ex_{s_new})");
                eff.push(iff(
                    "err_rw",
                    &format!("err_rw or not col_ex_{s_old} or col_ex_{s_new}"),
                ));
                let pfks: Vec<String> = spec
                    .fk_universe
                    .iter()
                    .enumerate()
                    .filter(|(_, e)| e.pt == step.table && e.pc == step.col)
                    .map(|(k, _)| format!("fk_act_{k}"))
                    .collect();
                if !pfks.is_empty() {
                    eff.push(iff(
                        "err_fk_integrity",
                        &format!("err_fk_integrity or ({ok} and {})", disj(&pfks)),
                    ));
                }
                eff.push(iff(
                    &format!("col_ex_{s_old}"),
                    &format!("not {ok} and col_ex_{s_old}"),
                ));
                eff.push(iff(
                    &format!("col_ex_{s_new}"),
                    &format!("{ok} or col_ex_{s_new}"),
                ));
                for attr in [
                    "col_nn",
                    "col_def",
                    "col_uq",
                    "col_null",
                    "col_chknn",
                    "col_chkval",
                ] {
                    eff.push(iff(
                        &format!("{attr}_{s_old}"),
                        &format!("not {ok} and {attr}_{s_old}"),
                    ));
                    eff.push(iff(
                        &format!("{attr}_{s_new}"),
                        &format!("({ok} and {attr}_{s_old}) or (not {ok} and {attr}_{s_new})"),
                    ));
                }
                let mut fk_src_for_new: HashMap<usize, usize> = HashMap::new();
                for (k_old, e) in spec.fk_universe.iter().enumerate() {
                    if e.ct == step.table && e.fkc == step.col {
                        let derived = FkEdge {
                            ct: step.table.clone(),
                            fkc: step.new_col.clone(),
                            pt: e.pt.clone(),
                            pc: e.pc.clone(),
                            on_delete: e.on_delete.clone(),
                        };
                        let k_new = spec
                            .fk_universe
                            .iter()
                            .position(|x| x == &derived)
                            .expect("derived FK in fk_universe");
                        fk_src_for_new.insert(k_new, k_old);
                    }
                }
                for (k, e) in spec.fk_universe.iter().enumerate() {
                    if let Some(&k_old) = fk_src_for_new.get(&k) {
                        eff.push(iff(
                            &format!("fk_act_{k}"),
                            &format!("({ok} and fk_act_{k_old}) or (not {ok} and fk_act_{k})"),
                        ));
                        eff.push(iff(
                            &format!("fk_val_{k}"),
                            &format!("({ok} and fk_val_{k_old}) or (not {ok} and fk_val_{k})"),
                        ));
                    } else if (e.ct == step.table && e.fkc == step.col)
                        || (e.ct == step.table && e.fkc == step.new_col)
                    {
                        eff.push(iff(
                            &format!("fk_act_{k}"),
                            &format!("not {ok} and fk_act_{k}"),
                        ));
                        eff.push(iff(
                            &format!("fk_val_{k}"),
                            &format!("not {ok} and fk_val_{k}"),
                        ));
                    }
                }
            }
            "backfill" => {
                let s = col_suf(&step.table, &step.col);
                eff.push(iff("err_rw", &format!("err_rw or not col_ex_{s}")));
                eff.push(iff(
                    &format!("col_null_{s}"),
                    &format!("not col_ex_{s} and col_null_{s}"),
                ));
            }
            "set_default" => {
                let s = col_suf(&step.table, &step.col);
                eff.push(iff("err_rw", &format!("err_rw or not col_ex_{s}")));
                eff.push(iff(
                    &format!("col_def_{s}"),
                    &format!("col_def_{s} or col_ex_{s}"),
                ));
            }
            "drop_default" => {
                let s = col_suf(&step.table, &step.col);
                eff.push(iff("err_rw", &format!("err_rw or not col_ex_{s}")));
                eff.push(iff(
                    &format!("col_def_{s}"),
                    &format!("not col_ex_{s} and col_def_{s}"),
                ));
            }
            "add_check_not_null" => {
                let s = col_suf(&step.table, &step.col);
                eff.push(iff("err_rw", &format!("err_rw or not col_ex_{s}")));
                eff.push(iff(
                    &format!("col_chknn_{s}"),
                    &format!("col_chknn_{s} or col_ex_{s}"),
                ));
                if step.not_valid {
                    eff.push(iff(
                        &format!("col_chkval_{s}"),
                        &format!("not col_ex_{s} and col_chkval_{s}"),
                    ));
                } else {
                    eff.push(iff(
                        "err_null_constraint",
                        &format!("err_null_constraint or (col_ex_{s} and col_null_{s})"),
                    ));
                    eff.push(iff(
                        &format!("col_chkval_{s}"),
                        &format!(
                            "(col_ex_{s} and not col_null_{s}) or (not col_ex_{s} and col_chkval_{s})"
                        ),
                    ));
                    if spec.dialect == "postgres" {
                        eff.push(iff(
                            "err_blocking_lock",
                            &format!("err_blocking_lock or col_ex_{s}"),
                        ));
                    }
                }
            }
            "validate_check" => {
                let s = col_suf(&step.table, &step.col);
                eff.push(iff("err_rw", &format!("err_rw or not col_ex_{s}")));
                eff.push(iff(
                    "err_null_constraint",
                    &format!(
                        "err_null_constraint or (col_ex_{s} and (not col_chknn_{s} or col_null_{s}))"
                    ),
                ));
                eff.push(iff(
                    &format!("col_chkval_{s}"),
                    &format!(
                        "col_chkval_{s} or (col_ex_{s} and col_chknn_{s} and not col_null_{s})"
                    ),
                ));
            }
            "set_not_null" => {
                let s = col_suf(&step.table, &step.col);
                eff.push(iff("err_rw", &format!("err_rw or not col_ex_{s}")));
                eff.push(iff(
                    "err_null_constraint",
                    &format!("err_null_constraint or (col_ex_{s} and col_null_{s})"),
                ));
                eff.push(iff(
                    &format!("col_nn_{s}"),
                    &format!("col_nn_{s} or (col_ex_{s} and not col_null_{s})"),
                ));
                if spec.dialect == "postgres" {
                    eff.push(iff(
                        "err_blocking_lock",
                        &format!(
                            "err_blocking_lock or (col_ex_{s} and not (col_chknn_{s} and col_chkval_{s}))"
                        ),
                    ));
                } else if spec.dialect == "mysql" && !step.lock_none {
                    eff.push(iff(
                        "err_blocking_lock",
                        &format!("err_blocking_lock or col_ex_{s}"),
                    ));
                }
            }
            "drop_not_null" => {
                let s = col_suf(&step.table, &step.col);
                eff.push(iff("err_rw", &format!("err_rw or not col_ex_{s}")));
                for pref in ["col_nn", "col_chknn", "col_chkval"] {
                    eff.push(iff(
                        &format!("{pref}_{s}"),
                        &format!("not col_ex_{s} and {pref}_{s}"),
                    ));
                }
            }
            "create_index" => {
                let s = col_suf(&step.table, &step.col);
                eff.push(iff("err_rw", &format!("err_rw or not col_ex_{s}")));
                if step.is_uq {
                    eff.push(iff(
                        &format!("col_uq_{s}"),
                        &format!("col_uq_{s} or col_ex_{s}"),
                    ));
                }
                if (spec.dialect == "postgres" && !step.concurrently)
                    || (spec.dialect == "mysql" && !step.lock_none)
                {
                    eff.push(iff(
                        "err_blocking_lock",
                        &format!("err_blocking_lock or col_ex_{s}"),
                    ));
                }
            }
            "add_fk" => {
                let edge = FkEdge {
                    ct: step.table.clone(),
                    fkc: step.col.clone(),
                    pt: step.parent_table.clone(),
                    pc: step.parent_col.clone(),
                    on_delete: step.on_delete.clone(),
                };
                let k0 = spec
                    .fk_universe
                    .iter()
                    .position(|x| x == &edge)
                    .expect("FK in fk_universe");
                let sc = col_suf(&step.table, &step.col);
                let sp = col_suf(&step.parent_table, &step.parent_col);
                let fk_ok = format!("(col_ex_{sc} and col_ex_{sp} and col_uq_{sp})");
                eff.push(iff(
                    "err_fk_integrity",
                    &format!("err_fk_integrity or not {fk_ok}"),
                ));
                eff.push(format!("next.fk_act_{k0}"));
                eff.push(if step.not_valid {
                    format!("not next.fk_val_{k0}")
                } else {
                    format!("next.fk_val_{k0}")
                });
                for (k, e) in spec.fk_universe.iter().enumerate() {
                    if e.ct == step.table && e.fkc == step.col && k != k0 {
                        eff.push(format!("not next.fk_act_{k}"));
                        eff.push(format!("not next.fk_val_{k}"));
                    }
                }
                if (spec.dialect == "postgres" && !step.not_valid) || spec.dialect == "mysql" {
                    eff.push("next.err_blocking_lock".into());
                }
            }
            "validate_fk" => {
                let c_fks: Vec<usize> = spec
                    .fk_universe
                    .iter()
                    .enumerate()
                    .filter(|(_, e)| e.ct == step.table && e.fkc == step.col)
                    .map(|(k, _)| k)
                    .collect();
                if c_fks.is_empty() {
                    eff.push("next.err_fk_integrity".into());
                } else {
                    let none_act = c_fks
                        .iter()
                        .map(|k| format!("not fk_act_{k}"))
                        .collect::<Vec<_>>()
                        .join(" and ");
                    eff.push(iff(
                        "err_fk_integrity",
                        &format!("err_fk_integrity or ({none_act})"),
                    ));
                    for k in c_fks {
                        eff.push(iff(
                            &format!("fk_val_{k}"),
                            &format!("fk_val_{k} or fk_act_{k}"),
                        ));
                    }
                }
            }
            "drop_fk" => {
                for (k, e) in spec.fk_universe.iter().enumerate() {
                    if e.ct == step.table && e.fkc == step.col {
                        eff.push(format!("not next.fk_act_{k}"));
                        eff.push(format!("not next.fk_val_{k}"));
                    }
                }
            }
            "start_deploy" => {
                guard = format!("mig_pc=={idx} and rel_active_{}", step.r1);
                eff.push(format!("next.rel_active_{}", step.r2));
                if has_rb_var {
                    eff.push(format!("next.prev_rel==rel_{}", step.r1));
                }
            }
            "complete_deploy" => {
                guard = format!(
                    "mig_pc=={idx} and rel_active_{} and rel_active_{}",
                    step.r1, step.r2
                );
                eff.push(format!("not next.rel_active_{}", step.r1));
            }
            other => unreachable!("unknown op {other}"),
        }
        action_lines.push(format!("action act_mig_{idx}: {guard} => {}", eff.join(" and ")));
    }

    // Concurrent application traffic actions
    let sd_table_set: HashSet<&str> = spec.sd_tables.iter().map(String::as_str).collect();
    for r in &spec.releases {
        let r_guard = format!("rel_active_{}", r.name);

        // app_read_<r>
        let mut read_eff = Vec::new();
        let miss_reads: Vec<String> = r
            .reads
            .iter()
            .map(|(tn, cn)| format!("not col_ex_{}", col_suf(tn, cn)))
            .collect();
        if !miss_reads.is_empty() {
            read_eff.push(iff("err_rw", &format!("err_rw or {}", disj(&miss_reads))));
        }
        let read_set: HashSet<(&str, &str)> = r
            .reads
            .iter()
            .map(|(t, c)| (t.as_str(), c.as_str()))
            .collect();
        let mut read_tables: Vec<&str> = Vec::new();
        for (tn, _) in &r.reads {
            if !read_tables.contains(&tn.as_str()) {
                read_tables.push(tn.as_str());
            }
        }
        let mut sd_orphan_terms = Vec::new();
        for tn in read_tables {
            for (k, e) in spec.fk_universe.iter().enumerate() {
                if e.ct == tn && sd_table_set.contains(e.pt.as_str()) {
                    let pt_sd = spec.table_by_name[&e.pt].soft_delete_col.as_deref();
                    if pt_sd.is_none_or(|c| !read_set.contains(&(e.pt.as_str(), c))) {
                        sd_orphan_terms.push(format!("(fk_act_{k} and tbl_sd_{})", e.pt));
                    }
                }
            }
        }
        if !sd_orphan_terms.is_empty() {
            read_eff.push(iff(
                "err_soft_delete",
                &format!("err_soft_delete or {}", disj(&sd_orphan_terms)),
            ));
        }
        action_lines.push(format!(
            "action act_read_{}: {r_guard} => {}",
            r.name,
            if read_eff.is_empty() {
                "true".into()
            } else {
                read_eff.join(" and ")
            }
        ));

        // app_write_<r>
        let mut write_eff = Vec::new();
        let write_set: HashSet<(&str, &str)> = r
            .writes
            .iter()
            .map(|(t, c)| (t.as_str(), c.as_str()))
            .collect();
        let mut written_tables: Vec<&str> = Vec::new();
        for (tn, _) in &r.writes {
            if !written_tables.contains(&tn.as_str()) {
                written_tables.push(tn.as_str());
            }
        }
        let mut write_rw_bad: Vec<String> = r
            .writes
            .iter()
            .map(|(tn, cn)| format!("not col_ex_{}", col_suf(tn, cn)))
            .collect();
        for tn in written_tables {
            for (ut, uc) in &spec.col_universe {
                if ut == tn && !write_set.contains(&(ut.as_str(), uc.as_str())) {
                    let s = col_suf(ut, uc);
                    write_rw_bad.push(format!(
                        "(col_ex_{s} and (col_nn_{s} or col_chknn_{s}) and not col_def_{s})"
                    ));
                    write_eff.push(iff(
                        &format!("col_null_{s}"),
                        &format!(
                            "col_null_{s} or (col_ex_{s} and not col_def_{s} and not col_nn_{s} and not col_chknn_{s})"
                        ),
                    ));
                }
            }
        }
        if !write_rw_bad.is_empty() {
            write_eff.insert(
                0,
                iff("err_rw", &format!("err_rw or {}", disj(&write_rw_bad))),
            );
        }
        action_lines.push(format!(
            "action act_write_{}: {r_guard} => {}",
            r.name,
            if write_eff.is_empty() {
                "true".into()
            } else {
                write_eff.join(" and ")
            }
        ));

        // app_soft_delete_<r>_<t>
        for tn in &r.soft_deletes {
            let act_sd_name = format!("act_sdel_{}_{}__{tn}", r.name.len(), r.name);
            let sd_col = spec.table_by_name[tn].soft_delete_col.as_deref();
            let sd_eff = if let Some(sdc) = sd_col {
                let s_sd = col_suf(tn, sdc);
                let mut v = vec![
                    iff("err_rw", &format!("err_rw or not col_ex_{s_sd}")),
                    iff(
                        &format!("tbl_sd_{tn}"),
                        &format!("tbl_sd_{tn} or col_ex_{s_sd}"),
                    ),
                ];
                let casc_fks: Vec<String> = spec
                    .fk_universe
                    .iter()
                    .enumerate()
                    .filter(|(_, e)| e.pt == *tn && e.on_delete == "cascade")
                    .map(|(k, _)| format!("fk_act_{k}"))
                    .collect();
                if !casc_fks.is_empty() {
                    v.push(iff(
                        "err_soft_delete",
                        &format!(
                            "err_soft_delete or (col_ex_{s_sd} and {})",
                            disj(&casc_fks)
                        ),
                    ));
                }
                v
            } else {
                vec!["next.err_rw".into()]
            };
            action_lines.push(format!("action {act_sd_name}: {r_guard} => {}", sd_eff.join(" and ")));
        }

        // app_hard_delete_<r>_<t>
        for tn in &r.hard_deletes {
            let act_hd_name = format!("act_hdel_{}_{}__{tn}", r.name.len(), r.name);
            let mut hd_eff = Vec::new();
            let mut hd_bad = Vec::new();
            let mut set_null_by_col: BTreeMap<(String, String), Vec<usize>> = BTreeMap::new();
            for (k, e) in spec.fk_universe.iter().enumerate() {
                if e.pt != *tn {
                    continue;
                }
                if e.on_delete == "restrict" {
                    hd_bad.push(format!("fk_act_{k}"));
                } else if e.on_delete == "set_null" {
                    let sfk = col_suf(&e.ct, &e.fkc);
                    hd_bad.push(format!("(fk_act_{k} and (col_nn_{sfk} or col_chknn_{sfk}))"));
                    set_null_by_col
                        .entry((e.ct.clone(), e.fkc.clone()))
                        .or_default()
                        .push(k);
                }
            }
            if !hd_bad.is_empty() {
                hd_eff.push(iff(
                    "err_fk_integrity",
                    &format!("err_fk_integrity or {}", disj(&hd_bad)),
                ));
            }
            for ((ct, fkc), ks) in set_null_by_col {
                let sfk = col_suf(&ct, &fkc);
                let act_terms: Vec<String> = ks.iter().map(|k| format!("fk_act_{k}")).collect();
                hd_eff.push(iff(
                    &format!("col_null_{sfk}"),
                    &format!(
                        "col_null_{sfk} or ({} and col_ex_{sfk} and not col_nn_{sfk} and not col_chknn_{sfk})",
                        disj(&act_terms)
                    ),
                ));
            }
            action_lines.push(format!(
                "action {act_hd_name}: {r_guard} => {}",
                if hd_eff.is_empty() {
                    "true".into()
                } else {
                    hd_eff.join(" and ")
                }
            ));
        }
    }

    if has_rb_var {
        let mut rb_eff: Vec<String> = spec
            .releases
            .iter()
            .map(|r| iff(&format!("rel_active_{}", r.name), &format!("prev_rel==rel_{}", r.name)))
            .collect();
        rb_eff.push("next.prev_rel==rel_none".into());
        action_lines.push(format!(
            "action act_rollback: mig_pc > 0 and prev_rel!=rel_none => {}",
            rb_eff.join(" and ")
        ));
    }

    if action_lines.is_empty() {
        lines.push("trans false".into());
    } else {
        lines.extend(action_lines);
    }

    for pol in spec.checks {
        lines.push(format!("forbid {}", policy_to_err(pol)));
    }

    Ok(lines.join("\n") + "\n")
}
