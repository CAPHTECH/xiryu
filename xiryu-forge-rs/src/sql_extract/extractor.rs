//! Stateful SQL DDL/DML analyzer & `.sqlm` IR emitter (`SqlMigrationExtractor`).

use std::collections::{BTreeMap, HashMap, HashSet};
use std::path::Path;

use super::lexer::{
    split_statements, tokenize_sql, tokens_snippet, Cursor, StmtOrPragma, Token, TokenKind,
};
use super::{
    match_deploy_pragma, normalize_on_delete, py_repr, sql_err, validate_sqlm_ident, ColDef,
    ConstraintInfo, FkDef, ManifestData, ReleaseDef, SqlExtractError, SqlInputUnit, TableState,
    MAX_COLS_PER_TABLE, MAX_RAW_MIG_STMTS, MAX_RELEASES, MAX_TABLES, MAX_TOTAL_COLS, MAX_TOTAL_FKS,
};

const SERIAL_TYPES: [&str; 6] = [
    "serial",
    "smallserial",
    "bigserial",
    "serial2",
    "serial4",
    "serial8",
];

const COL_MODIFIER_STOP_WORDS: [&str; 17] = [
    "NOT",
    "NULL",
    "PRIMARY",
    "UNIQUE",
    "REFERENCES",
    "CHECK",
    "CONSTRAINT",
    "DEFAULT",
    "AUTO_INCREMENT",
    "GENERATED",
    "COLLATE",
    "COMMENT",
    "CHARACTER",
    "CHARSET",
    "ON",
    "ALGORITHM",
    "LOCK",
];

const TYPE_DISALLOWED_STARTERS: [&str; 23] = [
    "NOT",
    "NULL",
    "PRIMARY",
    "UNIQUE",
    "REFERENCES",
    "CHECK",
    "CONSTRAINT",
    "DEFAULT",
    "AUTO_INCREMENT",
    "GENERATED",
    "COLLATE",
    "COMMENT",
    "CHARACTER",
    "CHARSET",
    "ON",
    "ALGORITHM",
    "LOCK",
    "KEY",
    "INDEX",
    "FOREIGN",
    "AS",
    "STORED",
    "VIRTUAL",
];

const HARMLESS_SET_VARS: [&str; 7] = [
    "lock_timeout",
    "statement_timeout",
    "idle_in_transaction_session_timeout",
    "lock_wait_timeout",
    "innodb_lock_wait_timeout",
    "client_min_messages",
    "check_function_bodies",
];

const SQL_LITERAL_NON_COLS: [&str; 9] = [
    "TRUE",
    "FALSE",
    "CURRENT_TIMESTAMP",
    "CURRENT_DATE",
    "CURRENT_TIME",
    "LOCALTIMESTAMP",
    "LOCALTIME",
    "CURRENT_USER",
    "SESSION_USER",
];

#[derive(Debug, Default)]
struct TxState {
    active: bool,
    start_line: Option<usize>,
    has_not_valid: bool,
    has_access_exclusive_alter: bool,
    has_update: bool,
}

impl TxState {
    fn reset(&mut self, active: bool, start_line: Option<usize>) {
        self.active = active;
        self.start_line = start_line;
        self.has_not_valid = false;
        self.has_access_exclusive_alter = false;
        self.has_update = false;
    }
}

struct ParsedColDef {
    name: String,
    line: usize,
    sql_type: String,
    pk: bool,
    not_null: bool,
    explicit_null: bool,
    has_default: bool,
    default_is_null: bool,
    unique: bool,
    inline_fk: Option<(String, String, Option<String>, Option<String>, Option<String>)>,
    named_constraints: Vec<(String, String)>,
    had_explicit_nullability: bool,
    had_explicit_default: bool,
    had_explicit_unique: bool,
}

pub struct SqlMigrationExtractor {
    pub dialect: String,
    pub tables_order: Vec<String>,
    pub tables: HashMap<String, TableState>,
    table_explicit_schema: HashMap<String, String>,
    migration_started: bool,
    mig_steps: Vec<String>,
    mig_step_origins: HashMap<usize, (String, usize, String)>,
    file_end_step: Vec<(SqlInputUnit, usize)>,
}

impl SqlMigrationExtractor {
    pub fn new(dialect: String) -> Self {
        Self {
            dialect,
            tables_order: Vec::new(),
            tables: HashMap::new(),
            table_explicit_schema: HashMap::new(),
            migration_started: false,
            mig_steps: Vec::new(),
            mig_step_origins: HashMap::new(),
            file_end_step: Vec::new(),
        }
    }

    fn register_schema_qualifier(
        &mut self,
        table_key: &str,
        table_display: &str,
        schema_name: &str,
        filename: &str,
        line: usize,
        snippet: &str,
    ) -> Result<(), SqlExtractError> {
        let schema_key = schema_name.to_ascii_lowercase();
        if let Some(prev) = self.table_explicit_schema.get(table_key) {
            if prev != &schema_key {
                return Err(sql_err(
                    filename,
                    Some(line),
                    &format!(
                        "conflicting schemas {} and {} for table {}",
                        py_repr(prev),
                        py_repr(&schema_key),
                        py_repr(table_display)
                    ),
                    Some(snippet),
                ));
            }
        }
        self.table_explicit_schema
            .insert(table_key.to_string(), schema_key);
        Ok(())
    }

    fn parse_table_ref(&mut self, cur: &mut Cursor) -> Result<(String, String, usize), SqlExtractError> {
        let (first, line) = cur.parse_raw_ident("table or schema")?;
        if cur.match_punct(".").is_some() {
            let (second, line2) = cur.parse_ident("table")?;
            if cur.match_punct(".").is_some() {
                return Err(cur.err(
                    "more than two name components (<schema>.<table>) are not supported",
                    Some(line2),
                ));
            }
            let tkey = second.to_ascii_lowercase();
            let fname = cur.filename.clone();
            let snip = cur.snippet.clone();
            self.register_schema_qualifier(&tkey, &second, &first, &fname, line, &snip)?;
            let disp = self
                .tables
                .get(&tkey)
                .map_or(second, |t| t.name.clone());
            return Ok((tkey, disp, line));
        }
        validate_sqlm_ident(
            &first,
            "table",
            &cur.filename,
            Some(line),
            Some(&cur.snippet),
        )?;
        let tkey = first.to_ascii_lowercase();
        let disp = self.tables.get(&tkey).map_or(first, |t| t.name.clone());
        Ok((tkey, disp, line))
    }

    fn require_table_err(
        &self,
        tkey: &str,
        tdisplay: &str,
        cur: &Cursor,
        line: Option<usize>,
    ) -> Result<&TableState, SqlExtractError> {
        self.tables.get(tkey).ok_or_else(|| {
            cur.err(
                &format!("reference to undeclared table {}", py_repr(tdisplay)),
                line,
            )
        })
    }

    fn require_live_col_clone(
        tstate: &TableState,
        col_name: &str,
        cur: &Cursor,
        line: Option<usize>,
    ) -> Result<ColDef, SqlExtractError> {
        tstate
            .live_cols
            .get(&col_name.to_ascii_lowercase())
            .cloned()
            .ok_or_else(|| {
                cur.err(
                    &format!(
                        "column {} does not exist on table {}",
                        py_repr(col_name),
                        py_repr(&tstate.name)
                    ),
                    line,
                )
            })
    }

    fn normalize_sql_type_str(&self, raw_type: &str, context: &str) -> Result<String, SqlExtractError> {
        let toks = tokenize_sql(raw_type, context, &self.dialect)?;
        if toks.is_empty()
            || toks
                .iter()
                .any(|t| matches!(t.kind, TokenKind::PragmaStmt | TokenKind::PragmaSoftDelete))
        {
            return Err(SqlExtractError::new(format!(
                "{context}: invalid column SQL type {}",
                py_repr(raw_type)
            )));
        }
        let mut tcur = Cursor::new(&toks, context, 1, raw_type);
        let norm = self.parse_sql_type(&mut tcur)?;
        tcur.ensure_end()?;
        Ok(norm)
    }

    pub fn load_manifest_tables(&mut self, manifest: &ManifestData) -> Result<(), SqlExtractError> {
        let fname = &manifest.source_name;
        for (tstate_in, _) in &manifest.tables {
            let tkey = tstate_in.name.to_ascii_lowercase();
            if self.tables.contains_key(&tkey) {
                return Err(SqlExtractError::new(format!(
                    "{fname}: duplicate table {} in manifest",
                    py_repr(&tstate_in.name)
                )));
            }
            let mut tstate = tstate_in.clone();
            for bcol in &mut tstate.baseline_cols {
                if let Some(raw_t) = bcol.sql_type.clone() {
                    let norm_t = self.normalize_sql_type_str(
                        &raw_t,
                        &format!("{fname} ({}.{}.type)", tstate.name, bcol.name),
                    )?;
                    bcol.sql_type = Some(norm_t.clone());
                    if let Some(lc) = tstate.live_cols.get_mut(&bcol.name.to_ascii_lowercase()) {
                        lc.sql_type = Some(norm_t);
                    }
                }
            }
            self.tables.insert(tkey.clone(), tstate);
            self.tables_order.push(tkey);
        }

        // Second pass for manifest FKs (supports forward table references)
        for (tstate_in, pending_fks) in &manifest.tables {
            let child_tkey = tstate_in.name.to_ascii_lowercase();
            let child_name = tstate_in.name.clone();
            for (fk_col_raw, fk_ref_raw, on_del, cname_fk) in pending_fks {
                let cdef_name = {
                    let ts = self.tables.get(&child_tkey).unwrap();
                    let Some(cdef) = ts.live_cols.get(&fk_col_raw.to_ascii_lowercase()) else {
                        return Err(SqlExtractError::new(format!(
                            "{fname}: FK column {} not found in table {}",
                            py_repr(fk_col_raw),
                            py_repr(&child_name)
                        )));
                    };
                    cdef.name.clone()
                };
                if !fk_ref_raw.contains('.') {
                    return Err(SqlExtractError::new(format!(
                        "{fname}: FK ref {} on {child_name}.{cdef_name} must be '<parent_table>.<parent_col>'",
                        py_repr(fk_ref_raw)
                    )));
                }
                let parts: Vec<&str> = fk_ref_raw.split('.').collect();
                if parts.len() != 2 {
                    return Err(SqlExtractError::new(format!(
                        "{fname}: FK ref {} on {child_name}.{cdef_name} must be '<parent_table>.<parent_col>'",
                        py_repr(fk_ref_raw)
                    )));
                }
                let pt_raw = parts[0].trim();
                let pc_raw = parts[1].trim();
                let (pt_name, pc_name) = {
                    let Some(pt_state) = self.tables.get(&pt_raw.to_ascii_lowercase()) else {
                        return Err(SqlExtractError::new(format!(
                            "{fname}: FK on {child_name}.{cdef_name} references unknown table {}",
                            py_repr(pt_raw)
                        )));
                    };
                    let Some(pc_def) = pt_state.live_cols.get(&pc_raw.to_ascii_lowercase()) else {
                        return Err(SqlExtractError::new(format!(
                            "{fname}: FK on {child_name}.{cdef_name} references unknown column {}.{pc_raw}",
                            pt_state.name
                        )));
                    };
                    (pt_state.name.clone(), pc_def.name.clone())
                };
                if (child_name.to_ascii_lowercase(), cdef_name.to_ascii_lowercase())
                    == (pt_name.to_ascii_lowercase(), pc_name.to_ascii_lowercase())
                {
                    return Err(SqlExtractError::new(format!(
                        "{fname}: self-column foreign key {child_name}.{cdef_name} -> {pt_name}.{pc_name} is invalid"
                    )));
                }
                let ts = self.tables.get_mut(&child_tkey).unwrap();
                let ckey = cdef_name.to_ascii_lowercase();
                if ts.live_fks.contains_key(&ckey) {
                    return Err(SqlExtractError::new(format!(
                        "{fname}: multiple foreign keys on {child_name}.{cdef_name} are not supported"
                    )));
                }
                let fk_def = FkDef {
                    col: cdef_name.clone(),
                    parent_table: pt_name,
                    parent_col: pc_name,
                    on_delete: on_del.clone(),
                };
                ts.baseline_fks.push(fk_def.clone());
                ts.live_fks.insert(ckey, fk_def);
                if let Some(cname) = cname_fk {
                    let c_low = cname.to_ascii_lowercase();
                    if ts.live_constraints.contains_key(&c_low) {
                        return Err(SqlExtractError::new(format!(
                            "{fname}: duplicate constraint name {} on table {}",
                            py_repr(cname),
                            py_repr(&child_name)
                        )));
                    }
                    ts.live_constraints.insert(
                        c_low,
                        ConstraintInfo {
                            name: cname.clone(),
                            kind: "fk".to_string(),
                            col: cdef_name,
                            valid: true,
                        },
                    );
                }
            }
        }

        Ok(())
    }

    pub fn process_unit(&mut self, unit: &SqlInputUnit) -> Result<(), SqlExtractError> {
        let tokens = tokenize_sql(&unit.content, &unit.label, &self.dialect)?;
        let items = split_statements(&tokens, &unit.label)?;
        let mut tx = TxState::default();

        for item in items {
            match item {
                StmtOrPragma::Pragma(p) => {
                    self.migration_started = true;
                    if p.directive != "migration_start" {
                        let idx = self.mig_steps.len();
                        self.mig_step_origins
                            .insert(idx, (p.filename, p.line, p.raw));
                        self.mig_steps.push(p.directive);
                    }
                }
                StmtOrPragma::Stmt(stmt) => {
                    self.process_statement(&stmt, &mut tx)?;
                }
            }
        }

        if tx.active {
            return Err(sql_err(
                &unit.label,
                tx.start_line,
                "unclosed BEGIN / START TRANSACTION block at end of file",
                None,
            ));
        }

        self.file_end_step.push((unit.clone(), self.mig_steps.len()));
        Ok(())
    }

    fn process_statement(
        &mut self,
        stmt: &super::lexer::SqlStatement,
        tx: &mut TxState,
    ) -> Result<(), SqlExtractError> {
        let mut cur = Cursor::new(&stmt.tokens, &stmt.filename, stmt.line, &stmt.snippet);
        let Some(first) = cur.peek().cloned() else {
            return Ok(());
        };
        let kw = first.upper();

        match kw.as_str() {
            "BEGIN" => {
                self.parse_begin(&mut cur)?;
                if tx.active {
                    return Err(cur.err("nested BEGIN inside an active transaction block", Some(stmt.line)));
                }
                tx.reset(true, Some(stmt.line));
                Ok(())
            }
            "START" => {
                self.parse_start_transaction(&mut cur)?;
                if tx.active {
                    return Err(cur.err(
                        "nested START TRANSACTION inside an active transaction block",
                        Some(stmt.line),
                    ));
                }
                tx.reset(true, Some(stmt.line));
                Ok(())
            }
            "COMMIT" | "END" => {
                self.parse_commit(&mut cur)?;
                if !tx.active {
                    return Err(cur.err(&format!("{kw} without an active transaction block"), Some(stmt.line)));
                }
                tx.reset(false, None);
                Ok(())
            }
            "ROLLBACK" => Err(cur.err(
                "ROLLBACK statement is not allowed in migration script",
                Some(stmt.line),
            )),
            "SAVEPOINT" | "RELEASE" => Err(cur.err(
                &format!("{kw} statement is not supported"),
                Some(stmt.line),
            )),
            "SET" => self.parse_set_session(&mut cur),
            "RESET" => self.parse_reset_session(&mut cur),
            "CREATE" => self.parse_create(&mut cur, tx),
            "ALTER" => self.parse_alter(&mut cur, tx),
            "UPDATE" => {
                if self.dialect == "postgres" && tx.active && tx.has_access_exclusive_alter {
                    return Err(cur.err(
                        "UPDATE backfill cannot run in the same PostgreSQL transaction as an ACCESS EXCLUSIVE ALTER TABLE action",
                        Some(stmt.line),
                    ));
                }
                self.parse_update_backfill(&mut cur)?;
                if tx.active {
                    tx.has_update = true;
                }
                Ok(())
            }
            _ => Err(cur.err(
                &format!("unsupported SQL statement starting with {}", py_repr(&first.raw)),
                Some(stmt.line),
            )),
        }
    }

    fn parse_begin(&self, cur: &mut Cursor) -> Result<(), SqlExtractError> {
        cur.expect_word("BEGIN")?;
        cur.match_words(&["TRANSACTION", "WORK"]);
        self.consume_tx_modes(cur)?;
        cur.ensure_end()
    }

    fn parse_start_transaction(&self, cur: &mut Cursor) -> Result<(), SqlExtractError> {
        cur.expect_word("START")?;
        cur.expect_word("TRANSACTION")?;
        self.consume_tx_modes(cur)?;
        cur.ensure_end()
    }

    fn consume_tx_modes(&self, cur: &mut Cursor) -> Result<(), SqlExtractError> {
        while !cur.at_end() {
            if cur.match_word("ISOLATION").is_some() {
                cur.expect_word("LEVEL")?;
                if cur.match_word("READ").is_some() {
                    if cur.match_words(&["COMMITTED", "UNCOMMITTED"]).is_none() {
                        return Err(cur.err("invalid ISOLATION LEVEL READ mode", None));
                    }
                } else if cur.match_word("REPEATABLE").is_some() {
                    cur.expect_word("READ")?;
                } else if cur.match_word("SERIALIZABLE").is_none() {
                    return Err(cur.err("invalid ISOLATION LEVEL", None));
                }
            } else if cur.match_word("READ").is_some() {
                if cur.match_words(&["WRITE", "ONLY"]).is_none() {
                    return Err(cur.err("expected READ WRITE or READ ONLY", None));
                }
            } else if cur.match_word("NOT").is_some() {
                cur.expect_word("DEFERRABLE")?;
            } else if cur.match_word("DEFERRABLE").is_some() {
                // ok
            } else {
                break;
            }
            cur.match_punct(",");
        }
        Ok(())
    }

    fn parse_commit(&self, cur: &mut Cursor) -> Result<(), SqlExtractError> {
        cur.advance()?;
        cur.match_words(&["TRANSACTION", "WORK"]);
        if cur.match_word("AND").is_some() {
            if cur.match_word("NO").is_some() {
                cur.expect_word("CHAIN")?;
            } else {
                if let Some(chain_tok) = cur.match_word("CHAIN") {
                    return Err(cur.err(
                        "COMMIT/END AND CHAIN implicitly starts a new transaction and is not supported; use COMMIT [AND NO CHAIN]",
                        Some(chain_tok.line),
                    ));
                }
                cur.expect_word("NO")?;
            }
        }
        cur.ensure_end()
    }

    fn parse_set_session(&self, cur: &mut Cursor) -> Result<(), SqlExtractError> {
        cur.expect_word("SET")?;
        if cur.match_words(&["LOCAL", "SESSION"]).is_some() {
            // ok
        } else if cur.match_op("@@").is_some() {
            let scope = cur.peek().cloned();
            let dot_next = cur.peek_offset(1).is_some_and(|t| t.is_punct("."));
            if let Some(st) = scope {
                if st.is_word_in(&["SESSION", "LOCAL"]) && dot_next {
                    cur.advance()?;
                    cur.advance()?;
                } else if st.is_word("GLOBAL") {
                    return Err(cur.err("SET @@GLOBAL is not allowed in migration script", None));
                }
            }
        }

        let Some(var_tok) = cur.peek().cloned() else {
            return Err(cur.err("expected session parameter name after SET", None));
        };
        if !matches!(var_tok.kind, TokenKind::Word | TokenKind::QIdent) {
            return Err(cur.err("expected session parameter name after SET", None));
        }
        cur.advance()?;
        let var_name = var_tok.value.to_ascii_lowercase();
        if !HARMLESS_SET_VARS.contains(&var_name.as_str()) {
            return Err(cur.err(
                &format!("unsupported or unsafe SET parameter {}", py_repr(&var_tok.raw)),
                None,
            ));
        }

        if cur.match_op("=").is_none() && cur.match_word("TO").is_none() {
            return Err(cur.err(
                &format!("expected '=' or 'TO' after SET {}", var_tok.raw),
                None,
            ));
        }

        if cur.at_end() {
            return Err(cur.err(&format!("missing value in SET {}", var_tok.raw), None));
        }
        let val_toks = &cur.tokens[cur.pos..];
        cur.pos = cur.tokens.len();
        let valid_val = (val_toks.len() == 1
            && matches!(
                val_toks[0].kind,
                TokenKind::StringLit | TokenKind::Number | TokenKind::Word
            ))
            || (val_toks.len() == 2
                && (val_toks[0].is_op("-") || val_toks[0].is_op("+"))
                && val_toks[1].kind == TokenKind::Number);
        if !valid_val {
            let joined = val_toks
                .iter()
                .map(|t| t.raw.as_str())
                .collect::<Vec<_>>()
                .join(" ");
            return Err(cur.err(
                &format!(
                    "expected single literal value in SET {}, got {}",
                    var_tok.raw,
                    py_repr(&joined)
                ),
                None,
            ));
        }
        Ok(())
    }

    fn parse_reset_session(&self, cur: &mut Cursor) -> Result<(), SqlExtractError> {
        cur.expect_word("RESET")?;
        let Some(var_tok) = cur.peek().cloned() else {
            return Err(cur.err("expected session parameter name after RESET", None));
        };
        if !matches!(var_tok.kind, TokenKind::Word | TokenKind::QIdent) {
            return Err(cur.err("expected session parameter name after RESET", None));
        }
        cur.advance()?;
        if !HARMLESS_SET_VARS.contains(&var_tok.value.to_ascii_lowercase().as_str()) {
            return Err(cur.err(
                &format!("unsupported RESET parameter {}", py_repr(&var_tok.raw)),
                None,
            ));
        }
        cur.ensure_end()
    }

    fn parse_create(&mut self, cur: &mut Cursor, tx: &TxState) -> Result<(), SqlExtractError> {
        cur.expect_word("CREATE")?;
        let Some(nxt) = cur.peek().cloned() else {
            return Err(cur.err("incomplete CREATE statement", None));
        };
        if nxt.is_word("TABLE") {
            return self.parse_create_table(cur);
        }
        if nxt.is_word("UNIQUE") || nxt.is_word("INDEX") {
            return self.parse_create_index(cur, tx);
        }
        Err(cur.err(
            &format!("unsupported CREATE {} statement", nxt.raw.to_ascii_uppercase()),
            None,
        ))
    }

    fn parse_create_table(&mut self, cur: &mut Cursor) -> Result<(), SqlExtractError> {
        cur.expect_word("TABLE")?;
        if cur.match_word("IF").is_some() {
            cur.expect_word("NOT")?;
            cur.expect_word("EXISTS")?;
        }
        let (tkey, tname, tline) = self.parse_table_ref(cur)?;
        if self.tables.contains_key(&tkey) {
            return Err(cur.err(
                &format!("duplicate CREATE TABLE for already-declared table {}", py_repr(&tname)),
                Some(tline),
            ));
        }
        if cur.match_words(&["AS", "LIKE", "PARTITION"]).is_some() {
            return Err(cur.err("CREATE TABLE AS / LIKE / PARTITION OF is not supported", None));
        }

        let lparen_code_pos = cur.pos;
        let lparen = cur.expect_punct("(")?;
        let raw_body_slice = self.extract_create_table_raw_body(cur, &lparen, lparen_code_pos)?;
        self.consume_create_table_options(cur)?;
        cur.ensure_end()?;

        let tstate = TableState::new(tname);
        self.tables.insert(tkey.clone(), tstate);
        self.tables_order.push(tkey.clone());

        if let Err(e) = self.populate_created_table(&tkey, &raw_body_slice, cur) {
            self.tables.remove(&tkey);
            if self.tables_order.last().is_some_and(|k| k == &tkey) {
                self.tables_order.pop();
            }
            return Err(e);
        }
        Ok(())
    }

    fn extract_create_table_raw_body(
        &self,
        cur: &mut Cursor,
        lparen_tok: &Token,
        lparen_code_pos: usize,
    ) -> Result<Vec<Token>, SqlExtractError> {
        let mut depth = 1usize;
        let mut close_code_pos: Option<usize> = None;
        while !cur.at_end() {
            let code_pos = cur.pos;
            let t = cur.advance()?;
            if t.is_punct("(") {
                depth += 1;
            } else if t.is_punct(")") {
                depth -= 1;
                if depth == 0 {
                    close_code_pos = Some(code_pos);
                    break;
                }
            }
        }
        let Some(ccp) = close_code_pos else {
            return Err(cur.err("unclosed '(' in CREATE TABLE definition", Some(lparen_tok.line)));
        };
        let raw_start = cur.raw_index_of_code_pos(lparen_code_pos) + 1;
        let raw_end = cur.raw_index_of_code_pos(ccp);
        Ok(cur.raw_tokens[raw_start..raw_end].to_vec())
    }

    fn consume_create_table_options(&self, cur: &mut Cursor) -> Result<(), SqlExtractError> {
        while !cur.at_end() {
            if cur.match_word("WITHOUT").is_some() {
                cur.expect_word("OIDS")?;
            } else if cur.match_word("WITH").is_some() {
                self.skip_balanced_parens(cur)?;
            } else if cur.match_word("TABLESPACE").is_some() {
                cur.parse_raw_ident("tablespace")?;
            } else if cur.match_words(&["ENGINE", "ROW_FORMAT"]).is_some() {
                cur.match_op("=");
                cur.parse_raw_ident("table option")?;
            } else if cur.match_word("DEFAULT").is_some() {
                if cur.match_word("CHARACTER").is_some() {
                    cur.expect_word("SET")?;
                } else if cur.match_words(&["CHARSET", "COLLATE"]).is_none() {
                    return Err(cur.err("unsupported DEFAULT table option after CREATE TABLE", None));
                }
                cur.match_op("=");
                cur.parse_raw_ident("charset/collation")?;
            } else if cur.match_word("CHARACTER").is_some() {
                cur.expect_word("SET")?;
                cur.match_op("=");
                cur.parse_raw_ident("charset")?;
            } else if cur.match_words(&["CHARSET", "COLLATE"]).is_some() {
                cur.match_op("=");
                cur.parse_raw_ident("charset/collation")?;
            } else if cur.match_word("AUTO_INCREMENT").is_some() {
                cur.match_op("=");
                let nt = cur.peek();
                if nt.is_none_or(|t| t.kind != TokenKind::Number) {
                    return Err(cur.err("expected integer after table AUTO_INCREMENT", None));
                }
                cur.advance()?;
            } else if cur.match_word("COMMENT").is_some() {
                cur.match_op("=");
                let st = cur.peek();
                if st.is_none_or(|t| t.kind != TokenKind::StringLit) {
                    return Err(cur.err("expected string literal after table COMMENT", None));
                }
                cur.advance()?;
            } else if cur.match_punct(",").is_some() {
                continue;
            } else {
                let bad = cur.peek().unwrap().clone();
                return Err(cur.err(
                    &format!("unsupported CREATE TABLE clause {}", py_repr(&bad.raw)),
                    Some(bad.line),
                ));
            }
        }
        Ok(())
    }

    fn skip_balanced_parens(&self, cur: &mut Cursor) -> Result<Vec<Token>, SqlExtractError> {
        let lp = cur.expect_punct("(")?;
        let mut inner = Vec::new();
        let mut depth = 1usize;
        while !cur.at_end() {
            let t = cur.advance()?;
            if t.is_punct("(") {
                depth += 1;
                inner.push(t);
            } else if t.is_punct(")") {
                depth -= 1;
                if depth == 0 {
                    return Ok(inner);
                }
                inner.push(t);
            } else {
                inner.push(t);
            }
        }
        Err(cur.err("unclosed '('", Some(lp.line)))
    }

    fn split_top_level_items_with_pragmas(
        &self,
        raw_body: &[Token],
        cur: &Cursor,
    ) -> Result<(Vec<Vec<Token>>, Vec<bool>, HashSet<String>), SqlExtractError> {
        let mut items: Vec<Vec<Token>> = Vec::new();
        let mut item_soft_delete: Vec<bool> = Vec::new();
        let mut named_soft_deletes = HashSet::new();

        let mut cur_item: Vec<Token> = Vec::new();
        let mut cur_sd = false;
        let mut last_comma_line: Option<usize> = None;
        let mut depth = 0i32;

        for tok in raw_body {
            if tok.kind == TokenKind::PragmaSoftDelete {
                if !tok.value.is_empty() {
                    let target = tok
                        .value
                        .rsplit('.')
                        .next()
                        .unwrap()
                        .to_ascii_lowercase();
                    named_soft_deletes.insert(target);
                } else if cur_item.is_empty()
                    && !items.is_empty()
                    && last_comma_line == Some(tok.line)
                {
                    if let Some(last) = item_soft_delete.last_mut() {
                        *last = true;
                    }
                } else {
                    cur_sd = true;
                }
                continue;
            }

            if tok.is_punct("(") {
                depth += 1;
                cur_item.push(tok.clone());
            } else if tok.is_punct(")") {
                depth -= 1;
                cur_item.push(tok.clone());
            } else if tok.is_punct(",") && depth == 0 {
                if cur_item.is_empty() {
                    return Err(cur.err(
                        "empty item in CREATE TABLE column/constraint list",
                        Some(tok.line),
                    ));
                }
                items.push(std::mem::take(&mut cur_item));
                item_soft_delete.push(cur_sd);
                cur_sd = false;
                last_comma_line = Some(tok.line);
            } else {
                cur_item.push(tok.clone());
            }
        }

        if !cur_item.is_empty() {
            items.push(cur_item);
            item_soft_delete.push(cur_sd);
        } else if cur_sd {
            return Err(cur.err("dangling -- xiryu: soft_delete at end of CREATE TABLE", None));
        }

        Ok((items, item_soft_delete, named_soft_deletes))
    }

    fn is_table_constraint_item(item_tokens: &[Token]) -> bool {
        let Some(t0) = item_tokens.first() else {
            return false;
        };
        if t0.kind != TokenKind::Word {
            return false;
        }
        let w0 = t0.upper();
        if matches!(w0.as_str(), "CONSTRAINT" | "FOREIGN" | "CHECK" | "FULLTEXT" | "SPATIAL" | "EXCLUDE") {
            return true;
        }
        if w0 == "PRIMARY" {
            return item_tokens.get(1).is_some_and(|t| t.is_word("KEY"));
        }
        if w0 == "UNIQUE" {
            if item_tokens.get(1).is_some_and(|t| {
                t.is_punct("(") || t.is_word_in(&["INDEX", "KEY"])
            }) {
                return true;
            }
            if item_tokens.get(2).is_some_and(|t| t.is_punct("(")) {
                return true;
            }
            return false;
        }
        if matches!(w0.as_str(), "INDEX" | "KEY") {
            if item_tokens.get(1).is_some_and(|t| t.is_punct("(")) {
                return true;
            }
            if item_tokens.get(2).is_some_and(|t| t.is_punct("(")) {
                return true;
            }
            return false;
        }
        false
    }

    fn populate_created_table(
        &mut self,
        tkey: &str,
        raw_body: &[Token],
        parent_cur: &Cursor,
    ) -> Result<(), SqlExtractError> {
        let (items, item_sd_flags, mut named_sds) =
            self.split_top_level_items_with_pragmas(raw_body, parent_cur)?;
        let tname = self.tables[tkey].name.clone();
        if items.is_empty() {
            return Err(parent_cur.err(
                &format!("CREATE TABLE {} must declare at least one column", py_repr(&tname)),
                None,
            ));
        }

        let mut explicit_null_cols = HashSet::new();
        let mut pending_fks: Vec<(String, String, String, Option<String>, Option<String>, usize)> =
            Vec::new();
        let mut pending_table_constraints: Vec<Vec<Token>> = Vec::new();

        // Pass 1: columns
        for (item_toks, has_sd_pragma) in items.into_iter().zip(item_sd_flags.into_iter()) {
            if Self::is_table_constraint_item(&item_toks) {
                if has_sd_pragma {
                    return Err(sql_err(
                        &parent_cur.filename,
                        Some(item_toks[0].line),
                        "-- xiryu: soft_delete must annotate a column definition, not a table constraint",
                        Some(&tokens_snippet(&item_toks)),
                    ));
                }
                pending_table_constraints.push(item_toks);
                continue;
            }

            let mut ic = Cursor::new(
                &item_toks,
                &parent_cur.filename,
                item_toks[0].line,
                &tokens_snippet(&item_toks),
            );
            let parsed = self.parse_column_def(&mut ic, true, true, false)?;
            ic.ensure_end()?;

            let ckey = parsed.name.to_ascii_lowercase();
            {
                let ts = self.tables.get(tkey).unwrap();
                if ts.live_cols.contains_key(&ckey) {
                    return Err(ic.err(
                        &format!(
                            "duplicate column {} in CREATE TABLE {}",
                            py_repr(&parsed.name),
                            py_repr(&tname)
                        ),
                        Some(parsed.line),
                    ));
                }
                if parsed.pk && ts.baseline_cols.iter().any(|c| c.pk) {
                    return Err(ic.err(
                        &format!(
                            "multiple PRIMARY KEY columns in table {} are not supported",
                            py_repr(&tname)
                        ),
                        Some(parsed.line),
                    ));
                }
            }

            let is_sd = has_sd_pragma || named_sds.contains(&ckey) || ckey == "deleted_at";
            named_sds.remove(&ckey);
            if is_sd && self.tables[tkey].baseline_cols.iter().any(|c| c.soft_delete) {
                return Err(ic.err(
                    &format!("table {} cannot declare multiple soft_delete columns", py_repr(&tname)),
                    Some(parsed.line),
                ));
            }
            if parsed.explicit_null || parsed.default_is_null {
                explicit_null_cols.insert(ckey.clone());
            }

            let cdef = ColDef {
                name: parsed.name.clone(),
                pk: parsed.pk,
                not_null: parsed.not_null,
                has_default: parsed.has_default,
                unique: parsed.unique,
                soft_delete: is_sd,
                sql_type: Some(parsed.sql_type),
            };
            {
                let ts = self.tables.get_mut(tkey).unwrap();
                ts.baseline_cols.push(cdef.clone());
                ts.known_col_names.insert(ckey.clone(), parsed.name.clone());
                ts.live_cols.insert(ckey, cdef);
            }

            for (con_name, con_kind) in &parsed.named_constraints {
                self.record_constraint(
                    tkey,
                    con_name,
                    con_kind,
                    &parsed.name,
                    true,
                    &ic,
                    Some(parsed.line),
                )?;
            }

            if let Some((pt_key, pt_disp, pc_opt, on_del, fk_cname)) = parsed.inline_fk {
                let spec = match pc_opt {
                    Some(pc) => format!("{pt_disp}.{pc}"),
                    None => pt_disp,
                };
                pending_fks.push((parsed.name, pt_key, spec, on_del, fk_cname, parsed.line));
            }
        }

        if self.tables[tkey].baseline_cols.is_empty() {
            return Err(parent_cur.err(
                &format!("CREATE TABLE {} must declare at least one column", py_repr(&tname)),
                None,
            ));
        }

        if !named_sds.is_empty() {
            let mut missing: Vec<String> = named_sds.into_iter().collect();
            missing.sort();
            return Err(parent_cur.err(
                &format!(
                    "-- xiryu: soft_delete references unknown column(s) {} in table {}",
                    missing.join(", "),
                    py_repr(&tname)
                ),
                None,
            ));
        }

        // Pass 2: table-level constraints
        for tc_toks in pending_table_constraints {
            let mut tc = Cursor::new(
                &tc_toks,
                &parent_cur.filename,
                tc_toks[0].line,
                &tokens_snippet(&tc_toks),
            );
            self.parse_create_table_constraint(
                &mut tc,
                tkey,
                &explicit_null_cols,
                &mut pending_fks,
            )?;
            tc.ensure_end()?;
        }

        // Pass 3: FKs
        for (col_name, pt_key, pt_pc_spec, on_del, fk_cname, fk_line) in pending_fks {
            let (pt_disp, pc_raw) = match pt_pc_spec.split_once('.') {
                Some((a, b)) => (a, Some(b)),
                None => (pt_pc_spec.as_str(), None),
            };
            let (pt_name, pc_name, parent_in_baseline) = {
                let pt_state = self.require_table_err(&pt_key, pt_disp, parent_cur, Some(fk_line))?;
                let pc_def = self.resolve_parent_fk_col(pt_state, pc_raw, parent_cur, Some(fk_line))?;
                let in_base = pt_state
                    .baseline_cols
                    .iter()
                    .any(|bc| bc.name.eq_ignore_ascii_case(&pc_def.name));
                (pt_state.name.clone(), pc_def.name.clone(), in_base)
            };

            if (tname.to_ascii_lowercase(), col_name.to_ascii_lowercase())
                == (pt_name.to_ascii_lowercase(), pc_name.to_ascii_lowercase())
            {
                return Err(parent_cur.err(
                    &format!(
                        "self-column foreign key {tname}.{col_name} -> {pt_name}.{pc_name} is invalid"
                    ),
                    Some(fk_line),
                ));
            }
            if self.tables[tkey]
                .live_fks
                .contains_key(&col_name.to_ascii_lowercase())
            {
                return Err(parent_cur.err(
                    &format!(
                        "multiple foreign keys on column {tname}.{col_name} are not supported"
                    ),
                    Some(fk_line),
                ));
            }

            let fk_obj = FkDef {
                col: col_name.clone(),
                parent_table: pt_name.clone(),
                parent_col: pc_name.clone(),
                on_delete: on_del.clone(),
            };
            self.tables
                .get_mut(tkey)
                .unwrap()
                .live_fks
                .insert(col_name.to_ascii_lowercase(), fk_obj.clone());

            if let Some(cn) = fk_cname {
                self.record_constraint(
                    tkey,
                    &cn,
                    "fk",
                    &col_name,
                    true,
                    parent_cur,
                    Some(fk_line),
                )?;
            }

            if !self.migration_started || parent_in_baseline {
                self.tables.get_mut(tkey).unwrap().baseline_fks.push(fk_obj);
            } else {
                let mut step = format!("add_fk {tname}.{col_name} -> {pt_name}.{pc_name}");
                if let Some(od) = on_del {
                    step.push_str(&format!(" on_delete {od}"));
                }
                self.mig_steps.push(step);
            }
        }

        Ok(())
    }

    fn resolve_parent_fk_col<'a>(
        &self,
        pt_state: &'a TableState,
        pc_name: Option<&str>,
        cur: &Cursor,
        line: Option<usize>,
    ) -> Result<&'a ColDef, SqlExtractError> {
        if let Some(pc) = pc_name {
            return pt_state
                .live_cols
                .get(&pc.to_ascii_lowercase())
                .ok_or_else(|| {
                    cur.err(
                        &format!(
                            "column {} does not exist on table {}",
                            py_repr(pc),
                            py_repr(&pt_state.name)
                        ),
                        line,
                    )
                });
        }
        let pk_cols: Vec<&ColDef> = pt_state.live_cols.values().filter(|c| c.pk).collect();
        if pk_cols.len() != 1 {
            return Err(cur.err(
                &format!(
                    "REFERENCES {} omits target column, and {} has no single PRIMARY KEY",
                    pt_state.name,
                    py_repr(&pt_state.name)
                ),
                line,
            ));
        }
        Ok(pk_cols[0])
    }

    #[allow(clippy::too_many_arguments)]
    fn record_constraint(
        &mut self,
        tkey: &str,
        cname: &str,
        kind: &str,
        col: &str,
        valid: bool,
        cur: &Cursor,
        line: Option<usize>,
    ) -> Result<(), SqlExtractError> {
        let ckey = cname.to_ascii_lowercase();
        let ts = self.tables.get_mut(tkey).unwrap();
        if ts.live_constraints.contains_key(&ckey) {
            return Err(cur.err(
                &format!(
                    "duplicate constraint name {} on table {}",
                    py_repr(cname),
                    py_repr(&ts.name)
                ),
                line,
            ));
        }
        ts.live_constraints.insert(
            ckey,
            ConstraintInfo {
                name: cname.to_string(),
                kind: kind.to_string(),
                col: col.to_string(),
                valid,
            },
        );
        Ok(())
    }

    fn set_baseline_col_attr(
        &mut self,
        tkey: &str,
        col_lower: &str,
        pk: Option<bool>,
        not_null: Option<bool>,
        unique: Option<bool>,
    ) {
        let ts = self.tables.get_mut(tkey).unwrap();
        if let Some(live_c) = ts.live_cols.get_mut(col_lower) {
            if let Some(v) = pk {
                live_c.pk = v;
            }
            if let Some(v) = not_null {
                live_c.not_null = v;
            }
            if let Some(v) = unique {
                live_c.unique = v;
            }
        }
        for bcol in &mut ts.baseline_cols {
            if bcol.name.eq_ignore_ascii_case(col_lower) {
                if let Some(v) = pk {
                    bcol.pk = v;
                }
                if let Some(v) = not_null {
                    bcol.not_null = v;
                }
                if let Some(v) = unique {
                    bcol.unique = v;
                }
                break;
            }
        }
    }

    fn parse_create_table_constraint(
        &mut self,
        cur: &mut Cursor,
        tkey: &str,
        explicit_null_cols: &HashSet<String>,
        pending_fks: &mut Vec<(String, String, String, Option<String>, Option<String>, usize)>,
    ) -> Result<(), SqlExtractError> {
        let mut cname: Option<String> = None;
        if cur.match_word("CONSTRAINT").is_some() {
            cname = Some(cur.parse_raw_ident("constraint name")?.0);
        }
        let tname = self.tables[tkey].name.clone();

        if cur.match_word("PRIMARY").is_some() {
            let line = cur.cur_line();
            cur.expect_word("KEY")?;
            let cols = self.parse_single_or_multi_col_parens(cur, "PRIMARY KEY", false)?;
            let col_def = Self::require_live_col_clone(&self.tables[tkey], &cols[0], cur, Some(line))?;
            if self.tables[tkey].baseline_cols.iter().any(|c| c.pk) {
                return Err(cur.err(
                    &format!(
                        "multiple PRIMARY KEY declarations in table {}",
                        py_repr(&tname)
                    ),
                    Some(line),
                ));
            }
            let col_low = col_def.name.to_ascii_lowercase();
            if explicit_null_cols.contains(&col_low) {
                return Err(cur.err(
                    &format!(
                        "PRIMARY KEY column {tname}.{} cannot be declared NULL / DEFAULT NULL",
                        col_def.name
                    ),
                    Some(line),
                ));
            }
            self.set_baseline_col_attr(tkey, &col_low, Some(true), Some(true), Some(true));
            if let Some(cn) = cname {
                self.record_constraint(tkey, &cn, "pk", &col_def.name, true, cur, Some(line))?;
            }
            return Ok(());
        }

        if cur.match_word("UNIQUE").is_some() {
            let line = cur.cur_line();
            cur.match_words(&["INDEX", "KEY"]);
            let mut idx_name: Option<String> = None;
            if cur.peek().is_some_and(|t| !t.is_punct("(")) {
                idx_name = Some(cur.parse_raw_ident("unique index name")?.0);
            }
            let cols = self.parse_single_or_multi_col_parens(cur, "UNIQUE", false)?;
            if cur.match_word("USING").is_some() {
                cur.parse_raw_ident("index method")?;
            }
            let col_def = Self::require_live_col_clone(&self.tables[tkey], &cols[0], cur, Some(line))?;
            self.set_baseline_col_attr(tkey, &col_def.name.to_ascii_lowercase(), None, None, Some(true));
            if let Some(eff_name) = cname.or(idx_name) {
                self.record_constraint(
                    tkey,
                    &eff_name,
                    "unique",
                    &col_def.name,
                    true,
                    cur,
                    Some(line),
                )?;
            }
            return Ok(());
        }

        if cur.match_word("FOREIGN").is_some() {
            let line = cur.cur_line();
            cur.expect_word("KEY")?;
            if cur.peek().is_some_and(|t| !t.is_punct("(")) {
                cur.parse_raw_ident("foreign key index name")?;
            }
            let cols = self.parse_single_or_multi_col_parens(cur, "FOREIGN KEY", false)?;
            let col_def = Self::require_live_col_clone(&self.tables[tkey], &cols[0], cur, Some(line))?;
            let (pt_key, pt_disp, pc_opt, on_del, not_valid) =
                self.parse_references_clause(cur, false)?;
            debug_assert!(!not_valid);
            let spec = match pc_opt {
                Some(pc) => format!("{pt_disp}.{pc}"),
                None => pt_disp,
            };
            pending_fks.push((col_def.name, pt_key, spec, on_del, cname, line));
            return Ok(());
        }

        if cur.match_word("CHECK").is_some() {
            let line = cur.cur_line();
            let ts_clone = self.tables[tkey].clone();
            let chk_col = self.parse_check_is_not_null(cur, Some(&ts_clone), None)?;
            self.set_baseline_col_attr(tkey, &chk_col.to_ascii_lowercase(), None, Some(true), None);
            if let Some(cn) = cname {
                self.record_constraint(tkey, &cn, "check_nn", &chk_col, true, cur, Some(line))?;
            }
            return Ok(());
        }

        if cname.is_none() && cur.match_words(&["INDEX", "KEY"]).is_some() {
            let line = cur.cur_line();
            if cur.peek().is_some_and(|t| !t.is_punct("(")) {
                cur.parse_raw_ident("index name")?;
            }
            if cur.match_word("USING").is_some() {
                cur.parse_raw_ident("index method")?;
            }
            let cols = self.parse_single_or_multi_col_parens(cur, "INDEX", true)?;
            for c in &cols {
                Self::require_live_col_clone(&self.tables[tkey], c, cur, Some(line))?;
            }
            if cur.match_word("USING").is_some() {
                cur.parse_raw_ident("index method")?;
            }
            return Ok(());
        }

        let bad = cur.peek().map_or("", |t| t.raw.as_str());
        Err(cur.err(
            &format!("unsupported table constraint {}", py_repr(bad)),
            None,
        ))
    }

    fn parse_column_def(
        &mut self,
        cur: &mut Cursor,
        allow_pk: bool,
        allow_fk: bool,
        in_alter: bool,
    ) -> Result<ParsedColDef, SqlExtractError> {
        let (col_name, col_line) = cur.parse_ident("column")?;
        let base_type = self.parse_sql_type(cur)?;

        let is_serial = SERIAL_TYPES.contains(&base_type.as_str());
        if in_alter && is_serial {
            return Err(cur.err(
                "adding/altering a SERIAL column rewrites the table under ACCESS EXCLUSIVE lock",
                Some(col_line),
            ));
        }

        let mut pk = false;
        let mut explicit_nn = false;
        let mut explicit_null = false;
        let mut has_default = is_serial;
        let mut default_is_null = false;
        let mut explicit_default = false;
        let mut unique = false;
        let mut explicit_unique = false;
        let mut inline_fk: Option<(String, String, Option<String>, Option<String>, Option<String>)> =
            None;
        let mut named_constraints: Vec<(String, String)> = Vec::new();

        while !cur.at_end() {
            let nxt = cur.peek().unwrap().clone();
            if nxt.is_word_in(&["ALGORITHM", "LOCK"]) {
                break;
            }

            let mut con_name: Option<String> = None;
            if cur.match_word("CONSTRAINT").is_some() {
                con_name = Some(cur.parse_raw_ident("constraint name")?.0);
            }

            if cur.match_word("PRIMARY").is_some() {
                cur.expect_word("KEY")?;
                if in_alter {
                    return Err(cur.err(
                        "inline UNIQUE/PRIMARY KEY in ALTER TABLE creates a blocking index under lock; use CREATE UNIQUE INDEX CONCURRENTLY or LOCK=NONE",
                        Some(nxt.line),
                    ));
                }
                if !allow_pk {
                    return Err(cur.err(
                        &format!(
                            "PRIMARY KEY on column {} is not supported in this context",
                            py_repr(&col_name)
                        ),
                        None,
                    ));
                }
                pk = true;
                if let Some(cn) = con_name {
                    named_constraints.push((cn, "pk".to_string()));
                }
                continue;
            }

            if cur.match_word("NOT").is_some() {
                cur.expect_word("NULL")?;
                explicit_nn = true;
                continue;
            }

            if cur.match_word("NULL").is_some() {
                explicit_null = true;
                continue;
            }

            if cur.match_word("UNIQUE").is_some() {
                cur.match_word("KEY");
                if in_alter {
                    return Err(cur.err(
                        "inline UNIQUE/PRIMARY KEY in ALTER TABLE creates a blocking index under lock; use CREATE UNIQUE INDEX CONCURRENTLY or LOCK=NONE",
                        Some(nxt.line),
                    ));
                }
                unique = true;
                explicit_unique = true;
                if let Some(cn) = con_name {
                    named_constraints.push((cn, "unique".to_string()));
                }
                continue;
            }

            if cur.match_word("AUTO_INCREMENT").is_some() {
                has_default = true;
                explicit_default = true;
                continue;
            }

            if cur.match_word("GENERATED").is_some() {
                if in_alter {
                    return Err(cur.err(
                        "GENERATED ALWAYS AS (...) STORED / AS IDENTITY in ALTER TABLE rewrites or locks the table",
                        Some(nxt.line),
                    ));
                }
                if cur.match_word("ALWAYS").is_some() {
                    // ok
                } else if cur.match_word("BY").is_some() {
                    cur.expect_word("DEFAULT")?;
                } else {
                    return Err(cur.err("expected ALWAYS or BY DEFAULT after GENERATED", None));
                }
                cur.expect_word("AS")?;
                if cur.match_word("IDENTITY").is_some() {
                    if cur.peek().is_some_and(|t| t.is_punct("(")) {
                        self.skip_balanced_parens(cur)?;
                    }
                    explicit_nn = true;
                    has_default = true;
                    explicit_default = true;
                } else if cur.peek().is_some_and(|t| t.is_punct("(")) {
                    self.skip_balanced_parens(cur)?;
                    cur.match_words(&["STORED", "VIRTUAL"]);
                    has_default = true;
                    explicit_default = true;
                } else {
                    return Err(cur.err("unsupported GENERATED clause", None));
                }
                continue;
            }

            if cur.match_word("DEFAULT").is_some() {
                let expr_toks = self.parse_default_expr(cur)?;
                if in_alter && !self.is_constant_literal_default(&expr_toks) {
                    return Err(cur.err(
                        "non-constant/potentially volatile DEFAULT expression in ALTER TABLE may rewrite table under lock",
                        Some(nxt.line),
                    ));
                }
                explicit_default = true;
                if self.expr_is_null(&expr_toks) {
                    default_is_null = true;
                    has_default = false;
                } else {
                    default_is_null = false;
                    has_default = true;
                }
                continue;
            }

            if cur.match_word("REFERENCES").is_some() {
                if !allow_fk {
                    return Err(cur.err(
                        &format!(
                            "inline REFERENCES on column {} is not supported in this action",
                            py_repr(&col_name)
                        ),
                        None,
                    ));
                }
                if inline_fk.is_some() {
                    return Err(cur.err(
                        &format!(
                            "duplicate REFERENCES clause on column {}",
                            py_repr(&col_name)
                        ),
                        None,
                    ));
                }
                cur.pos -= 1;
                let (pt_key, pt_disp, pc_opt, on_del, not_val) =
                    self.parse_references_clause(cur, false)?;
                debug_assert!(!not_val);
                inline_fk = Some((pt_key, pt_disp, pc_opt, on_del, con_name));
                continue;
            }

            if cur.match_word("CHECK").is_some() {
                if in_alter {
                    if self.dialect == "mysql" {
                        return Err(cur.err(
                            "MySQL ADD CHECK evaluates rows across the table (inline CHECK constraint in ALTER TABLE ... ADD COLUMN is not supported)",
                            Some(nxt.line),
                        ));
                    }
                    return Err(cur.err(
                        "inline CHECK constraint in ALTER TABLE ... ADD COLUMN is not supported; use ALTER TABLE ... ADD CONSTRAINT ... CHECK (...) NOT VALID",
                        Some(nxt.line),
                    ));
                }
                let chk_col = self.parse_check_is_not_null(cur, None, Some(&col_name))?;
                debug_assert!(chk_col.eq_ignore_ascii_case(&col_name));
                explicit_nn = true;
                if let Some(cn) = con_name {
                    named_constraints.push((cn, "check_nn".to_string()));
                }
                continue;
            }

            if let Some(cn) = con_name {
                return Err(cur.err(
                    &format!("unsupported constraint following CONSTRAINT {}", py_repr(&cn)),
                    None,
                ));
            }

            if cur.match_word("COLLATE").is_some() {
                cur.parse_raw_ident("collation")?;
                continue;
            }
            if cur.match_word("CHARACTER").is_some() {
                cur.expect_word("SET")?;
                cur.parse_raw_ident("charset")?;
                continue;
            }
            if cur.match_word("CHARSET").is_some() {
                cur.parse_raw_ident("charset")?;
                continue;
            }
            if cur.match_word("COMMENT").is_some() {
                let st = cur.peek();
                if st.is_none_or(|t| t.kind != TokenKind::StringLit) {
                    return Err(cur.err("expected string literal after COMMENT", None));
                }
                cur.advance()?;
                continue;
            }
            if cur.match_word("ON").is_some() {
                cur.expect_word("UPDATE")?;
                if cur
                    .match_words(&["CURRENT_TIMESTAMP", "NOW", "LOCALTIMESTAMP"])
                    .is_none()
                {
                    return Err(cur.err("expected CURRENT_TIMESTAMP after column ON UPDATE", None));
                }
                if cur.peek().is_some_and(|t| t.is_punct("(")) {
                    self.skip_balanced_parens(cur)?;
                }
                continue;
            }
            if cur.match_word("FIRST").is_some() {
                continue;
            }
            if cur.match_word("AFTER").is_some() {
                cur.parse_ident("column")?;
                continue;
            }

            return Err(cur.err(
                &format!("unsupported column modifier {}", py_repr(&nxt.raw)),
                Some(nxt.line),
            ));
        }

        if explicit_null && (explicit_nn || pk || is_serial) {
            return Err(cur.err(
                &format!(
                    "contradictory NULL and NOT NULL / PRIMARY KEY / SERIAL on column {}",
                    py_repr(&col_name)
                ),
                Some(col_line),
            ));
        }
        if default_is_null && (explicit_nn || pk || is_serial) {
            return Err(cur.err(
                &format!(
                    "column {} cannot combine NOT NULL / PRIMARY KEY with DEFAULT NULL",
                    py_repr(&col_name)
                ),
                Some(col_line),
            ));
        }

        let not_null = pk || explicit_nn || is_serial;
        if pk {
            unique = true;
        }

        Ok(ParsedColDef {
            name: col_name,
            line: col_line,
            sql_type: base_type,
            pk,
            not_null,
            explicit_null,
            has_default,
            default_is_null,
            unique,
            inline_fk,
            named_constraints,
            had_explicit_nullability: explicit_nn || explicit_null || pk,
            had_explicit_default: explicit_default,
            had_explicit_unique: explicit_unique,
        })
    }

    fn parse_sql_type(&self, cur: &mut Cursor) -> Result<String, SqlExtractError> {
        let tok = match cur.peek() {
            Some(t) if matches!(t.kind, TokenKind::Word | TokenKind::QIdent) => t.clone(),
            other => {
                let got = other.map_or("EOF", |t| t.raw.as_str());
                return Err(cur.err(
                    &format!("expected column SQL data type, got {}", py_repr(got)),
                    None,
                ));
            }
        };
        if tok.kind == TokenKind::Word && TYPE_DISALLOWED_STARTERS.contains(&tok.upper().as_str()) {
            return Err(cur.err(
                &format!("missing column SQL data type before {}", py_repr(&tok.raw)),
                None,
            ));
        }
        cur.advance()?;
        let mut parts = vec![tok.value.to_ascii_lowercase()];

        if cur.match_punct(".").is_some() {
            let (t2, _) = cur.parse_raw_ident("type name")?;
            parts = vec![format!("{}.{}", parts[0], t2.to_ascii_lowercase())];
        }

        let lead = parts[0].clone();
        if lead == "double" && cur.match_word("PRECISION").is_some() {
            parts.push("precision".to_string());
        } else if matches!(lead.as_str(), "character" | "char" | "nchar" | "bit")
            && cur.match_word("VARYING").is_some()
        {
            parts.push("varying".to_string());
        } else if lead == "national" {
            if let Some(nat_t) = cur.match_words(&["CHARACTER", "CHAR"]) {
                parts.push(nat_t.value.to_ascii_lowercase());
                if cur.match_word("VARYING").is_some() {
                    parts.push("varying".to_string());
                }
            }
        } else if lead == "long" {
            if let Some(long_t) = cur.match_words(&["VARCHAR", "VARBINARY"]) {
                parts.push(long_t.value.to_ascii_lowercase());
            }
        }

        if cur.peek().is_some_and(|t| t.is_punct("(")) {
            let inner = self.skip_balanced_parens(cur)?;
            if inner.is_empty() {
                return Err(cur.err("empty type parameter list '()'", None));
            }
            let mut inner_str = String::new();
            for t in &inner {
                match t.kind {
                    TokenKind::StringLit => inner_str.push_str(&t.raw),
                    TokenKind::Word | TokenKind::QIdent | TokenKind::Number => {
                        inner_str.push_str(&t.value.to_ascii_lowercase())
                    }
                    _ => inner_str.push_str(&t.raw),
                }
            }
            if let Some(last) = parts.last_mut() {
                last.push('(');
                last.push_str(&inner_str);
                last.push(')');
            }
        }

        if matches!(lead.as_str(), "timestamp" | "time") {
            if cur.match_word("WITH").is_some() {
                cur.expect_word("TIME")?;
                cur.expect_word("ZONE")?;
                parts.push("tz".to_string());
            } else if cur.match_word("WITHOUT").is_some() {
                cur.expect_word("TIME")?;
                cur.expect_word("ZONE")?;
                parts.push("without tz".to_string());
            }
        }

        while let Some(m) = cur.match_words(&["UNSIGNED", "ZEROFILL"]) {
            parts.push(m.value.to_ascii_lowercase());
        }

        while cur.match_punct("[").is_some() {
            let mut arr_dim = String::new();
            if let Some(nt) = cur.peek() {
                if nt.kind == TokenKind::Number {
                    arr_dim = cur.advance()?.value;
                }
            }
            cur.expect_punct("]")?;
            parts.push(format!("[{arr_dim}]"));
        }

        Ok(parts.join(" "))
    }

    fn parse_default_expr(&self, cur: &mut Cursor) -> Result<Vec<Token>, SqlExtractError> {
        let mut expr: Vec<Token> = Vec::new();
        let mut depth = 0i32;

        while !cur.at_end() {
            let tok = cur.peek().unwrap().clone();
            if depth == 0 {
                if tok.is_punct(",") || tok.is_punct(")") {
                    break;
                }
                if tok.kind == TokenKind::Word {
                    let up = tok.upper();
                    if up == "NULL" && expr.is_empty() {
                        expr.push(cur.advance()?);
                        while cur.peek().is_some_and(|t| t.is_op("::")) {
                            expr.push(cur.advance()?);
                            let cast_t = cur.peek().cloned();
                            if cast_t.is_none_or(|t| !matches!(t.kind, TokenKind::Word | TokenKind::QIdent)) {
                                return Err(cur.err("expected type name after '::'", None));
                            }
                            expr.push(cur.advance()?);
                            if cur.peek().is_some_and(|t| t.is_punct("(")) {
                                let lp_cast = cur.advance()?;
                                let lp_line = lp_cast.line;
                                expr.push(lp_cast);
                                let mut cdepth = 1i32;
                                while !cur.at_end() && cdepth > 0 {
                                    let ct = cur.advance()?;
                                    if ct.is_punct("(") {
                                        cdepth += 1;
                                    } else if ct.is_punct(")") {
                                        cdepth -= 1;
                                    }
                                    expr.push(ct);
                                }
                                if cdepth != 0 {
                                    return Err(cur.err(
                                        "unbalanced parentheses in DEFAULT cast",
                                        Some(lp_line),
                                    ));
                                }
                            }
                        }
                        break;
                    }
                    if expr.last().is_some_and(|t| t.is_op("::")) {
                        expr.push(cur.advance()?);
                        if cur.peek().is_some_and(|t| t.is_punct("(")) {
                            expr.push(cur.advance()?);
                            depth += 1;
                        }
                        continue;
                    }
                    if COL_MODIFIER_STOP_WORDS.contains(&up.as_str())
                        || matches!(up.as_str(), "FIRST" | "AFTER")
                    {
                        break;
                    }
                }
            }
            if tok.is_punct("(") {
                depth += 1;
            } else if tok.is_punct(")") {
                depth -= 1;
            }
            expr.push(cur.advance()?);
        }

        if depth != 0 {
            return Err(cur.err("unbalanced parentheses in DEFAULT expression", None));
        }
        if expr.is_empty() {
            return Err(cur.err("missing expression after DEFAULT", None));
        }
        Ok(expr)
    }

    fn strip_outer_parens(toks: &[Token]) -> Vec<Token> {
        let mut res = toks.to_vec();
        while res.len() >= 2 && res[0].is_punct("(") && res.last().unwrap().is_punct(")") {
            let mut depth = 0i32;
            let mut wraps_all = true;
            for (idx, t) in res.iter().enumerate() {
                if t.is_punct("(") {
                    depth += 1;
                } else if t.is_punct(")") {
                    depth -= 1;
                    if depth == 0 && idx + 1 < res.len() {
                        wraps_all = false;
                        break;
                    }
                }
            }
            if wraps_all && depth == 0 {
                res = res[1..res.len() - 1].to_vec();
            } else {
                break;
            }
        }
        res
    }

    fn expr_is_null(&self, expr_toks: &[Token]) -> bool {
        let core = Self::strip_outer_parens(expr_toks);
        if core.is_empty() {
            return true;
        }
        if core.len() == 1 && core[0].is_word("NULL") {
            return true;
        }
        if core.len() >= 3 && core[0].is_word("NULL") && core[1].is_op("::") {
            return true;
        }
        if core.len() >= 5
            && core[0].is_word("CAST")
            && core[1].is_punct("(")
            && core.last().unwrap().is_punct(")")
        {
            let inner = Self::strip_outer_parens(&core[2..core.len() - 1]);
            if !inner.is_empty()
                && inner[0].is_word("NULL")
                && (inner.len() == 1 || inner[1].is_word("AS"))
            {
                return true;
            }
        }
        false
    }

    fn is_simple_sql_type_tokens(&self, toks: &[Token]) -> bool {
        if toks.is_empty() {
            return false;
        }
        let mut tcur = Cursor::new(toks, "<default_type>", toks[0].line, &tokens_snippet(toks));
        self.parse_sql_type(&mut tcur).is_ok() && tcur.ensure_end().is_ok()
    }

    fn is_constant_literal_default(&self, expr_toks: &[Token]) -> bool {
        let core = Self::strip_outer_parens(expr_toks);
        if core.is_empty() {
            return false;
        }

        let mut depth = 0i32;
        let mut first_cast_idx: Option<usize> = None;
        for (idx, t) in core.iter().enumerate() {
            if t.is_punct("(") {
                depth += 1;
            } else if t.is_punct(")") {
                depth -= 1;
            } else if depth == 0 && t.is_op("::") {
                first_cast_idx = Some(idx);
                break;
            }
        }

        if let Some(fci) = first_cast_idx {
            if !self.is_constant_literal_default(&core[..fci]) {
                return false;
            }
            let mut seg_start = fci + 1;
            let mut seg_depth = 0i32;
            let mut pos = seg_start;
            while pos <= core.len() {
                let at_end = pos == core.len();
                let is_next_cast = !at_end && seg_depth == 0 && core[pos].is_op("::");
                if at_end || is_next_cast {
                    if !self.is_simple_sql_type_tokens(&core[seg_start..pos]) {
                        return false;
                    }
                    seg_start = pos + 1;
                } else if core[pos].is_punct("(") {
                    seg_depth += 1;
                } else if core[pos].is_punct(")") {
                    seg_depth -= 1;
                }
                pos += 1;
            }
            return true;
        }

        if core.len() >= 5
            && core[0].is_word("CAST")
            && core[1].is_punct("(")
            && core.last().unwrap().is_punct(")")
        {
            let inner = &core[2..core.len() - 1];
            let mut d = 0i32;
            let mut as_indices = Vec::new();
            for (idx, t) in inner.iter().enumerate() {
                if t.is_punct("(") {
                    d += 1;
                } else if t.is_punct(")") {
                    d -= 1;
                } else if d == 0 && t.is_word("AS") {
                    as_indices.push(idx);
                }
            }
            if as_indices.len() != 1 {
                return false;
            }
            let as_idx = as_indices[0];
            return self.is_constant_literal_default(&inner[..as_idx])
                && self.is_simple_sql_type_tokens(&inner[as_idx + 1..]);
        }

        if core.len() == 1 {
            let t0 = &core[0];
            if matches!(t0.kind, TokenKind::StringLit | TokenKind::Number) {
                return true;
            }
            if t0.is_word_in(&["TRUE", "FALSE", "NULL"]) {
                return true;
            }
            return false;
        }
        if core.len() == 2
            && (core[0].is_op("+") || core[0].is_op("-"))
            && core[1].kind == TokenKind::Number
        {
            return true;
        }
        false
    }

    fn parse_single_or_multi_col_parens(
        &self,
        cur: &mut Cursor,
        kind: &str,
        allow_multi: bool,
    ) -> Result<Vec<String>, SqlExtractError> {
        let lp = cur.expect_punct("(")?;
        let mut cols = Vec::new();
        loop {
            let (cname, cline) = cur.parse_ident("column")?;
            if cur.peek().is_some_and(|t| t.is_punct("(")) {
                if matches!(kind, "PRIMARY KEY" | "FOREIGN KEY" | "UNIQUE") {
                    return Err(cur.err(
                        &format!("expression or prefix length in {kind} is not supported"),
                        Some(cline),
                    ));
                }
                self.skip_balanced_parens(cur)?;
            }
            cur.match_words(&["ASC", "DESC"]);
            cols.push(cname);
            if cur.match_punct(",").is_some() {
                continue;
            }
            break;
        }
        if cur.match_punct(")").is_none() {
            return Err(cur.err(
                &format!("expected ')' closing {kind} column list"),
                Some(lp.line),
            ));
        }
        if !allow_multi && cols.len() != 1 {
            return Err(cur.err(
                &format!(
                    "composite multi-column {kind} ({}) is not supported",
                    cols.join(", ")
                ),
                Some(lp.line),
            ));
        }
        Ok(cols)
    }

    fn parse_references_clause(
        &mut self,
        cur: &mut Cursor,
        allow_not_valid: bool,
    ) -> Result<(String, String, Option<String>, Option<String>, bool), SqlExtractError> {
        cur.expect_word("REFERENCES")?;
        let (pt_key, pt_disp, _) = self.parse_table_ref(cur)?;
        let mut pc_opt: Option<String> = None;
        if cur.peek().is_some_and(|t| t.is_punct("(")) {
            let pcols =
                self.parse_single_or_multi_col_parens(cur, "FOREIGN KEY REFERENCES", false)?;
            pc_opt = Some(pcols.into_iter().next().unwrap());
        }

        let mut on_delete: Option<String> = None;
        let mut not_valid = false;

        while !cur.at_end() {
            if cur.match_word("MATCH").is_some() {
                if cur.match_words(&["SIMPLE", "FULL", "PARTIAL"]).is_none() {
                    return Err(cur.err("invalid MATCH clause in REFERENCES", None));
                }
                continue;
            }
            if cur.match_word("ON").is_some() {
                let act_line = cur.cur_line();
                if cur.match_word("DELETE").is_some() {
                    let mode_str = self.parse_fk_referential_action(cur)?;
                    on_delete = Some(normalize_on_delete(
                        mode_str,
                        &cur.filename,
                        Some(act_line),
                        Some(&cur.snippet),
                    )?);
                } else if cur.match_word("UPDATE").is_some() {
                    let _ = self.parse_fk_referential_action(cur)?;
                } else {
                    cur.pos -= 1;
                    break;
                }
                continue;
            }
            if cur.match_word("DEFERRABLE").is_some() {
                if cur.match_word("INITIALLY").is_some()
                    && cur.match_words(&["DEFERRED", "IMMEDIATE"]).is_none()
                {
                    return Err(cur.err("expected DEFERRED or IMMEDIATE after INITIALLY", None));
                }
                continue;
            }
            if cur.match_word("NOT").is_some() {
                if allow_not_valid && cur.match_word("VALID").is_some() {
                    not_valid = true;
                    continue;
                }
                if cur.match_word("DEFERRABLE").is_some() {
                    if cur.match_word("INITIALLY").is_some() {
                        cur.match_words(&["DEFERRED", "IMMEDIATE"]);
                    }
                    continue;
                }
                cur.pos -= 1;
                break;
            }
            break;
        }

        Ok((pt_key, pt_disp, pc_opt, on_delete, not_valid))
    }

    fn parse_fk_referential_action(&self, cur: &mut Cursor) -> Result<&'static str, SqlExtractError> {
        if cur.match_word("CASCADE").is_some() {
            return Ok("cascade");
        }
        if cur.match_word("RESTRICT").is_some() {
            return Ok("restrict");
        }
        if cur.match_word("NO").is_some() {
            cur.expect_word("ACTION")?;
            return Ok("no_action");
        }
        if cur.match_word("SET").is_some() {
            if cur.match_word("NULL").is_some() {
                return Ok("set_null");
            }
            if cur.match_word("DEFAULT").is_some() {
                return Err(cur.err("ON DELETE/UPDATE SET DEFAULT is not supported", None));
            }
            return Err(cur.err("expected NULL after ON DELETE/UPDATE SET", None));
        }
        let got = cur.peek().map_or("EOF", |t| t.raw.as_str());
        Err(cur.err(
            &format!(
                "expected referential action (CASCADE, RESTRICT, NO ACTION, SET NULL), got {}",
                py_repr(got)
            ),
            None,
        ))
    }

    fn parse_check_is_not_null(
        &self,
        cur: &mut Cursor,
        tstate: Option<&TableState>,
        expected_col: Option<&str>,
    ) -> Result<String, SqlExtractError> {
        let line = cur.cur_line();
        let inner = self.skip_balanced_parens(cur)?;
        let core = Self::strip_outer_parens(&inner);

        let mut col_tok: Option<&Token> = None;
        let mut rest_idx = 0usize;
        if core.len() == 4 && matches!(core[0].kind, TokenKind::Word | TokenKind::QIdent) {
            col_tok = Some(&core[0]);
            rest_idx = 1;
        } else if core.len() == 6
            && matches!(core[0].kind, TokenKind::Word | TokenKind::QIdent)
            && core[1].is_punct(".")
            && matches!(core[2].kind, TokenKind::Word | TokenKind::QIdent)
        {
            if let Some(ts) = tstate {
                if !core[0].value.eq_ignore_ascii_case(&ts.name) {
                    return Err(cur.err(
                        &format!(
                            "CHECK predicate table qualifier {} does not match table {}",
                            py_repr(&core[0].raw),
                            py_repr(&ts.name)
                        ),
                        Some(line),
                    ));
                }
            }
            col_tok = Some(&core[2]);
            rest_idx = 3;
        }

        let Some(ct) = col_tok else {
            return Err(cur.err(
                "unsupported CHECK predicate; only CHECK (<col> IS NOT NULL) is supported",
                Some(line),
            ));
        };
        if !core[rest_idx].is_word("IS")
            || !core[rest_idx + 1].is_word("NOT")
            || !core[rest_idx + 2].is_word("NULL")
        {
            return Err(cur.err(
                "unsupported CHECK predicate; only CHECK (<col> IS NOT NULL) is supported",
                Some(line),
            ));
        }

        let col_norm = if ct.kind == TokenKind::Word {
            ct.value.to_ascii_lowercase()
        } else {
            ct.value.clone()
        };
        validate_sqlm_ident(
            &col_norm,
            "column",
            &cur.filename,
            Some(line),
            Some(&cur.snippet),
        )?;

        if let Some(exp) = expected_col {
            if !col_norm.eq_ignore_ascii_case(exp) {
                return Err(cur.err(
                    &format!(
                        "column CHECK ({col_norm} IS NOT NULL) does not match column {}",
                        py_repr(exp)
                    ),
                    Some(line),
                ));
            }
        }
        if let Some(ts) = tstate {
            let cdef = Self::require_live_col_clone(ts, &col_norm, cur, Some(line))?;
            return Ok(cdef.name);
        }
        Ok(col_norm)
    }

    fn parse_alter(&mut self, cur: &mut Cursor, tx: &mut TxState) -> Result<(), SqlExtractError> {
        cur.expect_word("ALTER")?;
        if cur.match_word("TABLE").is_none() {
            let nxt_upper = cur.peek().map_or(String::new(), |t| t.raw.to_ascii_uppercase());
            return Err(cur.err(&format!("unsupported ALTER {nxt_upper} statement"), None));
        }

        self.migration_started = true;
        if cur.match_word("IF").is_some() {
            cur.expect_word("EXISTS")?;
        }
        cur.match_word("ONLY");

        let (tkey, tdisp, tline) = self.parse_table_ref(cur)?;
        let tname = self.require_table_err(&tkey, &tdisp, cur, Some(tline))?.name.clone();

        let remaining = cur.tokens[cur.pos..].to_vec();
        if remaining.is_empty() {
            return Err(cur.err(
                &format!("empty ALTER TABLE statement on {}", py_repr(&tname)),
                None,
            ));
        }

        let raw_chunks = self.split_alter_chunks(&remaining, cur)?;
        let (action_chunks, algo_mode, lock_mode) =
            self.extract_alter_algo_lock(&raw_chunks, cur)?;

        if self.dialect == "mysql"
            && (algo_mode.as_deref() == Some("COPY")
                || matches!(lock_mode.as_deref(), Some("SHARED" | "EXCLUSIVE")))
        {
            return Err(cur.err(
                &format!(
                    "blocking MySQL ALTER TABLE option ALGORITHM={}, LOCK={} acquires a table copy or read/write lock",
                    algo_mode.as_deref().unwrap_or("DEFAULT"),
                    lock_mode.as_deref().unwrap_or("DEFAULT")
                ),
                Some(cur.stmt_line),
            ));
        }

        let has_lock_none = Self::compute_lock_none(algo_mode.as_deref(), lock_mode.as_deref());
        if action_chunks.is_empty() {
            return Err(cur.err("ALTER TABLE has no column or constraint actions", None));
        }

        let mut stmt_has_not_valid = false;
        let mut stmt_has_validate = false;
        let mut stmt_has_non_validate_alter = false;
        let mut validate_line: Option<usize> = None;

        for chunk in action_chunks {
            let mut ac = Cursor::new(
                &chunk,
                &cur.filename,
                chunk[0].line,
                &tokens_snippet(&chunk),
            );
            let (is_validate, added_not_valid) =
                self.lower_alter_action(&mut ac, &tkey, has_lock_none)?;
            ac.ensure_end()?;
            if is_validate {
                stmt_has_validate = true;
                if validate_line.is_none() {
                    validate_line = Some(chunk[0].line);
                }
            } else {
                stmt_has_non_validate_alter = true;
            }
            if added_not_valid {
                stmt_has_not_valid = true;
            }
        }

        if stmt_has_validate && stmt_has_not_valid {
            return Err(cur.err(
                "cannot combine ADD CONSTRAINT ... NOT VALID and VALIDATE CONSTRAINT in the same ALTER TABLE statement",
                validate_line,
            ));
        }
        if self.dialect == "postgres" && stmt_has_validate && stmt_has_non_validate_alter {
            return Err(cur.err(
                "cannot combine ACCESS EXCLUSIVE ALTER TABLE action with VALIDATE CONSTRAINT in the same statement",
                validate_line,
            ));
        }
        if self.dialect == "postgres" && tx.active {
            if stmt_has_validate && (tx.has_not_valid || tx.has_access_exclusive_alter) {
                return Err(cur.err(
                    "VALIDATE CONSTRAINT cannot run in the same PostgreSQL transaction as an ACCESS EXCLUSIVE or NOT VALID ALTER TABLE action",
                    validate_line,
                ));
            }
            if stmt_has_non_validate_alter && tx.has_update {
                return Err(cur.err(
                    "ACCESS EXCLUSIVE ALTER TABLE action cannot run in the same PostgreSQL transaction after UPDATE backfill",
                    Some(cur.stmt_line),
                ));
            }
            if stmt_has_not_valid {
                tx.has_not_valid = true;
            }
            if stmt_has_non_validate_alter {
                tx.has_access_exclusive_alter = true;
            }
        }

        Ok(())
    }

    fn split_alter_chunks(
        &self,
        tokens: &[Token],
        cur: &Cursor,
    ) -> Result<Vec<Vec<Token>>, SqlExtractError> {
        let mut chunks = Vec::new();
        let mut buf: Vec<Token> = Vec::new();
        let mut depth = 0i32;

        for tok in tokens {
            if tok.is_punct("(") {
                depth += 1;
                buf.push(tok.clone());
            } else if tok.is_punct(")") {
                depth -= 1;
                if depth < 0 {
                    return Err(cur.err("unmatched ')' in ALTER TABLE", Some(tok.line)));
                }
                buf.push(tok.clone());
            } else if tok.is_punct(",") && depth == 0 {
                if buf.is_empty() {
                    return Err(cur.err("empty action before ',' in ALTER TABLE", Some(tok.line)));
                }
                chunks.push(std::mem::take(&mut buf));
            } else {
                buf.push(tok.clone());
            }
        }

        if depth != 0 {
            return Err(cur.err("unclosed '(' in ALTER TABLE", None));
        }
        if buf.is_empty() {
            return Err(cur.err("trailing ',' in ALTER TABLE", None));
        }
        chunks.push(buf);
        Ok(chunks)
    }

    fn extract_alter_algo_lock(
        &self,
        chunks: &[Vec<Token>],
        cur: &Cursor,
    ) -> Result<(Vec<Vec<Token>>, Option<String>, Option<String>), SqlExtractError> {
        let mut algo_mode: Option<String> = None;
        let mut lock_mode: Option<String> = None;
        let mut cleaned_chunks = Vec::new();

        let record_opt = |algo_m: &mut Option<String>,
                          lock_m: &mut Option<String>,
                          opt_kind: &str,
                          val: String,
                          opt_line: usize|
         -> Result<(), SqlExtractError> {
            if opt_kind == "ALGORITHM" {
                if algo_m.is_some() {
                    return Err(cur.err(
                        "duplicate ALGORITHM/LOCK option in statement",
                        Some(opt_line),
                    ));
                }
                *algo_m = Some(val);
            } else {
                if lock_m.is_some() {
                    return Err(cur.err(
                        "duplicate ALGORITHM/LOCK option in statement",
                        Some(opt_line),
                    ));
                }
                *lock_m = Some(val);
            }
            Ok(())
        };

        for chunk in chunks {
            let mut rem = chunk.clone();
            while !rem.is_empty() && rem[0].is_word_in(&["ALGORITHM", "LOCK"]) {
                let opt_tok = rem[0].clone();
                let (val, consumed) = self.parse_algo_or_lock_tokens(&rem, 0, cur)?;
                record_opt(&mut algo_mode, &mut lock_mode, &opt_tok.upper(), val, opt_tok.line)?;
                rem.drain(0..consumed);
            }
            if rem.is_empty() {
                continue;
            }

            while rem.len() >= 2 {
                let len = rem.len();
                if len >= 3
                    && rem[len - 3].is_word_in(&["ALGORITHM", "LOCK"])
                    && rem[len - 2].is_op("=")
                {
                    let opt_tok = rem[len - 3].clone();
                    let (val, consumed) = self.parse_algo_or_lock_tokens(&rem, len - 3, cur)?;
                    debug_assert_eq!(consumed, 3);
                    record_opt(&mut algo_mode, &mut lock_mode, &opt_tok.upper(), val, opt_tok.line)?;
                    rem.truncate(len - 3);
                    continue;
                }
                if len >= 4
                    && rem[len - 2].is_word_in(&["ALGORITHM", "LOCK"])
                    && rem[len - 1].kind == TokenKind::Word
                    && !rem[len - 3].is_word_in(&[
                        "CONSTRAINT",
                        "COLUMN",
                        "ADD",
                        "DROP",
                        "RENAME",
                        "ALTER",
                        "MODIFY",
                        "CHANGE",
                        "TO",
                    ])
                {
                    let opt_tok = rem[len - 2].clone();
                    let (val, consumed) = self.parse_algo_or_lock_tokens(&rem, len - 2, cur)?;
                    debug_assert_eq!(consumed, 2);
                    record_opt(&mut algo_mode, &mut lock_mode, &opt_tok.upper(), val, opt_tok.line)?;
                    rem.truncate(len - 2);
                    continue;
                }
                break;
            }

            if !rem.is_empty() {
                cleaned_chunks.push(rem);
            }
        }

        Ok((cleaned_chunks, algo_mode, lock_mode))
    }

    fn parse_algo_or_lock_tokens(
        &self,
        toks: &[Token],
        idx: usize,
        cur: &Cursor,
    ) -> Result<(String, usize), SqlExtractError> {
        let kw_tok = &toks[idx];
        let kind = kw_tok.upper();
        let mut j = idx + 1;
        if j < toks.len() && toks[j].is_op("=") {
            j += 1;
        }
        if j >= toks.len() || !matches!(toks[j].kind, TokenKind::Word | TokenKind::QIdent) {
            return Err(cur.err(
                &format!("expected mode value after {kind}"),
                Some(kw_tok.line),
            ));
        }
        let val = toks[j].value.to_ascii_uppercase();
        if kind == "ALGORITHM" {
            if !matches!(val.as_str(), "DEFAULT" | "INPLACE" | "INSTANT" | "COPY") {
                return Err(cur.err(
                    &format!("unsupported MySQL ALGORITHM={}", py_repr(&toks[j].raw)),
                    Some(toks[j].line),
                ));
            }
        } else if !matches!(val.as_str(), "DEFAULT" | "NONE" | "SHARED" | "EXCLUSIVE") {
            return Err(cur.err(
                &format!("unsupported MySQL LOCK={}", py_repr(&toks[j].raw)),
                Some(toks[j].line),
            ));
        }
        Ok((val, j + 1 - idx))
    }

    fn compute_lock_none(algo_mode: Option<&str>, lock_mode: Option<&str>) -> bool {
        if algo_mode == Some("COPY") || matches!(lock_mode, Some("SHARED" | "EXCLUSIVE")) {
            return false;
        }
        if lock_mode == Some("NONE") {
            return true;
        }
        if algo_mode == Some("INSTANT") && lock_mode.is_none() {
            return true;
        }
        false
    }

    fn lower_alter_action(
        &mut self,
        cur: &mut Cursor,
        tkey: &str,
        has_lock_none: bool,
    ) -> Result<(bool, bool), SqlExtractError> {
        let lead = cur.peek().unwrap().clone();
        match lead.upper().as_str() {
            "ADD" => {
                let nv = self.lower_alter_add(cur, tkey, has_lock_none)?;
                Ok((false, nv))
            }
            "DROP" => {
                self.lower_alter_drop(cur, tkey)?;
                Ok((false, false))
            }
            "RENAME" => {
                self.lower_alter_rename(cur, tkey)?;
                Ok((false, false))
            }
            "ALTER" => {
                self.lower_alter_column(cur, tkey, has_lock_none)?;
                Ok((false, false))
            }
            "MODIFY" => {
                self.lower_alter_modify(cur, tkey, has_lock_none)?;
                Ok((false, false))
            }
            "CHANGE" => {
                self.lower_alter_change(cur, tkey, has_lock_none)?;
                Ok((false, false))
            }
            "VALIDATE" => {
                self.lower_alter_validate(cur, tkey)?;
                Ok((true, false))
            }
            _ => Err(cur.err(
                &format!(
                    "unsupported ALTER TABLE action starting with {}",
                    py_repr(&lead.raw)
                ),
                Some(lead.line),
            )),
        }
    }

    fn lower_alter_add(
        &mut self,
        cur: &mut Cursor,
        tkey: &str,
        has_lock_none: bool,
    ) -> Result<bool, SqlExtractError> {
        let add_tok = cur.expect_word("ADD")?;
        let Some(nxt) = cur.peek().cloned() else {
            return Err(cur.err("incomplete ALTER TABLE ADD action", Some(add_tok.line)));
        };

        if nxt.is_word_in(&[
            "CONSTRAINT",
            "CHECK",
            "FOREIGN",
            "UNIQUE",
            "PRIMARY",
            "INDEX",
            "KEY",
        ]) {
            return self.lower_alter_add_constraint_or_index(cur, tkey, has_lock_none);
        }

        cur.match_word("COLUMN");
        if cur.match_word("IF").is_some() {
            cur.expect_word("NOT")?;
            cur.expect_word("EXISTS")?;
        }

        let parsed = self.parse_column_def(cur, false, true, true)?;
        let ckey = parsed.name.to_ascii_lowercase();
        let tname = self.tables[tkey].name.clone();
        if self.tables[tkey].live_cols.contains_key(&ckey) {
            return Err(cur.err(
                &format!(
                    "column {} already exists on table {}",
                    py_repr(&parsed.name),
                    py_repr(&tname)
                ),
                Some(parsed.line),
            ));
        }

        let mut parts = vec![format!("add_column {tname}.{}", parsed.name)];
        parts.push(if parsed.not_null {
            "not_null".to_string()
        } else {
            "nullable".to_string()
        });
        if parsed.has_default {
            parts.push("default".to_string());
        }
        if parsed.unique {
            parts.push("unique".to_string());
        }
        self.mig_steps.push(parts.join(" "));

        {
            let ts = self.tables.get_mut(tkey).unwrap();
            ts.known_col_names.insert(ckey.clone(), parsed.name.clone());
            ts.live_cols.insert(
                ckey.clone(),
                ColDef {
                    name: parsed.name.clone(),
                    pk: false,
                    not_null: parsed.not_null,
                    has_default: parsed.has_default,
                    unique: parsed.unique,
                    soft_delete: ckey == "deleted_at",
                    sql_type: Some(parsed.sql_type),
                },
            );
        }

        for (con_name, con_kind) in &parsed.named_constraints {
            self.record_constraint(
                tkey,
                con_name,
                con_kind,
                &parsed.name,
                true,
                cur,
                Some(parsed.line),
            )?;
        }

        if let Some((pt_key, pt_disp, pc_opt, on_del, fk_cname)) = parsed.inline_fk {
            if self.dialect == "mysql" && has_lock_none {
                return Err(cur.err(
                    "MySQL ADD FOREIGN KEY is incompatible with LOCK=NONE while foreign_key_checks=1",
                    Some(parsed.line),
                ));
            }
            let (pt_name, pc_name) = {
                let pt_state =
                    self.require_table_err(&pt_key, &pt_disp, cur, Some(parsed.line))?;
                let pc_def = self.resolve_parent_fk_col(
                    pt_state,
                    pc_opt.as_deref(),
                    cur,
                    Some(parsed.line),
                )?;
                (pt_state.name.clone(), pc_def.name.clone())
            };
            if (tname.to_ascii_lowercase(), ckey.clone())
                == (pt_name.to_ascii_lowercase(), pc_name.to_ascii_lowercase())
            {
                return Err(cur.err(
                    &format!(
                        "self-column foreign key {tname}.{} -> {pt_name}.{pc_name} is invalid",
                        parsed.name
                    ),
                    Some(parsed.line),
                ));
            }
            self.tables.get_mut(tkey).unwrap().live_fks.insert(
                ckey,
                FkDef {
                    col: parsed.name.clone(),
                    parent_table: pt_name.clone(),
                    parent_col: pc_name.clone(),
                    on_delete: on_del.clone(),
                },
            );
            if let Some(cn) = fk_cname {
                self.record_constraint(
                    tkey,
                    &cn,
                    "fk",
                    &parsed.name,
                    true,
                    cur,
                    Some(parsed.line),
                )?;
            }
            let mut fk_parts = vec![format!("add_fk {tname}.{} -> {pt_name}.{pc_name}", parsed.name)];
            if let Some(od) = on_del {
                fk_parts.push(format!("on_delete {od}"));
            }
            if has_lock_none {
                fk_parts.push("lock_none".to_string());
            }
            self.mig_steps.push(fk_parts.join(" "));
        }

        Ok(false)
    }

    fn lower_alter_add_constraint_or_index(
        &mut self,
        cur: &mut Cursor,
        tkey: &str,
        has_lock_none: bool,
    ) -> Result<bool, SqlExtractError> {
        let line = cur.cur_line();
        let tname = self.tables[tkey].name.clone();
        let mut cname: Option<String> = None;
        if cur.match_word("CONSTRAINT").is_some() {
            cname = Some(cur.parse_raw_ident("constraint name")?.0);
        }

        if cur.match_word("PRIMARY").is_some() {
            return Err(cur.err("ALTER TABLE ... ADD PRIMARY KEY cannot be lowered", Some(line)));
        }

        if cur.match_word("CHECK").is_some() {
            if self.dialect == "mysql" {
                return Err(cur.err("MySQL ADD CHECK evaluates rows across the table", Some(line)));
            }
            let ts_snap = self.tables[tkey].clone();
            let chk_col = self.parse_check_is_not_null(cur, Some(&ts_snap), None)?;
            let mut not_valid = false;
            if cur.match_word("NOT").is_some() {
                if cur.match_word("VALID").is_some() {
                    not_valid = true;
                } else if cur.match_word("ENFORCED").is_some() {
                    return Err(cur.err("CHECK ... NOT ENFORCED is not supported", Some(line)));
                } else {
                    return Err(cur.err("expected VALID after CHECK (...) NOT", Some(line)));
                }
            }
            let mut step = format!("add_check_not_null {tname}.{chk_col}");
            if not_valid {
                step.push_str(" not_valid");
            }
            self.mig_steps.push(step);
            if let Some(cn) = cname {
                self.record_constraint(
                    tkey,
                    &cn,
                    "check_nn",
                    &chk_col,
                    !not_valid,
                    cur,
                    Some(line),
                )?;
            }
            return Ok(not_valid);
        }

        if cur.match_word("FOREIGN").is_some() {
            cur.expect_word("KEY")?;
            if cur.peek().is_some_and(|t| !t.is_punct("(")) {
                cur.parse_raw_ident("foreign key index name")?;
            }
            let cols = self.parse_single_or_multi_col_parens(cur, "FOREIGN KEY", false)?;
            let cdef = Self::require_live_col_clone(&self.tables[tkey], &cols[0], cur, Some(line))?;
            let ckey = cdef.name.to_ascii_lowercase();
            if self.tables[tkey].live_fks.contains_key(&ckey) {
                return Err(cur.err(
                    &format!("column {tname}.{} already has an active foreign key", cdef.name),
                    Some(line),
                ));
            }
            let (pt_key, pt_disp, pc_opt, on_del, not_valid) =
                self.parse_references_clause(cur, true)?;
            if self.dialect == "mysql" && not_valid {
                return Err(cur.err("NOT VALID foreign key constraint is PostgreSQL-only", Some(line)));
            }
            if self.dialect == "mysql" && has_lock_none {
                return Err(cur.err(
                    "MySQL ADD FOREIGN KEY is incompatible with LOCK=NONE while foreign_key_checks=1",
                    Some(line),
                ));
            }
            let (pt_name, pc_name) = {
                let pt_state = self.require_table_err(&pt_key, &pt_disp, cur, Some(line))?;
                let pc_def =
                    self.resolve_parent_fk_col(pt_state, pc_opt.as_deref(), cur, Some(line))?;
                (pt_state.name.clone(), pc_def.name.clone())
            };
            if (tname.to_ascii_lowercase(), ckey.clone())
                == (pt_name.to_ascii_lowercase(), pc_name.to_ascii_lowercase())
            {
                return Err(cur.err(
                    &format!(
                        "self-column foreign key {tname}.{} -> {pt_name}.{pc_name} is invalid",
                        cdef.name
                    ),
                    Some(line),
                ));
            }
            self.tables.get_mut(tkey).unwrap().live_fks.insert(
                ckey,
                FkDef {
                    col: cdef.name.clone(),
                    parent_table: pt_name.clone(),
                    parent_col: pc_name.clone(),
                    on_delete: on_del.clone(),
                },
            );
            if let Some(cn) = cname {
                self.record_constraint(
                    tkey,
                    &cn,
                    "fk",
                    &cdef.name,
                    !not_valid,
                    cur,
                    Some(line),
                )?;
            }
            let mut fk_parts = vec![format!("add_fk {tname}.{} -> {pt_name}.{pc_name}", cdef.name)];
            if let Some(od) = on_del {
                fk_parts.push(format!("on_delete {od}"));
            }
            if not_valid {
                fk_parts.push("not_valid".to_string());
            }
            if has_lock_none {
                fk_parts.push("lock_none".to_string());
            }
            self.mig_steps.push(fk_parts.join(" "));
            return Ok(not_valid);
        }

        if cur.match_word("UNIQUE").is_some() {
            cur.match_words(&["INDEX", "KEY"]);
            if cur.match_word("USING").is_some() {
                return Err(cur.err(
                    "ADD CONSTRAINT ... UNIQUE USING INDEX is not supported",
                    Some(line),
                ));
            }
            let mut idx_name: Option<String> = None;
            if cur.peek().is_some_and(|t| !t.is_punct("(")) {
                idx_name = Some(cur.parse_raw_ident("unique index name")?.0);
            }
            let cols = self.parse_single_or_multi_col_parens(cur, "UNIQUE", false)?;
            if cur.match_word("USING").is_some() {
                cur.parse_raw_ident("index method")?;
            }
            let cdef = Self::require_live_col_clone(&self.tables[tkey], &cols[0], cur, Some(line))?;
            if let Some(lc) = self
                .tables
                .get_mut(tkey)
                .unwrap()
                .live_cols
                .get_mut(&cdef.name.to_ascii_lowercase())
            {
                lc.unique = true;
            }
            if let Some(eff_name) = cname.or(idx_name) {
                self.record_constraint(
                    tkey,
                    &eff_name,
                    "unique",
                    &cdef.name,
                    true,
                    cur,
                    Some(line),
                )?;
            }
            let mut step = format!("create_index {tname}.{} unique", cdef.name);
            if has_lock_none {
                step.push_str(" lock_none");
            }
            self.mig_steps.push(step);
            return Ok(false);
        }

        if cname.is_none() && cur.match_words(&["INDEX", "KEY"]).is_some() {
            if cur.peek().is_some_and(|t| !t.is_punct("(")) {
                cur.parse_raw_ident("index name")?;
            }
            if cur.match_word("USING").is_some() {
                cur.parse_raw_ident("index method")?;
            }
            let cols = self.parse_single_or_multi_col_parens(cur, "INDEX", true)?;
            let mut resolved = Vec::with_capacity(cols.len());
            for c in &cols {
                resolved.push(Self::require_live_col_clone(&self.tables[tkey], c, cur, Some(line))?);
            }
            if cur.match_word("USING").is_some() {
                cur.parse_raw_ident("index method")?;
            }
            let mut step = format!("create_index {tname}.{}", resolved[0].name);
            if has_lock_none {
                step.push_str(" lock_none");
            }
            self.mig_steps.push(step);
            return Ok(false);
        }

        let bad = cur.peek().map_or("", |t| t.raw.as_str());
        Err(cur.err(
            &format!("unsupported ALTER TABLE ADD {}", py_repr(bad)),
            Some(line),
        ))
    }

    fn lower_alter_drop(&mut self, cur: &mut Cursor, tkey: &str) -> Result<(), SqlExtractError> {
        let line = cur.cur_line();
        cur.expect_word("DROP")?;
        let tname = self.tables[tkey].name.clone();

        if cur.match_word("CONSTRAINT").is_some() {
            if cur.match_word("IF").is_some() {
                cur.expect_word("EXISTS")?;
            }
            let (cname, cline) = cur.parse_raw_ident("constraint name")?;
            if cur.match_word("CASCADE").is_some() {
                return Err(cur.err(
                    &format!("DROP CONSTRAINT {} CASCADE is unsafe and not supported", py_repr(&cname)),
                    Some(cline),
                ));
            }
            cur.match_word("RESTRICT");
            let con_key = cname.to_ascii_lowercase();
            let info = self.tables[tkey].live_constraints.get(&con_key).cloned();
            let Some(info) = info else {
                return Err(cur.err(
                    &format!(
                        "DROP CONSTRAINT references unknown constraint {} on table {}",
                        py_repr(&cname),
                        py_repr(&tname)
                    ),
                    Some(cline),
                ));
            };
            if info.kind == "fk" {
                self.mig_steps.push(format!("drop_fk {tname}.{}", info.col));
                let ts = self.tables.get_mut(tkey).unwrap();
                ts.live_fks.remove(&info.col.to_ascii_lowercase());
                ts.live_constraints.remove(&con_key);
            } else if info.kind == "check_nn" {
                self.mig_steps
                    .push(format!("drop_not_null {tname}.{}", info.col));
                let ts = self.tables.get_mut(tkey).unwrap();
                if let Some(cdef_nn) = ts.live_cols.get_mut(&info.col.to_ascii_lowercase()) {
                    if !cdef_nn.pk {
                        cdef_nn.not_null = false;
                    }
                }
                ts.live_constraints.remove(&con_key);
            } else {
                return Err(cur.err(
                    &format!(
                        "DROP CONSTRAINT on {} constraint {} cannot be lowered",
                        info.kind,
                        py_repr(&cname)
                    ),
                    Some(cline),
                ));
            }
            return Ok(());
        }

        if cur.match_word("FOREIGN").is_some() {
            cur.expect_word("KEY")?;
            let (cname, cline) = cur.parse_raw_ident("foreign key constraint name")?;
            let con_key = cname.to_ascii_lowercase();
            let info = self.tables[tkey].live_constraints.get(&con_key).cloned();
            let Some(info) = info.filter(|i| i.kind == "fk") else {
                return Err(cur.err(
                    &format!(
                        "DROP FOREIGN KEY references unknown FK constraint {} on table {}",
                        py_repr(&cname),
                        py_repr(&tname)
                    ),
                    Some(cline),
                ));
            };
            self.mig_steps.push(format!("drop_fk {tname}.{}", info.col));
            let ts = self.tables.get_mut(tkey).unwrap();
            ts.live_fks.remove(&info.col.to_ascii_lowercase());
            ts.live_constraints.remove(&con_key);
            return Ok(());
        }

        if cur.match_words(&["INDEX", "KEY", "PRIMARY", "CHECK"]).is_some() {
            return Err(cur.err(
                "ALTER TABLE DROP INDEX / KEY / PRIMARY KEY / CHECK is not supported",
                Some(line),
            ));
        }

        cur.match_word("COLUMN");
        if cur.match_word("IF").is_some() {
            cur.expect_word("EXISTS")?;
        }
        let (cname, cline) = cur.parse_ident("column")?;
        if cur.match_word("CASCADE").is_some() {
            return Err(cur.err(
                &format!("DROP COLUMN {tname}.{cname} CASCADE is unsafe and not supported"),
                Some(cline),
            ));
        }
        cur.match_word("RESTRICT");

        let cdef = Self::require_live_col_clone(&self.tables[tkey], &cname, cur, Some(cline))?;
        let ckey = cdef.name.to_ascii_lowercase();
        self.mig_steps.push(format!("drop_column {tname}.{}", cdef.name));
        let ts = self.tables.get_mut(tkey).unwrap();
        ts.live_cols.remove(&ckey);
        ts.live_fks.remove(&ckey);
        ts.live_constraints
            .retain(|_, v| !v.col.eq_ignore_ascii_case(&ckey));
        Ok(())
    }

    fn lower_alter_rename(&mut self, cur: &mut Cursor, tkey: &str) -> Result<(), SqlExtractError> {
        let line = cur.cur_line();
        cur.expect_word("RENAME")?;
        if cur.match_word("TO").is_some() {
            return Err(cur.err(
                "ALTER TABLE ... RENAME TO (table rename) is not supported",
                Some(line),
            ));
        }
        if cur.match_words(&["CONSTRAINT", "INDEX", "KEY"]).is_some() {
            return Err(cur.err("ALTER TABLE RENAME CONSTRAINT/INDEX is not supported", Some(line)));
        }
        cur.match_word("COLUMN");
        let (old_c, old_line) = cur.parse_ident("column")?;
        cur.expect_word("TO")?;
        let (new_c, new_line) = cur.parse_ident("column")?;

        let tname = self.tables[tkey].name.clone();
        let old_def = Self::require_live_col_clone(&self.tables[tkey], &old_c, cur, Some(old_line))?;
        let new_key = new_c.to_ascii_lowercase();
        if self.tables[tkey].live_cols.contains_key(&new_key) {
            return Err(cur.err(
                &format!(
                    "cannot rename {} to existing column {} on table {}",
                    py_repr(&old_def.name),
                    py_repr(&new_c),
                    py_repr(&tname)
                ),
                Some(new_line),
            ));
        }

        let old_key = old_def.name.to_ascii_lowercase();
        self.mig_steps
            .push(format!("rename_column {tname}.{} -> {new_c}", old_def.name));

        let ts = self.tables.get_mut(tkey).unwrap();
        let mut moved = ts.live_cols.remove(&old_key).unwrap();
        moved.name = new_c.clone();
        ts.live_cols.insert(new_key.clone(), moved);
        ts.known_col_names.insert(new_key.clone(), new_c.clone());
        if let Some(mut fk) = ts.live_fks.remove(&old_key) {
            fk.col = new_c.clone();
            ts.live_fks.insert(new_key, fk);
        }
        for info in ts.live_constraints.values_mut() {
            if info.col.eq_ignore_ascii_case(&old_key) {
                info.col = new_c.clone();
            }
        }
        Ok(())
    }

    fn lower_alter_column(
        &mut self,
        cur: &mut Cursor,
        tkey: &str,
        has_lock_none: bool,
    ) -> Result<(), SqlExtractError> {
        cur.expect_word("ALTER")?;
        cur.match_word("COLUMN");
        let (cname, cline) = cur.parse_ident("column")?;
        let tname = self.tables[tkey].name.clone();
        let cdef = Self::require_live_col_clone(&self.tables[tkey], &cname, cur, Some(cline))?;
        let ckey = cdef.name.to_ascii_lowercase();

        if cur.match_word("SET").is_some() {
            if cur.match_word("NOT").is_some() {
                cur.expect_word("NULL")?;
                let mut step = format!("set_not_null {tname}.{}", cdef.name);
                if has_lock_none {
                    step.push_str(" lock_none");
                }
                self.mig_steps.push(step);
                self.tables
                    .get_mut(tkey)
                    .unwrap()
                    .live_cols
                    .get_mut(&ckey)
                    .unwrap()
                    .not_null = true;
                return Ok(());
            }
            if cur.match_word("DEFAULT").is_some() {
                let expr_toks = self.parse_default_expr(cur)?;
                if !self.is_constant_literal_default(&expr_toks) {
                    return Err(cur.err(
                        "non-constant/potentially volatile DEFAULT expression in ALTER TABLE may rewrite table under lock",
                        Some(cline),
                    ));
                }
                if self.expr_is_null(&expr_toks) {
                    if cdef.not_null {
                        return Err(cur.err(
                            &format!(
                                "cannot SET DEFAULT NULL on NOT NULL column {tname}.{}",
                                cdef.name
                            ),
                            Some(cline),
                        ));
                    }
                    self.mig_steps
                        .push(format!("drop_default {tname}.{}", cdef.name));
                    self.tables
                        .get_mut(tkey)
                        .unwrap()
                        .live_cols
                        .get_mut(&ckey)
                        .unwrap()
                        .has_default = false;
                } else {
                    self.mig_steps
                        .push(format!("set_default {tname}.{}", cdef.name));
                    self.tables
                        .get_mut(tkey)
                        .unwrap()
                        .live_cols
                        .get_mut(&ckey)
                        .unwrap()
                        .has_default = true;
                }
                return Ok(());
            }
            if cur.match_word("DATA").is_some() {
                cur.expect_word("TYPE")?;
                return Err(cur.err(
                    &format!("ALTER COLUMN {tname}.{} SET DATA TYPE is not supported", cdef.name),
                    Some(cline),
                ));
            }
            let bad = cur.peek().map_or("", |t| t.raw.as_str());
            return Err(cur.err(
                &format!("unsupported ALTER COLUMN {} SET {}", cdef.name, py_repr(bad)),
                Some(cline),
            ));
        }

        if cur.match_word("DROP").is_some() {
            if cur.match_word("NOT").is_some() {
                cur.expect_word("NULL")?;
                if cdef.pk {
                    return Err(cur.err(
                        &format!(
                            "cannot DROP NOT NULL on PRIMARY KEY column {tname}.{}",
                            cdef.name
                        ),
                        Some(cline),
                    ));
                }
                self.mig_steps
                    .push(format!("drop_not_null {tname}.{}", cdef.name));
                self.tables
                    .get_mut(tkey)
                    .unwrap()
                    .live_cols
                    .get_mut(&ckey)
                    .unwrap()
                    .not_null = false;
                return Ok(());
            }
            if cur.match_word("DEFAULT").is_some() {
                self.mig_steps
                    .push(format!("drop_default {tname}.{}", cdef.name));
                self.tables
                    .get_mut(tkey)
                    .unwrap()
                    .live_cols
                    .get_mut(&ckey)
                    .unwrap()
                    .has_default = false;
                return Ok(());
            }
            let bad = cur.peek().map_or("", |t| t.raw.as_str());
            return Err(cur.err(
                &format!("unsupported ALTER COLUMN {} DROP {}", cdef.name, py_repr(bad)),
                Some(cline),
            ));
        }

        if cur.match_word("TYPE").is_some() {
            return Err(cur.err(
                &format!("ALTER COLUMN {tname}.{} TYPE change is not supported", cdef.name),
                Some(cline),
            ));
        }

        let bad = cur.peek().map_or("", |t| t.raw.as_str());
        Err(cur.err(
            &format!("unsupported ALTER COLUMN clause {}", py_repr(bad)),
            Some(cline),
        ))
    }

    fn lower_alter_modify(
        &mut self,
        cur: &mut Cursor,
        tkey: &str,
        has_lock_none: bool,
    ) -> Result<(), SqlExtractError> {
        cur.expect_word("MODIFY")?;
        cur.match_word("COLUMN");
        let parsed = self.parse_column_def(cur, false, false, true)?;
        let cdef =
            Self::require_live_col_clone(&self.tables[tkey], &parsed.name, cur, Some(parsed.line))?;
        self.apply_mysql_col_redefinition(cur, tkey, &cdef.name.to_ascii_lowercase(), &parsed, has_lock_none, false)
    }

    fn lower_alter_change(
        &mut self,
        cur: &mut Cursor,
        tkey: &str,
        has_lock_none: bool,
    ) -> Result<(), SqlExtractError> {
        cur.expect_word("CHANGE")?;
        cur.match_word("COLUMN");
        let (old_c, old_line) = cur.parse_ident("column")?;
        let old_def = Self::require_live_col_clone(&self.tables[tkey], &old_c, cur, Some(old_line))?;
        let parsed = self.parse_column_def(cur, false, false, true)?;

        let tname = self.tables[tkey].name.clone();
        let did_rename = !old_def.name.eq_ignore_ascii_case(&parsed.name);
        let target_ckey = if did_rename {
            let new_key = parsed.name.to_ascii_lowercase();
            if self.tables[tkey].live_cols.contains_key(&new_key) {
                return Err(cur.err(
                    &format!(
                        "cannot CHANGE {} to existing column {} on table {}",
                        py_repr(&old_def.name),
                        py_repr(&parsed.name),
                        py_repr(&tname)
                    ),
                    Some(parsed.line),
                ));
            }
            let old_key = old_def.name.to_ascii_lowercase();
            self.mig_steps
                .push(format!("rename_column {tname}.{} -> {}", old_def.name, parsed.name));
            let ts = self.tables.get_mut(tkey).unwrap();
            let mut moved = ts.live_cols.remove(&old_key).unwrap();
            moved.name = parsed.name.clone();
            ts.live_cols.insert(new_key.clone(), moved);
            ts.known_col_names.insert(new_key.clone(), parsed.name.clone());
            if let Some(mut fk) = ts.live_fks.remove(&old_key) {
                fk.col = parsed.name.clone();
                ts.live_fks.insert(new_key.clone(), fk);
            }
            for info in ts.live_constraints.values_mut() {
                if info.col.eq_ignore_ascii_case(&old_key) {
                    info.col = parsed.name.clone();
                }
            }
            new_key
        } else {
            old_def.name.to_ascii_lowercase()
        };

        self.apply_mysql_col_redefinition(cur, tkey, &target_ckey, &parsed, has_lock_none, did_rename)
    }

    fn apply_mysql_col_redefinition(
        &mut self,
        cur: &Cursor,
        tkey: &str,
        ckey: &str,
        parsed: &ParsedColDef,
        has_lock_none: bool,
        is_rename: bool,
    ) -> Result<(), SqlExtractError> {
        let tname = self.tables[tkey].name.clone();
        let cdef = self.tables[tkey].live_cols[ckey].clone();

        let Some(ref cur_sql_type) = cdef.sql_type else {
            return Err(cur.err(
                &format!(
                    "MODIFY/CHANGE COLUMN on {tname}.{} cannot verify data-type preservation because baseline column type is unknown",
                    cdef.name
                ),
                Some(parsed.line),
            ));
        };
        if cur_sql_type != &parsed.sql_type {
            return Err(cur.err(
                &format!(
                    "MODIFY/CHANGE COLUMN on {tname}.{} performs a data-type change ({} -> {})",
                    cdef.name,
                    py_repr(cur_sql_type),
                    py_repr(&parsed.sql_type)
                ),
                Some(parsed.line),
            ));
        }
        if cdef.pk && !parsed.not_null {
            return Err(cur.err(
                &format!("cannot make PRIMARY KEY column {tname}.{} nullable", cdef.name),
                Some(parsed.line),
            ));
        }

        let mut emitted = 0usize;
        let ts = self.tables.get_mut(tkey).unwrap();
        let lc = ts.live_cols.get_mut(ckey).unwrap();

        // 1. Default
        if parsed.has_default && (!lc.has_default || parsed.had_explicit_default) {
            if !lc.has_default {
                self.mig_steps.push(format!("set_default {tname}.{}", lc.name));
                lc.has_default = true;
                emitted += 1;
            } else if !is_rename
                && !parsed.had_explicit_nullability
                && !parsed.had_explicit_unique
            {
                self.mig_steps.push(format!("set_default {tname}.{}", lc.name));
                emitted += 1;
            }
        } else if !parsed.has_default && lc.has_default {
            self.mig_steps.push(format!("drop_default {tname}.{}", lc.name));
            lc.has_default = false;
            emitted += 1;
        }

        // 2. Nullability
        if parsed.not_null {
            if !lc.not_null || (!is_rename && parsed.had_explicit_nullability && emitted == 0) {
                let mut step = format!("set_not_null {tname}.{}", lc.name);
                if has_lock_none {
                    step.push_str(" lock_none");
                }
                self.mig_steps.push(step);
                lc.not_null = true;
                emitted += 1;
            }
        } else if lc.not_null {
            self.mig_steps.push(format!("drop_not_null {tname}.{}", lc.name));
            lc.not_null = false;
            emitted += 1;
        } else if !is_rename && parsed.explicit_null && emitted == 0 {
            self.mig_steps.push(format!("drop_not_null {tname}.{}", lc.name));
            emitted += 1;
        }

        // 3. Uniqueness
        if parsed.unique && (!lc.unique || (!is_rename && parsed.had_explicit_unique && emitted == 0))
        {
            let mut step = format!("create_index {tname}.{} unique", lc.name);
            if has_lock_none {
                step.push_str(" lock_none");
            }
            self.mig_steps.push(step);
            lc.unique = true;
            emitted += 1;
        }

        if !is_rename && emitted == 0 {
            return Err(cur.err(
                &format!(
                    "MODIFY/CHANGE COLUMN on {tname}.{} performs an unmodeled data-type change",
                    lc.name
                ),
                Some(parsed.line),
            ));
        }
        Ok(())
    }

    fn lower_alter_validate(&mut self, cur: &mut Cursor, tkey: &str) -> Result<(), SqlExtractError> {
        cur.expect_word("VALIDATE")?;
        cur.expect_word("CONSTRAINT")?;
        let (cname, cline) = cur.parse_raw_ident("constraint name")?;
        let tname = self.tables[tkey].name.clone();
        let con_key = cname.to_ascii_lowercase();
        let info = self
            .tables
            .get_mut(tkey)
            .unwrap()
            .live_constraints
            .get_mut(&con_key)
            .ok_or_else(|| {
                cur.err(
                    &format!(
                        "VALIDATE CONSTRAINT references unknown constraint {} on table {}",
                        py_repr(&cname),
                        py_repr(&tname)
                    ),
                    Some(cline),
                )
            })?;

        if info.kind == "check_nn" {
            self.mig_steps.push(format!("validate_check {tname}.{}", info.col));
            info.valid = true;
        } else if info.kind == "fk" {
            self.mig_steps.push(format!("validate_fk {tname}.{}", info.col));
            info.valid = true;
        } else {
            return Err(cur.err(
                &format!(
                    "VALIDATE CONSTRAINT is not supported for {} constraint {}",
                    info.kind,
                    py_repr(&cname)
                ),
                Some(cline),
            ));
        }
        Ok(())
    }

    fn parse_create_index(&mut self, cur: &mut Cursor, tx: &TxState) -> Result<(), SqlExtractError> {
        let line = cur.cur_line();
        let is_unique = cur.match_word("UNIQUE").is_some();
        cur.expect_word("INDEX")?;

        let is_concurrently = cur.match_word("CONCURRENTLY").is_some();
        if is_concurrently && self.dialect == "mysql" {
            return Err(cur.err(
                "CREATE INDEX CONCURRENTLY is only supported in PostgreSQL",
                Some(line),
            ));
        }
        if is_concurrently && tx.active {
            return Err(cur.err(
                "CREATE INDEX CONCURRENTLY cannot run inside a transaction block",
                Some(line),
            ));
        }
        if self.dialect == "postgres"
            && tx.active
            && (tx.has_not_valid || tx.has_access_exclusive_alter)
        {
            return Err(cur.err(
                "CREATE INDEX cannot run in the same PostgreSQL transaction as an ACCESS EXCLUSIVE or NOT VALID ALTER TABLE action",
                Some(line),
            ));
        }

        if cur.match_word("IF").is_some() {
            cur.expect_word("NOT")?;
            cur.expect_word("EXISTS")?;
        }

        if cur.peek().is_some_and(|t| !t.is_word("ON")) {
            cur.parse_raw_ident("index name")?;
        } else if self.dialect == "mysql" {
            return Err(cur.err("missing index name in MySQL CREATE INDEX", Some(line)));
        }

        cur.expect_word("ON")?;
        cur.match_word("ONLY");

        let (tkey, tdisp, tline) = self.parse_table_ref(cur)?;
        let ts_snap = self.require_table_err(&tkey, &tdisp, cur, Some(tline))?.clone();

        if cur.match_word("USING").is_some() {
            cur.parse_raw_ident("index method")?;
        }

        let key_cols = self.parse_index_key_columns(cur, &ts_snap)?;
        if is_unique && key_cols.len() > 1 {
            let names: Vec<&str> = key_cols.iter().map(|c| c.name.as_str()).collect();
            return Err(cur.err(
                &format!(
                    "composite CREATE UNIQUE INDEX on {}({}) cannot be lowered to single-column unique",
                    ts_snap.name,
                    names.join(", ")
                ),
                Some(line),
            ));
        }

        let mut has_where = false;
        let mut algo_mode: Option<String> = None;
        let mut lock_mode: Option<String> = None;

        while !cur.at_end() {
            if cur.match_word("INCLUDE").is_some() {
                let inc_cols = self.parse_single_or_multi_col_parens(cur, "INCLUDE", true)?;
                for ic_name in &inc_cols {
                    Self::require_live_col_clone(&ts_snap, ic_name, cur, None)?;
                }
                continue;
            }
            if cur.match_word("WITH").is_some() {
                self.skip_balanced_parens(cur)?;
                continue;
            }
            if cur.match_word("TABLESPACE").is_some() {
                cur.parse_raw_ident("tablespace")?;
                continue;
            }
            if cur.match_word("USING").is_some() {
                cur.parse_raw_ident("index method")?;
                continue;
            }
            if let Some(algo_tok) = cur.match_word("ALGORITHM") {
                if algo_mode.is_some() {
                    return Err(cur.err(
                        "duplicate ALGORITHM/LOCK option in statement",
                        Some(algo_tok.line),
                    ));
                }
                cur.match_op("=");
                let vt = match cur.peek() {
                    Some(t) if matches!(t.kind, TokenKind::Word | TokenKind::QIdent) => t.clone(),
                    _ => return Err(cur.err("expected value after ALGORITHM", None)),
                };
                cur.advance()?;
                let val = vt.value.to_ascii_uppercase();
                if !matches!(val.as_str(), "DEFAULT" | "INPLACE" | "INSTANT" | "COPY") {
                    return Err(cur.err(
                        &format!("unsupported index ALGORITHM={}", py_repr(&vt.raw)),
                        Some(vt.line),
                    ));
                }
                algo_mode = Some(val);
                continue;
            }
            if let Some(lock_tok) = cur.match_word("LOCK") {
                if lock_mode.is_some() {
                    return Err(cur.err(
                        "duplicate ALGORITHM/LOCK option in statement",
                        Some(lock_tok.line),
                    ));
                }
                cur.match_op("=");
                let vt = match cur.peek() {
                    Some(t) if matches!(t.kind, TokenKind::Word | TokenKind::QIdent) => t.clone(),
                    _ => return Err(cur.err("expected value after LOCK", None)),
                };
                cur.advance()?;
                let val = vt.value.to_ascii_uppercase();
                if !matches!(val.as_str(), "DEFAULT" | "NONE" | "SHARED" | "EXCLUSIVE") {
                    return Err(cur.err(
                        &format!("unsupported index LOCK={}", py_repr(&vt.raw)),
                        Some(vt.line),
                    ));
                }
                lock_mode = Some(val);
                continue;
            }
            if cur.match_word("WHERE").is_some() {
                has_where = true;
                let mut where_count = 0usize;
                let mut wdepth = 0i32;
                while !cur.at_end() {
                    let wt = cur.peek().unwrap().clone();
                    if wdepth == 0 && wt.is_word_in(&["ALGORITHM", "LOCK"]) {
                        break;
                    }
                    if wt.is_punct("(") {
                        wdepth += 1;
                    } else if wt.is_punct(")") {
                        wdepth -= 1;
                        if wdepth < 0 {
                            return Err(cur.err(
                                "unmatched ')' in CREATE INDEX WHERE predicate",
                                Some(wt.line),
                            ));
                        }
                    }
                    cur.advance()?;
                    where_count += 1;
                }
                if wdepth != 0 || where_count == 0 {
                    return Err(cur.err("invalid WHERE predicate in CREATE INDEX", Some(line)));
                }
                continue;
            }

            let bad = cur.peek().unwrap().clone();
            return Err(cur.err(
                &format!("unsupported CREATE INDEX clause {}", py_repr(&bad.raw)),
                Some(bad.line),
            ));
        }

        if is_unique && has_where {
            return Err(cur.err(
                "partial CREATE UNIQUE INDEX ... WHERE ... cannot be lowered without over-claiming full-column uniqueness",
                Some(line),
            ));
        }

        self.migration_started = true;
        let target_col = &key_cols[0];
        if is_unique {
            if let Some(lc) = self
                .tables
                .get_mut(&tkey)
                .unwrap()
                .live_cols
                .get_mut(&target_col.name.to_ascii_lowercase())
            {
                lc.unique = true;
            }
        }

        let has_lock_none = Self::compute_lock_none(algo_mode.as_deref(), lock_mode.as_deref());
        let mut parts = vec![format!("create_index {}.{}", ts_snap.name, target_col.name)];
        if is_unique {
            parts.push("unique".to_string());
        }
        if is_concurrently {
            parts.push("concurrently".to_string());
        }
        if has_lock_none {
            parts.push("lock_none".to_string());
        }
        self.mig_steps.push(parts.join(" "));
        Ok(())
    }

    fn parse_index_key_columns(
        &self,
        cur: &mut Cursor,
        tstate: &TableState,
    ) -> Result<Vec<ColDef>, SqlExtractError> {
        let lp = cur.expect_punct("(")?;
        let mut cols = Vec::new();
        loop {
            let nxt = cur.peek();
            if nxt.is_none_or(|t| t.is_punct("(")) {
                return Err(cur.err(
                    "expression index keys are not supported in CREATE INDEX",
                    Some(cur.cur_line()),
                ));
            }
            let (cname, cline) = cur.parse_ident("index column")?;
            if cur.peek().is_some_and(|t| t.is_punct("(")) {
                let inner = self.skip_balanced_parens(cur)?;
                if inner.len() == 1
                    && inner[0].kind == TokenKind::Number
                    && tstate.live_cols.contains_key(&cname.to_ascii_lowercase())
                    && self.dialect == "mysql"
                {
                    return Err(cur.err(
                        &format!("prefix/expression index key {cname}(...) is not supported"),
                        Some(cline),
                    ));
                }
                return Err(cur.err(
                    &format!("expression index key {cname}(...) is not supported"),
                    Some(cline),
                ));
            }

            let cdef = Self::require_live_col_clone(tstate, &cname, cur, Some(cline))?;

            if cur.match_word("COLLATE").is_some() {
                cur.parse_raw_ident("collation")?;
            }

            if let Some(pk_tok) = cur.peek() {
                if pk_tok.kind == TokenKind::Word && !pk_tok.is_word_in(&["ASC", "DESC", "NULLS"]) {
                    cur.advance()?;
                }
            }

            cur.match_words(&["ASC", "DESC"]);
            if cur.match_word("NULLS").is_some()
                && cur.match_words(&["FIRST", "LAST"]).is_none()
            {
                return Err(cur.err("expected FIRST or LAST after NULLS", Some(cline)));
            }

            cols.push(cdef);
            if cur.match_punct(",").is_some() {
                continue;
            }
            break;
        }
        if cur.match_punct(")").is_none() {
            return Err(cur.err(
                "expected ')' closing CREATE INDEX column list",
                Some(lp.line),
            ));
        }
        Ok(cols)
    }

    fn parse_update_backfill(&mut self, cur: &mut Cursor) -> Result<(), SqlExtractError> {
        let line = cur.cur_line();
        cur.expect_word("UPDATE")?;
        cur.match_word("ONLY");

        let (tkey, tdisp, tline) = self.parse_table_ref(cur)?;
        let ts_snap = self.require_table_err(&tkey, &tdisp, cur, Some(tline))?.clone();

        let mut alias: Option<String> = None;
        if cur.match_word("AS").is_some() {
            alias = Some(cur.parse_raw_ident("table alias")?.0);
        } else if let Some(nxt) = cur.peek() {
            if matches!(nxt.kind, TokenKind::Word | TokenKind::QIdent) && !nxt.is_word("SET") {
                alias = Some(cur.parse_raw_ident("table alias")?.0);
            }
        }

        cur.expect_word("SET")?;
        let set_col_name =
            self.parse_qualified_table_col(cur, &ts_snap, alias.as_deref())?;
        let cdef =
            Self::require_live_col_clone(&ts_snap, &set_col_name, cur, Some(cur.cur_line()))?;
        cur.expect_op("=")?;

        let mut rhs_toks = Vec::new();
        let mut depth = 0i32;
        while !cur.at_end() {
            let tok = cur.peek().unwrap().clone();
            if depth == 0 {
                if tok.is_word("WHERE") {
                    break;
                }
                if tok.is_punct(",") {
                    return Err(cur.err(
                        "multi-column UPDATE ... SET a = ..., b = ... cannot be lowered to single-column backfill",
                        Some(tok.line),
                    ));
                }
                if tok.is_word_in(&["FROM", "RETURNING", "ORDER", "LIMIT"]) {
                    return Err(cur.err(
                        &format!("UPDATE with {} clause is not supported for backfill", tok.upper()),
                        Some(tok.line),
                    ));
                }
            }
            if tok.is_punct("(") {
                depth += 1;
            } else if tok.is_punct(")") {
                depth -= 1;
                if depth < 0 {
                    return Err(cur.err(
                        "unmatched ')' in UPDATE SET expression",
                        Some(tok.line),
                    ));
                }
            }
            rhs_toks.push(cur.advance()?);
        }

        if depth != 0 {
            return Err(cur.err("unclosed '(' in UPDATE SET expression", Some(line)));
        }
        if rhs_toks.is_empty() {
            return Err(cur.err(
                &format!(
                    "missing expression in UPDATE {} SET {} = ...",
                    ts_snap.name, cdef.name
                ),
                Some(line),
            ));
        }

        if self.expr_is_null(&rhs_toks) {
            return Err(cur.err(
                &format!(
                    "UPDATE {} SET {} = NULL cannot backfill NULL values",
                    ts_snap.name, cdef.name
                ),
                Some(line),
            ));
        }

        let rhs_core = Self::strip_outer_parens(&rhs_toks);
        if rhs_core.len() == 1 && rhs_core[0].is_word("DEFAULT") && !cdef.has_default {
            return Err(cur.err(
                &format!(
                    "UPDATE {} SET {} = DEFAULT cannot backfill column without non-null default",
                    ts_snap.name, cdef.name
                ),
                Some(line),
            ));
        }
        if rhs_core.len() == 1
            && matches!(rhs_core[0].kind, TokenKind::Word | TokenKind::QIdent)
            && !SQL_LITERAL_NON_COLS.contains(&rhs_core[0].upper().as_str())
            && !rhs_core[0].is_word("DEFAULT")
        {
            let ref_col = if rhs_core[0].kind == TokenKind::Word {
                rhs_core[0].value.to_ascii_lowercase()
            } else {
                rhs_core[0].value.clone()
            };
            let ref_def =
                Self::require_live_col_clone(&ts_snap, &ref_col, cur, Some(rhs_core[0].line))?;
            if ref_def.name.eq_ignore_ascii_case(&cdef.name) {
                return Err(cur.err(
                    &format!(
                        "UPDATE {} SET {} = {} WHERE {} IS NULL leaves column NULL",
                        ts_snap.name, cdef.name, cdef.name, cdef.name
                    ),
                    Some(rhs_core[0].line),
                ));
            }
        } else if rhs_core.len() == 3
            && matches!(rhs_core[0].kind, TokenKind::Word | TokenKind::QIdent)
            && rhs_core[1].is_punct(".")
            && matches!(rhs_core[2].kind, TokenKind::Word | TokenKind::QIdent)
        {
            let qual_matches = rhs_core[0].value.eq_ignore_ascii_case(&ts_snap.name)
                || alias
                    .as_deref()
                    .is_some_and(|a| rhs_core[0].value.eq_ignore_ascii_case(a));
            if !qual_matches {
                return Err(cur.err(
                    &format!(
                        "unknown table qualifier {} in UPDATE SET expression",
                        py_repr(&rhs_core[0].raw)
                    ),
                    Some(rhs_core[0].line),
                ));
            }
            let ref_col = if rhs_core[2].kind == TokenKind::Word {
                rhs_core[2].value.to_ascii_lowercase()
            } else {
                rhs_core[2].value.clone()
            };
            let ref_def =
                Self::require_live_col_clone(&ts_snap, &ref_col, cur, Some(rhs_core[2].line))?;
            if ref_def.name.eq_ignore_ascii_case(&cdef.name) {
                return Err(cur.err(
                    &format!(
                        "UPDATE {} SET {} = {} WHERE {} IS NULL leaves column NULL",
                        ts_snap.name, cdef.name, cdef.name, cdef.name
                    ),
                    Some(rhs_core[2].line),
                ));
            }
        }

        if cur.match_word("WHERE").is_none() {
            return Err(cur.err(
                &format!(
                    "arbitrary UPDATE without 'WHERE {} IS NULL' is not supported",
                    cdef.name
                ),
                Some(line),
            ));
        }

        let where_toks = cur.tokens[cur.pos..].to_vec();
        cur.pos = cur.tokens.len();
        if where_toks.is_empty() {
            return Err(cur.err("missing predicate after WHERE in UPDATE", Some(line)));
        }

        let wcore = Self::strip_outer_parens(&where_toks);
        let wcol_name =
            self.extract_where_is_null_col(&wcore, &ts_snap, alias.as_deref(), cur, line)?;
        if !wcol_name.eq_ignore_ascii_case(&cdef.name) {
            return Err(cur.err(
                &format!(
                    "UPDATE SET column {} must match WHERE '<col> IS NULL' column (got {})",
                    py_repr(&cdef.name),
                    py_repr(&wcol_name)
                ),
                Some(line),
            ));
        }

        self.migration_started = true;
        self.mig_steps
            .push(format!("backfill {}.{}", ts_snap.name, cdef.name));
        Ok(())
    }

    fn parse_qualified_table_col(
        &self,
        cur: &mut Cursor,
        tstate: &TableState,
        alias: Option<&str>,
    ) -> Result<String, SqlExtractError> {
        let (first, line) = cur.parse_raw_ident("column")?;
        if cur.match_punct(".").is_some() {
            let valid = first.eq_ignore_ascii_case(&tstate.name)
                || alias.is_some_and(|a| first.eq_ignore_ascii_case(a));
            if !valid {
                return Err(cur.err(
                    &format!(
                        "qualifier {} does not match target table {}",
                        py_repr(&first),
                        py_repr(&tstate.name)
                    ),
                    Some(line),
                ));
            }
            let (col_name, _) = cur.parse_ident("column")?;
            return Ok(col_name);
        }
        validate_sqlm_ident(
            &first,
            "column",
            &cur.filename,
            Some(line),
            Some(&cur.snippet),
        )?;
        Ok(first)
    }

    fn extract_where_is_null_col(
        &self,
        wcore: &[Token],
        tstate: &TableState,
        alias: Option<&str>,
        cur: &Cursor,
        line: usize,
    ) -> Result<String, SqlExtractError> {
        let mut col_tok: Option<&Token> = None;
        let mut rest_idx = 0usize;
        if wcore.len() == 3 && matches!(wcore[0].kind, TokenKind::Word | TokenKind::QIdent) {
            col_tok = Some(&wcore[0]);
            rest_idx = 1;
        } else if wcore.len() == 5
            && matches!(wcore[0].kind, TokenKind::Word | TokenKind::QIdent)
            && wcore[1].is_punct(".")
            && matches!(wcore[2].kind, TokenKind::Word | TokenKind::QIdent)
        {
            let valid = wcore[0].value.eq_ignore_ascii_case(&tstate.name)
                || alias.is_some_and(|a| wcore[0].value.eq_ignore_ascii_case(a));
            if !valid {
                return Err(cur.err(
                    &format!(
                        "WHERE qualifier {} does not match table {}",
                        py_repr(&wcore[0].raw),
                        py_repr(&tstate.name)
                    ),
                    Some(line),
                ));
            }
            col_tok = Some(&wcore[2]);
            rest_idx = 3;
        }

        let Some(ct) = col_tok else {
            return Err(cur.err(
                "arbitrary UPDATE WHERE predicate is not supported; expected 'WHERE <col> IS NULL'",
                Some(line),
            ));
        };
        if !wcore[rest_idx].is_word("IS") || !wcore[rest_idx + 1].is_word("NULL") {
            return Err(cur.err(
                "arbitrary UPDATE WHERE predicate is not supported; expected 'WHERE <col> IS NULL'",
                Some(line),
            ));
        }
        Ok(if ct.kind == TokenKind::Word {
            ct.value.to_ascii_lowercase()
        } else {
            ct.value.clone()
        })
    }

    fn ordered_tables(&self) -> Vec<TableState> {
        let mut visited = HashSet::new();
        let mut visiting = HashSet::new();
        let mut ordered = Vec::new();

        fn visit(
            tkey: &str,
            tables: &HashMap<String, TableState>,
            visited: &mut HashSet<String>,
            visiting: &mut HashSet<String>,
            ordered: &mut Vec<TableState>,
        ) {
            if visited.contains(tkey) || visiting.contains(tkey) {
                return;
            }
            visiting.insert(tkey.to_string());
            let ts = &tables[tkey];
            for fk in &ts.baseline_fks {
                let pkey = fk.parent_table.to_ascii_lowercase();
                if pkey != tkey && tables.contains_key(&pkey) {
                    visit(&pkey, tables, visited, visiting, ordered);
                }
            }
            visiting.remove(tkey);
            visited.insert(tkey.to_string());
            ordered.push(ts.clone());
        }

        for tkey in &self.tables_order {
            visit(tkey, &self.tables, &mut visited, &mut visiting, &mut ordered);
        }
        ordered
    }

    pub fn build_sqlm(
        &self,
        manifest: Option<&ManifestData>,
        allow_rollback: bool,
        horizon: Option<i64>,
        checks: Option<&[String]>,
    ) -> Result<String, SqlExtractError> {
        if self.tables_order.is_empty() {
            return Err(SqlExtractError::new(
                "no tables found in SQL inputs or releases manifest",
            ));
        }

        let manifest_src = manifest.map_or("releases", |m| m.source_name.as_str());
        let releases = manifest.map_or(&[][..], |m| m.releases.as_slice());
        let mut rel_by_lower: HashMap<String, ReleaseDef> = HashMap::new();
        for r in releases {
            rel_by_lower.insert(r.name.to_ascii_lowercase(), r.clone());
        }

        let mut normalized_releases = Vec::with_capacity(releases.len());
        for rel in releases {
            let mut norm_reads = Vec::with_capacity(rel.reads.len());
            for (rt, rc) in &rel.reads {
                let Some(ts) = self.tables.get(&rt.to_ascii_lowercase()) else {
                    return Err(SqlExtractError::new(format!(
                        "{manifest_src}: release {} reads unknown table {}",
                        py_repr(&rel.name),
                        py_repr(rt)
                    )));
                };
                let col_c = ts
                    .known_col_names
                    .get(&rc.to_ascii_lowercase())
                    .cloned()
                    .unwrap_or_else(|| rc.clone());
                norm_reads.push((ts.name.clone(), col_c));
            }

            let mut norm_writes = Vec::with_capacity(rel.writes.len());
            for (wt, wc) in &rel.writes {
                let Some(ts) = self.tables.get(&wt.to_ascii_lowercase()) else {
                    return Err(SqlExtractError::new(format!(
                        "{manifest_src}: release {} writes unknown table {}",
                        py_repr(&rel.name),
                        py_repr(wt)
                    )));
                };
                let col_c = ts
                    .known_col_names
                    .get(&wc.to_ascii_lowercase())
                    .cloned()
                    .unwrap_or_else(|| wc.clone());
                norm_writes.push((ts.name.clone(), col_c));
            }

            let mut norm_sd = Vec::with_capacity(rel.soft_deletes.len());
            for sdt in &rel.soft_deletes {
                let Some(ts) = self.tables.get(&sdt.to_ascii_lowercase()) else {
                    return Err(SqlExtractError::new(format!(
                        "{manifest_src}: release {} soft_deletes unknown table {}",
                        py_repr(&rel.name),
                        py_repr(sdt)
                    )));
                };
                norm_sd.push(ts.name.clone());
            }

            let mut norm_hd = Vec::with_capacity(rel.hard_deletes.len());
            for hdt in &rel.hard_deletes {
                let Some(ts) = self.tables.get(&hdt.to_ascii_lowercase()) else {
                    return Err(SqlExtractError::new(format!(
                        "{manifest_src}: release {} hard_deletes unknown table {}",
                        py_repr(&rel.name),
                        py_repr(hdt)
                    )));
                };
                norm_hd.push(ts.name.clone());
            }

            normalized_releases.push(ReleaseDef {
                name: rel.name.clone(),
                reads: norm_reads,
                writes: norm_writes,
                soft_deletes: norm_sd,
                hard_deletes: norm_hd,
            });
        }

        let initial_rel_name: Option<String> = if !normalized_releases.is_empty() {
            if let Some(m) = manifest {
                if let Some(ref ir) = m.initial_release {
                    let Some(matched) = rel_by_lower.get(&ir.to_ascii_lowercase()) else {
                        return Err(SqlExtractError::new(format!(
                            "{}: initial_release {} is not a declared release",
                            m.source_name,
                            py_repr(ir)
                        )));
                    };
                    Some(matched.name.clone())
                } else {
                    Some(normalized_releases[0].name.clone())
                }
            } else {
                Some(normalized_releases[0].name.clone())
            }
        } else if let Some(m) = manifest {
            if let Some(ref ir) = m.initial_release {
                return Err(SqlExtractError::new(format!(
                    "{}: initial_release {} specified without any [[releases]]",
                    m.source_name,
                    py_repr(ir)
                )));
            }
            None
        } else {
            None
        };

        let mut insertions_at_pos: BTreeMap<usize, Vec<String>> = BTreeMap::new();
        if let Some(m) = manifest {
            if !m.deploy_after.is_empty() {
                let total_steps = self.mig_steps.len();
                for rule in &m.deploy_after {
                    let Some(r_from) = rel_by_lower.get(&rule.from_rel.to_ascii_lowercase()) else {
                        return Err(SqlExtractError::new(format!(
                            "{}: deploy_after 'from' release {} is not declared",
                            m.source_name,
                            py_repr(&rule.from_rel)
                        )));
                    };
                    let Some(r_to) = rel_by_lower.get(&rule.to_rel.to_ascii_lowercase()) else {
                        return Err(SqlExtractError::new(format!(
                            "{}: deploy_after 'to' release {} is not declared",
                            m.source_name,
                            py_repr(&rule.to_rel)
                        )));
                    };
                    let mut step_line = format!("{} {} -> {}", rule.kind, r_from.name, r_to.name);
                    if rule.pods.is_some() || rule.min_ready.is_some() {
                        let mut opt_items = Vec::new();
                        if let Some(p) = rule.pods {
                            opt_items.push(format!("pods: {p}"));
                        }
                        if let Some(mr) = rule.min_ready {
                            opt_items.push(format!("min_ready: {mr}"));
                        }
                        step_line.push_str(&format!(" ({})", opt_items.join(", ")));
                    }

                    let pos = if let Some(after_step) = rule.after_step {
                        if after_step > total_steps {
                            return Err(SqlExtractError::new(format!(
                                "{}: deploy_after after_step={after_step} exceeds number of extracted migration steps ({total_steps})",
                                m.source_name
                            )));
                        }
                        after_step
                    } else {
                        let target_file = rule.after_file.as_ref().unwrap();
                        let target_base = Path::new(target_file)
                            .file_name()
                            .and_then(|s| s.to_str())
                            .unwrap_or("");
                        let has_sep = target_file.contains('/') || target_file.contains('\\');
                        let normalized = target_file.replace('\\', "/");
                        let matches: Vec<usize> = self
                            .file_end_step
                            .iter()
                            .filter(|(unit, _)| {
                                unit.match_names.iter().any(|n| n.replace('\\', "/") == normalized)
                                    || (!has_sep && target_base == unit.label)
                            })
                            .map(|(_, idx)| *idx)
                            .collect();
                        if matches.is_empty() {
                            return Err(SqlExtractError::new(format!(
                                "{}: deploy_after after_file={} did not match any SQL input file",
                                m.source_name,
                                py_repr(target_file)
                            )));
                        }
                        if matches.len() > 1 {
                            return Err(SqlExtractError::new(format!(
                                "{}: deploy_after after_file={} matched multiple SQL input files",
                                m.source_name,
                                py_repr(target_file)
                            )));
                        }
                        matches[0]
                    };

                    insertions_at_pos.entry(pos).or_default().push(step_line);
                }
            }
        }

        let mut final_steps = Vec::new();
        for idx in 0..=self.mig_steps.len() {
            if let Some(ins) = insertions_at_pos.get(&idx) {
                final_steps.extend(ins.iter().cloned());
            }
            if idx < self.mig_steps.len() {
                let mut raw_step = self.mig_steps[idx].clone();
                if let Some((dep_kind, r1, r2, opts_raw)) = match_deploy_pragma(&raw_step) {
                    let r1_def = rel_by_lower.get(&r1.to_ascii_lowercase());
                    let r2_def = rel_by_lower.get(&r2.to_ascii_lowercase());
                    if r1_def.is_none() || r2_def.is_none() {
                        let missing = if r1_def.is_none() { &r1 } else { &r2 };
                        let msg = format!(
                            "SQL pragma '{raw_step}' references undeclared release {} (declare it in releases manifest)",
                            py_repr(missing)
                        );
                        if let Some((orig_f, orig_l, orig_raw)) = self.mig_step_origins.get(&idx) {
                            return Err(sql_err(orig_f, Some(*orig_l), &msg, Some(orig_raw)));
                        }
                        return Err(SqlExtractError::new(msg));
                    }
                    let opts_suf = opts_raw
                        .map(|s| format!(" {}", s.trim()))
                        .unwrap_or_default();
                    raw_step = format!(
                        "{dep_kind} {} -> {}{opts_suf}",
                        r1_def.unwrap().name,
                        r2_def.unwrap().name
                    );
                }
                final_steps.push(raw_step);
            }
        }

        let ordered_tables = self.ordered_tables();
        if ordered_tables.len() > MAX_TABLES {
            return Err(SqlExtractError::new(format!(
                "extracted schema declares {} tables, exceeding sql_migration limit of {MAX_TABLES}",
                ordered_tables.len()
            )));
        }
        if normalized_releases.len() > MAX_RELEASES {
            return Err(SqlExtractError::new(format!(
                "releases manifest declares {} releases, exceeding sql_migration limit of {MAX_RELEASES}",
                normalized_releases.len()
            )));
        }
        if final_steps.len() > MAX_RAW_MIG_STMTS {
            return Err(SqlExtractError::new(format!(
                "extracted migration has {} statements, exceeding sql_migration limit of {MAX_RAW_MIG_STMTS}",
                final_steps.len()
            )));
        }

        let mut distinct_cols: HashSet<(String, String)> = HashSet::new();
        let mut distinct_fks: HashSet<(String, String, String, String, String)> = HashSet::new();

        for ts in &ordered_tables {
            if ts.baseline_cols.len() > MAX_COLS_PER_TABLE {
                return Err(SqlExtractError::new(format!(
                    "table {} declares {} baseline columns, exceeding sql_migration limit of {MAX_COLS_PER_TABLE}",
                    py_repr(&ts.name),
                    ts.baseline_cols.len()
                )));
            }
            for col in &ts.baseline_cols {
                distinct_cols.insert((ts.name.clone(), col.name.clone()));
            }
            for fk in &ts.baseline_fks {
                distinct_fks.insert((
                    ts.name.clone(),
                    fk.col.clone(),
                    fk.parent_table.clone(),
                    fk.parent_col.clone(),
                    fk.on_delete.clone().unwrap_or_else(|| "restrict".to_string()),
                ));
            }
        }
        for rel in &normalized_releases {
            for item in &rel.reads {
                distinct_cols.insert(item.clone());
            }
            for item in &rel.writes {
                distinct_cols.insert(item.clone());
            }
        }
        for st in &final_steps {
            let toks: Vec<&str> = st.split_whitespace().collect();
            let op = toks[0];
            if matches!(op, "rolling_deploy" | "start_deploy" | "complete_deploy") {
                continue;
            }
            if op == "rename_column" {
                let (t_part, old_c) = toks[1].split_once('.').unwrap();
                let new_c = toks[3].rsplit('.').next().unwrap();
                distinct_cols.insert((t_part.to_string(), old_c.to_string()));
                distinct_cols.insert((t_part.to_string(), new_c.to_string()));
            } else if op == "add_fk" {
                let (ct_part, fkc_part) = toks[1].split_once('.').unwrap();
                let (pt_part, pc_part) = toks[3].split_once('.').unwrap();
                distinct_cols.insert((ct_part.to_string(), fkc_part.to_string()));
                distinct_cols.insert((pt_part.to_string(), pc_part.to_string()));
                let mut od_mode = "restrict";
                if let Some(pos_rel) = toks[4..].iter().position(|&t| t == "on_delete") {
                    od_mode = toks[4 + pos_rel + 1];
                }
                distinct_fks.insert((
                    ct_part.to_string(),
                    fkc_part.to_string(),
                    pt_part.to_string(),
                    pc_part.to_string(),
                    od_mode.to_string(),
                ));
            } else {
                let (t_part, c_part) = toks[1].split_once('.').unwrap();
                distinct_cols.insert((t_part.to_string(), c_part.to_string()));
            }
        }

        if distinct_cols.len() > MAX_TOTAL_COLS {
            return Err(SqlExtractError::new(format!(
                "extracted spec references {} distinct columns, exceeding sql_migration limit of {MAX_TOTAL_COLS}",
                distinct_cols.len()
            )));
        }
        if distinct_fks.len() > MAX_TOTAL_FKS {
            return Err(SqlExtractError::new(format!(
                "extracted spec references {} distinct foreign keys, exceeding sql_migration limit of {MAX_TOTAL_FKS}",
                distinct_fks.len()
            )));
        }

        // Render `.sqlm`
        let mut lines = vec![format!("dialect {}", self.dialect)];
        if let Some(h) = horizon {
            lines.push(format!("horizon {h}"));
        }
        lines.push(String::new());

        for ts in &ordered_tables {
            lines.push(format!("table {} {{", ts.name));
            for col in &ts.baseline_cols {
                let mut cparts = vec![format!("  col {}", col.name)];
                if col.pk {
                    cparts.push("pk".to_string());
                } else {
                    cparts.push(if col.not_null {
                        "not_null".to_string()
                    } else {
                        "nullable".to_string()
                    });
                }
                if col.has_default {
                    cparts.push("default".to_string());
                }
                if col.unique && !col.pk {
                    cparts.push("unique".to_string());
                }
                if col.soft_delete {
                    cparts.push("soft_delete".to_string());
                }
                lines.push(cparts.join(" "));
            }
            for fk in &ts.baseline_fks {
                let mut fparts = vec![format!("  fk {} -> {}.{}", fk.col, fk.parent_table, fk.parent_col)];
                if let Some(ref od) = fk.on_delete {
                    fparts.push(format!("on_delete {od}"));
                }
                lines.push(fparts.join(" "));
            }
            lines.push("}".to_string());
            lines.push(String::new());
        }

        for rel in &normalized_releases {
            lines.push(format!("release {} {{", rel.name));
            let reads_str = rel
                .reads
                .iter()
                .map(|(t, c)| format!("{t}.{c}"))
                .collect::<Vec<_>>()
                .join(", ");
            let writes_str = rel
                .writes
                .iter()
                .map(|(t, c)| format!("{t}.{c}"))
                .collect::<Vec<_>>()
                .join(", ");
            lines.push(format!("  reads: [{reads_str}]"));
            lines.push(format!("  writes: [{writes_str}]"));
            if !rel.soft_deletes.is_empty() {
                lines.push(format!("  soft_deletes: [{}]", rel.soft_deletes.join(", ")));
            }
            if !rel.hard_deletes.is_empty() {
                lines.push(format!("  hard_deletes: [{}]", rel.hard_deletes.join(", ")));
            }
            lines.push("}".to_string());
            lines.push(String::new());
        }

        if let Some(init_rel) = initial_rel_name {
            lines.push(format!("initial_release {init_rel}"));
            lines.push(String::new());
        }

        let mig_header = if allow_rollback {
            "migration allow_rollback {"
        } else {
            "migration {"
        };
        lines.push(mig_header.to_string());
        for st in &final_steps {
            lines.push(format!("  {st}"));
        }
        lines.push("}".to_string());

        if let Some(chk) = checks {
            lines.push(String::new());
            lines.push(format!("check {}", chk.join(", ")));
        }

        let mut out = lines.join("\n");
        out.push('\n');
        Ok(out)
    }
}
