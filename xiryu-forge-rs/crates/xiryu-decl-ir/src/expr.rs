//! Include resolver, macro argument validator, bound-variable hygiene, count desugaring,
//! and operator-precedence expression parser for declarative DSFLs.

use std::collections::{BTreeSet, HashMap, HashSet};
use std::path::{Path, PathBuf};

use crate::ast::{
    BagDef, BoolExpr, DeclError, DeclErrorKind, ExprMacro, IntExpr, PoolDef, PropertyParam,
    QueueDef, SourceLine, VarDecl, VarKind, VarValues,
};
use crate::schema::{
    alpha_rename_template, is_bound_var_ref_token, is_ident, spec_err, tokenize_expr, Tok, TokKind,
    RESERVED_BASE,
};

pub const COUNT_AT_LEAST_MAX_TERMS: usize = 50_000;

#[derive(Debug, Clone)]
pub struct ExprErr {
    pub decl: DeclError,
    /// Mirrors Python `(XryLimitError, _RangeError)`: NEVER swallowed by paren backtracking.
    pub fatal_backtrack: bool,
}

impl ExprErr {
    fn spec(msg: impl Into<String>, ln: Option<usize>, file: Option<&str>) -> Self {
        Self {
            decl: spec_err(&msg.into(), ln, file),
            fatal_backtrack: false,
        }
    }

    fn range(msg: String) -> Self {
        Self {
            decl: DeclError::spec(msg),
            fatal_backtrack: true,
        }
    }
}

impl From<DeclError> for ExprErr {
    fn from(decl: DeclError) -> Self {
        let fatal = decl.kind == DeclErrorKind::Limit;
        Self {
            decl,
            fatal_backtrack: fatal,
        }
    }
}

pub fn strip_line_comment(raw: &str) -> &str {
    match raw.find('#') {
        Some(idx) => &raw[..idx],
        None => raw,
    }
}

pub fn split_spec_lines(text: &str, file: Option<&str>) -> Result<Vec<SourceLine>, DeclError> {
    let mut lines = Vec::new();
    for (idx, part) in text.split('\n').enumerate() {
        let line_no = idx + 1;
        let line = part.strip_suffix('\r').unwrap_or(part);
        for ch in line.chars() {
            let cp = ch as u32;
            if (cp < 0x20 && ch != '\t') || matches!(ch, '\x7f' | '\u{0085}' | '\u{2028}' | '\u{2029}') {
                return Err(spec_err(
                    &format!("control or line-separator character U+{cp:04X} is not allowed"),
                    Some(line_no),
                    file,
                ));
            }
        }
        lines.push(SourceLine {
            file: file.map(str::to_string),
            line_no,
            text: line.to_string(),
        });
    }
    Ok(lines)
}

#[cfg(any(windows, test))]
fn strip_verbatim_str(s: &str) -> Option<&str> {
    let rest = s.strip_prefix(r"\\?\")?;
    if rest.starts_with(r"UNC\") {
        None
    } else {
        Some(rest)
    }
}

pub fn strip_verbatim_prefix(p: PathBuf) -> PathBuf {
    #[cfg(windows)]
    {
        if let Some(s) = p.to_str().and_then(strip_verbatim_str) {
            return PathBuf::from(s);
        }
    }
    p
}

/// `os.path.relpath(target, root_base)` with `/` separators (both absolute), or `target` when they share no root.
pub fn relpath_display(target: &Path, root_base: &Path) -> String {
    let t_comps: Vec<_> = target.components().collect();
    let b_comps: Vec<_> = root_base.components().collect();
    let mut common = 0usize;
    while common < t_comps.len() && common < b_comps.len() && t_comps[common] == b_comps[common] {
        common += 1;
    }
    if common == 0 {
        return target.display().to_string();
    }
    let mut parts: Vec<String> = Vec::new();
    for _ in common..b_comps.len() {
        parts.push("..".to_string());
    }
    for c in &t_comps[common..] {
        parts.push(c.as_os_str().to_string_lossy().into_owned());
    }
    if parts.is_empty() {
        ".".to_string()
    } else {
        parts.join("/")
    }
}

pub fn resolve_includes(
    text: &str,
    include_kw: &str,
    allow_includes: bool,
    base_dir: Option<&Path>,
    source_name: Option<&str>,
) -> Result<Vec<SourceLine>, DeclError> {
    resolve_includes_bounded(text, include_kw, allow_includes, base_dir, source_name, None)
}

/// The error of [`resolve_includes_bounded`] past its depth bound (`DeclErrorKind::Limit`).
pub const INCLUDE_DEPTH_EXCEEDED: &str = "maximum recursion depth exceeded";

/// [`resolve_includes`], optionally bounded: with `Some(max)`, a file `max` levels deep (the root file is 0)
/// whose `include` names a file not yet included fails with [`INCLUDE_DEPTH_EXCEEDED`] (kind `Limit`), before
/// that file is read or checked for a cycle. That is where the recursive Python resolver hit `RecursionError`
/// (measured for `trace check`, which passes `Some(983)`), and it bounds the stack this walk uses. `None`
/// keeps [`resolve_includes`] unbounded.
pub fn resolve_includes_bounded(
    text: &str,
    include_kw: &str,
    allow_includes: bool,
    base_dir: Option<&Path>,
    source_name: Option<&str>,
    max_depth: Option<usize>,
) -> Result<Vec<SourceLine>, DeclError> {
    let root_base = base_dir.map(|b| strip_verbatim_prefix(b.canonicalize().unwrap_or_else(|_| b.to_path_buf())));
    let mut active: Vec<PathBuf> = Vec::new();
    let mut seen_done: HashSet<PathBuf> = HashSet::new();

    if let (Some(src), Some(rb)) = (source_name, root_base.as_ref()) {
        let p = Path::new(src);
        let root_cand = if p.is_absolute() { p.to_path_buf() } else { rb.join(p) };
        let canon = strip_verbatim_prefix(root_cand.canonicalize().unwrap_or(root_cand));
        if canon.is_file() {
            active.push(canon);
        }
    }

    #[allow(clippy::too_many_arguments)]
    fn walk(
        src_text: &str,
        cur_dir: Option<&Path>,
        cur_file: Option<&str>,
        include_kw: &str,
        allow_includes: bool,
        root_base: Option<&Path>,
        active: &mut Vec<PathBuf>,
        seen_done: &mut HashSet<PathBuf>,
        out: &mut Vec<SourceLine>,
        depth: usize,
        max_depth: Option<usize>,
    ) -> Result<(), DeclError> {
        let lines = split_spec_lines(src_text, cur_file)?;
        for sl in lines {
            let trimmed = strip_line_comment(&sl.text).trim();
            let is_inc = trimmed == include_kw
                || (trimmed.starts_with(include_kw)
                    && trimmed[include_kw.len()..]
                        .chars()
                        .next()
                        .map_or(false, char::is_whitespace));
            if !is_inc {
                out.push(sl);
                continue;
            }
            if !allow_includes {
                return Err(spec_err(
                    &format!("`{include_kw}` is disabled in this domain"),
                    Some(sl.line_no),
                    cur_file,
                ));
            }
            let arg = trimmed[include_kw.len()..].trim();
            if arg.is_empty() {
                return Err(spec_err(
                    &format!("`{include_kw}` needs a file path: `{include_kw} <path>`"),
                    Some(sl.line_no),
                    cur_file,
                ));
            }
            let Some(cdir) = cur_dir else {
                return Err(spec_err(
                    &format!("`{include_kw}` requires a file-backed spec"),
                    Some(sl.line_no),
                    cur_file,
                ));
            };
            let raw_target = cdir.join(arg);
            let target = strip_verbatim_prefix(raw_target.canonicalize().unwrap_or(raw_target));
            if max_depth.is_some_and(|m| depth >= m) && !seen_done.contains(&target) {
                return Err(DeclError { kind: DeclErrorKind::Limit, message: INCLUDE_DEPTH_EXCEEDED.to_owned() });
            }
            if let Some(idx) = active.iter().position(|p| p == &target) {
                let mut chain: Vec<String> = active[idx..]
                    .iter()
                    .map(|p| root_base.map_or_else(|| p.display().to_string(), |rb| relpath_display(p, rb)))
                    .collect();
                chain.push(root_base.map_or_else(|| target.display().to_string(), |rb| relpath_display(&target, rb)));
                return Err(spec_err(
                    &format!("circular {include_kw}: {}", chain.join(" -> ")),
                    Some(sl.line_no),
                    cur_file,
                ));
            }
            if seen_done.contains(&target) {
                continue;
            }
            // Python's message: `cannot include {arg!r}: {e.strerror}` / `not UTF-8 text ({reason})`.
            let cannot = |why: String| {
                spec_err(
                    &format!("cannot {include_kw} {}: {why}", crate::py_text::py_repr(arg)),
                    Some(sl.line_no),
                    cur_file,
                )
            };
            let inc_bytes = std::fs::read(&target).map_err(|e| cannot(crate::py_text::py_strerror(&e)))?;
            let inc_text = String::from_utf8(inc_bytes).map_err(|e| {
                cannot(format!("not UTF-8 text ({})", crate::py_text::py_utf8_reason(e.as_bytes(), &e.utf8_error())))
            })?;
            let disp = root_base.map_or_else(|| target.display().to_string(), |rb| relpath_display(&target, rb));
            let inc_dir = target.parent().map(Path::to_path_buf);
            active.push(target.clone());
            walk(
                &inc_text,
                inc_dir.as_deref(),
                Some(&disp),
                include_kw,
                allow_includes,
                root_base,
                active,
                seen_done,
                out,
                depth + 1,
                max_depth,
            )?;
            active.pop();
            seen_done.insert(target);
        }
        Ok(())
    }

    let mut out = Vec::new();
    walk(
        text,
        base_dir,
        source_name,
        include_kw,
        allow_includes,
        root_base.as_deref(),
        &mut active,
        &mut seen_done,
        &mut out,
        0,
        max_depth,
    )?;
    Ok(out)
}

/// difflib-style closeness heuristic for friendly suggestions.
pub fn did_you_mean<'a, I>(word: &str, candidates: I) -> String
where
    I: IntoIterator<Item = &'a str>,
{
    let w_chars: Vec<char> = word.chars().collect();
    let mut best: Option<(f64, &str)> = None;
    let mut sorted: Vec<&str> = candidates.into_iter().collect();
    sorted.sort_unstable();
    sorted.dedup();
    for cand in sorted {
        let c_chars: Vec<char> = cand.chars().collect();
        let denom = w_chars.len() + c_chars.len();
        if denom == 0 {
            continue;
        }
        let matches = lcs_matching_chars(&w_chars, &c_chars);
        let ratio = (2.0 * matches as f64) / (denom as f64);
        if ratio >= 0.6 {
            if best.map_or(true, |(br, _)| ratio > br) {
                best = Some((ratio, cand));
            }
        }
    }
    match best {
        Some((_, b)) => format!("; did you mean {b:?}?"),
        None => String::new(),
    }
}

fn lcs_matching_chars(a: &[char], b: &[char]) -> usize {
    let m = a.len();
    let n = b.len();
    let mut dp = vec![vec![0usize; n + 1]; m + 1];
    for i in 0..m {
        for j in 0..n {
            dp[i + 1][j + 1] = if a[i] == b[j] {
                dp[i][j] + 1
            } else {
                dp[i + 1][j].max(dp[i][j + 1])
            };
        }
    }
    dp[m][n]
}

pub fn cmp_int_domain(op: &str, a: i128, b: i128) -> bool {
    match op {
        "==" => a == b,
        "!=" => a != b,
        "<" => a < b,
        "<=" => a <= b,
        ">" => a > b,
        ">=" => a >= b,
        _ => unreachable!("unknown int cmp {op}"),
    }
}

fn flip_cmp(op: &str) -> &'static str {
    match op {
        "==" => "==",
        "!=" => "!=",
        "<" => ">",
        "<=" => ">=",
        ">" => "<",
        ">=" => "<=",
        _ => unreachable!(),
    }
}

fn comb_u128(n: usize, k: usize) -> Option<usize> {
    if k > n {
        return Some(0);
    }
    let k = k.min(n - k);
    let mut res: u128 = 1;
    for i in 0..k {
        res = res.checked_mul((n - i) as u128)?;
        res /= (i + 1) as u128;
        if res > (COUNT_AT_LEAST_MAX_TERMS as u128) + 1 {
            return None;
        }
    }
    usize::try_from(res).ok()
}

fn at_least_bool(bs: &[BoolExpr], m: i64, ln: Option<usize>, file: Option<&str>) -> Result<BoolExpr, DeclError> {
    if m <= 0 {
        return Ok(BoolExpr::Const(true));
    }
    let mu = m as usize;
    if mu > bs.len() {
        return Ok(BoolExpr::Const(false));
    }
    if mu == 1 {
        return Ok(if bs.len() == 1 {
            bs[0].clone()
        } else {
            BoolExpr::Or(bs.to_vec())
        });
    }
    if mu == bs.len() {
        return Ok(if bs.len() == 1 {
            bs[0].clone()
        } else {
            BoolExpr::And(bs.to_vec())
        });
    }
    let ok = comb_u128(bs.len(), mu).map_or(false, |c| c <= COUNT_AT_LEAST_MAX_TERMS);
    if !ok {
        return Err(spec_err(
            &format!("`count(...)` threshold {mu} of {} exceeds combinatorial expansion limit", bs.len()),
            ln,
            file,
        ));
    }
    let mut terms = Vec::new();
    let mut chosen = Vec::with_capacity(mu);
    fn gen(
        start: usize,
        mu: usize,
        bs: &[BoolExpr],
        chosen: &mut Vec<BoolExpr>,
        terms: &mut Vec<BoolExpr>,
    ) {
        if chosen.len() == mu {
            terms.push(BoolExpr::And(chosen.clone()));
            return;
        }
        let rem = mu - chosen.len();
        for i in start..=(bs.len() - rem) {
            chosen.push(bs[i].clone());
            gen(i + 1, mu, bs, chosen, terms);
            chosen.pop();
        }
    }
    gen(0, mu, bs, &mut chosen, &mut terms);
    Ok(if terms.len() == 1 {
        terms.into_iter().next().unwrap()
    } else {
        BoolExpr::Or(terms)
    })
}

pub fn desugar_count(
    conds: &[BoolExpr],
    op: &str,
    target: i64,
    ln: Option<usize>,
    file: Option<&str>,
) -> Result<BoolExpr, DeclError> {
    let true_cnt = conds
        .iter()
        .filter(|c| matches!(c, BoolExpr::Const(true)))
        .count() as i64;
    let rem: Vec<BoolExpr> = conds
        .iter()
        .filter(|c| !matches!(c, BoolExpr::Const(_)))
        .cloned()
        .collect();
    let k = target - true_cnt;
    let n = rem.len() as i64;
    if n == 0 {
        return Ok(BoolExpr::Const(cmp_int_domain(op, 0, k as i128)));
    }
    match op {
        ">=" => at_least_bool(&rem, k, ln, file),
        ">" => at_least_bool(&rem, k + 1, ln, file),
        "<=" => {
            if k < 0 {
                Ok(BoolExpr::Const(false))
            } else if k >= n {
                Ok(BoolExpr::Const(true))
            } else if k == 0 {
                let nots: Vec<BoolExpr> = rem.into_iter().map(|b| BoolExpr::Not(Box::new(b))).collect();
                Ok(if nots.len() == 1 {
                    nots.into_iter().next().unwrap()
                } else {
                    BoolExpr::And(nots)
                })
            } else {
                Ok(BoolExpr::Not(Box::new(at_least_bool(&rem, k + 1, ln, file)?)))
            }
        }
        "<" => desugar_count(&rem, "<=", k - 1, ln, file),
        "==" => {
            if k < 0 || k > n {
                Ok(BoolExpr::Const(false))
            } else if k == 0 {
                let nots: Vec<BoolExpr> = rem.into_iter().map(|b| BoolExpr::Not(Box::new(b))).collect();
                Ok(if nots.len() == 1 {
                    nots.into_iter().next().unwrap()
                } else {
                    BoolExpr::And(nots)
                })
            } else if k == n {
                Ok(if rem.len() == 1 {
                    rem.into_iter().next().unwrap()
                } else {
                    BoolExpr::And(rem)
                })
            } else {
                Ok(BoolExpr::And(vec![
                    at_least_bool(&rem, k, ln, file)?,
                    BoolExpr::Not(Box::new(at_least_bool(&rem, k + 1, ln, file)?)),
                ]))
            }
        }
        "!=" => {
            if k < 0 || k > n {
                Ok(BoolExpr::Const(true))
            } else {
                Ok(BoolExpr::Not(Box::new(desugar_count(&rem, "==", k, ln, file)?)))
            }
        }
        _ => unreachable!("unknown op {op}"),
    }
}

pub fn substitute_placeholders(tmpl: &str, subs: &HashMap<String, String>) -> String {
    let mut out = String::with_capacity(tmpl.len() + 32);
    let mut i = 0usize;
    let bytes = tmpl.as_bytes();
    while i < bytes.len() {
        if bytes[i] == b'{' {
            if let Some(rel) = tmpl[i + 1..].find('}') {
                let key = &tmpl[i + 1..i + 1 + rel];
                if let Some(rep) = subs.get(key) {
                    out.push_str(rep);
                    i = i + 1 + rel + 1;
                    continue;
                }
            }
        }
        let c = tmpl[i..].chars().next().unwrap();
        out.push(c);
        i += c.len_utf8();
    }
    out
}

pub fn rename_caller_bound_vars_in_arg(
    arg_str: &str,
    rename_map: &HashMap<String, String>,
    non_bv_lhs: &HashSet<String>,
    ln: Option<usize>,
    file: Option<&str>,
) -> Result<String, DeclError> {
    if rename_map.is_empty() {
        return Ok(arg_str.to_string());
    }
    let toks = tokenize_expr(arg_str, ln, file)?;
    let mut replacements: HashMap<usize, String> = HashMap::new();
    let rm_keys: HashSet<String> = rename_map.keys().cloned().collect();

    fn walk(
        toks: &[Tok],
        lo: usize,
        hi: usize,
        shadowed: &HashSet<String>,
        rename_map: &HashMap<String, String>,
        rm_keys: &HashSet<String>,
        non_bv_lhs: &HashSet<String>,
        replacements: &mut HashMap<usize, String>,
    ) {
        let mut k = lo;
        while k < hi {
            let t = &toks[k];
            if t.kind == TokKind::Ident
                && matches!(t.text.as_str(), "forall" | "exists" | "count")
                && (k == 0 || toks[k - 1].kind != TokKind::Dot)
                && k + 5 < hi
                && toks[k + 1].kind == TokKind::LParen
                && toks[k + 2].kind == TokKind::Ident
                && toks[k + 3].kind == TokKind::Ident
                && toks[k + 3].text == "in"
                && toks[k + 5].kind == TokKind::Colon
            {
                let mut depth = 1usize;
                let mut close_idx = k + 2;
                while close_idx < hi && depth > 0 {
                    if toks[close_idx].kind == TokKind::LParen {
                        depth += 1;
                    } else if toks[close_idx].kind == TokKind::RParen {
                        depth -= 1;
                        if depth == 0 {
                            break;
                        }
                    }
                    close_idx += 1;
                }
                let mut next_shad = shadowed.clone();
                next_shad.insert(toks[k + 2].text.clone());
                walk(
                    toks,
                    k + 6,
                    close_idx,
                    &next_shad,
                    rename_map,
                    rm_keys,
                    non_bv_lhs,
                    replacements,
                );
                k = close_idx + 1;
                continue;
            }
            if t.kind == TokKind::Ident && !shadowed.contains(&t.text) {
                if let Some(new_name) = rename_map.get(&t.text) {
                    if is_bound_var_ref_token(toks, k, rm_keys, Some(non_bv_lhs)) {
                        replacements.insert(k, new_name.clone());
                    }
                }
            }
            k += 1;
        }
    }

    walk(
        &toks,
        0,
        toks.len(),
        &HashSet::new(),
        rename_map,
        &rm_keys,
        non_bv_lhs,
        &mut replacements,
    );
    if replacements.is_empty() {
        return Ok(arg_str.to_string());
    }
    let mut keys: Vec<usize> = replacements.keys().copied().collect();
    keys.sort_unstable();
    let mut out = String::with_capacity(arg_str.len() + 16);
    let mut last_end = 0usize;
    for idx in keys {
        let tok = &toks[idx];
        out.push_str(&arg_str[last_end..tok.start]);
        out.push_str(&replacements[&idx]);
        last_end = tok.end;
    }
    out.push_str(&arg_str[last_end..]);
    Ok(out)
}

fn parse_pool_index_expr(s: &str) -> Option<(&str, i64, Option<&str>)> {
    // Matches `pname[ [-]digits ].fname` or `pname[ [-]digits ]`
    let lb = s.find('[')?;
    let rb = s.find(']')?;
    if rb < lb {
        return None;
    }
    let pname = &s[..lb];
    if !is_ident(pname) {
        return None;
    }
    let inner = s[lb + 1..rb].trim();
    let idx: i64 = inner.parse().ok()?;
    let tail = &s[rb + 1..];
    if tail.is_empty() {
        Some((pname, idx, None))
    } else if let Some(fname) = tail.strip_prefix('.') {
        if is_ident(fname) {
            Some((pname, idx, Some(fname)))
        } else {
            None
        }
    } else {
        None
    }
}

pub fn resolve_target_ref_name(
    tok: &str,
    what: &str,
    pools: &HashMap<String, PoolDef>,
    bound_vars: &HashMap<String, (String, usize)>,
    ln: Option<usize>,
    file: Option<&str>,
) -> Result<String, DeclError> {
    if !tok.contains('.') && !tok.contains('[') {
        if !is_ident(tok) {
            return Err(spec_err(&format!("invalid identifier {tok:?} in `{what}`"), ln, file));
        }
        if tok.contains("__") {
            return Err(spec_err(
                &format!("`{what}` target {tok:?} must not contain '__'"),
                ln,
                file,
            ));
        }
        return Ok(tok.to_string());
    }
    if let Some((pname, idx_val, Some(fname))) = parse_pool_index_expr(tok) {
        let Some(pool) = pools.get(pname) else {
            let msg = format!(
                "`{what}`: unknown pool {pname:?}{}",
                did_you_mean(pname, pools.keys().map(String::as_str))
            );
            return Err(spec_err(&msg, ln, file));
        };
        if idx_val < 0 || (idx_val as usize) >= pool.size {
            return Err(spec_err(
                &format!("`{what}`: pool {pname:?} index {idx_val} out of bounds 0..{}", pool.size - 1),
                ln,
                file,
            ));
        }
        if pool.field(fname).is_none() {
            let msg = format!(
                "`{what}`: unknown field {fname:?} on pool {pname:?}{}",
                did_you_mean(fname, pool.fields.iter().map(|f| f.name.as_str()))
            );
            return Err(spec_err(&msg, ln, file));
        }
        return Ok(format!("{pname}__{idx_val}__{fname}"));
    }
    if let Some((vname, fname)) = tok.split_once('.') {
        if !tok.contains('[') && is_ident(vname) && is_ident(fname) {
            let Some((pname, slot_idx)) = bound_vars.get(vname) else {
                return Err(spec_err(
                    &format!("`{what}`: unknown bound variable {vname:?}"),
                    ln,
                    file,
                ));
            };
            let pool = &pools[pname];
            if pool.field(fname).is_none() {
                let msg = format!(
                    "`{what}`: unknown field {fname:?} on pool {pname:?}{}",
                    did_you_mean(fname, pool.fields.iter().map(|f| f.name.as_str()))
                );
                return Err(spec_err(&msg, ln, file));
            }
            return Ok(format!("{pname}__{slot_idx}__{fname}"));
        }
    }
    Err(spec_err(
        &format!("invalid variable reference {tok:?} in `{what}`"),
        ln,
        file,
    ))
}

pub fn strip_optional_when(body: &str) -> (String, String) {
    let n = body.len();
    let mut depth = 0usize;
    let mut m: Option<usize> = None;
    for (idx, ch) in body.char_indices() {
        if ch == '(' {
            depth += 1;
        } else if ch == ')' && depth > 0 {
            depth -= 1;
        } else if depth == 0 && body[idx..].starts_with("when") {
            let prev_ok = idx > 0 && body[..idx].chars().next_back().is_some_and(char::is_whitespace);
            let next_ok = idx + 4 < n && body[idx + 4..].chars().next().is_some_and(char::is_whitespace);
            if prev_ok && next_ok {
                m = Some(idx);
                break;
            }
        }
    }
    match m {
        None => (body.trim().to_string(), "true".to_string()),
        Some(idx) => (body[..idx].trim().to_string(), body[idx + 4..].trim().to_string()),
    }
}

pub fn split_top_level_arrow(text: &str) -> Option<(String, String)> {
    let bytes = text.as_bytes();
    let n = bytes.len();
    let mut depth = 0usize;
    let mut hits = Vec::new();
    let mut i = 0usize;
    while i < n {
        if bytes[i] == b'(' {
            depth += 1;
            i += 1;
        } else if bytes[i] == b')' && depth > 0 {
            depth -= 1;
            i += 1;
        } else if depth == 0 && text[i..].starts_with("<->") {
            i += 3;
        } else if depth == 0 && text[i..].starts_with("->") {
            hits.push(i);
            i += 2;
        } else {
            let c = text[i..].chars().next().unwrap();
            i += c.len_utf8();
        }
    }
    if hits.len() != 1 {
        return None;
    }
    let idx = hits[0];
    Some((text[..idx].trim().to_string(), text[idx + 2..].trim().to_string()))
}

pub struct ParseExprEnv<'a> {
    pub decls: &'a [VarDecl],
    pub decl_idx_by_domain: &'a HashMap<String, usize>,
    pub states: &'a HashSet<String>,
    pub roles: &'a HashSet<String>,
    pub users: &'a HashSet<String>,
    pub records: &'a HashSet<String>,
    pub pools: &'a HashMap<String, PoolDef>,
    pub queues: &'a HashMap<String, QueueDef>,
    pub bags: &'a HashMap<String, BagDef>,
    pub expr_macros: &'a HashMap<String, ExprMacro>,
    pub pools_enabled: bool,
    pub queues_enabled: bool,
    pub bags_enabled: bool,
    pub expr_macro_overrides: &'a HashMap<String, bool>,
}

pub struct ExprResult {
    pub expr: BoolExpr,
    pub modified_xry: HashSet<String>,
    pub next_containers: HashSet<String>,
    pub used_expr_macros: Vec<String>,
}

pub fn validate_macro_args(
    mname: &str,
    params: &[PropertyParam],
    distinct_params: &[(String, String)],
    raw_args: &[String],
    env: &ParseExprEnv<'_>,
    bound_vars: &HashMap<String, (String, usize)>,
    allow_slot_refs: bool,
    parse_expr_fn: &mut dyn FnMut(&str, &str) -> Result<(), ExprErr>,
    ln: Option<usize>,
    file: Option<&str>,
) -> Result<HashMap<String, String>, ExprErr> {
    if raw_args.len() != params.len() {
        if params.is_empty() {
            return Err(ExprErr::spec(format!("`{mname}` takes 0 arguments"), ln, file));
        }
        let expected: Vec<String> = params.iter().map(|p| format!("<{}>", p.name)).collect();
        return Err(ExprErr::spec(
            format!("`{mname}` expects arguments `{}`", expected.join(", ")),
            ln,
            file,
        ));
    }

    let get_decl = |dn: &str| env.decl_idx_by_domain.get(dn).map(|&i| &env.decls[i]);

    let resolve_typed = |arg: &str, expected_kinds: &[VarKind], label: &str| -> Result<String, ExprErr> {
        if allow_slot_refs && (arg.contains('.') || arg.contains('[')) {
            let dn = resolve_target_ref_name(arg, mname, env.pools, bound_vars, ln, file)?;
            let Some(d) = get_decl(&dn) else {
                return Err(ExprErr::spec(format!("`{mname}`: unknown {label} {arg:?}"), ln, file));
            };
            if !expected_kinds.contains(&d.kind) {
                return Err(ExprErr::spec(format!("`{mname}`: unknown {label} {arg:?}"), ln, file));
            }
            return Ok(arg.to_string());
        }
        if arg.contains("__") {
            return Err(ExprErr::spec(
                format!("`{mname}` {label} {arg:?} must not contain '__'"),
                ln,
                file,
            ));
        }
        match get_decl(arg) {
            Some(d) if expected_kinds.contains(&d.kind) && !d.is_internal => Ok(arg.to_string()),
            _ => {
                let cands = env
                    .decls
                    .iter()
                    .filter(|v| expected_kinds.contains(&v.kind) && !v.is_internal)
                    .map(|v| v.domain_name.as_str());
                Err(ExprErr::spec(
                    format!("`{mname}`: unknown {label} {arg:?}{}", did_you_mean(arg, cands)),
                    ln,
                    file,
                ))
            }
        }
    };

    let mut subs = HashMap::new();
    for (p, arg) in params.iter().zip(raw_args.iter()) {
        match p.kind.as_str() {
            "state" => {
                if !env.states.contains(arg) {
                    return Err(ExprErr::spec(
                        format!(
                            "`{mname}`: unknown state {arg:?}{}",
                            did_you_mean(arg, env.states.iter().map(String::as_str))
                        ),
                        ln,
                        file,
                    ));
                }
                subs.insert(p.name.clone(), arg.clone());
            }
            "flag" => {
                subs.insert(p.name.clone(), resolve_typed(arg, &[VarKind::Flag, VarKind::Var], "flag/bool")?);
            }
            "int" => {
                subs.insert(p.name.clone(), resolve_typed(arg, &[VarKind::Counter, VarKind::Int], "int/counter")?);
            }
            "enum" => {
                subs.insert(p.name.clone(), resolve_typed(arg, &[VarKind::Enum], "enum")?);
            }
            "record" => {
                if !env.records.contains(arg) {
                    return Err(ExprErr::spec(
                        format!(
                            "`{mname}`: unknown record slot {arg:?}{}",
                            did_you_mean(arg, env.records.iter().map(String::as_str))
                        ),
                        ln,
                        file,
                    ));
                }
                subs.insert(p.name.clone(), arg.clone());
            }
            "role" => {
                if !env.roles.contains(arg) {
                    return Err(ExprErr::spec(
                        format!(
                            "`{mname}`: unknown role {arg:?}{}",
                            did_you_mean(arg, env.roles.iter().map(String::as_str))
                        ),
                        ln,
                        file,
                    ));
                }
                subs.insert(p.name.clone(), arg.clone());
            }
            "user" => {
                if !env.users.contains(arg) {
                    return Err(ExprErr::spec(
                        format!(
                            "`{mname}`: unknown user {arg:?}{}",
                            did_you_mean(arg, env.users.iter().map(String::as_str))
                        ),
                        ln,
                        file,
                    ));
                }
                subs.insert(p.name.clone(), arg.clone());
            }
            "pool" => {
                if env.pools.contains_key(arg) || (allow_slot_refs && bound_vars.contains_key(arg)) {
                    subs.insert(p.name.clone(), arg.clone());
                } else if allow_slot_refs {
                    if let Some((pname, idx_val, None)) = parse_pool_index_expr(arg) {
                        let Some(pool) = env.pools.get(pname) else {
                            return Err(ExprErr::spec(
                                format!(
                                    "`{mname}`: unknown pool {pname:?}{}",
                                    did_you_mean(pname, env.pools.keys().map(String::as_str))
                                ),
                                ln,
                                file,
                            ));
                        };
                        if idx_val < 0 || (idx_val as usize) >= pool.size {
                            return Err(ExprErr::spec(
                                format!("`{mname}`: pool {pname:?} index {idx_val} out of bounds 0..{}", pool.size - 1),
                                ln,
                                file,
                            ));
                        }
                        subs.insert(p.name.clone(), arg.clone());
                    } else {
                        let cands = env.pools.keys().chain(bound_vars.keys()).map(String::as_str);
                        return Err(ExprErr::spec(
                            format!("`{mname}`: unknown pool {arg:?}{}", did_you_mean(arg, cands)),
                            ln,
                            file,
                        ));
                    }
                } else {
                    return Err(ExprErr::spec(
                        format!(
                            "`{mname}`: unknown pool {arg:?}{}",
                            did_you_mean(arg, env.pools.keys().map(String::as_str))
                        ),
                        ln,
                        file,
                    ));
                }
            }
            "queue" => {
                if !env.queues.contains_key(arg) {
                    return Err(ExprErr::spec(
                        format!(
                            "`{mname}`: unknown queue {arg:?}{}",
                            did_you_mean(arg, env.queues.keys().map(String::as_str))
                        ),
                        ln,
                        file,
                    ));
                }
                subs.insert(p.name.clone(), arg.clone());
            }
            "bag" => {
                if !env.bags.contains_key(arg) {
                    return Err(ExprErr::spec(
                        format!(
                            "`{mname}`: unknown bag {arg:?}{}",
                            did_you_mean(arg, env.bags.keys().map(String::as_str))
                        ),
                        ln,
                        file,
                    ));
                }
                subs.insert(p.name.clone(), arg.clone());
            }
            "state_or_flag" => {
                if let Some(st_name) = arg.strip_prefix("state:") {
                    if !env.states.contains(st_name) {
                        return Err(ExprErr::spec(
                            format!(
                                "`{mname}`: unknown state {st_name:?}{}",
                                did_you_mean(st_name, env.states.iter().map(String::as_str))
                            ),
                            ln,
                            file,
                        ));
                    }
                    subs.insert(p.name.clone(), format!("(state == {st_name})"));
                } else if let Some(fl_name) = arg.strip_prefix("flag:") {
                    subs.insert(p.name.clone(), resolve_typed(fl_name, &[VarKind::Flag, VarKind::Var], "flag")?);
                } else if allow_slot_refs && (arg.contains('.') || arg.contains('[')) {
                    subs.insert(p.name.clone(), resolve_typed(arg, &[VarKind::Flag, VarKind::Var], "flag")?);
                } else {
                    if arg.contains("__") {
                        return Err(ExprErr::spec(
                            format!("`{mname}` state or flag {arg:?} must not contain '__'"),
                            ln,
                            file,
                        ));
                    }
                    let in_s = env.states.contains(arg);
                    let in_f = get_decl(arg)
                        .map_or(false, |d| matches!(d.kind, VarKind::Flag | VarKind::Var) && !d.is_internal);
                    if in_s && in_f {
                        return Err(ExprErr::spec(
                            format!("`{mname}`: {arg:?} is both a state and a flag; use `state:{arg}` or `flag:{arg}`"),
                            ln,
                            file,
                        ));
                    }
                    if in_s {
                        subs.insert(p.name.clone(), format!("(state == {arg})"));
                    } else if in_f {
                        subs.insert(p.name.clone(), arg.clone());
                    } else {
                        let cands = env.states.iter().map(String::as_str).chain(
                            env.decls
                                .iter()
                                .filter(|v| matches!(v.kind, VarKind::Flag | VarKind::Var) && !v.is_internal)
                                .map(|v| v.domain_name.as_str()),
                        );
                        return Err(ExprErr::spec(
                            format!("`{mname}`: unknown state or flag {arg:?}{}", did_you_mean(arg, cands)),
                            ln,
                            file,
                        ));
                    }
                }
            }
            "expr" => {
                parse_expr_fn(arg, mname)?;
                subs.insert(p.name.clone(), format!("({arg})"));
            }
            other => return Err(ExprErr::spec(format!("unknown macro param type {other:?}"), ln, file)),
        }
    }

    let canon_tokens = |val: &str| -> Result<Vec<(TokKind, String)>, ExprErr> {
        let mut toks = tokenize_expr(val, ln, file)?;
        while toks.len() >= 2 && toks[0].kind == TokKind::LParen && toks.last().unwrap().kind == TokKind::RParen {
            let mut depth = 0usize;
            let mut wraps = true;
            for (ti, tk) in toks.iter().enumerate() {
                if tk.kind == TokKind::LParen {
                    depth += 1;
                } else if tk.kind == TokKind::RParen {
                    depth -= 1;
                    if depth == 0 && ti + 1 < toks.len() {
                        wraps = false;
                        break;
                    }
                }
            }
            if wraps && depth == 0 {
                toks = toks[1..toks.len() - 1].to_vec();
            } else {
                break;
            }
        }
        Ok(toks
            .into_iter()
            .map(|tk| {
                let txt = if tk.kind == TokKind::Int {
                    tk.text.parse::<i64>().map_or(tk.text, |n| n.to_string())
                } else {
                    tk.text
                };
                (tk.kind, txt)
            })
            .collect())
    };

    let raw_map: HashMap<&str, &str> = params
        .iter()
        .zip(raw_args.iter())
        .map(|(p, a)| (p.name.as_str(), a.as_str()))
        .collect();
    for (p1, p2) in distinct_params {
        if canon_tokens(&subs[p1])? == canon_tokens(&subs[p2])? {
            return Err(ExprErr::spec(
                format!(
                    "`{mname}` requires distinct `{p1}` and `{p2}` (got {:?} and {:?})",
                    raw_map[p1.as_str()],
                    raw_map[p2.as_str()]
                ),
                ln,
                file,
            ));
        }
    }
    Ok(subs)
}

#[allow(clippy::too_many_arguments)]
pub fn parse_expr(
    raw: &str,
    ln: Option<usize>,
    file: Option<&str>,
    where_ctx: &str,
    env: &ParseExprEnv<'_>,
    allow_next: bool,
    allow_actor: bool,
    bound_vars: &HashMap<String, (String, usize)>,
    fresh_bv_counter: &mut usize,
    all_existing_syms: &HashSet<String>,
) -> Result<ExprResult, ExprErr> {
    parse_expr_inner(
        raw,
        ln,
        file,
        where_ctx,
        env,
        allow_next,
        allow_actor,
        bound_vars,
        &[],
        fresh_bv_counter,
        all_existing_syms,
        0,
    )
}

/// Issue #126 (`_ExprParser.__init__`): the `.xry` nesting limit on the tokens, before any
/// recursion; `depth_base` is the depth of the expression calling a macro whose body these are.
fn check_nesting(toks: &[Tok], depth_base: usize, ln: Option<usize>, file: Option<&str>) -> Result<usize, ExprErr> {
    let nesting = depth_base + crate::depth::expr_nesting_depth(toks.iter().map(|t| t.text.as_str()));
    if nesting > crate::depth::EXPR_NESTING_LIMIT {
        // `bc.XryLimitError` in `_ExprParser.__init__`: a spec error ("SPEC ERROR", exit 2, as
        // `XryLimitError` is an `XrySpecError`) that paren backtracking does not swallow.
        return Err(ExprErr {
            decl: spec_err(&crate::depth::nesting_message(nesting), ln, file),
            fatal_backtrack: true,
        });
    }
    Ok(nesting)
}

#[allow(clippy::too_many_arguments)]
fn parse_expr_inner(
    raw: &str,
    ln: Option<usize>,
    file: Option<&str>,
    where_ctx: &str,
    env: &ParseExprEnv<'_>,
    allow_next: bool,
    allow_actor: bool,
    bound_vars: &HashMap<String, (String, usize)>,
    macro_stack: &[String],
    fresh_bv_counter: &mut usize,
    all_existing_syms: &HashSet<String>,
    depth_base: usize,
) -> Result<ExprResult, ExprErr> {
    let toks = tokenize_expr(raw, ln, file)?;
    let nesting = check_nesting(&toks, depth_base, ln, file)?;
    let mut existing = all_existing_syms.clone();
    for t in &toks {
        if t.kind == TokKind::Ident {
            existing.insert(t.text.clone());
        }
    }
    let mut p = ParserState {
        raw,
        toks,
        pos: 0,
        depth: 0,
        nesting,
        ln,
        file,
        where_ctx,
        env,
        allow_next,
        allow_actor,
        bound_vars: bound_vars.clone(),
        macro_stack: macro_stack.to_vec(),
        modified_xry: HashSet::new(),
        next_containers: HashSet::new(),
        used_expr_macros: Vec::new(),
        fresh_bv_counter,
        existing_idents: existing,
    };
    let expr = p.parse_full()?;
    Ok(ExprResult {
        expr,
        modified_xry: p.modified_xry,
        next_containers: p.next_containers,
        used_expr_macros: p.used_expr_macros,
    })
}

/// An integer state expression in a command-line obligation (no next state or actor).
pub fn parse_state_integer(raw: &str, env: &ParseExprEnv<'_>) -> Result<IntExpr, ExprErr> {
    let toks = tokenize_expr(raw, None, None)?;
    let nesting = check_nesting(&toks, 0, None, None)?;
    let mut p = ParserState {
        raw,
        toks,
        pos: 0,
        depth: 0,
        nesting,
        ln: None,
        file: None,
        where_ctx: "state expression",
        env,
        allow_next: false,
        allow_actor: false,
        bound_vars: HashMap::new(),
        macro_stack: Vec::new(),
        modified_xry: HashSet::new(),
        next_containers: HashSet::new(),
        used_expr_macros: Vec::new(),
        fresh_bv_counter: &mut 0,
        existing_idents: HashSet::new(),
    };
    let value = p.parse_int_expr()?;
    if p.pos != p.toks.len() {
        return Err(p.err(format!("unexpected trailing token in integer expression {raw:?}")));
    }
    Ok(value)
}

enum TargetRef {
    Decl(usize),
    QueueEmpty(String),
    QueueFull(String),
    QueueHead(String),
    QueueContains(String, String),
    BagEmpty(String),
    BagFull(String),
    BagHas(String, String),
}

const MAX_EXPR_DEPTH: usize = 256;

struct ParserState<'a, 'b> {
    raw: &'a str,
    toks: Vec<Tok>,
    pos: usize,
    depth: usize,
    /// Nesting depth of these tokens plus that of the expressions calling this macro body.
    nesting: usize,
    ln: Option<usize>,
    file: Option<&'a str>,
    where_ctx: &'a str,
    env: &'a ParseExprEnv<'a>,
    allow_next: bool,
    allow_actor: bool,
    bound_vars: HashMap<String, (String, usize)>,
    macro_stack: Vec<String>,
    modified_xry: HashSet<String>,
    next_containers: HashSet<String>,
    used_expr_macros: Vec<String>,
    fresh_bv_counter: &'b mut usize,
    existing_idents: HashSet<String>,
}

impl<'a, 'b> ParserState<'a, 'b> {
    fn peek(&self, offset: usize) -> Option<&Tok> {
        self.toks.get(self.pos + offset)
    }

    fn pop(&mut self) -> Option<Tok> {
        if self.pos < self.toks.len() {
            let t = self.toks[self.pos].clone();
            self.pos += 1;
            Some(t)
        } else {
            None
        }
    }

    fn err(&self, msg: impl Into<String>) -> ExprErr {
        ExprErr::spec(msg, self.ln, self.file)
    }

    fn alloc_fresh_bv(&mut self, prefix: &str) -> String {
        loop {
            let cand = format!("{prefix}{}", *self.fresh_bv_counter);
            *self.fresh_bv_counter += 1;
            if !self.existing_idents.contains(&cand) && !self.bound_vars.contains_key(&cand) {
                self.existing_idents.insert(cand.clone());
                return cand;
            }
        }
    }

    fn format_loc_prefix(&self) -> String {
        match (self.file, self.ln) {
            (Some(f), Some(l)) => format!("{f}:{l}: "),
            (None, Some(l)) => format!("line {l}: "),
            (Some(f), None) => format!("{f}: "),
            (None, None) => String::new(),
        }
    }

    fn parse_full(&mut self) -> Result<BoolExpr, ExprErr> {
        let e = self.parse_iff()?;
        if let Some(t) = self.peek(0) {
            return Err(self.err(format!("unexpected token {:?} in {}", t.text, self.where_ctx)));
        }
        Ok(e)
    }

    fn parse_iff(&mut self) -> Result<BoolExpr, ExprErr> {
        if self.depth >= MAX_EXPR_DEPTH {
            return Err(self.err(format!("expression nesting exceeds maximum depth ({MAX_EXPR_DEPTH})")));
        }
        self.depth += 1;
        let res = (|| {
            let mut lhs = self.parse_imp()?;
            while self
                .peek(0)
                .map_or(false, |t| t.kind == TokKind::Op && t.text == "<->")
            {
                self.pop();
                let rhs = self.parse_imp()?;
                lhs = BoolExpr::Iff(Box::new(lhs), Box::new(rhs));
            }
            Ok(lhs)
        })();
        self.depth -= 1;
        res
    }

    fn parse_imp(&mut self) -> Result<BoolExpr, ExprErr> {
        let lhs = self.parse_or()?;
        if self
            .peek(0)
            .map_or(false, |t| t.kind == TokKind::Op && t.text == "->")
        {
            self.pop();
            let rhs = self.parse_imp()?;
            return Ok(BoolExpr::Imp(Box::new(lhs), Box::new(rhs)));
        }
        Ok(lhs)
    }

    fn parse_or(&mut self) -> Result<BoolExpr, ExprErr> {
        let mut items = vec![self.parse_and()?];
        while self
            .peek(0)
            .map_or(false, |t| t.kind == TokKind::Ident && t.text == "or")
        {
            self.pop();
            items.push(self.parse_and()?);
        }
        Ok(if items.len() == 1 {
            items.into_iter().next().unwrap()
        } else {
            BoolExpr::Or(items)
        })
    }

    fn parse_and(&mut self) -> Result<BoolExpr, ExprErr> {
        let mut items = vec![self.parse_not()?];
        while self
            .peek(0)
            .map_or(false, |t| t.kind == TokKind::Ident && t.text == "and")
        {
            self.pop();
            items.push(self.parse_not()?);
        }
        Ok(if items.len() == 1 {
            items.into_iter().next().unwrap()
        } else {
            BoolExpr::And(items)
        })
    }

    fn parse_not(&mut self) -> Result<BoolExpr, ExprErr> {
        if self.peek(0).map_or(false, |t| {
            (t.kind == TokKind::Ident && t.text == "not") || (t.kind == TokKind::Op && t.text == "!")
        }) {
            if self.depth >= MAX_EXPR_DEPTH {
                return Err(self.err(format!("expression nesting exceeds maximum depth ({MAX_EXPR_DEPTH})")));
            }
            self.depth += 1;
            self.pop();
            let res = self.parse_not().map(|sub| BoolExpr::Not(Box::new(sub)));
            self.depth -= 1;
            return res;
        }
        self.parse_atom()
    }

    fn parse_next_prefix(&mut self) -> Result<(bool, bool), ExprErr> {
        let is_next_ident = self
            .peek(0)
            .map_or(false, |t| t.kind == TokKind::Ident && t.text == "next");
        if is_next_ident {
            if let Some(nxt) = self.peek(1) {
                if nxt.kind == TokKind::Dot || nxt.kind == TokKind::LParen {
                    if !self.allow_next {
                        let ks = if nxt.kind == TokKind::Dot { "`next.`" } else { "`next(...)`" };
                        return Err(self.err(format!("{ks} is not allowed in {}", self.where_ctx)));
                    }
                    let hp = nxt.kind == TokKind::LParen;
                    self.pop();
                    self.pop();
                    return Ok((true, hp));
                }
            }
        }
        Ok((false, false))
    }

    fn parse_target_ref(&mut self, is_next: bool, had_parens: bool) -> Result<TargetRef, ExprErr> {
        let Some(bt) = self.peek(0).cloned() else {
            return Err(self.err("expected variable name, got '<eof>'"));
        };
        if bt.kind != TokKind::Ident {
            return Err(self.err(format!("expected variable name, got {:?}", bt.text)));
        }
        let base = bt.text.clone();
        if base == "next"
            && self
                .peek(1)
                .map_or(false, |n| n.kind == TokKind::Dot || n.kind == TokKind::LParen)
        {
            return Err(self.err("nested `next` is not allowed"));
        }
        self.pop();
        if base.contains("__") {
            return Err(self.err(format!(
                "identifier {base:?} must not contain '__' (internal lowered names cannot be referenced directly)"
            )));
        }

        let res = if let Some((pname, slot_idx)) = self.bound_vars.get(&base).cloned() {
            if self.peek(0).map_or(true, |t| t.kind != TokKind::Dot) {
                return Err(self.err(format!("bound pool variable {base:?} requires `.<field>`")));
            }
            self.pop();
            let Some(ft) = self.peek(0).cloned() else {
                return Err(self.err(format!("expected field name after `{base}.`")));
            };
            if ft.kind != TokKind::Ident {
                return Err(self.err(format!("expected field name after `{base}.`")));
            }
            self.pop();
            let pool = &self.env.pools[&pname];
            if pool.field(&ft.text).is_none() {
                return Err(self.err(format!(
                    "unknown field {:?} on pool {pname:?}{}",
                    ft.text,
                    did_you_mean(&ft.text, pool.fields.iter().map(|f| f.name.as_str()))
                )));
            }
            let dn = format!("{pname}__{slot_idx}__{}", ft.text);
            TargetRef::Decl(self.env.decl_idx_by_domain[&dn])
        } else if let Some(pool) = self.env.pools.get(&base) {
            if self.peek(0).map_or(true, |t| t.kind != TokKind::LBrack) {
                return Err(self.err(format!("pool {base:?} requires `[<index>].<field>`")));
            }
            self.pop();
            let mut neg = false;
            if self
                .peek(0)
                .map_or(false, |t| t.kind == TokKind::Op && t.text == "-")
            {
                neg = true;
                self.pop();
            }
            let Some(it) = self.peek(0).cloned() else {
                return Err(self.err(format!("pool {base:?} index must be a constant integer, got '<eof>'")));
            };
            if it.kind != TokKind::Int {
                return Err(self.err(format!(
                    "pool {base:?} index must be a constant integer, got {:?}",
                    it.text
                )));
            }
            self.pop();
            let iv_raw: i64 = it.text.parse().map_err(|_| self.err("integer overflow in pool index"))?;
            let idx_val = if neg { -iv_raw } else { iv_raw };
            if self.peek(0).map_or(true, |t| t.kind != TokKind::RBrack) {
                return Err(self.err(format!("expected ']' after pool index in `{base}[{idx_val}`")));
            }
            self.pop();
            if idx_val < 0 || (idx_val as usize) >= pool.size {
                return Err(self.err(format!(
                    "pool {base:?} index {idx_val} out of bounds 0..{}",
                    pool.size - 1
                )));
            }
            if self.peek(0).map_or(true, |t| t.kind != TokKind::Dot) {
                return Err(self.err(format!("expected `.<field>` after `{base}[{idx_val}]`")));
            }
            self.pop();
            let Some(ft) = self.peek(0).cloned() else {
                return Err(self.err(format!("expected field name after `{base}[{idx_val}].`")));
            };
            if ft.kind != TokKind::Ident {
                return Err(self.err(format!("expected field name after `{base}[{idx_val}].`")));
            }
            self.pop();
            if pool.field(&ft.text).is_none() {
                return Err(self.err(format!(
                    "unknown field {:?} on pool {base:?}{}",
                    ft.text,
                    did_you_mean(&ft.text, pool.fields.iter().map(|f| f.name.as_str()))
                )));
            }
            let dn = format!("{base}__{idx_val}__{}", ft.text);
            TargetRef::Decl(self.env.decl_idx_by_domain[&dn])
        } else if let Some(q) = self.env.queues.get(&base) {
            if is_next {
                self.next_containers.insert(base.clone());
            }
            if self.peek(0).map_or(true, |t| t.kind != TokKind::Dot) {
                return Err(self.err(format!(
                    "queue {base:?} requires `.len`, `.empty`, `.full`, `.head`, or `.contains(...)`"
                )));
            }
            self.pop();
            let Some(at) = self.peek(0).cloned() else {
                return Err(self.err(format!("expected attribute after `{base}.`")));
            };
            if at.kind != TokKind::Ident {
                return Err(self.err(format!("expected attribute after `{base}.`")));
            }
            self.pop();
            match at.text.as_str() {
                "len" => TargetRef::Decl(self.env.decl_idx_by_domain[&format!("{base}__len")]),
                "empty" => TargetRef::QueueEmpty(base),
                "full" => TargetRef::QueueFull(base),
                "head" => TargetRef::QueueHead(base),
                "contains" => {
                    if self.peek(0).map_or(true, |t| t.kind != TokKind::LParen) {
                        return Err(self.err(format!(
                            "`{base}.contains` requires parentheses: `{base}.contains(<item>)`"
                        )));
                    }
                    self.pop();
                    let Some(vt) = self.peek(0).cloned() else {
                        return Err(self.err(format!("expected item inside `{base}.contains(...)`")));
                    };
                    if vt.kind != TokKind::Ident && vt.kind != TokKind::Int {
                        return Err(self.err(format!("expected item inside `{base}.contains(...)`")));
                    }
                    self.pop();
                    if !q.items.contains(&vt.text) {
                        return Err(self.err(format!(
                            "unknown item {:?} for queue {base:?}{}",
                            vt.text,
                            did_you_mean(&vt.text, q.items.iter().map(String::as_str))
                        )));
                    }
                    if self.peek(0).map_or(true, |t| t.kind != TokKind::RParen) {
                        return Err(self.err(format!("expected ')' closing `{base}.contains({})`", vt.text)));
                    }
                    self.pop();
                    TargetRef::QueueContains(base, vt.text)
                }
                other => {
                    return Err(self.err(format!(
                        "unknown queue attribute `{base}.{other}`{}",
                        did_you_mean(other, ["len", "empty", "full", "head", "contains"])
                    )));
                }
            }
        } else if let Some(b) = self.env.bags.get(&base) {
            if is_next {
                self.next_containers.insert(base.clone());
            }
            if self.peek(0).map_or(true, |t| t.kind != TokKind::Dot) {
                return Err(self.err(format!(
                    "bag {base:?} requires `.len`, `.empty`, `.full`, `.has(...)`, or `.count(...)`"
                )));
            }
            self.pop();
            let Some(at) = self.peek(0).cloned() else {
                return Err(self.err(format!("expected attribute after `{base}.`")));
            };
            if at.kind != TokKind::Ident {
                return Err(self.err(format!("expected attribute after `{base}.`")));
            }
            self.pop();
            match at.text.as_str() {
                "len" => TargetRef::Decl(self.env.decl_idx_by_domain[&format!("{base}__len")]),
                "empty" => TargetRef::BagEmpty(base),
                "full" => TargetRef::BagFull(base),
                "has" | "count" => {
                    if self.peek(0).map_or(true, |t| t.kind != TokKind::LParen) {
                        return Err(self.err(format!(
                            "`{base}.{}` requires parentheses: `{base}.{}(<item>)`",
                            at.text, at.text
                        )));
                    }
                    self.pop();
                    let Some(vt) = self.peek(0).cloned() else {
                        return Err(self.err(format!("expected item inside `{base}.{}(...)`", at.text)));
                    };
                    if vt.kind != TokKind::Ident && vt.kind != TokKind::Int {
                        return Err(self.err(format!("expected item inside `{base}.{}(...)`", at.text)));
                    }
                    self.pop();
                    if !b.items.contains(&vt.text) {
                        return Err(self.err(format!(
                            "unknown item {:?} for bag {base:?}{}",
                            vt.text,
                            did_you_mean(&vt.text, b.items.iter().map(String::as_str))
                        )));
                    }
                    if self.peek(0).map_or(true, |t| t.kind != TokKind::RParen) {
                        return Err(self.err(format!(
                            "expected ')' closing `{base}.{}({})`",
                            at.text, vt.text
                        )));
                    }
                    self.pop();
                    if at.text == "count" {
                        TargetRef::Decl(self.env.decl_idx_by_domain[&format!("{base}__cnt_{}", vt.text)])
                    } else {
                        TargetRef::BagHas(base, vt.text)
                    }
                }
                other => {
                    return Err(self.err(format!(
                        "unknown bag attribute `{base}.{other}`{}",
                        did_you_mean(other, ["len", "empty", "full", "has", "count"])
                    )));
                }
            }
        } else {
            if self.peek(0).map_or(false, |t| t.kind == TokKind::Dot) {
                let suffix = match self.peek(1) {
                    Some(nt) if nt.kind == TokKind::Ident => format!(".{}", nt.text),
                    _ => ".".to_string(),
                };
                return Err(self.err(format!("invalid dotted identifier {:?}", format!("{base}{suffix}"))));
            }
            match self.env.decl_idx_by_domain.get(&base) {
                Some(&idx) if !self.env.decls[idx].is_internal => TargetRef::Decl(idx),
                _ => {
                    let mut cands: Vec<&str> = self
                        .env
                        .decls
                        .iter()
                        .filter(|d| !d.is_internal)
                        .map(|d| d.domain_name.as_str())
                        .collect();
                    for k in self.env.pools.keys() { cands.push(k.as_str()); }
                    for k in self.env.queues.keys() { cands.push(k.as_str()); }
                    for k in self.env.bags.keys() { cands.push(k.as_str()); }
                    cands.push("true");
                    cands.push("false");
                    return Err(self.err(format!(
                        "unknown identifier {base:?}{}",
                        did_you_mean(&base, cands)
                    )));
                }
            }
        };

        if had_parens {
            if self.peek(0).map_or(true, |t| t.kind != TokKind::RParen) {
                return Err(self.err("expected ')' after variable inside `next(...)`"));
            }
            self.pop();
        }
        Ok(res)
    }

    fn parse_quantifier_body(&mut self, kind_kw: &str) -> Result<(&'a PoolDef, Vec<BoolExpr>), ExprErr> {
        if !self.env.pools_enabled {
            return Err(self.err(format!("`{kind_kw}(...)` requires `pools` feature to be enabled")));
        }
        self.pop(); // kind_kw
        if self.peek(0).map_or(true, |t| t.kind != TokKind::LParen) {
            return Err(self.err(format!("`{kind_kw}` requires `(<var> in <pool>: <expr>)`")));
        }
        self.pop();
        let Some(vt) = self.peek(0).cloned() else {
            return Err(self.err(format!("`{kind_kw}` expected bound variable name")));
        };
        if vt.kind != TokKind::Ident {
            return Err(self.err(format!("`{kind_kw}` expected bound variable name")));
        }
        self.pop();
        let vname = vt.text;
        if vname.contains("__") {
            return Err(self.err(format!("`{kind_kw}` variable {vname:?} must not contain '__'")));
        }
        if self.bound_vars.contains_key(&vname) {
            return Err(self.err(format!(
                "`{kind_kw}` variable {vname:?} shadows enclosing bound variable {vname:?}"
            )));
        }
        let collides = RESERVED_BASE.contains(&vname.as_str())
            || matches!(
                vname.as_str(),
                "in" | "forall" | "exists" | "count" | "actor" | "none" | "has_role" | "state"
            )
            || self.env.decl_idx_by_domain.contains_key(&vname)
            || self.env.pools.contains_key(&vname)
            || self.env.queues.contains_key(&vname)
            || self.env.bags.contains_key(&vname)
            || self.env.expr_macros.contains_key(&vname)
            || self.env.states.contains(&vname)
            || self.env.roles.contains(&vname)
            || self.env.users.contains(&vname)
            || self.env.records.contains(&vname);
        if collides {
            return Err(self.err(format!(
                "`{kind_kw}` variable {vname:?} collides with a reserved keyword or declared symbol"
            )));
        }
        if self
            .peek(0)
            .map_or(true, |t| t.kind != TokKind::Ident || t.text != "in")
        {
            return Err(self.err(format!("`{kind_kw}` expected `in <pool>` after {vname:?}")));
        }
        self.pop();
        let Some(pt) = self.peek(0).cloned() else {
            return Err(self.err(format!("`{kind_kw}`: unknown pool '<eof>'")));
        };
        if pt.kind != TokKind::Ident || !self.env.pools.contains_key(&pt.text) {
            return Err(self.err(format!(
                "`{kind_kw}`: unknown pool {:?}{}",
                pt.text,
                did_you_mean(&pt.text, self.env.pools.keys().map(String::as_str))
            )));
        }
        self.pop();
        let pool = &self.env.pools[&pt.text];
        if self.peek(0).map_or(true, |t| t.kind != TokKind::Colon) {
            return Err(self.err(format!("`{kind_kw}` expected `:` before body expression")));
        }
        self.pop();

        let body_start = self.pos;
        let mut results = Vec::with_capacity(pool.size);
        let mut body_end = None;
        for idx in 0..pool.size {
            self.pos = body_start;
            self.bound_vars.insert(vname.clone(), (pool.name.clone(), idx));
            let res = self.parse_iff();
            if res.is_err() {
                self.bound_vars.remove(&vname);
                return Err(res.unwrap_err());
            }
            if body_end.is_none() {
                body_end = Some(self.pos);
            }
            results.push(res.unwrap());
        }
        self.bound_vars.remove(&vname);
        self.pos = body_end.unwrap();
        if self.peek(0).map_or(true, |t| t.kind != TokKind::RParen) {
            return Err(self.err(format!("missing ')' closing `{kind_kw}({vname} in {}: ...)`", pool.name)));
        }
        self.pop();
        Ok((pool, results))
    }

    fn parse_int_const(&mut self, ctx: &str) -> Result<i64, ExprErr> {
        let mut neg = false;
        if self
            .peek(0)
            .map_or(false, |t| t.kind == TokKind::Op && t.text == "-")
        {
            neg = true;
            self.pop();
        }
        let Some(nt) = self.peek(0).cloned() else {
            return Err(self.err(format!("expected integer constant {ctx}, got '<eof>'")));
        };
        if nt.kind != TokKind::Int {
            return Err(self.err(format!("expected integer constant {ctx}, got {:?}", nt.text)));
        }
        self.pop();
        let v: i64 = nt.text.parse().map_err(|_| self.err("integer overflow"))?;
        Ok(if neg { -v } else { v })
    }

    fn try_parse_int_const_before_count(&mut self) -> Result<Option<BoolExpr>, ExprErr> {
        if !self.env.pools_enabled {
            return Ok(None);
        }
        let saved = self.pos;
        let mut neg = false;
        if self
            .peek(0)
            .map_or(false, |t| t.kind == TokKind::Op && t.text == "-")
        {
            neg = true;
            self.pop();
        }
        let Some(t) = self.peek(0).cloned() else {
            self.pos = saved;
            return Ok(None);
        };
        if t.kind != TokKind::Int {
            self.pos = saved;
            return Ok(None);
        }
        let iv: i64 = t.text.parse().map_err(|_| self.err("integer overflow"))?;
        let val = if neg { -iv } else { iv };
        self.pop();
        let op_ok = self.peek(0).map_or(false, |o| {
            o.kind == TokKind::Op && matches!(o.text.as_str(), "==" | "!=" | "<" | "<=" | ">" | ">=")
        });
        let cnt_ok = self
            .peek(1)
            .map_or(false, |c| c.kind == TokKind::Ident && c.text == "count");
        let lp_ok = self.peek(2).map_or(false, |l| l.kind == TokKind::LParen);
        if op_ok && cnt_ok && lp_ok {
            let op_text = self.pop().unwrap().text;
            let (_pool, conds) = self.parse_quantifier_body("count")?;
            return Ok(Some(desugar_count(&conds, flip_cmp(&op_text), val, self.ln, self.file)?));
        }
        self.pos = saved;
        Ok(None)
    }

    fn make_int_cmp(&self, op: String, lhs: IntExpr, rhs: IntExpr) -> Result<BoolExpr, ExprErr> {
        let check_bounds = |name: &str, cval: i64| -> Result<(), ExprErr> {
            let idx = self.env.decl_idx_by_domain[name];
            if let VarValues::Ints(ref vals) = self.env.decls[idx].values {
                let lo = *vals.first().unwrap();
                let hi = *vals.last().unwrap();
                if cval < lo || cval > hi {
                    return Err(ExprErr::range(format!(
                        "{}{}: integer literal {cval} is outside `{name}` bounds {lo}..{hi}",
                        self.format_loc_prefix(),
                        self.where_ctx
                    )));
                }
            }
            Ok(())
        };
        match (&lhs, &rhs) {
            (IntExpr::Var { name, .. }, IntExpr::Const(v)) => check_bounds(name, *v)?,
            (IntExpr::Const(v), IntExpr::Var { name, .. }) => check_bounds(name, *v)?,
            _ => {}
        }
        Ok(BoolExpr::IntCmp { op, lhs, rhs })
    }

    fn queue_head_expr(qname: &str, item: &str, positive: bool, is_next: bool) -> BoolExpr {
        let head_eq = BoolExpr::And(vec![
            BoolExpr::IntCmp {
                op: ">".to_string(),
                lhs: IntExpr::Var {
                    name: format!("{qname}__len"),
                    is_next,
                },
                rhs: IntExpr::Const(0),
            },
            BoolExpr::EnumEq {
                var: format!("{qname}__slot_0"),
                value: item.to_string(),
                positive: true,
                is_next,
            },
        ]);
        if positive {
            head_eq
        } else {
            BoolExpr::Not(Box::new(head_eq))
        }
    }

    fn parse_atom(&mut self) -> Result<BoolExpr, ExprErr> {
        let Some(t) = self.peek(0).cloned() else {
            return Err(self.err(format!("unexpected end of expression in {:?}", self.raw)));
        };

        if t.kind == TokKind::LParen {
            let saved_pos = self.pos;
            let saved_mod = self.modified_xry.clone();
            let saved_nc = self.next_containers.clone();
            match self.parse_int_expr() {
                Ok(lhs_int) => {
                    if let Some(cmp) = self.peek(0).cloned() {
                        if cmp.kind == TokKind::Op
                            && matches!(cmp.text.as_str(), "==" | "!=" | "<" | "<=" | ">" | ">=")
                        {
                            self.pop();
                            match self.parse_int_expr() {
                                Ok(rhs_int) => return self.make_int_cmp(cmp.text, lhs_int, rhs_int),
                                Err(e) if e.fatal_backtrack => return Err(e),
                                Err(_) => {}
                            }
                        }
                    }
                }
                Err(e) if e.fatal_backtrack => return Err(e),
                Err(_) => {}
            }
            self.pos = saved_pos;
            self.modified_xry = saved_mod;
            self.next_containers = saved_nc;
            self.pop();
            let inner = self.parse_iff()?;
            if self.peek(0).map_or(true, |rp| rp.kind != TokKind::RParen) {
                return Err(self.err(format!("missing ')' in {:?}", self.raw)));
            }
            self.pop();
            return Ok(inner);
        }

        if let Some(rev) = self.try_parse_int_const_before_count()? {
            return Ok(rev);
        }

        if t.kind == TokKind::Ident && t.text == "true" {
            self.pop();
            return Ok(BoolExpr::Const(true));
        }
        if t.kind == TokKind::Ident && t.text == "false" {
            self.pop();
            return Ok(BoolExpr::Const(false));
        }

        if t.kind == TokKind::Ident
            && t.text == "unchanged"
            && self.peek(1).map_or(false, |n| n.kind == TokKind::LParen)
        {
            if !self.allow_next {
                return Err(self.err(format!("`unchanged(...)` is not allowed in {}", self.where_ctx)));
            }
            self.pop();
            self.pop();
            let mut names = Vec::new();
            let mut seen_names = HashSet::new();
            let mut push_var = |dn: String, mod_xry: &mut HashSet<String>| {
                let d = &self.env.decls[self.env.decl_idx_by_domain[&dn]];
                mod_xry.insert(d.xry_name.clone());
                if seen_names.insert(dn.clone()) {
                    names.push(dn);
                }
            };
            loop {
                let Some(vt) = self.peek(0).cloned() else {
                    return Err(self.err("expected variable name inside `unchanged(...)`, got '<eof>'"));
                };
                if vt.kind != TokKind::Ident {
                    return Err(self.err(format!(
                        "expected variable name inside `unchanged(...)`, got {:?}",
                        vt.text
                    )));
                }
                let base = vt.text.clone();
                self.pop();
                if base.contains("__") {
                    return Err(self.err(format!("identifier {base:?} in `unchanged(...)` must not contain '__'")));
                }
                if let Some((pname, slot_idx)) = self.bound_vars.get(&base).cloned() {
                    if self.peek(0).map_or(true, |d| d.kind != TokKind::Dot) {
                        return Err(self.err(format!("bound pool variable {base:?} in `unchanged(...)` requires `.<field>`")));
                    }
                    self.pop();
                    let Some(ft) = self.peek(0).cloned() else {
                        return Err(self.err(format!("expected field name after `{base}.` in `unchanged(...)`")));
                    };
                    if ft.kind != TokKind::Ident {
                        return Err(self.err(format!("expected field name after `{base}.` in `unchanged(...)`")));
                    }
                    self.pop();
                    let pool = &self.env.pools[&pname];
                    if pool.field(&ft.text).is_none() {
                        return Err(self.err(format!(
                            "unknown field {:?} on pool {pname:?}{}",
                            ft.text,
                            did_you_mean(&ft.text, pool.fields.iter().map(|f| f.name.as_str()))
                        )));
                    }
                    push_var(format!("{pname}__{slot_idx}__{}", ft.text), &mut self.modified_xry);
                } else if let Some(pool) = self.env.pools.get(&base) {
                    if self.peek(0).map_or(false, |d| d.kind == TokKind::LBrack) {
                        self.pop();
                        let mut neg = false;
                        if self.peek(0).map_or(false, |m| m.kind == TokKind::Op && m.text == "-") {
                            neg = true;
                            self.pop();
                        }
                        let Some(it) = self.peek(0).cloned() else {
                            return Err(self.err(format!("pool {base:?} index in `unchanged(...)` must be integer")));
                        };
                        if it.kind != TokKind::Int {
                            return Err(self.err(format!("pool {base:?} index in `unchanged(...)` must be integer")));
                        }
                        self.pop();
                        let iv_raw: i64 = it.text.parse().map_err(|_| self.err("pool index overflow"))?;
                        let iv = if neg { -iv_raw } else { iv_raw };
                        if self.peek(0).map_or(true, |r| r.kind != TokKind::RBrack) {
                            return Err(self.err(format!("expected ']' in `{base}[{iv}`")));
                        }
                        self.pop();
                        if iv < 0 || (iv as usize) >= pool.size {
                            return Err(self.err(format!("pool {base:?} index {iv} out of bounds 0..{}", pool.size - 1)));
                        }
                        if self.peek(0).map_or(true, |d| d.kind != TokKind::Dot) {
                            return Err(self.err(format!("expected `.<field>` after `{base}[{iv}]`")));
                        }
                        self.pop();
                        let Some(ft) = self.peek(0).cloned() else {
                            return Err(self.err(format!("expected field name after `{base}[{iv}].`")));
                        };
                        if ft.kind != TokKind::Ident {
                            return Err(self.err(format!("expected field name after `{base}[{iv}].`")));
                        }
                        self.pop();
                        if pool.field(&ft.text).is_none() {
                            return Err(self.err(format!("unknown field {:?} on pool {base:?}", ft.text)));
                        }
                        push_var(format!("{base}__{iv}__{}", ft.text), &mut self.modified_xry);
                    } else {
                        for idx in 0..pool.size {
                            for pf in &pool.fields {
                                push_var(format!("{base}__{idx}__{}", pf.name), &mut self.modified_xry);
                            }
                        }
                    }
                } else if let Some(q) = self.env.queues.get(&base) {
                    if self.peek(0).map_or(false, |d| d.kind == TokKind::Dot) {
                        return Err(self.err(format!("use `unchanged({base})` (not `{base}.len`) to preserve queue {base:?}")));
                    }
                    self.next_containers.insert(base.clone());
                    push_var(format!("{base}__len"), &mut self.modified_xry);
                    for k in 0..q.cap {
                        push_var(format!("{base}__slot_{k}"), &mut self.modified_xry);
                    }
                } else if let Some(b) = self.env.bags.get(&base) {
                    if self.peek(0).map_or(false, |d| d.kind == TokKind::Dot) {
                        return Err(self.err(format!("use `unchanged({base})` (not `{base}.len`) to preserve bag {base:?}")));
                    }
                    self.next_containers.insert(base.clone());
                    push_var(format!("{base}__len"), &mut self.modified_xry);
                    for item in &b.items {
                        push_var(format!("{base}__cnt_{item}"), &mut self.modified_xry);
                    }
                } else {
                    match self.env.decl_idx_by_domain.get(&base) {
                        Some(&idx) if !self.env.decls[idx].is_internal => {
                            push_var(base, &mut self.modified_xry);
                        }
                        _ => return Err(self.err(format!("unknown variable {base:?} in `unchanged(...)`"))),
                    }
                }

                let Some(nxt) = self.peek(0).cloned() else {
                    return Err(self.err("unclosed `unchanged(...)`"));
                };
                if nxt.kind == TokKind::Comma {
                    self.pop();
                } else if nxt.kind == TokKind::RParen {
                    self.pop();
                    break;
                } else {
                    return Err(self.err(format!("expected ',' or ')' in `unchanged(...)`, got {:?}", nxt.text)));
                }
            }
            return Ok(BoolExpr::Unchanged(names));
        }

        if t.kind == TokKind::Ident && t.text == "actor" {
            if !self.allow_actor {
                return Err(self.err("`actor` can only be used in a transition `when` / `when` property guard"));
            }
            self.pop();
            let Some(op_tok) = self.peek(0).cloned() else {
                return Err(self.err("`actor` must be compared with `== <record>` or `!= <record>`"));
            };
            if op_tok.kind != TokKind::Op || !matches!(op_tok.text.as_str(), "==" | "!=") {
                return Err(self.err("`actor` must be compared with `== <record>` or `!= <record>`"));
            }
            self.pop();
            let Some(rhs) = self.peek(0).cloned() else {
                return Err(self.err("unknown record slot '<eof>' in `actor` comparison"));
            };
            if rhs.kind != TokKind::Ident || !self.env.records.contains(&rhs.text) {
                return Err(self.err(format!(
                    "unknown record slot {:?} in `actor` comparison{}",
                    rhs.text,
                    did_you_mean(&rhs.text, self.env.records.iter().map(String::as_str))
                )));
            }
            self.pop();
            return Ok(BoolExpr::ActorEqSlot {
                slot: rhs.text,
                positive: op_tok.text == "==",
            });
        }

        if t.kind == TokKind::Ident
            && matches!(t.text.as_str(), "forall" | "exists")
            && self.env.pools_enabled
        {
            let is_all = t.text == "forall";
            let (pool, items) = self.parse_quantifier_body(&t.text)?;
            let _ = pool;
            if items.len() == 1 {
                return Ok(items.into_iter().next().unwrap());
            }
            return Ok(if is_all {
                BoolExpr::And(items)
            } else {
                BoolExpr::Or(items)
            });
        }

        if t.kind == TokKind::Ident
            && t.text == "count"
            && self.peek(1).map_or(false, |n| n.kind == TokKind::LParen)
        {
            let (_pool, conds) = self.parse_quantifier_body("count")?;
            let Some(op_tok) = self.peek(0).cloned() else {
                return Err(self.err("`count(...)` must be compared with ==, !=, <, <=, >, or >="));
            };
            if op_tok.kind != TokKind::Op
                || !matches!(op_tok.text.as_str(), "==" | "!=" | "<" | "<=" | ">" | ">=")
            {
                return Err(self.err("`count(...)` must be compared with ==, !=, <, <=, >, or >="));
            }
            self.pop();
            let target = self.parse_int_const("after `count(...)` comparison")?;
            return Ok(desugar_count(&conds, &op_tok.text, target, self.ln, self.file)?);
        }

        // Reversed queue head: `<item> ==/!= [next.]<queue>.head`
        if self.env.queues_enabled
            && (t.kind == TokKind::Ident || t.kind == TokKind::Int)
            && !self.bound_vars.contains_key(&t.text)
            && self
                .peek(1)
                .map_or(false, |o| o.kind == TokKind::Op && matches!(o.text.as_str(), "==" | "!="))
        {
            let saved_h = self.pos;
            let saved_nc_h = self.next_containers.clone();
            let item_tok = self.pop().unwrap();
            let op_h = self.pop().unwrap();
            let head_res: Result<Option<BoolExpr>, ExprErr> = (|| {
                let (is_next_h, had_parens_h) = self.parse_next_prefix()?;
                if let Some(qt) = self.peek(0).cloned() {
                    if qt.kind == TokKind::Ident
                        && self.env.queues.contains_key(&qt.text)
                        && self.peek(1).map_or(false, |d| d.kind == TokKind::Dot)
                        && self
                            .peek(2)
                            .map_or(false, |a| a.kind == TokKind::Ident && a.text == "head")
                    {
                        self.pop();
                        self.pop();
                        self.pop();
                        if is_next_h {
                            self.next_containers.insert(qt.text.clone());
                        }
                        if had_parens_h {
                            if self.peek(0).map_or(true, |r| r.kind != TokKind::RParen) {
                                return Err(self.err("expected ')' after variable inside `next(...)`"));
                            }
                            self.pop();
                        }
                        let q = &self.env.queues[&qt.text];
                        if !q.items.contains(&item_tok.text) {
                            return Err(self.err(format!(
                                "unknown item {:?} for queue {:?}{}",
                                item_tok.text,
                                q.name,
                                did_you_mean(&item_tok.text, q.items.iter().map(String::as_str))
                            )));
                        }
                        return Ok(Some(Self::queue_head_expr(
                            &q.name,
                            &item_tok.text,
                            op_h.text == "==",
                            is_next_h,
                        )));
                    }
                }
                Ok(None)
            })();
            match head_res {
                Ok(Some(expr)) => return Ok(expr),
                Ok(None) => {
                    self.pos = saved_h;
                    self.next_containers = saved_nc_h;
                }
                Err(e) => {
                    if e.decl.message.contains("unknown item") || e.decl.message.contains("is not allowed") {
                        return Err(e);
                    }
                    self.pos = saved_h;
                    self.next_containers = saved_nc_h;
                }
            }
        }

        // Bound pool variable compile-time slot equality: `<v1> ==/!= <v2>`
        if t.kind == TokKind::Ident
            && self.bound_vars.contains_key(&t.text)
            && self.peek(1).map_or(true, |n| n.kind != TokKind::Dot)
        {
            self.pop();
            let Some(op_tok) = self.peek(0).cloned() else {
                return Err(self.err(format!(
                    "bound pool variable {:?} requires `.<field>` or `==`/`!=` with another bound variable",
                    t.text
                )));
            };
            if op_tok.kind != TokKind::Op || !matches!(op_tok.text.as_str(), "==" | "!=") {
                return Err(self.err(format!(
                    "bound pool variable {:?} requires `.<field>` or `==`/`!=` with another bound variable",
                    t.text
                )));
            }
            self.pop();
            let Some(rhs_tok) = self.peek(0).cloned() else {
                return Err(self.err(format!(
                    "expected bound pool variable after `{} {}`, got '<eof>'",
                    t.text, op_tok.text
                )));
            };
            if rhs_tok.kind != TokKind::Ident || !self.bound_vars.contains_key(&rhs_tok.text) {
                return Err(self.err(format!(
                    "expected bound pool variable after `{} {}`, got {:?}",
                    t.text, op_tok.text, rhs_tok.text
                )));
            }
            self.pop();
            let (p1, idx1) = &self.bound_vars[&t.text];
            let (p2, idx2) = &self.bound_vars[&rhs_tok.text];
            if p1 != p2 {
                return Err(self.err(format!(
                    "cannot compare bound variables {:?} (pool {p1:?}) and {:?} (pool {p2:?}) from different pools",
                    t.text, rhs_tok.text
                )));
            }
            return Ok(BoolExpr::Const(if op_tok.text == "==" { idx1 == idx2 } else { idx1 != idx2 }));
        }

        if t.kind == TokKind::Ident {
            if let Some(mname_macro) = self.env.expr_macros.get(&t.text) {
                let mname = t.text.clone();
                let macro_def = mname_macro;
                if self.macro_stack.contains(&mname) {
                    let mut chain = self.macro_stack.clone();
                    chain.push(mname);
                    return Err(self.err(format!("cyclic expression macro call: {}", chain.join(" -> "))));
                }
                self.pop();
                if let Some(nxt) = self.peek(0).cloned() {
                    if nxt.kind == TokKind::Dot {
                        let suffix = match self.peek(1) {
                            Some(nt) if nt.kind == TokKind::Ident => format!(".{}", nt.text),
                            _ => ".".to_string(),
                        };
                        return Err(self.err(format!("expression macro {mname:?} does not support `{suffix}`")));
                    }
                    if nxt.kind == TokKind::LBrack {
                        return Err(self.err(format!("expression macro {mname:?} cannot be indexed with `[...]`")));
                    }
                }
                let mut raw_args = Vec::new();
                if self.peek(0).map_or(false, |n| n.kind == TokKind::LParen) {
                    self.pop();
                    if self.peek(0).map_or(false, |r| r.kind == TokKind::RParen) {
                        self.pop();
                    } else {
                        let Some(mut arg_start_tok) = self.peek(0).cloned() else {
                            return Err(self.err(format!("unclosed '(' in call to `{mname}(...)`")));
                        };
                        let mut depth = 1usize;
                        let mut brack_depth = 0usize;
                        let mut last_tok: Option<Tok> = None;
                        loop {
                            let Some(cur) = self.peek(0).cloned() else {
                                return Err(self.err(format!("unclosed '(' in call to `{mname}(...)`")));
                            };
                            match cur.kind {
                                TokKind::LParen => {
                                    depth += 1;
                                    last_tok = self.pop();
                                }
                                TokKind::LBrack => {
                                    brack_depth += 1;
                                    last_tok = self.pop();
                                }
                                TokKind::RBrack => {
                                    if brack_depth == 0 {
                                        return Err(self.err(format!("unexpected ']' in call to `{mname}(...)`")));
                                    }
                                    brack_depth -= 1;
                                    last_tok = self.pop();
                                }
                                TokKind::RParen => {
                                    if depth == 1 {
                                        if brack_depth != 0 {
                                            return Err(self.err(format!("unclosed '[' in call to `{mname}(...)`")));
                                        }
                                        let Some(lt) = last_tok else {
                                            return Err(self.err(format!("empty argument in call to `{mname}(...)`")));
                                        };
                                        raw_args.push(self.raw[arg_start_tok.start..lt.end].trim().to_string());
                                        self.pop();
                                        break;
                                    }
                                    depth -= 1;
                                    last_tok = self.pop();
                                }
                                TokKind::Comma if depth == 1 && brack_depth == 0 => {
                                    let Some(lt) = last_tok else {
                                        return Err(self.err(format!("empty argument before ',' in call to `{mname}(...)`")));
                                    };
                                    raw_args.push(self.raw[arg_start_tok.start..lt.end].trim().to_string());
                                    self.pop();
                                    let Some(nxt_a) = self.peek(0).cloned() else {
                                        return Err(self.err(format!("unclosed '(' in call to `{mname}(...)`")));
                                    };
                                    arg_start_tok = nxt_a;
                                    last_tok = None;
                                }
                                _ => {
                                    last_tok = self.pop();
                                }
                            }
                        }
                    }
                }

                let env = self.env;
                let ln = self.ln;
                let file = self.file;
                let allow_next = self.allow_next;
                let allow_actor = self.allow_actor;
                let macro_stack = self.macro_stack.clone();
                let bvars_snap = self.bound_vars.clone();
                let subs = validate_macro_args(
                    &mname,
                    &macro_def.params,
                    &macro_def.distinct_params,
                    &raw_args,
                    env,
                    &bvars_snap,
                    true,
                    &mut |e_s, w_s| {
                        parse_expr_inner(
                            e_s,
                            ln,
                            file,
                            w_s,
                            env,
                            allow_next,
                            allow_actor,
                            &bvars_snap,
                            &macro_stack,
                            self.fresh_bv_counter,
                            &self.existing_idents,
                            0,
                        )
                        .map(|_| ())
                    },
                    ln,
                    file,
                )?;
                if !self.used_expr_macros.contains(&mname) {
                    self.used_expr_macros.push(mname.clone());
                }
                if let Some(cmp_nxt) = self.peek(0) {
                    if cmp_nxt.kind == TokKind::Op
                        && matches!(cmp_nxt.text.as_str(), "==" | "!=" | "<" | "<=" | ">" | ">=")
                    {
                        return Err(self.err(format!(
                            "boolean expression macro `{mname}` cannot be compared with `{}`",
                            cmp_nxt.text
                        )));
                    }
                }
                if let Some(&over) = self.env.expr_macro_overrides.get(&mname) {
                    return Ok(BoolExpr::Const(over));
                }

                let mut callee_bvs = HashMap::new();
                let mut final_subs = subs;
                if !self.bound_vars.is_empty() && !final_subs.is_empty() {
                    let mut non_bv_lhs: HashSet<String> = self
                        .env
                        .decl_idx_by_domain
                        .keys()
                        .cloned()
                        .collect();
                    non_bv_lhs.insert("state".to_string());
                    non_bv_lhs.insert("actor".to_string());
                    for r in self.env.records {
                        non_bv_lhs.insert(r.clone());
                    }
                    let mut bv_rename = HashMap::new();
                    let mut bv_keys: Vec<String> = self.bound_vars.keys().cloned().collect();
                    bv_keys.sort();
                    for bv in bv_keys {
                        let cbv = self.alloc_fresh_bv("_cbv");
                        callee_bvs.insert(cbv.clone(), self.bound_vars[&bv].clone());
                        bv_rename.insert(bv, cbv);
                    }
                    let mut renamed = HashMap::new();
                    for (pk, pv) in final_subs {
                        renamed.insert(
                            pk,
                            rename_caller_bound_vars_in_arg(&pv, &bv_rename, &non_bv_lhs, self.ln, self.file)?,
                        );
                    }
                    final_subs = renamed;
                }

                let alpha_tmpl = alpha_rename_template(&macro_def.expr, &mut || self.alloc_fresh_bv("_mbv"))?;
                let expanded = substitute_placeholders(&alpha_tmpl, &final_subs);
                let mut nxt_stack = self.macro_stack.clone();
                nxt_stack.push(mname.clone());
                let sub_res = parse_expr_inner(
                    &expanded,
                    self.ln,
                    self.file,
                    &format!("{} ({mname})", self.where_ctx),
                    self.env,
                    self.allow_next,
                    self.allow_actor,
                    &callee_bvs,
                    &nxt_stack,
                    self.fresh_bv_counter,
                    &self.existing_idents,
                    self.nesting,
                )?;
                self.modified_xry.extend(sub_res.modified_xry);
                self.next_containers.extend(sub_res.next_containers);
                for em in sub_res.used_expr_macros {
                    if !self.used_expr_macros.contains(&em) {
                        self.used_expr_macros.push(em);
                    }
                }
                return Ok(sub_res.expr);
            }

            let saved_pos = self.pos;
            let saved_mod = self.modified_xry.clone();
            let saved_nc = self.next_containers.clone();
            let (is_next, had_parens) = self.parse_next_prefix()?;
            match self.parse_target_ref(is_next, had_parens)? {
                TargetRef::QueueEmpty(qname) => {
                    if let Some(nt) = self.peek(0) {
                        if nt.kind == TokKind::Op && matches!(nt.text.as_str(), "==" | "!=" | "<" | "<=" | ">" | ">=") {
                            return Err(self.err(format!("boolean `{qname}.empty` cannot be compared with `{}`", nt.text)));
                        }
                    }
                    return Ok(BoolExpr::IntCmp {
                        op: "==".to_string(),
                        lhs: IntExpr::Var { name: format!("{qname}__len"), is_next },
                        rhs: IntExpr::Const(0),
                    });
                }
                TargetRef::QueueFull(qname) => {
                    let cap = self.env.queues[&qname].cap as i64;
                    if let Some(nt) = self.peek(0) {
                        if nt.kind == TokKind::Op && matches!(nt.text.as_str(), "==" | "!=" | "<" | "<=" | ">" | ">=") {
                            return Err(self.err(format!("boolean `{qname}.full` cannot be compared with `{}`", nt.text)));
                        }
                    }
                    return Ok(BoolExpr::IntCmp {
                        op: "==".to_string(),
                        lhs: IntExpr::Var { name: format!("{qname}__len"), is_next },
                        rhs: IntExpr::Const(cap),
                    });
                }
                TargetRef::QueueHead(qname) => {
                    let Some(op_tok) = self.peek(0).cloned() else {
                        return Err(self.err(format!("`{qname}.head` requires `== <item>` or `!= <item>`")));
                    };
                    if op_tok.kind != TokKind::Op || !matches!(op_tok.text.as_str(), "==" | "!=") {
                        return Err(self.err(format!("`{qname}.head` requires `== <item>` or `!= <item>`")));
                    }
                    self.pop();
                    let Some(vt) = self.peek(0).cloned() else {
                        return Err(self.err(format!("expected item after `{qname}.head {}`", op_tok.text)));
                    };
                    if vt.kind != TokKind::Ident && vt.kind != TokKind::Int {
                        return Err(self.err(format!("expected item after `{qname}.head {}`", op_tok.text)));
                    }
                    self.pop();
                    let q = &self.env.queues[&qname];
                    if !q.items.contains(&vt.text) {
                        return Err(self.err(format!(
                            "unknown item {:?} for queue {qname:?}{}",
                            vt.text,
                            did_you_mean(&vt.text, q.items.iter().map(String::as_str))
                        )));
                    }
                    return Ok(Self::queue_head_expr(&qname, &vt.text, op_tok.text == "==", is_next));
                }
                TargetRef::QueueContains(qname, item) => {
                    if let Some(nt) = self.peek(0) {
                        if nt.kind == TokKind::Op && matches!(nt.text.as_str(), "==" | "!=" | "<" | "<=" | ">" | ">=") {
                            return Err(self.err(format!("boolean `{qname}.contains(...)` cannot be compared with `{}`", nt.text)));
                        }
                    }
                    let cap = self.env.queues[&qname].cap;
                    let terms: Vec<BoolExpr> = (0..cap)
                        .map(|k| {
                            BoolExpr::And(vec![
                                BoolExpr::EnumEq {
                                    var: format!("{qname}__slot_{k}"),
                                    value: item.clone(),
                                    positive: true,
                                    is_next,
                                },
                                BoolExpr::IntCmp {
                                    op: ">".to_string(),
                                    lhs: IntExpr::Var { name: format!("{qname}__len"), is_next },
                                    rhs: IntExpr::Const(k as i64),
                                },
                            ])
                        })
                        .collect();
                    return Ok(if terms.len() == 1 {
                        terms.into_iter().next().unwrap()
                    } else {
                        BoolExpr::Or(terms)
                    });
                }
                TargetRef::BagEmpty(bname) => {
                    if let Some(nt) = self.peek(0) {
                        if nt.kind == TokKind::Op && matches!(nt.text.as_str(), "==" | "!=" | "<" | "<=" | ">" | ">=") {
                            return Err(self.err(format!("boolean `{bname}.empty` cannot be compared with `{}`", nt.text)));
                        }
                    }
                    return Ok(BoolExpr::IntCmp {
                        op: "==".to_string(),
                        lhs: IntExpr::Var { name: format!("{bname}__len"), is_next },
                        rhs: IntExpr::Const(0),
                    });
                }
                TargetRef::BagFull(bname) => {
                    let cap = self.env.bags[&bname].cap as i64;
                    if let Some(nt) = self.peek(0) {
                        if nt.kind == TokKind::Op && matches!(nt.text.as_str(), "==" | "!=" | "<" | "<=" | ">" | ">=") {
                            return Err(self.err(format!("boolean `{bname}.full` cannot be compared with `{}`", nt.text)));
                        }
                    }
                    return Ok(BoolExpr::IntCmp {
                        op: "==".to_string(),
                        lhs: IntExpr::Var { name: format!("{bname}__len"), is_next },
                        rhs: IntExpr::Const(cap),
                    });
                }
                TargetRef::BagHas(bname, item) => {
                    if let Some(nt) = self.peek(0) {
                        if nt.kind == TokKind::Op && matches!(nt.text.as_str(), "==" | "!=" | "<" | "<=" | ">" | ">=") {
                            return Err(self.err(format!("boolean `{bname}.has(...)` cannot be compared with `{}`", nt.text)));
                        }
                    }
                    return Ok(BoolExpr::IntCmp {
                        op: ">".to_string(),
                        lhs: IntExpr::Var { name: format!("{bname}__cnt_{item}"), is_next },
                        rhs: IntExpr::Const(0),
                    });
                }
                TargetRef::Decl(didx) => {
                    let decl = &self.env.decls[didx];
                    let vname = &decl.domain_name;
                    match decl.kind {
                        VarKind::Flag | VarKind::Var => {
                            if is_next {
                                self.modified_xry.insert(decl.xry_name.clone());
                            }
                            if let Some(nt) = self.peek(0) {
                                if nt.kind == TokKind::Op && matches!(nt.text.as_str(), "==" | "!=" | "<" | "<=" | ">" | ">=") {
                                    return Err(self.err(format!("boolean `{vname}` cannot be compared with `{}`", nt.text)));
                                }
                            }
                            return Ok(BoolExpr::BoolRef {
                                name: vname.clone(),
                                positive: true,
                                is_next,
                            });
                        }
                        VarKind::State | VarKind::Enum => {
                            let Some(op_tok) = self.peek(0).cloned() else {
                                return Err(self.err(format!("`{vname}` requires `== <value>` or `!= <value>`")));
                            };
                            if op_tok.kind != TokKind::Op || !matches!(op_tok.text.as_str(), "==" | "!=") {
                                return Err(self.err(format!("`{vname}` requires `== <value>` or `!= <value>`")));
                            }
                            self.pop();
                            let Some(vt) = self.peek(0).cloned() else {
                                return Err(self.err(format!("expected value after `{vname} {}`", op_tok.text)));
                            };
                            if vt.kind != TokKind::Ident && vt.kind != TokKind::Int {
                                return Err(self.err(format!("expected value after `{vname} {}`", op_tok.text)));
                            }
                            self.pop();
                            let valid = match &decl.values {
                                VarValues::Strings(vs) => vs.contains(&vt.text),
                                _ => false,
                            };
                            if !valid {
                                let cands: Vec<&str> = match &decl.values {
                                    VarValues::Strings(vs) => vs.iter().map(String::as_str).collect(),
                                    _ => Vec::new(),
                                };
                                return Err(self.err(format!(
                                    "unknown value {:?} for `{vname}`{}",
                                    vt.text,
                                    did_you_mean(&vt.text, cands)
                                )));
                            }
                            if is_next {
                                self.modified_xry.insert(decl.xry_name.clone());
                            }
                            let pos = op_tok.text == "==";
                            if decl.kind == VarKind::State {
                                return Ok(BoolExpr::StateEq {
                                    state: vt.text,
                                    positive: pos,
                                    is_next,
                                });
                            }
                            return Ok(BoolExpr::EnumEq {
                                var: vname.clone(),
                                value: vt.text,
                                positive: pos,
                                is_next,
                            });
                        }
                        VarKind::Record => {
                            if self
                                .peek(0)
                                .map_or(false, |o| o.kind == TokKind::Ident && o.text == "has_role")
                            {
                                self.pop();
                                let Some(rt) = self.peek(0).cloned() else {
                                    return Err(self.err(format!("unknown role '<eof>' in `{vname} has_role`")));
                                };
                                if rt.kind != TokKind::Ident || !self.env.roles.contains(&rt.text) {
                                    return Err(self.err(format!(
                                        "unknown role {:?} in `{vname} has_role`{}",
                                        rt.text,
                                        did_you_mean(&rt.text, self.env.roles.iter().map(String::as_str))
                                    )));
                                }
                                self.pop();
                                if is_next {
                                    self.modified_xry.insert(decl.xry_name.clone());
                                }
                                return Ok(BoolExpr::RecHasRole {
                                    slot: vname.clone(),
                                    role: rt.text,
                                    positive: true,
                                    is_next,
                                });
                            }
                            let Some(op_tok) = self.peek(0).cloned() else {
                                return Err(self.err(format!("record slot `{vname}` expects `==`, `!=`, or `has_role`")));
                            };
                            if op_tok.kind != TokKind::Op || !matches!(op_tok.text.as_str(), "==" | "!=") {
                                return Err(self.err(format!("record slot `{vname}` expects `==`, `!=`, or `has_role`")));
                            }
                            self.pop();
                            let (is_next2, had_parens2) = self.parse_next_prefix()?;
                            let Some(rhs_tok) = self.peek(0).cloned() else {
                                return Err(self.err(format!(
                                    "expected `none`, a user, or a record slot after `{vname} {}`",
                                    op_tok.text
                                )));
                            };
                            if rhs_tok.kind != TokKind::Ident {
                                return Err(self.err(format!(
                                    "expected `none`, a user, or a record slot after `{vname} {}`",
                                    op_tok.text
                                )));
                            }
                            self.pop();
                            let rname = rhs_tok.text;
                            if had_parens2 {
                                if self.peek(0).map_or(true, |r| r.kind != TokKind::RParen) {
                                    return Err(self.err("expected ')' after variable inside `next(...)`"));
                                }
                                self.pop();
                            }
                            if is_next {
                                self.modified_xry.insert(decl.xry_name.clone());
                            }
                            if is_next2 {
                                if let Some(&ri) = self.env.decl_idx_by_domain.get(&rname) {
                                    self.modified_xry.insert(self.env.decls[ri].xry_name.clone());
                                }
                            }
                            let pos = op_tok.text == "==";
                            if rname == "none" && !is_next2 {
                                return Ok(BoolExpr::RecEqUser {
                                    slot: vname.clone(),
                                    user: "none".to_string(),
                                    positive: pos,
                                    is_next,
                                });
                            }
                            if self.env.users.contains(&rname) && !is_next2 {
                                return Ok(BoolExpr::RecEqUser {
                                    slot: vname.clone(),
                                    user: rname,
                                    positive: pos,
                                    is_next,
                                });
                            }
                            if self.env.records.contains(&rname) {
                                return Ok(BoolExpr::RecEqRec {
                                    slot1: vname.clone(),
                                    slot2: rname,
                                    positive: pos,
                                    is_next1: is_next,
                                    is_next2,
                                });
                            }
                            let mut cands: Vec<&str> = self
                                .env
                                .users
                                .iter()
                                .chain(self.env.records.iter())
                                .map(String::as_str)
                                .collect();
                            cands.push("none");
                            return Err(self.err(format!(
                                "unknown record operand {rname:?} (expected `none`, a user, or a record slot){}",
                                did_you_mean(&rname, cands)
                            )));
                        }
                        VarKind::Counter | VarKind::Int => {
                            self.pos = saved_pos;
                            self.modified_xry = saved_mod;
                            self.next_containers = saved_nc;
                        }
                    }
                }
            }
        }

        let lhs = self.parse_int_expr()?;
        let Some(cmp_tok) = self.peek(0).cloned() else {
            return Err(self.err(format!(
                "integer expression must be compared with ==, !=, <, <=, >, or >= in {:?}",
                self.raw
            )));
        };
        if cmp_tok.kind != TokKind::Op
            || !matches!(cmp_tok.text.as_str(), "==" | "!=" | "<" | "<=" | ">" | ">=")
        {
            return Err(self.err(format!(
                "integer expression must be compared with ==, !=, <, <=, >, or >= in {:?}",
                self.raw
            )));
        }
        self.pop();
        let rhs = self.parse_int_expr()?;
        self.make_int_cmp(cmp_tok.text, lhs, rhs)
    }

    fn parse_int_expr(&mut self) -> Result<IntExpr, ExprErr> {
        let mut lhs = self.parse_int_term()?;
        while let Some(t) = self.peek(0).cloned() {
            if t.kind == TokKind::Op && (t.text == "+" || t.text == "-") {
                self.pop();
                let rhs = self.parse_int_term()?;
                lhs = IntExpr::Bin {
                    op: t.text.chars().next().unwrap(),
                    lhs: Box::new(lhs),
                    rhs: Box::new(rhs),
                };
            } else {
                break;
            }
        }
        Ok(lhs)
    }

    fn parse_int_term(&mut self) -> Result<IntExpr, ExprErr> {
        if self.depth >= MAX_EXPR_DEPTH {
            return Err(self.err(format!("expression nesting exceeds maximum depth ({MAX_EXPR_DEPTH})")));
        }
        self.depth += 1;
        let res = self.parse_int_term_inner();
        self.depth -= 1;
        res
    }

    fn parse_int_term_inner(&mut self) -> Result<IntExpr, ExprErr> {
        let Some(t) = self.peek(0).cloned() else {
            return Err(self.err(format!("expected integer term in {:?}", self.raw)));
        };
        if t.kind == TokKind::Op && t.text == "-" {
            self.pop();
            let sub = self.parse_int_term()?;
            return match sub {
                IntExpr::Const(v) => Ok(IntExpr::Const(
                    v.checked_neg()
                        .ok_or_else(|| self.err("integer constant overflow"))?,
                )),
                other => Ok(IntExpr::Neg(Box::new(other))),
            };
        }
        if t.kind == TokKind::Int {
            self.pop();
            let v: i64 = t.text.parse().map_err(|_| self.err("integer constant overflow"))?;
            return Ok(IntExpr::Const(v));
        }
        if t.kind == TokKind::LParen {
            self.pop();
            let sub = self.parse_int_expr()?;
            if self.peek(0).map_or(true, |c| c.kind != TokKind::RParen) {
                return Err(self.err(format!("missing ')' in integer expression {:?}", self.raw)));
            }
            self.pop();
            return Ok(sub);
        }
        if t.kind == TokKind::Ident {
            let (is_next, had_parens) = self.parse_next_prefix()?;
            let tr = self.parse_target_ref(is_next, had_parens)?;
            if let TargetRef::Decl(didx) = tr {
                let decl = &self.env.decls[didx];
                if matches!(decl.kind, VarKind::Counter | VarKind::Int) {
                    if is_next && !decl.is_container_internal {
                        self.modified_xry.insert(decl.xry_name.clone());
                    }
                    return Ok(IntExpr::Var {
                        name: decl.domain_name.clone(),
                        is_next,
                    });
                }
                let cands = self
                    .env
                    .decls
                    .iter()
                    .filter(|d| matches!(d.kind, VarKind::Counter | VarKind::Int))
                    .map(|d| d.domain_name.as_str());
                return Err(self.err(format!(
                    "{:?} is not an integer/counter variable{}",
                    decl.domain_name,
                    did_you_mean(&decl.domain_name, cands)
                )));
            }
            return Err(self.err("container attribute is not an integer/counter variable"));
        }
        Err(self.err(format!("expected integer term, got {:?}", t.text)))
    }
}

pub fn expand_alpha_template(
    tmpl: &str,
    fresh_bv_counter: &mut usize,
    existing_syms: &BTreeSet<String>,
) -> Result<String, DeclError> {
    let mut seen = existing_syms.clone();
    alpha_rename_template(tmpl, &mut || loop {
        let cand = format!("_mbv{}", *fresh_bv_counter);
        *fresh_bv_counter += 1;
        if seen.insert(cand.clone()) {
            return cand;
        }
    })
}

#[cfg(test)]
mod tests {
    use super::{strip_optional_when, strip_verbatim_str};

    /// `Some(max)`: a file `max` levels deep may not include a new file (that is the `Limit` error), but may
    /// repeat one already included; `None` (what `resolve_includes` passes) has no bound.
    #[test]
    fn bounded_include_depth() {
        use super::{resolve_includes, resolve_includes_bounded, DeclErrorKind, INCLUDE_DEPTH_EXCEEDED};
        let dir = std::env::temp_dir().join(format!("xiryu-inc-depth-{}", std::process::id()));
        std::fs::create_dir_all(&dir).unwrap();
        std::fs::write(dir.join("a.xry"), "include b.xry\n").unwrap();
        std::fs::write(dir.join("b.xry"), "include c.xry\n").unwrap();
        std::fs::write(dir.join("c.xry"), "var y\n").unwrap();
        std::fs::write(dir.join("d.xry"), "include c.xry\ninclude e.xry\n").unwrap();
        std::fs::write(dir.join("e.xry"), "include c.xry\n").unwrap();
        let run = |text: &str, max| resolve_includes_bounded(text, "include", true, Some(&dir), Some("m.xry"), max);
        let main = "include a.xry\n";
        assert!(run(main, None).is_ok());
        assert!(resolve_includes(main, "include", true, Some(&dir), Some("m.xry")).is_ok());
        assert!(run(main, Some(3)).is_ok());
        let e = run(main, Some(2)).unwrap_err();
        assert_eq!((e.kind, e.message.as_str()), (DeclErrorKind::Limit, INCLUDE_DEPTH_EXCEEDED));
        // d (1) includes c (2) and then e (2), whose `include c.xry` is already done: allowed at the bound.
        assert!(run("include d.xry\n", Some(2)).is_ok());
        let _ = std::fs::remove_dir_all(&dir);
    }

    #[test]
    fn strip_optional_when_handles_non_ascii_safely() {
        assert_eq!(
            strip_optional_when("forbid_flag(x)\u{3000}when y"),
            ("forbid_flag(x)".to_string(), "y".to_string())
        );
        assert_eq!(
            strip_optional_when("forbid_flag(é)"),
            ("forbid_flag(é)".to_string(), "true".to_string())
        );
    }

    #[test]
    fn strip_verbatim_str_strips_drive_but_keeps_unc() {
        assert_eq!(strip_verbatim_str(r"\\?\C:\foo\bar"), Some(r"C:\foo\bar"));
        assert_eq!(strip_verbatim_str(r"C:\foo\bar"), None);
        assert_eq!(strip_verbatim_str(r"\\?\UNC\server\share"), None);
    }
}
