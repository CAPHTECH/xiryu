//! Path B: Independent character-by-character `.sqlm` parser and 1-step symbolic semantics
//! producing `crate::tv::BSemantics` directly from `domains/sql_migration/spec.md`.
//!
//! Strictly isolated from `translator.rs` (Path A): shares NO AST, IR, lexer, parser, or helpers.
//! Ports `domains/sql_migration/reference.py` (`_parse_program` + `semantics`).

use std::collections::{BTreeMap, HashMap, HashSet};

use crate::cnf::{DeclKind, Mode, Val};
use crate::tv::{BExpr, BSemantics, BTransition, BVar};

const DIALECTS: [&str; 2] = ["postgres", "mysql"];
const POLICIES: [&str; 5] = [
    "read_write_safety",
    "backfill_safety",
    "zero_downtime_lock",
    "fk_integrity",
    "soft_delete_integrity",
];

fn err_var_for(p: &str) -> &'static str {
    match p {
        "read_write_safety" => "err_rw",
        "backfill_safety" => "err_null_constraint",
        "zero_downtime_lock" => "err_blocking_lock",
        "fk_integrity" => "err_fk_integrity",
        "soft_delete_integrity" => "err_soft_delete",
        _ => unreachable!(),
    }
}

const CAP_HORIZON: usize = 32;
const CAP_TABLES: usize = 4;
const CAP_COLS_PER_TABLE: usize = 6;
const CAP_TOTAL_COLS: usize = 12;
const CAP_RELEASES: usize = 4;
const CAP_RAW_STEPS: usize = 12;
const CAP_TOTAL_FKS: usize = 6;
const CAP_FK_UNIVERSE: usize = 12;

const COL_MOD_KWS: [&str; 6] = ["pk", "not_null", "nullable", "default", "unique", "soft_delete"];
const ADD_MOD_KWS: [&str; 4] = ["nullable", "not_null", "default", "unique"];
const OD_KWS: [&str; 3] = ["cascade", "restrict", "set_null"];
const MIG_STMT_KWS: [&str; 17] = [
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
const ASSUME_COL_KWS: [&str; 9] = [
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
enum LexItem {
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
    Arrow,
    Num(usize),
    Word(String),
    EndLine,
}

impl LexItem {
    fn show(&self) -> String {
        match self {
            LexItem::LBrace => "'{'".into(),
            LexItem::RBrace => "'}'".into(),
            LexItem::LBrack => "'['".into(),
            LexItem::RBrack => "']'".into(),
            LexItem::LParen => "'('".into(),
            LexItem::RParen => "')'".into(),
            LexItem::Comma => "','".into(),
            LexItem::Colon => "':'".into(),
            LexItem::Dot => "'.'".into(),
            LexItem::Bang => "'!'".into(),
            LexItem::Semi => "';'".into(),
            LexItem::Arrow => "'->'".into(),
            LexItem::Num(n) => n.to_string(),
            LexItem::Word(w) => format!("'{w}'"),
            LexItem::EndLine => "'\\n'".into(),
        }
    }
}

fn is_alpha_or_us(ch: char) -> bool {
    ch.is_ascii_alphabetic() || ch == '_'
}

fn is_alnum_or_us(ch: char) -> bool {
    ch.is_ascii_alphanumeric() || ch == '_'
}

fn scan_tokens(text: &str) -> Result<Vec<(LexItem, usize)>, String> {
    let mut out = Vec::new();
    for (idx, mut raw) in text.split('\n').enumerate() {
        let ln = idx + 1;
        if let Some(s) = raw.strip_suffix('\r') {
            raw = s;
        }
        let chars: Vec<char> = raw.chars().collect();
        for &ch in &chars {
            let code = ch as u32;
            if (code < 32 && ch != '\t')
                || matches!(ch, '\x7f' | '\u{0085}' | '\u{2028}' | '\u{2029}')
            {
                return Err(format!("line {ln}: disallowed control character U+{code:04X}"));
            }
        }
        let n = chars.len();
        let mut i = 0;
        let mut line_has = false;
        while i < n {
            let ch = chars[i];
            if ch == ' ' || ch == '\t' {
                i += 1;
                continue;
            }
            if ch == '#' {
                break;
            }
            if ch == '-' {
                if i + 1 < n && chars[i + 1] == '-' {
                    break;
                }
                if i + 1 < n && chars[i + 1] == '>' {
                    out.push((LexItem::Arrow, ln));
                    line_has = true;
                    i += 2;
                    continue;
                }
                return Err(format!("line {ln}: unexpected '-'"));
            }
            let single = match ch {
                '{' => Some(LexItem::LBrace),
                '}' => Some(LexItem::RBrace),
                '[' => Some(LexItem::LBrack),
                ']' => Some(LexItem::RBrack),
                '(' => Some(LexItem::LParen),
                ')' => Some(LexItem::RParen),
                ',' => Some(LexItem::Comma),
                ':' => Some(LexItem::Colon),
                '.' => Some(LexItem::Dot),
                '!' => Some(LexItem::Bang),
                ';' => Some(LexItem::Semi),
                _ => None,
            };
            if let Some(tok) = single {
                out.push((tok, ln));
                line_has = true;
                i += 1;
                continue;
            }
            if ch.is_ascii_digit() {
                let mut j = i + 1;
                while j < n && chars[j].is_ascii_digit() {
                    j += 1;
                }
                let s: String = chars[i..j].iter().collect();
                if s.len() > 1 && s.starts_with('0') {
                    return Err(format!("line {ln}: leading zeros in integer '{s}'"));
                }
                let v: usize = s
                    .parse()
                    .map_err(|_| format!("line {ln}: integer overflow '{s}'"))?;
                out.push((LexItem::Num(v), ln));
                line_has = true;
                i = j;
                continue;
            }
            if is_alpha_or_us(ch) {
                let mut j = i + 1;
                while j < n && is_alnum_or_us(chars[j]) {
                    j += 1;
                }
                let w: String = chars[i..j].iter().collect();
                out.push((LexItem::Word(w), ln));
                line_has = true;
                i = j;
                continue;
            }
            return Err(format!("line {ln}: unexpected character {ch:?}"));
        }
        if line_has {
            out.push((LexItem::EndLine, ln));
        }
    }
    Ok(out)
}

struct Cursor {
    toks: Vec<(LexItem, usize)>,
    idx: usize,
}

impl Cursor {
    fn cur_line(&self) -> usize {
        self.toks
            .get(self.idx)
            .or_else(|| self.toks.last())
            .map_or(1, |x| x.1)
    }

    fn peek(&self) -> Option<&(LexItem, usize)> {
        self.toks.get(self.idx)
    }

    fn pop(&mut self) -> Result<(LexItem, usize), String> {
        if self.idx >= self.toks.len() {
            return Err(format!("line {}: unexpected end of input", self.cur_line()));
        }
        let item = self.toks[self.idx].clone();
        self.idx += 1;
        Ok(item)
    }

    fn skip_nl(&mut self) {
        while matches!(self.peek().map(|x| &x.0), Some(LexItem::EndLine)) {
            self.idx += 1;
        }
    }

    fn skip_delim(&mut self) {
        while matches!(
            self.peek().map(|x| &x.0),
            Some(LexItem::EndLine | LexItem::Semi)
        ) {
            self.idx += 1;
        }
    }

    fn is_end(&self) -> bool {
        matches!(
            self.peek().map(|x| &x.0),
            None | Some(LexItem::EndLine | LexItem::Semi | LexItem::RBrace)
        )
    }

    fn consume_end(&mut self) -> Result<(), String> {
        match self.peek() {
            None | Some((LexItem::RBrace, _)) => Ok(()),
            Some((LexItem::EndLine | LexItem::Semi, _)) => {
                self.idx += 1;
                Ok(())
            }
            Some((tok, ln)) => Err(format!(
                "line {ln}: unexpected trailing token {}",
                tok.show()
            )),
        }
    }

    fn req_kind(&mut self, want: &LexItem, desc: &str) -> Result<usize, String> {
        let (tok, ln) = self.pop()?;
        if &tok != want {
            return Err(format!("line {ln}: expected {desc}, got {}", tok.show()));
        }
        Ok(ln)
    }

    fn req_ident(&mut self, desc: &str) -> Result<(String, usize), String> {
        let (tok, ln) = self.pop()?;
        match tok {
            LexItem::Word(w) => Ok((w, ln)),
            other => Err(format!(
                "line {ln}: expected {desc} identifier, got {}",
                other.show()
            )),
        }
    }

    fn req_int(&mut self, desc: &str) -> Result<(usize, usize), String> {
        let (tok, ln) = self.pop()?;
        match tok {
            LexItem::Num(v) => Ok((v, ln)),
            other => Err(format!(
                "line {ln}: expected {desc} integer, got {}",
                other.show()
            )),
        }
    }

    fn req_dotted(&mut self, desc: &str) -> Result<(String, String, usize), String> {
        let (tn, ln) = self.req_ident(&format!("{desc} table"))?;
        self.req_kind(&LexItem::Dot, "'.'")?;
        let (cn, _) = self.req_ident(&format!("{desc} column"))?;
        Ok((tn, cn, ln))
    }
}

#[derive(Debug, Clone)]
struct ColSpec {
    name: String,
    nn: bool,
    def: bool,
    uq: bool,
    sd: bool,
}

#[derive(Debug, Clone)]
struct RelSpec {
    name: String,
    reads: Vec<(String, String)>,
    writes: Vec<(String, String)>,
    soft_deletes: Vec<String>,
    hard_deletes: Vec<String>,
}

type FkTuple = (String, String, String, String, String);

#[derive(Debug, Clone)]
struct StepItem {
    op: String,
    t: String,
    c: String,
    new_c: String,
    pt: String,
    pc: String,
    od: String,
    nn: bool,
    def: bool,
    uq: bool,
    not_valid: bool,
    lock_none: bool,
    concurrently: bool,
    r1: String,
    r2: String,
}

impl Default for StepItem {
    fn default() -> Self {
        Self {
            op: String::new(),
            t: String::new(),
            c: String::new(),
            new_c: String::new(),
            pt: String::new(),
            pc: String::new(),
            od: "restrict".into(),
            nn: false,
            def: false,
            uq: false,
            not_valid: false,
            lock_none: false,
            concurrently: false,
            r1: String::new(),
            r2: String::new(),
        }
    }
}

#[derive(Debug, Clone)]
struct AssumeItem {
    pred: String,
    neg: bool,
    t: String,
    c: String,
    r: String,
}

struct Program {
    dialect: String,
    horizon: usize,
    t_sd_col: HashMap<String, Option<String>>,
    releases: Vec<RelSpec>,
    rel_order: Vec<String>,
    initial_release: Option<String>,
    allow_rollback: bool,
    steps: Vec<StepItem>,
    col_universe: Vec<(String, String)>,
    init_cols: HashMap<(String, String), ColSpec>,
    fk_universe: Vec<FkTuple>,
    init_fk_set: HashSet<usize>,
    sd_tables: Vec<String>,
    assumes: Vec<Vec<AssumeItem>>,
    checks: Vec<&'static str>,
}

fn parse_mig_item(cur: &mut Cursor, op: &str, ln: usize) -> Result<Vec<(usize, StepItem)>, String> {
    match op {
        "add_column" => {
            let (tn, cn, _) = cur.req_dotted(op)?;
            let mut mods = HashSet::new();
            while !cur.is_end() {
                let (m, mln) = cur.req_ident("add_column modifier")?;
                if !ADD_MOD_KWS.contains(&m.as_str()) {
                    return Err(format!("line {mln}: unknown add_column modifier '{m}'"));
                }
                if !mods.insert(m.clone()) {
                    return Err(format!("line {mln}: duplicate add_column modifier '{m}'"));
                }
            }
            if mods.contains("nullable") && mods.contains("not_null") {
                return Err(format!(
                    "line {ln}: add_column cannot combine `nullable` and `not_null`"
                ));
            }
            Ok(vec![(
                ln,
                StepItem {
                    op: "add_column".into(),
                    t: tn,
                    c: cn,
                    nn: mods.contains("not_null"),
                    def: mods.contains("default"),
                    uq: mods.contains("unique"),
                    ..Default::default()
                },
            )])
        }
        "drop_column" | "backfill" | "set_default" | "drop_default" | "validate_check"
        | "drop_not_null" | "validate_fk" | "drop_fk" => {
            let (tn, cn, _) = cur.req_dotted(op)?;
            Ok(vec![(
                ln,
                StepItem {
                    op: op.into(),
                    t: tn,
                    c: cn,
                    ..Default::default()
                },
            )])
        }
        "rename_column" => {
            let (tn, old_c, _) = cur.req_dotted(op)?;
            cur.req_kind(&LexItem::Arrow, "'->'")?;
            let (first_rhs, rln) = cur.req_ident("target column")?;
            let new_c = if matches!(cur.peek().map(|x| &x.0), Some(LexItem::Dot)) {
                cur.pop()?;
                let (nc, _) = cur.req_ident("target column")?;
                if first_rhs != tn {
                    return Err(format!(
                        "line {rln}: rename_column target table '{first_rhs}' must match '{tn}'"
                    ));
                }
                nc
            } else {
                first_rhs
            };
            if old_c == new_c {
                return Err(format!(
                    "line {rln}: rename_column requires distinct column names ('{old_c}')"
                ));
            }
            Ok(vec![(
                ln,
                StepItem {
                    op: "rename_column".into(),
                    t: tn,
                    c: old_c,
                    new_c,
                    ..Default::default()
                },
            )])
        }
        "add_check_not_null" => {
            let (tn, cn, _) = cur.req_dotted(op)?;
            let mut nv = false;
            if !cur.is_end() {
                let (m, mln) = cur.req_ident("not_valid")?;
                if m != "not_valid" {
                    return Err(format!("line {mln}: expected `not_valid`, got '{m}'"));
                }
                nv = true;
            }
            Ok(vec![(
                ln,
                StepItem {
                    op: "add_check_not_null".into(),
                    t: tn,
                    c: cn,
                    not_valid: nv,
                    ..Default::default()
                },
            )])
        }
        "set_not_null" => {
            let (tn, cn, _) = cur.req_dotted(op)?;
            let mut lnone = false;
            if !cur.is_end() {
                let (m, mln) = cur.req_ident("lock_none")?;
                if m != "lock_none" {
                    return Err(format!("line {mln}: expected `lock_none`, got '{m}'"));
                }
                lnone = true;
            }
            Ok(vec![(
                ln,
                StepItem {
                    op: "set_not_null".into(),
                    t: tn,
                    c: cn,
                    lock_none: lnone,
                    ..Default::default()
                },
            )])
        }
        "create_index" => {
            let (tn, cn, _) = cur.req_dotted(op)?;
            let mut ci_mods = HashSet::new();
            while !cur.is_end() {
                let (m, mln) = cur.req_ident("create_index modifier")?;
                if !matches!(m.as_str(), "unique" | "concurrently" | "lock_none") {
                    return Err(format!("line {mln}: unknown create_index modifier '{m}'"));
                }
                if !ci_mods.insert(m.clone()) {
                    return Err(format!("line {mln}: duplicate create_index modifier '{m}'"));
                }
            }
            Ok(vec![(
                ln,
                StepItem {
                    op: "create_index".into(),
                    t: tn,
                    c: cn,
                    uq: ci_mods.contains("unique"),
                    concurrently: ci_mods.contains("concurrently"),
                    lock_none: ci_mods.contains("lock_none"),
                    ..Default::default()
                },
            )])
        }
        "add_fk" => {
            let (tn, cn, _) = cur.req_dotted(op)?;
            cur.req_kind(&LexItem::Arrow, "'->'")?;
            let (pt, pc, _) = cur.req_dotted("parent")?;
            let mut od = "restrict".to_owned();
            let mut has_od = false;
            let mut nv = false;
            let mut lnone = false;
            while !cur.is_end() {
                let (m, mln) = cur.req_ident("add_fk clause")?;
                match m.as_str() {
                    "on_delete" => {
                        if has_od {
                            return Err(format!("line {mln}: duplicate `on_delete`"));
                        }
                        let (od_v, ovln) = cur.req_ident("on_delete mode")?;
                        if !OD_KWS.contains(&od_v.as_str()) {
                            return Err(format!("line {ovln}: invalid on_delete mode '{od_v}'"));
                        }
                        od = od_v;
                        has_od = true;
                    }
                    "not_valid" => {
                        if nv {
                            return Err(format!("line {mln}: duplicate `not_valid`"));
                        }
                        nv = true;
                    }
                    "lock_none" => {
                        if lnone {
                            return Err(format!("line {mln}: duplicate `lock_none`"));
                        }
                        lnone = true;
                    }
                    _ => return Err(format!("line {mln}: unknown add_fk clause '{m}'")),
                }
            }
            Ok(vec![(
                ln,
                StepItem {
                    op: "add_fk".into(),
                    t: tn,
                    c: cn,
                    pt,
                    pc,
                    od,
                    not_valid: nv,
                    lock_none: lnone,
                    ..Default::default()
                },
            )])
        }
        "rolling_deploy" | "start_deploy" | "complete_deploy" => {
            let (r1, _) = cur.req_ident("source release")?;
            cur.req_kind(&LexItem::Arrow, "'->'")?;
            let (r2, _) = cur.req_ident("target release")?;
            if op == "rolling_deploy" && matches!(cur.peek().map(|x| &x.0), Some(LexItem::LParen)) {
                cur.pop()?;
                let mut opts: HashMap<String, usize> = HashMap::new();
                loop {
                    cur.skip_nl();
                    match cur.peek() {
                        None => return Err(format!("line {ln}: unclosed '(' in rolling_deploy")),
                        Some((LexItem::RParen, _)) => {
                            cur.pop()?;
                            break;
                        }
                        _ => {}
                    }
                    let (okw, oln) = cur.req_ident("deploy parameter")?;
                    if !matches!(okw.as_str(), "pods" | "min_ready") {
                        return Err(format!(
                            "line {oln}: unknown rolling_deploy parameter '{okw}'"
                        ));
                    }
                    if opts.contains_key(&okw) {
                        return Err(format!(
                            "line {oln}: duplicate rolling_deploy parameter '{okw}'"
                        ));
                    }
                    cur.skip_nl();
                    cur.req_kind(&LexItem::Colon, "':'")?;
                    cur.skip_nl();
                    let (oval, vln) = cur.req_int(&okw)?;
                    if okw == "pods" && oval < 1 {
                        return Err(format!("line {vln}: pods must be >= 1"));
                    }
                    opts.insert(okw, oval);
                    cur.skip_nl();
                    if matches!(cur.peek().map(|x| &x.0), Some(LexItem::Comma)) {
                        cur.pop()?;
                    }
                }
                if let (Some(&p), Some(&mr)) = (opts.get("pods"), opts.get("min_ready")) {
                    if mr > p {
                        return Err(format!("line {ln}: min_ready cannot exceed pods"));
                    }
                }
            }
            if op == "rolling_deploy" {
                Ok(vec![
                    (
                        ln,
                        StepItem {
                            op: "start_deploy".into(),
                            r1: r1.clone(),
                            r2: r2.clone(),
                            ..Default::default()
                        },
                    ),
                    (
                        ln,
                        StepItem {
                            op: "complete_deploy".into(),
                            r1,
                            r2,
                            ..Default::default()
                        },
                    ),
                ])
            } else {
                Ok(vec![(
                    ln,
                    StepItem {
                        op: op.into(),
                        r1,
                        r2,
                        ..Default::default()
                    },
                )])
            }
        }
        _ => Err(format!("line {ln}: unsupported migration statement '{op}'")),
    }
}

type RawTbl = (
    usize,
    String,
    Vec<ColSpec>,
    Vec<(usize, String)>,
    Vec<(usize, FkTuple)>,
);
type RawRel = (
    usize,
    String,
    Vec<(usize, String, String)>,
    Vec<(usize, String, String)>,
    Vec<(usize, String)>,
    Vec<(usize, String)>,
);

fn parse_program(text: &str) -> Result<Program, String> {
    let mut cur = Cursor {
        toks: scan_tokens(text)?,
        idx: 0,
    };

    let mut dialect = "postgres".to_owned();
    let mut seen_dialect = false;
    let mut horizon: Option<usize> = None;
    let mut horizon_ln = 0;

    let mut raw_tables: Vec<RawTbl> = Vec::new();
    let mut seen_tables = HashSet::new();
    let mut raw_releases: Vec<RawRel> = Vec::new();
    let mut seen_releases = HashSet::new();

    let mut init_rel: Option<String> = None;
    let mut init_rel_ln = 0;

    let mut seen_mig = false;
    let mut allow_rollback = false;
    let mut raw_steps: Vec<(usize, StepItem)> = Vec::new();
    let mut raw_assumes: Vec<Vec<(usize, AssumeItem)>> = Vec::new();
    let mut raw_checks: Vec<(usize, &'static str)> = Vec::new();

    cur.skip_delim();
    while cur.peek().is_some() {
        let (kw, ln) = cur.req_ident("directive")?;
        match kw.as_str() {
            "dialect" => {
                if seen_dialect {
                    return Err(format!("line {ln}: duplicate `dialect`"));
                }
                let (dv, dln) = cur.req_ident("dialect")?;
                if !DIALECTS.contains(&dv.as_str()) {
                    return Err(format!("line {dln}: unknown dialect '{dv}'"));
                }
                dialect = dv;
                seen_dialect = true;
                cur.consume_end()?;
            }
            "horizon" => {
                if horizon.is_some() {
                    return Err(format!("line {ln}: duplicate `horizon`"));
                }
                let (hv, hln) = cur.req_int("horizon")?;
                if hv > CAP_HORIZON {
                    return Err(format!("line {hln}: horizon must be in 0..{CAP_HORIZON}"));
                }
                horizon = Some(hv);
                horizon_ln = hln;
                cur.consume_end()?;
            }
            "table" => {
                let (tn, tln) = cur.req_ident("table")?;
                if !seen_tables.insert(tn.clone()) {
                    return Err(format!("line {tln}: duplicate table '{tn}'"));
                }
                if raw_tables.len() >= CAP_TABLES {
                    return Err(format!("line {tln}: maximum {CAP_TABLES} tables exceeded"));
                }
                cur.skip_nl();
                cur.req_kind(&LexItem::LBrace, "'{'")?;
                let mut cols = Vec::new();
                let mut cnames = HashSet::new();
                let mut sd_dirs = Vec::new();
                let mut fks = Vec::new();
                let mut fk_cols = HashSet::new();

                cur.skip_delim();
                loop {
                    match cur.peek() {
                        None => return Err(format!("line {tln}: unclosed table '{tn}'")),
                        Some((LexItem::RBrace, _)) => {
                            cur.pop()?;
                            break;
                        }
                        _ => {}
                    }
                    let (tkw, kln) = cur.req_ident("table item")?;
                    match tkw.as_str() {
                        "col" => {
                            let (cn, cln) = cur.req_ident("column")?;
                            if cnames.contains(&cn) {
                                return Err(format!("line {cln}: duplicate column '{cn}' in '{tn}'"));
                            }
                            if cols.len() >= CAP_COLS_PER_TABLE {
                                return Err(format!(
                                    "line {cln}: table '{tn}' exceeds {CAP_COLS_PER_TABLE} columns"
                                ));
                            }
                            let mut mods = HashSet::new();
                            while !cur.is_end() {
                                let (m, mln) = cur.req_ident("column modifier")?;
                                if !COL_MOD_KWS.contains(&m.as_str()) {
                                    return Err(format!(
                                        "line {mln}: unknown column modifier '{m}'"
                                    ));
                                }
                                if !mods.insert(m.clone()) {
                                    return Err(format!("line {mln}: duplicate modifier '{m}'"));
                                }
                            }
                            if mods.contains("not_null") && mods.contains("nullable") {
                                return Err(format!(
                                    "line {cln}: conflicting `not_null` and `nullable`"
                                ));
                            }
                            if mods.contains("pk") && mods.contains("nullable") {
                                return Err(format!("line {cln}: `pk` column cannot be `nullable`"));
                            }
                            let is_pk = mods.contains("pk");
                            cols.push(ColSpec {
                                name: cn.clone(),
                                nn: is_pk || mods.contains("not_null"),
                                def: mods.contains("default"),
                                uq: is_pk || mods.contains("unique"),
                                sd: mods.contains("soft_delete"),
                            });
                            cnames.insert(cn);
                            cur.consume_end()?;
                        }
                        "soft_delete" => {
                            let (sdc, sln) = cur.req_ident("soft_delete column")?;
                            sd_dirs.push((sln, sdc));
                            cur.consume_end()?;
                        }
                        "fk" => {
                            let (fkc, fln) = cur.req_ident("fk column")?;
                            cur.req_kind(&LexItem::Arrow, "'->'")?;
                            let (pt, pc, _) = cur.req_dotted("parent")?;
                            let mut od = "restrict".to_owned();
                            if !cur.is_end() {
                                let (okw, oln) = cur.req_ident("on_delete")?;
                                if okw != "on_delete" {
                                    return Err(format!(
                                        "line {oln}: expected `on_delete`, got '{okw}'"
                                    ));
                                }
                                let (odv, ovln) = cur.req_ident("on_delete mode")?;
                                if !OD_KWS.contains(&odv.as_str()) {
                                    return Err(format!(
                                        "line {ovln}: unknown on_delete mode '{odv}'"
                                    ));
                                }
                                od = odv;
                            }
                            if !fk_cols.insert(fkc.clone()) {
                                return Err(format!("line {fln}: duplicate fk on {tn}.{fkc}"));
                            }
                            fks.push((fln, (tn.clone(), fkc, pt, pc, od)));
                            cur.consume_end()?;
                        }
                        _ => return Err(format!("line {kln}: unknown table item '{tkw}'")),
                    }
                    cur.skip_delim();
                }
                if cols.is_empty() {
                    return Err(format!("line {tln}: table '{tn}' needs at least 1 column"));
                }
                raw_tables.push((tln, tn, cols, sd_dirs, fks));
                cur.consume_end()?;
            }
            "release" => {
                let (rn, rln) = cur.req_ident("release")?;
                if !seen_releases.insert(rn.clone()) {
                    return Err(format!("line {rln}: duplicate release '{rn}'"));
                }
                if raw_releases.len() >= CAP_RELEASES {
                    return Err(format!(
                        "line {rln}: maximum {CAP_RELEASES} releases exceeded"
                    ));
                }
                cur.skip_nl();
                cur.req_kind(&LexItem::LBrace, "'{'")?;
                let mut fseen = HashSet::new();
                let mut rds = Vec::new();
                let mut wrs = Vec::new();
                let mut sds = Vec::new();
                let mut hds = Vec::new();
                cur.skip_delim();
                loop {
                    match cur.peek() {
                        None => return Err(format!("line {rln}: unclosed release '{rn}'")),
                        Some((LexItem::RBrace, _)) => {
                            cur.pop()?;
                            break;
                        }
                        _ => {}
                    }
                    let (fkw, fln) = cur.req_ident("release field")?;
                    if !matches!(
                        fkw.as_str(),
                        "reads" | "writes" | "soft_deletes" | "hard_deletes"
                    ) {
                        return Err(format!("line {fln}: unknown release field '{fkw}'"));
                    }
                    if !fseen.insert(fkw.clone()) {
                        return Err(format!("line {fln}: duplicate `{fkw}` in release '{rn}'"));
                    }
                    cur.skip_nl();
                    cur.req_kind(&LexItem::Colon, "':'")?;
                    cur.skip_nl();
                    cur.req_kind(&LexItem::LBrack, "'['")?;
                    if fkw == "reads" || fkw == "writes" {
                        let dest = if fkw == "reads" { &mut rds } else { &mut wrs };
                        let mut seen_p = HashSet::new();
                        loop {
                            cur.skip_nl();
                            match cur.peek() {
                                None => return Err(format!("line {fln}: unclosed '['")),
                                Some((LexItem::RBrack, _)) => {
                                    cur.pop()?;
                                    break;
                                }
                                _ => {}
                            }
                            let (tn, cn, cln) = cur.req_dotted(&fkw)?;
                            if seen_p.insert((tn.clone(), cn.clone())) {
                                dest.push((cln, tn, cn));
                            }
                            cur.skip_nl();
                            if matches!(cur.peek().map(|x| &x.0), Some(LexItem::Comma)) {
                                cur.pop()?;
                            }
                        }
                    } else {
                        let dest_t = if fkw == "soft_deletes" {
                            &mut sds
                        } else {
                            &mut hds
                        };
                        let mut seen_t = HashSet::new();
                        loop {
                            cur.skip_nl();
                            match cur.peek() {
                                None => return Err(format!("line {fln}: unclosed '['")),
                                Some((LexItem::RBrack, _)) => {
                                    cur.pop()?;
                                    break;
                                }
                                _ => {}
                            }
                            let (tn, tln2) = cur.req_ident(&fkw)?;
                            if seen_t.insert(tn.clone()) {
                                dest_t.push((tln2, tn));
                            }
                            cur.skip_nl();
                            if matches!(cur.peek().map(|x| &x.0), Some(LexItem::Comma)) {
                                cur.pop()?;
                            }
                        }
                    }
                    cur.skip_delim();
                }
                raw_releases.push((rln, rn, rds, wrs, sds, hds));
                cur.consume_end()?;
            }
            "initial_release" => {
                if init_rel.is_some() {
                    return Err(format!("line {ln}: duplicate `initial_release`"));
                }
                let (ir, iln) = cur.req_ident("initial_release")?;
                init_rel = Some(ir);
                init_rel_ln = iln;
                cur.consume_end()?;
            }
            "migration" => {
                if seen_mig {
                    return Err(format!("line {ln}: duplicate `migration`"));
                }
                seen_mig = true;
                cur.skip_nl();
                if matches!(cur.peek().map(|x| &x.0), Some(LexItem::Word(_))) {
                    let (mkw, mln) = cur.req_ident("allow_rollback")?;
                    if mkw != "allow_rollback" {
                        return Err(format!(
                            "line {mln}: expected `allow_rollback` or '{{', got '{mkw}'"
                        ));
                    }
                    allow_rollback = true;
                    cur.skip_nl();
                }
                cur.req_kind(&LexItem::LBrace, "'{'")?;
                let mut stmt_cnt = 0;
                cur.skip_delim();
                loop {
                    match cur.peek() {
                        None => return Err(format!("line {ln}: unclosed `migration` block")),
                        Some((LexItem::RBrace, _)) => {
                            cur.pop()?;
                            break;
                        }
                        _ => {}
                    }
                    let (op, oln) = cur.req_ident("migration op")?;
                    if !MIG_STMT_KWS.contains(&op.as_str()) {
                        return Err(format!("line {oln}: unknown migration op '{op}'"));
                    }
                    stmt_cnt += 1;
                    if stmt_cnt > CAP_RAW_STEPS {
                        return Err(format!(
                            "line {oln}: migration exceeds {CAP_RAW_STEPS} statements"
                        ));
                    }
                    raw_steps.extend(parse_mig_item(&mut cur, &op, oln)?);
                    cur.consume_end()?;
                    cur.skip_delim();
                }
                cur.consume_end()?;
            }
            "assume" => {
                let mut aconj = Vec::new();
                loop {
                    let neg = if matches!(cur.peek().map(|x| &x.0), Some(LexItem::Bang)) {
                        cur.pop()?;
                        true
                    } else {
                        false
                    };
                    let (pred, pln) = cur.req_ident("assume predicate")?;
                    cur.req_kind(&LexItem::LParen, "'('")?;
                    cur.skip_nl();
                    let aobj = if ASSUME_COL_KWS.contains(&pred.as_str()) {
                        let (tn, cn, _) = cur.req_dotted(&pred)?;
                        AssumeItem {
                            pred,
                            neg,
                            t: tn,
                            c: cn,
                            r: String::new(),
                        }
                    } else if pred == "active" {
                        let (rn, _) = cur.req_ident("release")?;
                        AssumeItem {
                            pred,
                            neg,
                            t: String::new(),
                            c: String::new(),
                            r: rn,
                        }
                    } else if pred == "soft_deleted" {
                        let (tn, _) = cur.req_ident("table")?;
                        AssumeItem {
                            pred,
                            neg,
                            t: tn,
                            c: String::new(),
                            r: String::new(),
                        }
                    } else {
                        return Err(format!("line {pln}: unknown assume predicate '{pred}'"));
                    };
                    cur.skip_nl();
                    cur.req_kind(&LexItem::RParen, "')'")?;
                    aconj.push((pln, aobj));
                    if matches!(cur.peek().map(|x| &x.0), Some(LexItem::Word(w)) if w == "and") {
                        cur.pop()?;
                        cur.skip_nl();
                        continue;
                    }
                    break;
                }
                cur.consume_end()?;
                raw_assumes.push(aconj);
            }
            "check" => {
                loop {
                    let (pol, pln) = cur.req_ident("policy")?;
                    let Some(&pol_s) = POLICIES.iter().find(|&&p| p == pol) else {
                        return Err(format!("line {pln}: unknown policy '{pol}'"));
                    };
                    raw_checks.push((pln, pol_s));
                    if matches!(cur.peek().map(|x| &x.0), Some(LexItem::Comma)) {
                        cur.pop()?;
                        cur.skip_nl();
                        continue;
                    }
                    break;
                }
                cur.consume_end()?;
            }
            _ => return Err(format!("line {ln}: unknown directive '{kw}'")),
        }
        cur.skip_delim();
    }

    if raw_tables.is_empty() {
        return Err("sql_migration: missing `table` declaration".into());
    }

    let mut t_cols: HashMap<String, HashMap<String, ColSpec>> = HashMap::new();
    let mut t_sd_col: HashMap<String, Option<String>> = HashMap::new();
    for (tln, tn, cols, sd_dirs, _fks) in &raw_tables {
        let cmap: HashMap<String, ColSpec> =
            cols.iter().map(|c| (c.name.clone(), c.clone())).collect();
        let mut chosen_sd: Option<String> = None;
        for c in cols {
            if c.sd {
                if chosen_sd.as_ref().is_some_and(|p| p != &c.name) {
                    return Err(format!("line {tln}: multiple soft_delete columns in '{tn}'"));
                }
                chosen_sd = Some(c.name.clone());
            }
        }
        let mut seen_sdd = HashSet::new();
        for (sln, sdc) in sd_dirs {
            if !cmap.contains_key(sdc) {
                return Err(format!(
                    "line {sln}: undeclared soft_delete column '{sdc}' in '{tn}'"
                ));
            }
            if !seen_sdd.insert(sdc.clone()) {
                return Err(format!("line {sln}: duplicate soft_delete '{sdc}'"));
            }
            if chosen_sd.as_ref().is_some_and(|p| p != sdc) {
                return Err(format!("line {tln}: multiple soft_delete columns in '{tn}'"));
            }
            chosen_sd = Some(sdc.clone());
        }
        t_cols.insert(tn.clone(), cmap);
        t_sd_col.insert(tn.clone(), chosen_sd);
    }

    let mut table_order = Vec::new();
    let mut col_universe: Vec<(String, String)> = Vec::new();
    let mut init_cols: HashMap<(String, String), ColSpec> = HashMap::new();
    let mut fk_universe: Vec<FkTuple> = Vec::new();
    let mut init_fk_set: HashSet<usize> = HashSet::new();

    for (_tln, tn, cols, _sd_dirs, fks) in &raw_tables {
        table_order.push(tn.clone());
        for c in cols {
            let pair = (tn.clone(), c.name.clone());
            col_universe.push(pair.clone());
            init_cols.insert(
                pair,
                ColSpec {
                    name: c.name.clone(),
                    nn: c.nn,
                    def: c.def,
                    uq: c.uq,
                    sd: t_sd_col[tn].as_deref() == Some(c.name.as_str()),
                },
            );
        }
        for (fln, edge) in fks {
            let (_, fkc, pt, pc, _) = edge;
            if !t_cols[tn].contains_key(fkc) {
                return Err(format!("line {fln}: undeclared fk column {tn}.{fkc}"));
            }
            let Some(pt_map) = t_cols.get(pt) else {
                return Err(format!("line {fln}: undeclared fk parent table '{pt}'"));
            };
            let Some(pc_spec) = pt_map.get(pc) else {
                return Err(format!("line {fln}: undeclared fk parent column {pt}.{pc}"));
            };
            if (tn.as_str(), fkc.as_str()) == (pt.as_str(), pc.as_str()) {
                return Err(format!("line {fln}: self-column fk {tn}.{fkc} is invalid"));
            }
            if !pc_spec.uq {
                return Err(format!(
                    "line {fln}: fk parent column {pt}.{pc} must be `pk` or `unique`"
                ));
            }
            let idx = if let Some(pos) = fk_universe.iter().position(|e| e == edge) {
                pos
            } else {
                if fk_universe.len() >= CAP_TOTAL_FKS {
                    return Err(format!(
                        "line {fln}: maximum {CAP_TOTAL_FKS} foreign keys exceeded"
                    ));
                }
                fk_universe.push(edge.clone());
                fk_universe.len() - 1
            };
            init_fk_set.insert(idx);
        }
    }

    let ensure_col = |ln_ref: usize,
                      tn: &str,
                      cn: &str,
                      col_u: &mut Vec<(String, String)>|
     -> Result<(), String> {
        if !t_cols.contains_key(tn) {
            return Err(format!("line {ln_ref}: undeclared table '{tn}'"));
        }
        if !col_u.iter().any(|(t, c)| t == tn && c == cn) {
            if col_u.len() >= CAP_TOTAL_COLS {
                return Err(format!(
                    "line {ln_ref}: total columns exceed maximum {CAP_TOTAL_COLS}"
                ));
            }
            col_u.push((tn.to_owned(), cn.to_owned()));
        }
        Ok(())
    };

    let mut releases = Vec::new();
    let mut rel_order = Vec::new();
    for (_rln, rn, rds, wrs, sds, hds) in raw_releases {
        for (cln, tn, cn) in &rds {
            ensure_col(*cln, tn, cn, &mut col_universe)?;
        }
        for (cln, tn, cn) in &wrs {
            ensure_col(*cln, tn, cn, &mut col_universe)?;
        }
        for (tln2, tn) in &sds {
            if !t_cols.contains_key(tn) {
                return Err(format!(
                    "line {tln2}: undeclared table '{tn}' in soft_deletes"
                ));
            }
        }
        for (tln2, tn) in &hds {
            if !t_cols.contains_key(tn) {
                return Err(format!(
                    "line {tln2}: undeclared table '{tn}' in hard_deletes"
                ));
            }
        }
        rel_order.push(rn.clone());
        releases.push(RelSpec {
            name: rn,
            reads: rds.into_iter().map(|(_, t, c)| (t, c)).collect(),
            writes: wrs.into_iter().map(|(_, t, c)| (t, c)).collect(),
            soft_deletes: sds.into_iter().map(|(_, t)| t).collect(),
            hard_deletes: hds.into_iter().map(|(_, t)| t).collect(),
        });
    }

    let rel_set: HashSet<&str> = rel_order.iter().map(String::as_str).collect();
    let eff_init_rel = if releases.is_empty() {
        if init_rel.is_some() {
            return Err(format!(
                "line {init_rel_ln}: initial_release requires at least 1 release"
            ));
        }
        None
    } else if let Some(ir) = init_rel {
        if !rel_set.contains(ir.as_str()) {
            return Err(format!(
                "line {init_rel_ln}: undeclared initial_release '{ir}'"
            ));
        }
        Some(ir)
    } else {
        Some(rel_order[0].clone())
    };

    let mut steps = Vec::new();
    let mut step_lns = Vec::new();
    for (sln, st_item) in raw_steps {
        let op = st_item.op.as_str();
        if dialect == "mysql" {
            if op == "create_index" && st_item.concurrently {
                return Err(format!(
                    "line {sln}: MySQL does not support `concurrently` in `create_index`"
                ));
            }
            if op == "add_fk" && st_item.lock_none {
                return Err(format!(
                    "line {sln}: MySQL `add_fk` does not support `lock_none`"
                ));
            }
            if op == "add_fk" && st_item.not_valid {
                return Err(format!(
                    "line {sln}: MySQL `add_fk` does not support `not_valid`"
                ));
            }
        } else if dialect == "postgres"
            && matches!(op, "set_not_null" | "create_index" | "add_fk")
            && st_item.lock_none
        {
            return Err(format!(
                "line {sln}: PostgreSQL `{op}` does not support `lock_none`"
            ));
        }
        match op {
            "start_deploy" | "complete_deploy" => {
                if !rel_set.contains(st_item.r1.as_str()) {
                    return Err(format!("line {sln}: undeclared release '{}'", st_item.r1));
                }
                if !rel_set.contains(st_item.r2.as_str()) {
                    return Err(format!("line {sln}: undeclared release '{}'", st_item.r2));
                }
                if st_item.r1 == st_item.r2 {
                    return Err(format!("line {sln}: deploy releases must be distinct"));
                }
            }
            "rename_column" => {
                ensure_col(sln, &st_item.t, &st_item.c, &mut col_universe)?;
                ensure_col(sln, &st_item.t, &st_item.new_c, &mut col_universe)?;
            }
            "add_fk" => {
                ensure_col(sln, &st_item.t, &st_item.c, &mut col_universe)?;
                ensure_col(sln, &st_item.pt, &st_item.pc, &mut col_universe)?;
                if (st_item.t.as_str(), st_item.c.as_str())
                    == (st_item.pt.as_str(), st_item.pc.as_str())
                {
                    return Err(format!(
                        "line {sln}: self-column fk {}.{} is invalid",
                        st_item.t, st_item.c
                    ));
                }
                let edge = (
                    st_item.t.clone(),
                    st_item.c.clone(),
                    st_item.pt.clone(),
                    st_item.pc.clone(),
                    st_item.od.clone(),
                );
                if !fk_universe.contains(&edge) {
                    if fk_universe.len() >= CAP_TOTAL_FKS {
                        return Err(format!(
                            "line {sln}: maximum {CAP_TOTAL_FKS} foreign keys exceeded"
                        ));
                    }
                    fk_universe.push(edge);
                }
            }
            _ => {
                ensure_col(sln, &st_item.t, &st_item.c, &mut col_universe)?;
            }
        }
        steps.push(st_item);
        step_lns.push(sln);
    }

    let mut fk_changed = true;
    while fk_changed {
        fk_changed = false;
        for (&sln, st_item) in step_lns.iter().zip(steps.iter()) {
            if st_item.op != "rename_column" {
                continue;
            }
            let snap = fk_universe.clone();
            for e in snap {
                if e.0 == st_item.t && e.1 == st_item.c {
                    let derived = (st_item.t.clone(), st_item.new_c.clone(), e.2, e.3, e.4);
                    if !fk_universe.contains(&derived) {
                        if fk_universe.len() >= CAP_FK_UNIVERSE {
                            return Err(format!(
                                "line {sln}: maximum {CAP_FK_UNIVERSE} derived foreign keys exceeded"
                            ));
                        }
                        fk_universe.push(derived);
                        fk_changed = true;
                    }
                }
            }
        }
    }

    let col_set: HashSet<(&str, &str)> = col_universe
        .iter()
        .map(|(t, c)| (t.as_str(), c.as_str()))
        .collect();
    let mut assumes = Vec::new();
    let mut assume_sd_t = HashSet::new();
    for conj in raw_assumes {
        let mut items = Vec::new();
        for (aln, a) in conj {
            let pr = a.pred.as_str();
            if ASSUME_COL_KWS.contains(&pr) {
                if !t_cols.contains_key(&a.t) {
                    return Err(format!("line {aln}: undeclared table '{}' in assume", a.t));
                }
                if !col_set.contains(&(a.t.as_str(), a.c.as_str())) {
                    return Err(format!(
                        "line {aln}: unknown column {}.{} in assume",
                        a.t, a.c
                    ));
                }
            } else if pr == "active" {
                if !rel_set.contains(a.r.as_str()) {
                    return Err(format!("line {aln}: undeclared release '{}' in assume", a.r));
                }
            } else if pr == "soft_deleted" {
                if !t_cols.contains_key(&a.t) {
                    return Err(format!("line {aln}: undeclared table '{}' in assume", a.t));
                }
                assume_sd_t.insert(a.t.clone());
            }
            items.push(a);
        }
        assumes.push(items);
    }

    let checks: Vec<&'static str> = if raw_checks.is_empty() {
        POLICIES.to_vec()
    } else {
        let mut cseen = HashSet::new();
        for (cln, pol) in raw_checks {
            if !cseen.insert(pol) {
                return Err(format!("line {cln}: duplicate policy '{pol}' in check"));
            }
        }
        POLICIES
            .iter()
            .copied()
            .filter(|p| cseen.contains(p))
            .collect()
    };

    let rel_sdel_set: HashSet<&str> = releases
        .iter()
        .flat_map(|r| r.soft_deletes.iter().map(String::as_str))
        .collect();
    let sd_tables: Vec<String> = table_order
        .iter()
        .filter(|tn| {
            t_sd_col[*tn].is_some()
                || rel_sdel_set.contains(tn.as_str())
                || assume_sd_t.contains(*tn)
        })
        .cloned()
        .collect();
    let has_sdel_traffic = releases.iter().any(|r| !r.soft_deletes.is_empty());
    let extra_post = if !releases.is_empty() && (allow_rollback || has_sdel_traffic) {
        2
    } else if !releases.is_empty() {
        1
    } else {
        0
    };
    let min_horizon = steps.len() + extra_post;
    let eff_horizon = if let Some(h) = horizon {
        if h < min_horizon {
            return Err(format!(
                "line {horizon_ln}: horizon {h} is too short for {} migration step(s): minimum execution lower bound is {min_horizon}",
                steps.len()
            ));
        }
        h
    } else {
        steps.len() + 4
    };

    Ok(Program {
        dialect,
        horizon: eff_horizon,
        t_sd_col,
        releases,
        rel_order,
        initial_release: eff_init_rel,
        allow_rollback,
        steps,
        col_universe,
        init_cols,
        fk_universe,
        init_fk_set,
        sd_tables,
        assumes,
        checks,
    })
}

fn csuf(t: &str, c: &str) -> String {
    format!("{}_{}__{}", t.len(), t, c)
}

fn describe_step(idx: usize, step: &StepItem) -> String {
    match step.op.as_str() {
        "start_deploy" | "complete_deploy" => {
            format!("mig[{idx}]: {} {} -> {}", step.op, step.r1, step.r2)
        }
        "rename_column" => format!(
            "mig[{idx}]: rename_column {}.{} -> {}",
            step.t, step.c, step.new_c
        ),
        "add_fk" => format!(
            "mig[{idx}]: add_fk {}.{} -> {}.{} ({})",
            step.t, step.c, step.pt, step.pc, step.od
        ),
        op => format!("mig[{idx}]: {op} {}.{}", step.t, step.c),
    }
}

struct VarTab {
    vars: Vec<BVar>,
    by_name: HashMap<String, usize>,
}

impl VarTab {
    fn new() -> Self {
        Self {
            vars: Vec::new(),
            by_name: HashMap::new(),
        }
    }

    fn add(&mut self, name: String, kind: DeclKind, values: Vec<Val>) -> usize {
        let idx = self.vars.len();
        self.by_name.insert(name.clone(), idx);
        self.vars.push(BVar { name, kind, values });
        idx
    }

    fn add_bool(&mut self, name: String) {
        self.add(name, DeclKind::Bool, vec![Val::Bool(true), Val::Bool(false)]);
    }

    fn vi(&self, name: &str) -> usize {
        self.by_name[name]
    }

    fn cur_b(&self, name: &str, val: bool) -> BExpr {
        BExpr::Cur(self.vi(name), if val { 0 } else { 1 })
    }

    fn next_b(&self, name: &str, val: bool) -> BExpr {
        BExpr::Next(self.vi(name), if val { 0 } else { 1 })
    }

    fn cur_v(&self, name: &str, val: &Val) -> BExpr {
        let vi = self.vi(name);
        let vj = self.vars[vi]
            .values
            .iter()
            .position(|x| x == val)
            .expect("value in var domain");
        BExpr::Cur(vi, vj)
    }

    fn next_v(&self, name: &str, val: &Val) -> BExpr {
        let vi = self.vi(name);
        let vj = self.vars[vi]
            .values
            .iter()
            .position(|x| x == val)
            .expect("value in var domain");
        BExpr::Next(vi, vj)
    }

    fn keep(&self, vi: usize) -> BExpr {
        let n = self.vars[vi].values.len();
        BExpr::Or(
            (0..n)
                .map(|j| BExpr::And(vec![BExpr::Cur(vi, j), BExpr::Next(vi, j)]))
                .collect(),
        )
    }

    fn iff_b(&self, name: &str, expr: BExpr) -> BExpr {
        BExpr::Or(vec![
            BExpr::And(vec![self.next_b(name, true), expr.clone()]),
            BExpr::And(vec![self.next_b(name, false), BExpr::Not(Box::new(expr))]),
        ])
    }

    fn ite_const(&self, cond_var: &str, cur_var: &str, new_const: bool) -> BExpr {
        if new_const {
            BExpr::Or(vec![
                self.cur_b(cur_var, true),
                BExpr::Not(Box::new(self.cur_b(cond_var, true))),
            ])
        } else {
            BExpr::And(vec![self.cur_b(cond_var, true), self.cur_b(cur_var, true)])
        }
    }

    fn finish_rel(&self, guards: Vec<BExpr>, updates: &HashMap<String, BExpr>) -> BExpr {
        let mut rel = guards;
        for (vi, v) in self.vars.iter().enumerate() {
            if let Some(u) = updates.get(&v.name) {
                rel.push(u.clone());
            } else {
                rel.push(self.keep(vi));
            }
        }
        BExpr::And(rel)
    }
}

fn or_expr(mut items: Vec<BExpr>) -> BExpr {
    match items.len() {
        0 => BExpr::Const(false),
        1 => items.pop().unwrap(),
        _ => BExpr::Or(items),
    }
}

fn assume_atom_expr(vt: &VarTab, a: &AssumeItem, fk_u: &[FkTuple]) -> BExpr {
    let base = match a.pred.as_str() {
        "active" => vt.cur_b(&format!("rel_active_{}", a.r), true),
        "soft_deleted" => vt.cur_b(&format!("tbl_sd_{}", a.t), true),
        "fk_active" | "fk_valid" => {
            let pref = if a.pred == "fk_active" {
                "fk_act_"
            } else {
                "fk_val_"
            };
            let items: Vec<BExpr> = fk_u
                .iter()
                .enumerate()
                .filter(|(_, e)| e.0 == a.t && e.1 == a.c)
                .map(|(k, _)| vt.cur_b(&format!("{pref}{k}"), true))
                .collect();
            or_expr(items)
        }
        other => {
            let s = csuf(&a.t, &a.c);
            let pref = match other {
                "col_exists" => "col_ex_",
                "has_null" => "col_null_",
                "not_null" => "col_nn_",
                "has_default" => "col_def_",
                "is_unique" => "col_uq_",
                "check_nn" => "col_chknn_",
                "check_valid" => "col_chkval_",
                _ => unreachable!(),
            };
            vt.cur_b(&format!("{pref}{s}"), true)
        }
    };
    if a.neg {
        BExpr::Not(Box::new(base))
    } else {
        base
    }
}

/// Independently parse `.sqlm` and produce 1-step symbolic `BSemantics` for DRAT TV.
pub fn semantics(text: &str) -> Result<BSemantics, String> {
    let prog = parse_program(text)?;
    let num_mig = prog.steps.len();
    let has_rb = prog.allow_rollback && !prog.releases.is_empty();

    let mut vt = VarTab::new();
    let mig_vals: Vec<Val> = (0..=num_mig).map(|i| Val::Int(i as i64)).collect();
    vt.add("mig_pc".into(), DeclKind::Int, mig_vals);

    if has_rb {
        let mut rb_vals = vec![Val::Enum("rel_none".into())];
        rb_vals.extend(
            prog.rel_order
                .iter()
                .map(|rn| Val::Enum(format!("rel_{rn}"))),
        );
        vt.add("prev_rel".into(), DeclKind::Enum, rb_vals);
    }

    for pol in POLICIES {
        vt.add_bool(err_var_for(pol).into());
    }
    for rn in &prog.rel_order {
        vt.add_bool(format!("rel_active_{rn}"));
    }
    for tn in &prog.sd_tables {
        vt.add_bool(format!("tbl_sd_{tn}"));
    }
    for (tn, cn) in &prog.col_universe {
        let s = csuf(tn, cn);
        for pref in [
            "col_ex_",
            "col_nn_",
            "col_def_",
            "col_uq_",
            "col_null_",
            "col_chknn_",
            "col_chkval_",
        ] {
            vt.add_bool(format!("{pref}{s}"));
        }
    }
    for k in 0..prog.fk_universe.len() {
        vt.add_bool(format!("fk_act_{k}"));
        vt.add_bool(format!("fk_val_{k}"));
    }

    // Init
    let mut init_parts = vec![vt.cur_v("mig_pc", &Val::Int(0))];
    if has_rb {
        init_parts.push(vt.cur_v("prev_rel", &Val::Enum("rel_none".into())));
    }
    for pol in POLICIES {
        init_parts.push(vt.cur_b(err_var_for(pol), false));
    }
    for rn in &prog.rel_order {
        init_parts.push(vt.cur_b(
            &format!("rel_active_{rn}"),
            prog.initial_release.as_deref() == Some(rn.as_str()),
        ));
    }
    for tn in &prog.sd_tables {
        init_parts.push(vt.cur_b(&format!("tbl_sd_{tn}"), false));
    }
    for (tn, cn) in &prog.col_universe {
        let s = csuf(tn, cn);
        if let Some(ic) = prog.init_cols.get(&(tn.clone(), cn.clone())) {
            init_parts.push(vt.cur_b(&format!("col_ex_{s}"), true));
            init_parts.push(vt.cur_b(&format!("col_nn_{s}"), ic.nn));
            init_parts.push(vt.cur_b(&format!("col_def_{s}"), ic.def));
            init_parts.push(vt.cur_b(&format!("col_uq_{s}"), ic.uq));
            init_parts.push(vt.cur_b(&format!("col_null_{s}"), !ic.nn && !ic.def));
        } else {
            for pref in ["col_ex_", "col_nn_", "col_def_", "col_uq_", "col_null_"] {
                init_parts.push(vt.cur_b(&format!("{pref}{s}"), false));
            }
        }
        init_parts.push(vt.cur_b(&format!("col_chknn_{s}"), false));
        init_parts.push(vt.cur_b(&format!("col_chkval_{s}"), false));
    }
    for k in 0..prog.fk_universe.len() {
        let in_init = prog.init_fk_set.contains(&k);
        init_parts.push(vt.cur_b(&format!("fk_act_{k}"), in_init));
        init_parts.push(vt.cur_b(&format!("fk_val_{k}"), in_init));
    }

    // Assume
    let assume = if prog.assumes.is_empty() {
        BExpr::Const(true)
    } else {
        BExpr::And(
            prog.assumes
                .iter()
                .map(|conj| {
                    BExpr::And(
                        conj.iter()
                            .map(|a| assume_atom_expr(&vt, a, &prog.fk_universe))
                            .collect(),
                    )
                })
                .collect(),
        )
    };

    let mut transitions = Vec::new();

    // 1. Migration actions
    for (idx, step) in prog.steps.iter().enumerate() {
        let mut guards = vec![vt.cur_v("mig_pc", &Val::Int(idx as i64))];
        let mut upd: HashMap<String, BExpr> = HashMap::new();
        upd.insert(
            "mig_pc".into(),
            vt.next_v("mig_pc", &Val::Int((idx + 1) as i64)),
        );
        match step.op.as_str() {
            "add_column" => {
                let s = csuf(&step.t, &step.c);
                let ex_var = format!("col_ex_{s}");
                upd.insert(
                    "err_rw".into(),
                    vt.iff_b(
                        "err_rw",
                        BExpr::Or(vec![vt.cur_b("err_rw", true), vt.cur_b(&ex_var, true)]),
                    ),
                );
                if step.nn && !step.def {
                    upd.insert(
                        "err_null_constraint".into(),
                        vt.iff_b(
                            "err_null_constraint",
                            BExpr::Or(vec![
                                vt.cur_b("err_null_constraint", true),
                                BExpr::Not(Box::new(vt.cur_b(&ex_var, true))),
                            ]),
                        ),
                    );
                }
                if step.uq {
                    upd.insert(
                        "err_blocking_lock".into(),
                        vt.iff_b(
                            "err_blocking_lock",
                            BExpr::Or(vec![
                                vt.cur_b("err_blocking_lock", true),
                                BExpr::Not(Box::new(vt.cur_b(&ex_var, true))),
                            ]),
                        ),
                    );
                }
                upd.insert(ex_var.clone(), vt.next_b(&ex_var, true));
                upd.insert(
                    format!("col_nn_{s}"),
                    vt.iff_b(
                        &format!("col_nn_{s}"),
                        vt.ite_const(&ex_var, &format!("col_nn_{s}"), step.nn),
                    ),
                );
                upd.insert(
                    format!("col_def_{s}"),
                    vt.iff_b(
                        &format!("col_def_{s}"),
                        vt.ite_const(&ex_var, &format!("col_def_{s}"), step.def),
                    ),
                );
                upd.insert(
                    format!("col_uq_{s}"),
                    vt.iff_b(
                        &format!("col_uq_{s}"),
                        vt.ite_const(&ex_var, &format!("col_uq_{s}"), step.uq),
                    ),
                );
                upd.insert(
                    format!("col_null_{s}"),
                    vt.iff_b(
                        &format!("col_null_{s}"),
                        vt.ite_const(&ex_var, &format!("col_null_{s}"), !step.def),
                    ),
                );
                upd.insert(
                    format!("col_chknn_{s}"),
                    vt.iff_b(
                        &format!("col_chknn_{s}"),
                        vt.ite_const(&ex_var, &format!("col_chknn_{s}"), false),
                    ),
                );
                upd.insert(
                    format!("col_chkval_{s}"),
                    vt.iff_b(
                        &format!("col_chkval_{s}"),
                        vt.ite_const(&ex_var, &format!("col_chkval_{s}"), false),
                    ),
                );
            }
            "drop_column" => {
                let s = csuf(&step.t, &step.c);
                upd.insert(
                    "err_rw".into(),
                    vt.iff_b(
                        "err_rw",
                        BExpr::Or(vec![
                            vt.cur_b("err_rw", true),
                            BExpr::Not(Box::new(vt.cur_b(&format!("col_ex_{s}"), true))),
                        ]),
                    ),
                );
                let pfks: Vec<BExpr> = prog
                    .fk_universe
                    .iter()
                    .enumerate()
                    .filter(|(_, e)| e.2 == step.t && e.3 == step.c)
                    .map(|(k, _)| vt.cur_b(&format!("fk_act_{k}"), true))
                    .collect();
                if !pfks.is_empty() {
                    let mut args = vec![vt.cur_b("err_fk_integrity", true)];
                    args.extend(pfks);
                    upd.insert(
                        "err_fk_integrity".into(),
                        vt.iff_b("err_fk_integrity", BExpr::Or(args)),
                    );
                }
                for pref in [
                    "col_ex_",
                    "col_nn_",
                    "col_def_",
                    "col_uq_",
                    "col_null_",
                    "col_chknn_",
                    "col_chkval_",
                ] {
                    let vn = format!("{pref}{s}");
                    upd.insert(vn.clone(), vt.next_b(&vn, false));
                }
                for (k, e) in prog.fk_universe.iter().enumerate() {
                    if e.0 == step.t && e.1 == step.c {
                        upd.insert(format!("fk_act_{k}"), vt.next_b(&format!("fk_act_{k}"), false));
                        upd.insert(format!("fk_val_{k}"), vt.next_b(&format!("fk_val_{k}"), false));
                    }
                }
            }
            "rename_column" => {
                let s_old = csuf(&step.t, &step.c);
                let s_new = csuf(&step.t, &step.new_c);
                let ok_expr = BExpr::And(vec![
                    vt.cur_b(&format!("col_ex_{s_old}"), true),
                    BExpr::Not(Box::new(vt.cur_b(&format!("col_ex_{s_new}"), true))),
                ]);
                upd.insert(
                    "err_rw".into(),
                    vt.iff_b(
                        "err_rw",
                        BExpr::Or(vec![
                            vt.cur_b("err_rw", true),
                            BExpr::Not(Box::new(vt.cur_b(&format!("col_ex_{s_old}"), true))),
                            vt.cur_b(&format!("col_ex_{s_new}"), true),
                        ]),
                    ),
                );
                let pfks: Vec<BExpr> = prog
                    .fk_universe
                    .iter()
                    .enumerate()
                    .filter(|(_, e)| e.2 == step.t && e.3 == step.c)
                    .map(|(k, _)| vt.cur_b(&format!("fk_act_{k}"), true))
                    .collect();
                if !pfks.is_empty() {
                    upd.insert(
                        "err_fk_integrity".into(),
                        vt.iff_b(
                            "err_fk_integrity",
                            BExpr::Or(vec![
                                vt.cur_b("err_fk_integrity", true),
                                BExpr::And(vec![ok_expr.clone(), or_expr(pfks)]),
                            ]),
                        ),
                    );
                }
                upd.insert(
                    format!("col_ex_{s_old}"),
                    vt.iff_b(
                        &format!("col_ex_{s_old}"),
                        BExpr::And(vec![
                            BExpr::Not(Box::new(ok_expr.clone())),
                            vt.cur_b(&format!("col_ex_{s_old}"), true),
                        ]),
                    ),
                );
                upd.insert(
                    format!("col_ex_{s_new}"),
                    vt.iff_b(
                        &format!("col_ex_{s_new}"),
                        BExpr::Or(vec![
                            ok_expr.clone(),
                            vt.cur_b(&format!("col_ex_{s_new}"), true),
                        ]),
                    ),
                );
                for pref in [
                    "col_nn_",
                    "col_def_",
                    "col_uq_",
                    "col_null_",
                    "col_chknn_",
                    "col_chkval_",
                ] {
                    let old_v = format!("{pref}{s_old}");
                    let new_v = format!("{pref}{s_new}");
                    upd.insert(
                        old_v.clone(),
                        vt.iff_b(
                            &old_v,
                            BExpr::And(vec![
                                BExpr::Not(Box::new(ok_expr.clone())),
                                vt.cur_b(&old_v, true),
                            ]),
                        ),
                    );
                    upd.insert(
                        new_v.clone(),
                        vt.iff_b(
                            &new_v,
                            BExpr::Or(vec![
                                BExpr::And(vec![ok_expr.clone(), vt.cur_b(&old_v, true)]),
                                BExpr::And(vec![
                                    BExpr::Not(Box::new(ok_expr.clone())),
                                    vt.cur_b(&new_v, true),
                                ]),
                            ]),
                        ),
                    );
                }
                let mut fk_src_for_new: HashMap<usize, usize> = HashMap::new();
                for (k_old, e) in prog.fk_universe.iter().enumerate() {
                    if e.0 == step.t && e.1 == step.c {
                        let derived = (
                            step.t.clone(),
                            step.new_c.clone(),
                            e.2.clone(),
                            e.3.clone(),
                            e.4.clone(),
                        );
                        let k_new = prog
                            .fk_universe
                            .iter()
                            .position(|x| x == &derived)
                            .expect("derived FK in fk_universe");
                        fk_src_for_new.insert(k_new, k_old);
                    }
                }
                for (k, e) in prog.fk_universe.iter().enumerate() {
                    if let Some(&k_old) = fk_src_for_new.get(&k) {
                        for pref in ["fk_act_", "fk_val_"] {
                            let kv = format!("{pref}{k}");
                            let ov = format!("{pref}{k_old}");
                            upd.insert(
                                kv.clone(),
                                vt.iff_b(
                                    &kv,
                                    BExpr::Or(vec![
                                        BExpr::And(vec![ok_expr.clone(), vt.cur_b(&ov, true)]),
                                        BExpr::And(vec![
                                            BExpr::Not(Box::new(ok_expr.clone())),
                                            vt.cur_b(&kv, true),
                                        ]),
                                    ]),
                                ),
                            );
                        }
                    } else if (e.0 == step.t && e.1 == step.c)
                        || (e.0 == step.t && e.1 == step.new_c)
                    {
                        for pref in ["fk_act_", "fk_val_"] {
                            let kv = format!("{pref}{k}");
                            upd.insert(
                                kv.clone(),
                                vt.iff_b(
                                    &kv,
                                    BExpr::And(vec![
                                        BExpr::Not(Box::new(ok_expr.clone())),
                                        vt.cur_b(&kv, true),
                                    ]),
                                ),
                            );
                        }
                    }
                }
            }
            "backfill" => {
                let s = csuf(&step.t, &step.c);
                let ex_v = format!("col_ex_{s}");
                upd.insert(
                    "err_rw".into(),
                    vt.iff_b(
                        "err_rw",
                        BExpr::Or(vec![
                            vt.cur_b("err_rw", true),
                            BExpr::Not(Box::new(vt.cur_b(&ex_v, true))),
                        ]),
                    ),
                );
                upd.insert(
                    format!("col_null_{s}"),
                    vt.iff_b(
                        &format!("col_null_{s}"),
                        BExpr::And(vec![
                            BExpr::Not(Box::new(vt.cur_b(&ex_v, true))),
                            vt.cur_b(&format!("col_null_{s}"), true),
                        ]),
                    ),
                );
            }
            "set_default" => {
                let s = csuf(&step.t, &step.c);
                let ex_v = format!("col_ex_{s}");
                upd.insert(
                    "err_rw".into(),
                    vt.iff_b(
                        "err_rw",
                        BExpr::Or(vec![
                            vt.cur_b("err_rw", true),
                            BExpr::Not(Box::new(vt.cur_b(&ex_v, true))),
                        ]),
                    ),
                );
                upd.insert(
                    format!("col_def_{s}"),
                    vt.iff_b(
                        &format!("col_def_{s}"),
                        BExpr::Or(vec![
                            vt.cur_b(&format!("col_def_{s}"), true),
                            vt.cur_b(&ex_v, true),
                        ]),
                    ),
                );
            }
            "drop_default" => {
                let s = csuf(&step.t, &step.c);
                let ex_v = format!("col_ex_{s}");
                upd.insert(
                    "err_rw".into(),
                    vt.iff_b(
                        "err_rw",
                        BExpr::Or(vec![
                            vt.cur_b("err_rw", true),
                            BExpr::Not(Box::new(vt.cur_b(&ex_v, true))),
                        ]),
                    ),
                );
                upd.insert(
                    format!("col_def_{s}"),
                    vt.iff_b(
                        &format!("col_def_{s}"),
                        BExpr::And(vec![
                            BExpr::Not(Box::new(vt.cur_b(&ex_v, true))),
                            vt.cur_b(&format!("col_def_{s}"), true),
                        ]),
                    ),
                );
            }
            "add_check_not_null" => {
                let s = csuf(&step.t, &step.c);
                let ex_v = format!("col_ex_{s}");
                upd.insert(
                    "err_rw".into(),
                    vt.iff_b(
                        "err_rw",
                        BExpr::Or(vec![
                            vt.cur_b("err_rw", true),
                            BExpr::Not(Box::new(vt.cur_b(&ex_v, true))),
                        ]),
                    ),
                );
                upd.insert(
                    format!("col_chknn_{s}"),
                    vt.iff_b(
                        &format!("col_chknn_{s}"),
                        BExpr::Or(vec![
                            vt.cur_b(&format!("col_chknn_{s}"), true),
                            vt.cur_b(&ex_v, true),
                        ]),
                    ),
                );
                if step.not_valid {
                    upd.insert(
                        format!("col_chkval_{s}"),
                        vt.iff_b(
                            &format!("col_chkval_{s}"),
                            BExpr::And(vec![
                                BExpr::Not(Box::new(vt.cur_b(&ex_v, true))),
                                vt.cur_b(&format!("col_chkval_{s}"), true),
                            ]),
                        ),
                    );
                } else {
                    upd.insert(
                        "err_null_constraint".into(),
                        vt.iff_b(
                            "err_null_constraint",
                            BExpr::Or(vec![
                                vt.cur_b("err_null_constraint", true),
                                BExpr::And(vec![
                                    vt.cur_b(&ex_v, true),
                                    vt.cur_b(&format!("col_null_{s}"), true),
                                ]),
                            ]),
                        ),
                    );
                    upd.insert(
                        format!("col_chkval_{s}"),
                        vt.iff_b(
                            &format!("col_chkval_{s}"),
                            BExpr::Or(vec![
                                BExpr::And(vec![
                                    vt.cur_b(&ex_v, true),
                                    BExpr::Not(Box::new(vt.cur_b(&format!("col_null_{s}"), true))),
                                ]),
                                BExpr::And(vec![
                                    BExpr::Not(Box::new(vt.cur_b(&ex_v, true))),
                                    vt.cur_b(&format!("col_chkval_{s}"), true),
                                ]),
                            ]),
                        ),
                    );
                    if prog.dialect == "postgres" {
                        upd.insert(
                            "err_blocking_lock".into(),
                            vt.iff_b(
                                "err_blocking_lock",
                                BExpr::Or(vec![
                                    vt.cur_b("err_blocking_lock", true),
                                    vt.cur_b(&ex_v, true),
                                ]),
                            ),
                        );
                    }
                }
            }
            "validate_check" => {
                let s = csuf(&step.t, &step.c);
                let ex_v = format!("col_ex_{s}");
                upd.insert(
                    "err_rw".into(),
                    vt.iff_b(
                        "err_rw",
                        BExpr::Or(vec![
                            vt.cur_b("err_rw", true),
                            BExpr::Not(Box::new(vt.cur_b(&ex_v, true))),
                        ]),
                    ),
                );
                upd.insert(
                    "err_null_constraint".into(),
                    vt.iff_b(
                        "err_null_constraint",
                        BExpr::Or(vec![
                            vt.cur_b("err_null_constraint", true),
                            BExpr::And(vec![
                                vt.cur_b(&ex_v, true),
                                BExpr::Or(vec![
                                    BExpr::Not(Box::new(vt.cur_b(&format!("col_chknn_{s}"), true))),
                                    vt.cur_b(&format!("col_null_{s}"), true),
                                ]),
                            ]),
                        ]),
                    ),
                );
                upd.insert(
                    format!("col_chkval_{s}"),
                    vt.iff_b(
                        &format!("col_chkval_{s}"),
                        BExpr::Or(vec![
                            vt.cur_b(&format!("col_chkval_{s}"), true),
                            BExpr::And(vec![
                                vt.cur_b(&ex_v, true),
                                vt.cur_b(&format!("col_chknn_{s}"), true),
                                BExpr::Not(Box::new(vt.cur_b(&format!("col_null_{s}"), true))),
                            ]),
                        ]),
                    ),
                );
            }
            "set_not_null" => {
                let s = csuf(&step.t, &step.c);
                let ex_v = format!("col_ex_{s}");
                upd.insert(
                    "err_rw".into(),
                    vt.iff_b(
                        "err_rw",
                        BExpr::Or(vec![
                            vt.cur_b("err_rw", true),
                            BExpr::Not(Box::new(vt.cur_b(&ex_v, true))),
                        ]),
                    ),
                );
                upd.insert(
                    "err_null_constraint".into(),
                    vt.iff_b(
                        "err_null_constraint",
                        BExpr::Or(vec![
                            vt.cur_b("err_null_constraint", true),
                            BExpr::And(vec![
                                vt.cur_b(&ex_v, true),
                                vt.cur_b(&format!("col_null_{s}"), true),
                            ]),
                        ]),
                    ),
                );
                upd.insert(
                    format!("col_nn_{s}"),
                    vt.iff_b(
                        &format!("col_nn_{s}"),
                        BExpr::Or(vec![
                            vt.cur_b(&format!("col_nn_{s}"), true),
                            BExpr::And(vec![
                                vt.cur_b(&ex_v, true),
                                BExpr::Not(Box::new(vt.cur_b(&format!("col_null_{s}"), true))),
                            ]),
                        ]),
                    ),
                );
                if prog.dialect == "postgres" {
                    upd.insert(
                        "err_blocking_lock".into(),
                        vt.iff_b(
                            "err_blocking_lock",
                            BExpr::Or(vec![
                                vt.cur_b("err_blocking_lock", true),
                                BExpr::And(vec![
                                    vt.cur_b(&ex_v, true),
                                    BExpr::Not(Box::new(BExpr::And(vec![
                                        vt.cur_b(&format!("col_chknn_{s}"), true),
                                        vt.cur_b(&format!("col_chkval_{s}"), true),
                                    ]))),
                                ]),
                            ]),
                        ),
                    );
                } else if prog.dialect == "mysql" && !step.lock_none {
                    upd.insert(
                        "err_blocking_lock".into(),
                        vt.iff_b(
                            "err_blocking_lock",
                            BExpr::Or(vec![
                                vt.cur_b("err_blocking_lock", true),
                                vt.cur_b(&ex_v, true),
                            ]),
                        ),
                    );
                }
            }
            "drop_not_null" => {
                let s = csuf(&step.t, &step.c);
                let ex_v = format!("col_ex_{s}");
                upd.insert(
                    "err_rw".into(),
                    vt.iff_b(
                        "err_rw",
                        BExpr::Or(vec![
                            vt.cur_b("err_rw", true),
                            BExpr::Not(Box::new(vt.cur_b(&ex_v, true))),
                        ]),
                    ),
                );
                for pref in ["col_nn_", "col_chknn_", "col_chkval_"] {
                    let vn = format!("{pref}{s}");
                    upd.insert(
                        vn.clone(),
                        vt.iff_b(
                            &vn,
                            BExpr::And(vec![
                                BExpr::Not(Box::new(vt.cur_b(&ex_v, true))),
                                vt.cur_b(&vn, true),
                            ]),
                        ),
                    );
                }
            }
            "create_index" => {
                let s = csuf(&step.t, &step.c);
                let ex_v = format!("col_ex_{s}");
                upd.insert(
                    "err_rw".into(),
                    vt.iff_b(
                        "err_rw",
                        BExpr::Or(vec![
                            vt.cur_b("err_rw", true),
                            BExpr::Not(Box::new(vt.cur_b(&ex_v, true))),
                        ]),
                    ),
                );
                if step.uq {
                    upd.insert(
                        format!("col_uq_{s}"),
                        vt.iff_b(
                            &format!("col_uq_{s}"),
                            BExpr::Or(vec![
                                vt.cur_b(&format!("col_uq_{s}"), true),
                                vt.cur_b(&ex_v, true),
                            ]),
                        ),
                    );
                }
                if (prog.dialect == "postgres" && !step.concurrently)
                    || (prog.dialect == "mysql" && !step.lock_none)
                {
                    upd.insert(
                        "err_blocking_lock".into(),
                        vt.iff_b(
                            "err_blocking_lock",
                            BExpr::Or(vec![
                                vt.cur_b("err_blocking_lock", true),
                                vt.cur_b(&ex_v, true),
                            ]),
                        ),
                    );
                }
            }
            "add_fk" => {
                let edge = (
                    step.t.clone(),
                    step.c.clone(),
                    step.pt.clone(),
                    step.pc.clone(),
                    step.od.clone(),
                );
                let k0 = prog
                    .fk_universe
                    .iter()
                    .position(|x| x == &edge)
                    .expect("FK in fk_universe");
                let sc = csuf(&step.t, &step.c);
                let sp = csuf(&step.pt, &step.pc);
                let fk_ok = BExpr::And(vec![
                    vt.cur_b(&format!("col_ex_{sc}"), true),
                    vt.cur_b(&format!("col_ex_{sp}"), true),
                    vt.cur_b(&format!("col_uq_{sp}"), true),
                ]);
                upd.insert(
                    "err_fk_integrity".into(),
                    vt.iff_b(
                        "err_fk_integrity",
                        BExpr::Or(vec![
                            vt.cur_b("err_fk_integrity", true),
                            BExpr::Not(Box::new(fk_ok)),
                        ]),
                    ),
                );
                upd.insert(format!("fk_act_{k0}"), vt.next_b(&format!("fk_act_{k0}"), true));
                upd.insert(
                    format!("fk_val_{k0}"),
                    vt.next_b(&format!("fk_val_{k0}"), !step.not_valid),
                );
                for (k, e) in prog.fk_universe.iter().enumerate() {
                    if e.0 == step.t && e.1 == step.c && k != k0 {
                        upd.insert(format!("fk_act_{k}"), vt.next_b(&format!("fk_act_{k}"), false));
                        upd.insert(format!("fk_val_{k}"), vt.next_b(&format!("fk_val_{k}"), false));
                    }
                }
                if (prog.dialect == "postgres" && !step.not_valid) || prog.dialect == "mysql" {
                    upd.insert(
                        "err_blocking_lock".into(),
                        vt.next_b("err_blocking_lock", true),
                    );
                }
            }
            "validate_fk" => {
                let cfks: Vec<usize> = prog
                    .fk_universe
                    .iter()
                    .enumerate()
                    .filter(|(_, e)| e.0 == step.t && e.1 == step.c)
                    .map(|(k, _)| k)
                    .collect();
                if cfks.is_empty() {
                    upd.insert(
                        "err_fk_integrity".into(),
                        vt.next_b("err_fk_integrity", true),
                    );
                } else {
                    let none_act: Vec<BExpr> = cfks
                        .iter()
                        .map(|k| BExpr::Not(Box::new(vt.cur_b(&format!("fk_act_{k}"), true))))
                        .collect();
                    upd.insert(
                        "err_fk_integrity".into(),
                        vt.iff_b(
                            "err_fk_integrity",
                            BExpr::Or(vec![
                                vt.cur_b("err_fk_integrity", true),
                                BExpr::And(none_act),
                            ]),
                        ),
                    );
                    for k in cfks {
                        let kv = format!("fk_val_{k}");
                        upd.insert(
                            kv.clone(),
                            vt.iff_b(
                                &kv,
                                BExpr::Or(vec![
                                    vt.cur_b(&kv, true),
                                    vt.cur_b(&format!("fk_act_{k}"), true),
                                ]),
                            ),
                        );
                    }
                }
            }
            "drop_fk" => {
                for (k, e) in prog.fk_universe.iter().enumerate() {
                    if e.0 == step.t && e.1 == step.c {
                        upd.insert(format!("fk_act_{k}"), vt.next_b(&format!("fk_act_{k}"), false));
                        upd.insert(format!("fk_val_{k}"), vt.next_b(&format!("fk_val_{k}"), false));
                    }
                }
            }
            "start_deploy" => {
                guards.push(vt.cur_b(&format!("rel_active_{}", step.r1), true));
                let r2v = format!("rel_active_{}", step.r2);
                upd.insert(r2v.clone(), vt.next_b(&r2v, true));
                if has_rb {
                    upd.insert(
                        "prev_rel".into(),
                        vt.next_v("prev_rel", &Val::Enum(format!("rel_{}", step.r1))),
                    );
                }
            }
            "complete_deploy" => {
                guards.push(vt.cur_b(&format!("rel_active_{}", step.r1), true));
                guards.push(vt.cur_b(&format!("rel_active_{}", step.r2), true));
                let r1v = format!("rel_active_{}", step.r1);
                upd.insert(r1v.clone(), vt.next_b(&r1v, false));
            }
            other => unreachable!("unknown op {other}"),
        }
        transitions.push(BTransition {
            name: format!("act_mig_{idx}"),
            label: describe_step(idx, step),
            rel: vt.finish_rel(guards, &upd),
        });
    }

    // 2. Concurrent application traffic actions
    let sd_set: HashSet<&str> = prog.sd_tables.iter().map(String::as_str).collect();
    for r in &prog.releases {
        let rn = &r.name;
        let rg = vec![vt.cur_b(&format!("rel_active_{rn}"), true)];

        // app_read
        let mut upd_rd: HashMap<String, BExpr> = HashMap::new();
        let miss_r: Vec<BExpr> = r
            .reads
            .iter()
            .map(|(tn, cn)| BExpr::Not(Box::new(vt.cur_b(&format!("col_ex_{}", csuf(tn, cn)), true))))
            .collect();
        if !miss_r.is_empty() {
            let mut args = vec![vt.cur_b("err_rw", true)];
            args.extend(miss_r);
            upd_rd.insert("err_rw".into(), vt.iff_b("err_rw", BExpr::Or(args)));
        }
        let rset: HashSet<(&str, &str)> = r
            .reads
            .iter()
            .map(|(t, c)| (t.as_str(), c.as_str()))
            .collect();
        let mut rtables: Vec<&str> = Vec::new();
        for (tn, _) in &r.reads {
            if !rtables.contains(&tn.as_str()) {
                rtables.push(tn.as_str());
            }
        }
        let mut sd_orph = Vec::new();
        for tn in rtables {
            for (k, e) in prog.fk_universe.iter().enumerate() {
                if e.0 == tn && sd_set.contains(e.2.as_str()) {
                    let pt_sd = prog.t_sd_col[&e.2].as_deref();
                    if pt_sd.is_none_or(|c| !rset.contains(&(e.2.as_str(), c))) {
                        sd_orph.push(BExpr::And(vec![
                            vt.cur_b(&format!("fk_act_{k}"), true),
                            vt.cur_b(&format!("tbl_sd_{}", e.2), true),
                        ]));
                    }
                }
            }
        }
        if !sd_orph.is_empty() {
            let mut args = vec![vt.cur_b("err_soft_delete", true)];
            args.extend(sd_orph);
            upd_rd.insert(
                "err_soft_delete".into(),
                vt.iff_b("err_soft_delete", BExpr::Or(args)),
            );
        }
        transitions.push(BTransition {
            name: format!("act_read_{rn}"),
            label: format!("app_read({rn})"),
            rel: vt.finish_rel(rg.clone(), &upd_rd),
        });

        // app_write
        let mut upd_wr: HashMap<String, BExpr> = HashMap::new();
        let wset: HashSet<(&str, &str)> = r
            .writes
            .iter()
            .map(|(t, c)| (t.as_str(), c.as_str()))
            .collect();
        let mut wtables: Vec<&str> = Vec::new();
        for (tn, _) in &r.writes {
            if !wtables.contains(&tn.as_str()) {
                wtables.push(tn.as_str());
            }
        }
        let mut wr_bad: Vec<BExpr> = r
            .writes
            .iter()
            .map(|(tn, cn)| BExpr::Not(Box::new(vt.cur_b(&format!("col_ex_{}", csuf(tn, cn)), true))))
            .collect();
        for tn in wtables {
            for (ut, uc) in &prog.col_universe {
                if ut == tn && !wset.contains(&(ut.as_str(), uc.as_str())) {
                    let s = csuf(ut, uc);
                    wr_bad.push(BExpr::And(vec![
                        vt.cur_b(&format!("col_ex_{s}"), true),
                        BExpr::Or(vec![
                            vt.cur_b(&format!("col_nn_{s}"), true),
                            vt.cur_b(&format!("col_chknn_{s}"), true),
                        ]),
                        BExpr::Not(Box::new(vt.cur_b(&format!("col_def_{s}"), true))),
                    ]));
                    let reintro = BExpr::And(vec![
                        vt.cur_b(&format!("col_ex_{s}"), true),
                        BExpr::Not(Box::new(vt.cur_b(&format!("col_def_{s}"), true))),
                        BExpr::Not(Box::new(vt.cur_b(&format!("col_nn_{s}"), true))),
                        BExpr::Not(Box::new(vt.cur_b(&format!("col_chknn_{s}"), true))),
                    ]);
                    let nv = format!("col_null_{s}");
                    upd_wr.insert(
                        nv.clone(),
                        vt.iff_b(&nv, BExpr::Or(vec![vt.cur_b(&nv, true), reintro])),
                    );
                }
            }
        }
        if !wr_bad.is_empty() {
            let mut args = vec![vt.cur_b("err_rw", true)];
            args.extend(wr_bad);
            upd_wr.insert("err_rw".into(), vt.iff_b("err_rw", BExpr::Or(args)));
        }
        transitions.push(BTransition {
            name: format!("act_write_{rn}"),
            label: format!("app_write({rn})"),
            rel: vt.finish_rel(rg.clone(), &upd_wr),
        });

        // app_soft_delete
        for tn in &r.soft_deletes {
            let mut upd_sd: HashMap<String, BExpr> = HashMap::new();
            if let Some(sd_c) = prog.t_sd_col[tn].as_deref() {
                let s_sd = csuf(tn, sd_c);
                let ex_v = format!("col_ex_{s_sd}");
                upd_sd.insert(
                    "err_rw".into(),
                    vt.iff_b(
                        "err_rw",
                        BExpr::Or(vec![
                            vt.cur_b("err_rw", true),
                            BExpr::Not(Box::new(vt.cur_b(&ex_v, true))),
                        ]),
                    ),
                );
                let tsd = format!("tbl_sd_{tn}");
                upd_sd.insert(
                    tsd.clone(),
                    vt.iff_b(&tsd, BExpr::Or(vec![vt.cur_b(&tsd, true), vt.cur_b(&ex_v, true)])),
                );
                let cfks: Vec<BExpr> = prog
                    .fk_universe
                    .iter()
                    .enumerate()
                    .filter(|(_, e)| e.2 == *tn && e.4 == "cascade")
                    .map(|(k, _)| vt.cur_b(&format!("fk_act_{k}"), true))
                    .collect();
                if !cfks.is_empty() {
                    upd_sd.insert(
                        "err_soft_delete".into(),
                        vt.iff_b(
                            "err_soft_delete",
                            BExpr::Or(vec![
                                vt.cur_b("err_soft_delete", true),
                                BExpr::And(vec![vt.cur_b(&ex_v, true), or_expr(cfks)]),
                            ]),
                        ),
                    );
                }
            } else {
                upd_sd.insert("err_rw".into(), vt.next_b("err_rw", true));
            }
            transitions.push(BTransition {
                name: format!("act_sdel_{}_{rn}__{tn}", rn.len()),
                label: format!("app_soft_delete({rn}, {tn})"),
                rel: vt.finish_rel(rg.clone(), &upd_sd),
            });
        }

        // app_hard_delete
        for tn in &r.hard_deletes {
            let mut upd_hd: HashMap<String, BExpr> = HashMap::new();
            let mut hd_bad = Vec::new();
            let mut sn_by_col: BTreeMap<(String, String), Vec<usize>> = BTreeMap::new();
            for (k, e) in prog.fk_universe.iter().enumerate() {
                if e.2 != *tn {
                    continue;
                }
                if e.4 == "restrict" {
                    hd_bad.push(vt.cur_b(&format!("fk_act_{k}"), true));
                } else if e.4 == "set_null" {
                    let sfk = csuf(&e.0, &e.1);
                    hd_bad.push(BExpr::And(vec![
                        vt.cur_b(&format!("fk_act_{k}"), true),
                        BExpr::Or(vec![
                            vt.cur_b(&format!("col_nn_{sfk}"), true),
                            vt.cur_b(&format!("col_chknn_{sfk}"), true),
                        ]),
                    ]));
                    sn_by_col
                        .entry((e.0.clone(), e.1.clone()))
                        .or_default()
                        .push(k);
                }
            }
            if !hd_bad.is_empty() {
                let mut args = vec![vt.cur_b("err_fk_integrity", true)];
                args.extend(hd_bad);
                upd_hd.insert(
                    "err_fk_integrity".into(),
                    vt.iff_b("err_fk_integrity", BExpr::Or(args)),
                );
            }
            for ((ct, fkc), ks) in sn_by_col {
                let sfk = csuf(&ct, &fkc);
                let nv = format!("col_null_{sfk}");
                let act_any: Vec<BExpr> = ks
                    .iter()
                    .map(|k| vt.cur_b(&format!("fk_act_{k}"), true))
                    .collect();
                upd_hd.insert(
                    nv.clone(),
                    vt.iff_b(
                        &nv,
                        BExpr::Or(vec![
                            vt.cur_b(&nv, true),
                            BExpr::And(vec![
                                or_expr(act_any),
                                vt.cur_b(&format!("col_ex_{sfk}"), true),
                                BExpr::Not(Box::new(vt.cur_b(&format!("col_nn_{sfk}"), true))),
                                BExpr::Not(Box::new(vt.cur_b(&format!("col_chknn_{sfk}"), true))),
                            ]),
                        ]),
                    ),
                );
            }
            transitions.push(BTransition {
                name: format!("act_hdel_{}_{rn}__{tn}", rn.len()),
                label: format!("app_hard_delete({rn}, {tn})"),
                rel: vt.finish_rel(rg.clone(), &upd_hd),
            });
        }
    }

    // 3. Rollback action
    if has_rb {
        let rb_guards = vec![
            or_expr(
                (1..=num_mig)
                    .map(|v| vt.cur_v("mig_pc", &Val::Int(v as i64)))
                    .collect(),
            ),
            BExpr::Not(Box::new(vt.cur_v("prev_rel", &Val::Enum("rel_none".into())))),
        ];
        let mut upd_rb: HashMap<String, BExpr> = HashMap::new();
        upd_rb.insert(
            "prev_rel".into(),
            vt.next_v("prev_rel", &Val::Enum("rel_none".into())),
        );
        for rn in &prog.rel_order {
            let rv = format!("rel_active_{rn}");
            upd_rb.insert(
                rv.clone(),
                vt.iff_b(&rv, vt.cur_v("prev_rel", &Val::Enum(format!("rel_{rn}")))),
            );
        }
        transitions.push(BTransition {
            name: "act_rollback".into(),
            label: "rollback_release".into(),
            rel: vt.finish_rel(rb_guards, &upd_rb),
        });
    }

    let bad = or_expr(
        prog.checks
            .iter()
            .map(|p| vt.cur_b(err_var_for(p), true))
            .collect(),
    );

    Ok(BSemantics {
        mode: Mode::Bmc,
        horizon: prog.horizon,
        vars: vt.vars,
        init: BExpr::And(init_parts),
        assume,
        bad,
        transitions,
        eventuallies: Vec::new(),
        always_eventuallies: Vec::new(),
        justices: Vec::new(),
        compassions: Vec::new(),
    })
}
