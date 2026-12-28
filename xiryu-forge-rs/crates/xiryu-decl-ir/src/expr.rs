//! Include resolver, macro argument validator, bound-variable hygiene, count desugaring,
//! and operator-precedence expression parser for declarative DSFLs.

use std::collections::{BTreeSet, HashMap, HashSet};
use std::path::{Path, PathBuf};

use crate::ast::{
    BagDef, BoolExpr, BoundSource, BoundVar, DeclError, DeclErrorKind, EnumOperand, ExprMacro,
    IntExpr, MapDef, MapKey, MapValueKind, PoolDef, PropertyParam, QueueDef, SourceLine,
    StructDef, SymIndexAxis, SymIndexVal, SymLookup, SymWriteTarget, VarDecl, VarKind, VarValues,
    MAX_SYM_INDEX_PRODUCT,
};
use crate::sequence_spec::SequenceDef;
use crate::schema::{
    alpha_rename_template, is_bound_var_ref_token, is_ident, spec_err, tokenize_expr, Tok, TokKind,
    MAX_INT_CMP_PRODUCT, RESERVED_BASE,
};

pub const COUNT_AT_LEAST_MAX_TERMS: usize = 50_000;
const MAX_QUANT_DEPTH: usize = 16;
const MAX_QUANT_PRODUCT: usize = 4096;
const MAX_QUANT_EXPANSION: u64 = 65_536;
const MAX_SYM_INT_CMP_EXPAND: usize = 65_536;

fn parse_signed_i64(digits: &str, neg: bool) -> Option<i64> {
    if neg {
        format!("-{digits}").parse::<i64>().ok()
    } else {
        digits.parse::<i64>().ok()
    }
}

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

/// One resolved `include` dependency captured with its normalized display path and exact bytes.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct ResolvedDep {
    pub rel_path: String,
    pub bytes: Vec<u8>,
    pub traversed_symlink: bool,
}

fn include_arg_traverses_symlink(canon_cdir: &Path, arg: &str) -> bool {
    use std::path::Component;
    let mut cur = canon_cdir.to_path_buf();
    for comp in Path::new(arg).components() {
        match comp {
            Component::RootDir | Component::Prefix(_) => return true,
            Component::CurDir => {}
            Component::ParentDir => {
                let _ = cur.pop();
            }
            Component::Normal(seg) => {
                cur.push(seg);
                if std::fs::symlink_metadata(&cur).is_ok_and(|m| m.file_type().is_symlink()) {
                    return true;
                }
            }
        }
    }
    false
}

pub fn resolve_includes(
    text: &str,
    include_kw: &str,
    allow_includes: bool,
    base_dir: Option<&Path>,
    source_name: Option<&str>,
) -> Result<Vec<SourceLine>, DeclError> {
    resolve_includes_inner(text, include_kw, allow_includes, base_dir, source_name, None, None)
        .map(|(lines, _)| lines)
}

/// The error of [`resolve_includes_bounded`] past its depth bound (`DeclErrorKind::Limit`).
pub const INCLUDE_DEPTH_EXCEEDED: &str = "maximum recursion depth exceeded";

/// [`resolve_includes`], optionally bounded: with `Some(max)`, a file `max` levels deep (the root file is 0)
/// whose `include` names a file not yet included fails with [`INCLUDE_DEPTH_EXCEEDED`] (kind `Limit`), before
/// that file is read or checked for a cycle. That is where the recursive Python resolver hit `RecursionError`
/// (measured for `trace check`, which passes `Some(983)`). `None`
/// keeps [`resolve_includes`] unbounded.
pub fn resolve_includes_bounded(
    text: &str,
    include_kw: &str,
    allow_includes: bool,
    base_dir: Option<&Path>,
    source_name: Option<&str>,
    max_depth: Option<usize>,
) -> Result<Vec<SourceLine>, DeclError> {
    resolve_includes_inner(text, include_kw, allow_includes, base_dir, source_name, max_depth, None)
        .map(|(lines, _)| lines)
}

/// Expand `include` directives while also recording each resolved dependency's relative path and exact file bytes.
pub fn resolve_includes_with_deps(
    text: &str,
    include_kw: &str,
    allow_includes: bool,
    base_dir: Option<&Path>,
    source_name: Option<&str>,
    max_depth: Option<usize>,
) -> Result<(Vec<SourceLine>, Vec<ResolvedDep>), DeclError> {
    let mut deps = Vec::new();
    let (lines, _) = resolve_includes_inner(
        text,
        include_kw,
        allow_includes,
        base_dir,
        source_name,
        max_depth,
        Some(&mut deps),
    )?;
    Ok((lines, deps))
}

fn resolve_includes_inner(
    text: &str,
    include_kw: &str,
    allow_includes: bool,
    base_dir: Option<&Path>,
    source_name: Option<&str>,
    max_depth: Option<usize>,
    mut deps_out: Option<&mut Vec<ResolvedDep>>,
) -> Result<(Vec<SourceLine>, ()), DeclError> {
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

    // Resume the parent after its child finishes, without a native stack frame per include.
    // The root may have no backing file, so count depth from the iterators, not active paths.
    let root_base = root_base.as_deref();
    let mut positions: HashMap<PathBuf, usize> =
        active.iter().cloned().enumerate().map(|(i, p)| (p, i)).collect();
    let mut stack = vec![split_spec_lines(text, source_name)?.into_iter()];
    let mut out = Vec::new();
    while let Some(lines) = stack.last_mut() {
        let Some(sl) = lines.next() else {
            stack.pop();
            if !stack.is_empty() {
                let path = active.pop().expect("every included file has a path");
                positions.remove(&path);
                seen_done.insert(path);
            }
            continue;
        };
        let depth = stack.len() - 1;
        let cur_file = sl.file.as_deref();
        let code = strip_line_comment(&sl.text);
        let trimmed = code.trim();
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
        if code.len() < sl.text.len() && !code.ends_with(char::is_whitespace) {
            return Err(spec_err(
                &format!("invalid '#' in {include_kw} path; separate trailing comments with whitespace"),
                Some(sl.line_no),
                cur_file,
            ));
        }
        if arg.is_empty() {
            return Err(spec_err(
                &format!("`{include_kw}` needs a file path: `{include_kw} <path>`"),
                Some(sl.line_no),
                cur_file,
            ));
        }
        let Some(cdir) = (if depth == 0 { base_dir } else { active.last().and_then(|p| p.parent()) }) else {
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
        if let Some(&idx) = positions.get(&target) {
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
        let via_symlink = if deps_out.is_some() {
            let canon_cdir = if depth == 0 {
                root_base.unwrap_or(cdir)
            } else {
                active.last().and_then(|p| p.parent()).unwrap_or(cdir)
            };
            include_arg_traverses_symlink(canon_cdir, arg)
        } else {
            false
        };
        if seen_done.contains(&target) {
            if via_symlink {
                let disp = root_base.map_or_else(
                    || target.display().to_string(),
                    |rb| relpath_display(&target, rb),
                );
                if let Some(out_deps) = deps_out.as_deref_mut() {
                    for d in out_deps.iter_mut() {
                        if d.rel_path == disp {
                            d.traversed_symlink = true;
                        }
                    }
                }
            }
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
        let raw_dep_bytes = deps_out.as_ref().map(|_| inc_bytes.clone());
        let inc_text = String::from_utf8(inc_bytes).map_err(|e| {
            cannot(format!("not UTF-8 text ({})", crate::py_text::py_utf8_reason(e.as_bytes(), &e.utf8_error())))
        })?;
        let disp = root_base.map_or_else(|| target.display().to_string(), |rb| relpath_display(&target, rb));
        if let (Some(out_deps), Some(bytes)) = (deps_out.as_deref_mut(), raw_dep_bytes) {
            out_deps.push(ResolvedDep {
                rel_path: disp.clone(),
                bytes,
                traversed_symlink: via_symlink,
            });
        }
        positions.insert(target.clone(), active.len());
        active.push(target);
        stack.push(split_spec_lines(&inc_text, Some(&disp))?.into_iter());
    }
    Ok((out, ()))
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

fn at_least_bool(bs: &[BoolExpr], m: i128, ln: Option<usize>, file: Option<&str>) -> Result<BoolExpr, DeclError> {
    if m <= 0 {
        return Ok(BoolExpr::Const(true));
    }
    if m > bs.len() as i128 {
        return Ok(BoolExpr::Const(false));
    }
    let mu = m as usize;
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
    desugar_count_i128(conds, op, target as i128, ln, file)
}

fn desugar_count_i128(
    conds: &[BoolExpr],
    op: &str,
    target: i128,
    ln: Option<usize>,
    file: Option<&str>,
) -> Result<BoolExpr, DeclError> {
    let true_cnt = conds
        .iter()
        .filter(|c| matches!(c, BoolExpr::Const(true)))
        .count() as i128;
    let rem: Vec<BoolExpr> = conds
        .iter()
        .filter(|c| !matches!(c, BoolExpr::Const(_)))
        .cloned()
        .collect();
    let k = target - true_cnt;
    let n = rem.len() as i128;
    if n == 0 {
        return Ok(BoolExpr::Const(cmp_int_domain(op, 0, k)));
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
        "<" => desugar_count_i128(&rem, "<=", k - 1, ln, file),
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
                Ok(BoolExpr::Not(Box::new(desugar_count_i128(&rem, "==", k, ln, file)?)))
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

fn parse_bracket_ref(s: &str) -> Option<(&str, &str, Option<&str>)> {
    let lb = s.find('[')?;
    let rb = s.find(']')?;
    if rb <= lb {
        return None;
    }
    let name = s[..lb].trim();
    if !is_ident(name) {
        return None;
    }
    let inner = s[lb + 1..rb].trim();
    let tail = s[rb + 1..].trim();
    if tail.is_empty() {
        Some((name, inner, None))
    } else if let Some(fname) = tail.strip_prefix('.') {
        if is_ident(fname) {
            Some((name, inner, Some(fname)))
        } else {
            None
        }
    } else {
        None
    }
}

pub fn resolve_key_token_str(
    raw: &str,
    bound_vars: &HashMap<String, BoundVar>,
    ln: Option<usize>,
    file: Option<&str>,
) -> Result<MapKey, DeclError> {
    let s = raw.trim();
    if s.is_empty() {
        return Err(spec_err("empty index key", ln, file));
    }
    if let Some(bv) = bound_vars.get(s) {
        return Ok(bv.key.clone());
    }
    if let Ok(n) = s.parse::<i64>() {
        return Ok(MapKey::Int(n));
    }
    if is_ident(s) {
        return Ok(MapKey::Label(s.to_string()));
    }
    Err(spec_err(&format!("invalid index key {s:?}"), ln, file))
}

fn parse_bracket_keys_str(
    inner: &str,
    what: &str,
    bound_vars: &HashMap<String, BoundVar>,
    decls: &[VarDecl],
    decl_idx_by_domain: &HashMap<String, usize>,
    ln: Option<usize>,
    file: Option<&str>,
) -> Result<Vec<MapKey>, DeclError> {
    let mut keys = Vec::new();
    for piece in inner.split(',') {
        let s = piece.trim();
        if !bound_vars.contains_key(s) {
            if let Some(&didx) = decl_idx_by_domain.get(s) {
                if !decls[didx].is_internal {
                    return Err(spec_err(
                        &format!(
                            "`{what}`: symbolic write/target using variable {s:?} is not supported"
                        ),
                        ln,
                        file,
                    ));
                }
            }
        }
        keys.push(resolve_key_token_str(piece, bound_vars, ln, file)?);
    }
    Ok(keys)
}

fn format_key_domain_preview(dom: &[MapKey]) -> String {
    if dom.is_empty() {
        return "()".to_string();
    }
    if let (Some(MapKey::Int(lo)), Some(MapKey::Int(hi))) = (dom.first(), dom.last()) {
        if dom.len() as i128 == (*hi as i128 - *lo as i128 + 1)
            && dom
                .iter()
                .enumerate()
                .all(|(i, k)| *k == MapKey::Int(*lo + i as i64))
        {
            return format!("{lo}..{hi}");
        }
    }
    dom.iter().map(MapKey::display).collect::<Vec<_>>().join(", ")
}

#[allow(clippy::too_many_arguments)]
pub fn resolve_target_ref_name(
    tok: &str,
    what: &str,
    pools: &HashMap<String, PoolDef>,
    maps: &HashMap<String, MapDef>,
    structs: &HashMap<String, StructDef>,
    bound_vars: &HashMap<String, BoundVar>,
    decls: &[VarDecl],
    decl_idx_by_domain: &HashMap<String, usize>,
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
    if let Some((base, inner, field_opt)) = parse_bracket_ref(tok) {
        if let Some(pool) = pools.get(base) {
            let Some(fname) = field_opt else {
                return Err(spec_err(
                    &format!("`{what}`: pool {base:?} requires `[<key>].<field>`"),
                    ln,
                    file,
                ));
            };
            let keys = parse_bracket_keys_str(
                inner,
                what,
                bound_vars,
                decls,
                decl_idx_by_domain,
                ln,
                file,
            )?;
            if keys.len() != 1 {
                return Err(spec_err(
                    &format!("`{what}`: pool {base:?} expects 1 index key, got {}", keys.len()),
                    ln,
                    file,
                ));
            }
            let Some(ki) = pool.key_index(&keys[0]) else {
                return Err(spec_err(
                    &format!(
                        "`{what}`: pool {base:?} index {} out of bounds {}",
                        keys[0].display(),
                        format_key_domain_preview(&pool.keys)
                    ),
                    ln,
                    file,
                ));
            };
            let Some((fi, _)) = pool.field_index(fname) else {
                let msg = format!(
                    "`{what}`: unknown field {fname:?} on pool {base:?}{}",
                    did_you_mean(fname, pool.fields.iter().map(|f| f.name.as_str()))
                );
                return Err(spec_err(&msg, ln, file));
            };
            return Ok(pool.cell_domain_name(ki, fi));
        }
        if let Some(m) = maps.get(base) {
            let keys = parse_bracket_keys_str(
                inner,
                what,
                bound_vars,
                decls,
                decl_idx_by_domain,
                ln,
                file,
            )?;
            if keys.len() != m.arity() {
                return Err(spec_err(
                    &format!(
                        "`{what}`: map {base:?} expects {} key(s), got {}",
                        m.arity(),
                        keys.len()
                    ),
                    ln,
                    file,
                ));
            }
            let Some(kis) = m.key_indices(&keys) else {
                let kdisp: Vec<String> = keys.iter().map(MapKey::display).collect();
                return Err(spec_err(
                    &format!("`{what}`: key [{}] out of domain for map {base:?}", kdisp.join(", ")),
                    ln,
                    file,
                ));
            };
            match (&m.value, field_opt) {
                (MapValueKind::Scalar(_, _), None) => {
                    return Ok(m.cell_domain_name(&kis, None));
                }
                (MapValueKind::Scalar(_, _), Some(fname)) => {
                    return Err(spec_err(
                        &format!("`{what}`: scalar map {base:?} has no field {fname:?}"),
                        ln,
                        file,
                    ));
                }
                (MapValueKind::Record(fields), Some(fname)) => {
                    let Some((fi, _)) = m.field_index(fname) else {
                        return Err(spec_err(
                            &format!(
                                "`{what}`: unknown field {fname:?} on map {base:?}{}",
                                did_you_mean(fname, fields.iter().map(|f| f.name.as_str()))
                            ),
                            ln,
                            file,
                        ));
                    };
                    return Ok(m.cell_domain_name(&kis, Some(fi)));
                }
                (MapValueKind::Record(_), None) => {
                    return Err(spec_err(
                        &format!("`{what}`: record-valued map {base:?} requires `[...].<field>`"),
                        ln,
                        file,
                    ));
                }
            }
        }
        let cands = pools.keys().chain(maps.keys()).map(String::as_str);
        return Err(spec_err(
            &format!("`{what}`: unknown pool/map {base:?}{}", did_you_mean(base, cands)),
            ln,
            file,
        ));
    }
    if let Some((vname, fname)) = tok.split_once('.') {
        if !tok.contains('[') && is_ident(vname) && is_ident(fname) {
            if let Some(st) = structs.get(vname) {
                let Some((fi, _)) = st.field_index(fname) else {
                    return Err(spec_err(
                        &format!(
                            "`{what}`: unknown field {fname:?} on struct {vname:?}{}",
                            did_you_mean(fname, st.fields.iter().map(|f| f.name.as_str()))
                        ),
                        ln,
                        file,
                    ));
                };
                return Ok(st.field_domain_name(fi));
            }
            if let Some(bv) = bound_vars.get(vname) {
                match &bv.source {
                    BoundSource::Pool(pname) => {
                        let pool = &pools[pname];
                        let Some((fi, _)) = pool.field_index(fname) else {
                            let msg = format!(
                                "`{what}`: unknown field {fname:?} on pool {pname:?}{}",
                                did_you_mean(fname, pool.fields.iter().map(|f| f.name.as_str()))
                            );
                            return Err(spec_err(&msg, ln, file));
                        };
                        return Ok(pool.cell_domain_name(bv.key_idx, fi));
                    }
                    BoundSource::Map(mname) => {
                        return Err(spec_err(
                            &format!(
                                "`{what}`: bound key variable {vname:?} cannot use `{vname}.{fname}`; use `{mname}[{vname}].{fname}`"
                            ),
                            ln,
                            file,
                        ));
                    }
                }
            }
            return Err(spec_err(
                &format!("`{what}`: unknown struct or bound variable {vname:?}"),
                ln,
                file,
            ));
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
    pub maps: &'a HashMap<String, MapDef>,
    pub structs: &'a HashMap<String, StructDef>,
    pub expr_macros: &'a HashMap<String, ExprMacro>,
    pub pools_enabled: bool,
    pub queues_enabled: bool,
    pub bags_enabled: bool,
    pub maps_enabled: bool,
    pub sequences: &'a [SequenceDef],
    pub expr_macro_overrides: &'a HashMap<String, bool>,
}

pub struct ExprResult {
    pub expr: BoolExpr,
    pub modified_xry: HashSet<String>,
    pub next_containers: HashSet<String>,
    pub sym_writes: Vec<SymWriteTarget>,
    pub concrete_modified_cells: Vec<String>,
    pub used_expr_macros: Vec<String>,
}

/// Target resolved for a structured clause (`set`/`clear`/`inc`/`dec`/`reset`/`havoc`/`insert`/`remove`).
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum ResolvedTargetRef {
    Concrete(String),
    Sym(SymLookup),
}

pub fn validate_macro_args(
    mname: &str,
    params: &[PropertyParam],
    distinct_params: &[(String, String)],
    raw_args: &[String],
    env: &ParseExprEnv<'_>,
    bound_vars: &HashMap<String, BoundVar>,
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
            let dn = resolve_target_ref_name(
                arg,
                mname,
                env.pools,
                env.maps,
                env.structs,
                bound_vars,
                env.decls,
                env.decl_idx_by_domain,
                ln,
                file,
            )?;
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
            "enum_value" => {
                if !is_ident(arg) || arg.contains("__") {
                    return Err(ExprErr::spec(
                        format!(
                            "`{mname}` enum_value {arg:?} must be a valid identifier without '__'"
                        ),
                        ln,
                        file,
                    ));
                }
                let mut all_vals: Vec<&str> = Vec::new();
                let mut seen: HashSet<&str> = HashSet::new();
                for d in env
                    .decls
                    .iter()
                    .filter(|v| v.kind == VarKind::Enum && !v.is_internal)
                {
                    if let VarValues::Strings(vs) = &d.values {
                        for val in vs {
                            if seen.insert(val.as_str()) {
                                all_vals.push(val.as_str());
                            }
                        }
                    }
                }
                if !seen.contains(arg.as_str()) {
                    return Err(ExprErr::spec(
                        format!(
                            "`{mname}`: unknown enum value {arg:?}{}",
                            did_you_mean(arg, all_vals.into_iter())
                        ),
                        ln,
                        file,
                    ));
                }
                subs.insert(p.name.clone(), arg.clone());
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
                    if let Some((pname, inner, None)) = parse_bracket_ref(arg) {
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
                        let keys = parse_bracket_keys_str(
                            inner,
                            mname,
                            bound_vars,
                            env.decls,
                            env.decl_idx_by_domain,
                            ln,
                            file,
                        )?;
                        if keys.len() != 1 || pool.key_index(&keys[0]).is_none() {
                            return Err(ExprErr::spec(
                                format!(
                                    "`{mname}`: pool {pname:?} index {inner} out of bounds {}",
                                    format_key_domain_preview(&pool.keys)
                                ),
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
            "map" => {
                if !env.maps.contains_key(arg) {
                    return Err(ExprErr::spec(
                        format!(
                            "`{mname}`: unknown map {arg:?}{}",
                            did_you_mean(arg, env.maps.keys().map(String::as_str))
                        ),
                        ln,
                        file,
                    ));
                }
                subs.insert(p.name.clone(), arg.clone());
            }
            "set" => {
                if !env.maps.get(arg).map_or(false, |m| m.is_set) {
                    let cands = env.maps.values().filter(|m| m.is_set).map(|m| m.name.as_str());
                    return Err(ExprErr::spec(
                        format!("`{mname}`: unknown set {arg:?}{}", did_you_mean(arg, cands)),
                        ln,
                        file,
                    ));
                }
                subs.insert(p.name.clone(), arg.clone());
            }
            "struct" => {
                if !env.structs.contains_key(arg) {
                    return Err(ExprErr::spec(
                        format!(
                            "`{mname}`: unknown struct {arg:?}{}",
                            did_you_mean(arg, env.structs.keys().map(String::as_str))
                        ),
                        ln,
                        file,
                    ));
                }
                subs.insert(p.name.clone(), arg.clone());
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
                if let Err(mut e) = parse_expr_fn(arg, mname) {
                    if e.decl.message.contains("requires `== <value>` or `!= <value>`")
                        && !e.decl.message.contains("type = \"enum\"")
                    {
                        e.decl.message.push_str(&format!(
                            " (hint: macro `{mname}` parameter `{}` has type = \"expr\", which expects a boolean expression; to pass an enum variable, use type = \"enum\")",
                            p.name
                        ));
                    }
                    return Err(e);
                }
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
    bound_vars: &HashMap<String, BoundVar>,
    fresh_bv_counter: &mut usize,
    all_existing_syms: &HashSet<String>,
) -> Result<ExprResult, ExprErr> {
    let mut quant_expansion: u64 = 0;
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
        0,
        1,
        &mut quant_expansion,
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
    bound_vars: &HashMap<String, BoundVar>,
    macro_stack: &[String],
    fresh_bv_counter: &mut usize,
    all_existing_syms: &HashSet<String>,
    depth_base: usize,
    quant_depth: usize,
    quant_product: usize,
    quant_expansion: &mut u64,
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
        quant_depth,
        quant_product,
        quant_expansion,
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
        sym_writes: Vec::new(),
        concrete_modified_cells: Vec::new(),
        used_expr_macros: Vec::new(),
        fresh_bv_counter,
        existing_idents: existing,
    };
    let expr = p.parse_full()?;
    Ok(ExprResult {
        expr,
        modified_xry: p.modified_xry,
        next_containers: p.next_containers,
        sym_writes: p.sym_writes,
        concrete_modified_cells: p.concrete_modified_cells,
        used_expr_macros: p.used_expr_macros,
    })
}

/// An integer state expression in a command-line obligation (no next state or actor).
pub fn parse_state_integer(raw: &str, env: &ParseExprEnv<'_>) -> Result<IntExpr, ExprErr> {
    let toks = tokenize_expr(raw, None, None)?;
    let nesting = check_nesting(&toks, 0, None, None)?;
    let mut quant_expansion: u64 = 0;
    let mut p = ParserState {
        raw,
        toks,
        pos: 0,
        depth: 0,
        nesting,
        quant_depth: 0,
        quant_product: 1,
        quant_expansion: &mut quant_expansion,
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
        sym_writes: Vec::new(),
        concrete_modified_cells: Vec::new(),
        used_expr_macros: Vec::new(),
        fresh_bv_counter: &mut 0,
        existing_idents: HashSet::new(),
    };
    let value = p.parse_int_expr()?;
    if p.pos != p.toks.len() {
        return Err(p.err(format!("unexpected trailing token in integer expression {raw:?}")));
    }
    if int_expr_has_sym_lookup(&value) {
        return Err(p.err("symbolic indexing is not supported in standalone integer expressions"));
    }
    Ok(value)
}

fn int_expr_has_sym_lookup(e: &IntExpr) -> bool {
    match e {
        IntExpr::Const(_) | IntExpr::Var { .. } => false,
        IntExpr::SymLookup(_) => true,
        IntExpr::Neg(sub) => int_expr_has_sym_lookup(sub),
        IntExpr::Bin { lhs, rhs, .. } => {
            int_expr_has_sym_lookup(lhs) || int_expr_has_sym_lookup(rhs)
        }
    }
}

fn collect_int_sym_axes(e: &IntExpr, axes: &mut Vec<SymIndexAxis>) {
    match e {
        IntExpr::Const(_) | IntExpr::Var { .. } => {}
        IntExpr::SymLookup(lk) => {
            for ax in &lk.axes {
                if !axes.iter().any(|existing| existing.var == ax.var) {
                    axes.push(ax.clone());
                }
            }
        }
        IntExpr::Neg(sub) => collect_int_sym_axes(sub, axes),
        IntExpr::Bin { lhs, rhs, .. } => {
            collect_int_sym_axes(lhs, axes);
            collect_int_sym_axes(rhs, axes);
        }
    }
}

fn collect_int_branch_vars(
    e: &IntExpr,
    env: &ParseExprEnv<'_>,
    seen_vars: &mut Vec<(bool, String)>,
    sym_cell_widths: &mut Vec<usize>,
    has_arith: &mut bool,
) {
    match e {
        IntExpr::Const(_) => {}
        IntExpr::Var { name, is_next } => {
            let key = (*is_next, name.clone());
            if !seen_vars.contains(&key) {
                seen_vars.push(key);
            }
        }
        IntExpr::SymLookup(lk) => {
            let didx = env.decl_idx_by_domain[&lk.cells[0]];
            if let VarValues::Ints(ref vals) = env.decls[didx].values {
                sym_cell_widths.push(vals.len());
            }
        }
        IntExpr::Neg(sub) => {
            *has_arith = true;
            collect_int_branch_vars(sub, env, seen_vars, sym_cell_widths, has_arith);
        }
        IntExpr::Bin { lhs, rhs, .. } => {
            *has_arith = true;
            collect_int_branch_vars(lhs, env, seen_vars, sym_cell_widths, has_arith);
            collect_int_branch_vars(rhs, env, seen_vars, sym_cell_widths, has_arith);
        }
    }
}

fn checked_axes_product(axes: &[SymIndexAxis], ctx: &str) -> Result<usize, ExprErr> {
    let mut prod: usize = 1;
    for ax in axes {
        match prod.checked_mul(ax.values.len()) {
            Some(n) if n <= MAX_SYM_INDEX_PRODUCT => prod = n,
            _ => {
                return Err(DeclError::limit(format!(
                    "symbolic index Cartesian product exceeds limit ({MAX_SYM_INDEX_PRODUCT}) in {ctx}"
                ))
                .into());
            }
        }
    }
    Ok(prod)
}

enum RawKeyArg {
    Const(MapKey),
    Ident(String),
}

enum ResolvedKeyArg {
    Const(MapKey),
    Sym { var_name: String, decl_idx: usize },
}

enum TargetRef {
    Decl(usize),
    SymBool(SymLookup),
    SymEnum(SymLookup, Vec<String>),
    SymInt(SymLookup),
    QueueEmpty(String),
    QueueFull(String),
    QueueHead(String),
    QueueContains(String, String),
    BagEmpty(String),
    BagFull(String),
    BagHas(String, String),
    SetEmpty(String),
    SetFull(String),
    MapWhole(String),
    SequencePc(usize),
}

const MAX_EXPR_DEPTH: usize = 256;

struct ParserState<'a, 'b> {
    raw: &'a str,
    toks: Vec<Tok>,
    pos: usize,
    depth: usize,
    /// Nesting depth of these tokens plus that of the expressions calling this macro body.
    nesting: usize,
    quant_depth: usize,
    quant_product: usize,
    quant_expansion: &'b mut u64,
    ln: Option<usize>,
    file: Option<&'a str>,
    where_ctx: &'a str,
    env: &'a ParseExprEnv<'a>,
    allow_next: bool,
    allow_actor: bool,
    bound_vars: HashMap<String, BoundVar>,
    macro_stack: Vec<String>,
    modified_xry: HashSet<String>,
    next_containers: HashSet<String>,
    sym_writes: Vec<SymWriteTarget>,
    concrete_modified_cells: Vec<String>,
    used_expr_macros: Vec<String>,
    fresh_bv_counter: &'b mut usize,
    existing_idents: HashSet<String>,
}

impl<'a, 'b> ParserState<'a, 'b> {
    fn record_concrete_mod(&mut self, domain_name: &str) {
        if let Some(&idx) = self.env.decl_idx_by_domain.get(domain_name) {
            self.modified_xry
                .insert(self.env.decls[idx].xry_name.clone());
            if !self.concrete_modified_cells.iter().any(|c| c == domain_name) {
                self.concrete_modified_cells.push(domain_name.to_string());
            }
        }
    }

    fn record_sym_write(&mut self, lookup: &SymLookup) {
        if lookup.is_next {
            self.sym_writes.push(SymWriteTarget {
                display: lookup.display.clone(),
                axes: lookup.axes.clone(),
                cells: lookup.cells.clone(),
            });
        }
    }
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

    fn enum_cmp_err(&self, disp: &str, next_kind: Option<TokKind>) -> ExprErr {
        let base = format!("`{disp}` requires `== <value>` or `!= <value>`");
        let msg = if matches!(next_kind, Some(TokKind::RParen)) {
            format!(
                "{base} (hint: enum variables cannot be parenthesized on their own; in [exprs.*] / [properties.*] macros, use type = \"enum\" instead of type = \"expr\")"
            )
        } else {
            base
        };
        self.err(msg)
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

        let res = if let Some(bv) = self.bound_vars.get(&base).cloned() {
            match bv.source {
                BoundSource::Pool(pname) => {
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
                    let Some((fi, _)) = pool.field_index(&ft.text) else {
                        return Err(self.err(format!(
                            "unknown field {:?} on pool {pname:?}{}",
                            ft.text,
                            did_you_mean(&ft.text, pool.fields.iter().map(|f| f.name.as_str()))
                        )));
                    };
                    let dn = pool.cell_domain_name(bv.key_idx, fi);
                    TargetRef::Decl(self.env.decl_idx_by_domain[&dn])
                }
                BoundSource::Map(mname) => {
                    return Err(self.err(format!(
                        "bound key variable {base:?} cannot be used as a state variable; index `{mname}[{base}]` instead"
                    )));
                }
            }
        } else if let Some(st) = self.env.structs.get(&base) {
            if self.peek(0).map_or(true, |t| t.kind != TokKind::Dot) {
                return Err(self.err(format!("struct {base:?} requires `.<field>`")));
            }
            self.pop();
            let Some(ft) = self.peek(0).cloned() else {
                return Err(self.err(format!("expected field name after `{base}.`")));
            };
            if ft.kind != TokKind::Ident {
                return Err(self.err(format!("expected field name after `{base}.`")));
            }
            self.pop();
            let Some((fi, _)) = st.field_index(&ft.text) else {
                return Err(self.err(format!(
                    "unknown field {:?} on struct {base:?}{}",
                    ft.text,
                    did_you_mean(&ft.text, st.fields.iter().map(|f| f.name.as_str()))
                )));
            };
            let dn = st.field_domain_name(fi);
            TargetRef::Decl(self.env.decl_idx_by_domain[&dn])
        } else if let Some(pool) = self.env.pools.get(&base) {
            if self.peek(0).map_or(true, |t| t.kind != TokKind::LBrack) {
                return Err(self.err(format!("pool {base:?} requires `[<index>].<field>`")));
            }
            let ctx = format!("pool {base:?}");
            let raw_keys = self.parse_raw_bracket_key_list(&ctx)?;
            if raw_keys.len() != 1 {
                return Err(self.err(format!(
                    "pool {base:?} expects 1 index key, got {}",
                    raw_keys.len()
                )));
            }
            let resolved = self.resolve_key_args(
                &raw_keys,
                std::slice::from_ref(&pool.keys),
                &ctx,
                is_next,
                true,
            )?;
            let is_sym = resolved.iter().any(|r| matches!(r, ResolvedKeyArg::Sym { .. }));
            let key_disp = match &resolved[0] {
                ResolvedKeyArg::Const(k) => k.display(),
                ResolvedKeyArg::Sym { var_name, .. } => var_name.clone(),
            };
            if self.peek(0).map_or(true, |t| t.kind != TokKind::Dot) {
                return Err(self.err(format!("expected `.<field>` after `{base}[{key_disp}]`")));
            }
            self.pop();
            let Some(ft) = self.peek(0).cloned() else {
                return Err(self.err(format!("expected field name after `{base}[{key_disp}].`")));
            };
            if ft.kind != TokKind::Ident {
                return Err(self.err(format!("expected field name after `{base}[{key_disp}].`")));
            }
            self.pop();
            let Some((fi, _)) = pool.field_index(&ft.text) else {
                return Err(self.err(format!(
                    "unknown field {:?} on pool {base:?}{}",
                    ft.text,
                    did_you_mean(&ft.text, pool.fields.iter().map(|f| f.name.as_str()))
                )));
            };
            if !is_sym {
                let ResolvedKeyArg::Const(ref key) = resolved[0] else {
                    unreachable!()
                };
                let Some(ki) = pool.key_index(key) else {
                    return Err(self.err(format!(
                        "pool {base:?} index {} out of bounds {}",
                        key.display(),
                        format_key_domain_preview(&pool.keys)
                    )));
                };
                let dn = pool.cell_domain_name(ki, fi);
                TargetRef::Decl(self.env.decl_idx_by_domain[&dn])
            } else {
                let display = format!("{base}[{key_disp}].{}", ft.text);
                let lookup = self.build_sym_lookup(
                    display,
                    &resolved,
                    std::slice::from_ref(&pool.keys),
                    &ctx,
                    is_next,
                    |kis| pool.cell_domain_name(kis[0], fi),
                )?;
                self.target_ref_from_sym_lookup(lookup)
            }
        } else if let Some(m) = self.env.maps.get(&base) {
            if self.peek(0).map_or(false, |t| t.kind == TokKind::LBrack) {
                let ctx = format!("map {base:?}");
                let raw_keys = self.parse_raw_bracket_key_list(&ctx)?;
                if raw_keys.len() != m.arity() {
                    return Err(self.err(format!(
                        "map {base:?} expects {} key(s), got {}",
                        m.arity(),
                        raw_keys.len()
                    )));
                }
                let resolved = self.resolve_key_args(
                    &raw_keys,
                    &m.key_domains,
                    &ctx,
                    is_next,
                    true,
                )?;
                let is_sym = resolved.iter().any(|r| matches!(r, ResolvedKeyArg::Sym { .. }));
                let field_opt: Option<(usize, String)> = match &m.value {
                    MapValueKind::Scalar(_, _) => {
                        if self.peek(0).map_or(false, |t| t.kind == TokKind::Dot) {
                            return Err(self.err(format!("scalar map {base:?} cell has no fields")));
                        }
                        None
                    }
                    MapValueKind::Record(fields) => {
                        if self.peek(0).map_or(true, |t| t.kind != TokKind::Dot) {
                            return Err(self.err(format!(
                                "record-valued map {base:?} requires `[...].<field>`"
                            )));
                        }
                        self.pop();
                        let Some(ft) = self.peek(0).cloned() else {
                            return Err(self.err(format!("expected field name after `{base}[...].`")));
                        };
                        if ft.kind != TokKind::Ident {
                            return Err(self.err(format!("expected field name after `{base}[...].`")));
                        }
                        self.pop();
                        let Some((fi, _)) = m.field_index(&ft.text) else {
                            return Err(self.err(format!(
                                "unknown field {:?} on map {base:?}{}",
                                ft.text,
                                did_you_mean(&ft.text, fields.iter().map(|f| f.name.as_str()))
                            )));
                        };
                        Some((fi, ft.text))
                    }
                };
                if !is_sym {
                    let keys: Vec<MapKey> = resolved
                        .into_iter()
                        .map(|r| match r {
                            ResolvedKeyArg::Const(k) => k,
                            ResolvedKeyArg::Sym { .. } => unreachable!(),
                        })
                        .collect();
                    let Some(kis) = m.key_indices(&keys) else {
                        let kdisp: Vec<String> = keys.iter().map(MapKey::display).collect();
                        return Err(self.err(format!(
                            "key [{}] out of domain for map {base:?}",
                            kdisp.join(", ")
                        )));
                    };
                    let dn = m.cell_domain_name(&kis, field_opt.as_ref().map(|(fi, _)| *fi));
                    TargetRef::Decl(self.env.decl_idx_by_domain[&dn])
                } else {
                    let arg_disps: Vec<String> = resolved
                        .iter()
                        .map(|r| match r {
                            ResolvedKeyArg::Const(k) => k.display(),
                            ResolvedKeyArg::Sym { var_name, .. } => var_name.clone(),
                        })
                        .collect();
                    let display = match &field_opt {
                        Some((_, fname)) => format!("{base}[{}].{fname}", arg_disps.join(",")),
                        None => format!("{base}[{}]", arg_disps.join(",")),
                    };
                    let fi_opt = field_opt.as_ref().map(|(fi, _)| *fi);
                    let lookup = self.build_sym_lookup(
                        display,
                        &resolved,
                        &m.key_domains,
                        &ctx,
                        is_next,
                        |kis| m.cell_domain_name(kis, fi_opt),
                    )?;
                    self.target_ref_from_sym_lookup(lookup)
                }
            } else if m.is_set && self.peek(0).map_or(false, |t| t.kind == TokKind::Dot) {
                self.pop();
                let Some(at) = self.peek(0).cloned() else {
                    return Err(self.err(format!("expected attribute after `{base}.`")));
                };
                if at.kind != TokKind::Ident {
                    return Err(self.err(format!("expected attribute after `{base}.`")));
                }
                self.pop();
                match at.text.as_str() {
                    "empty" => TargetRef::SetEmpty(base),
                    "full" => TargetRef::SetFull(base),
                    "has" => {
                        if self.peek(0).map_or(true, |t| t.kind != TokKind::LParen) {
                            return Err(self.err(format!(
                                "`{base}.has` requires parentheses: `{base}.has(<key>)`"
                            )));
                        }
                        self.pop();
                        let ctx = format!("`{base}.has(...)`");
                        let raw_key = self.parse_raw_key_arg(&ctx)?;
                        if self.peek(0).map_or(true, |t| t.kind != TokKind::RParen) {
                            return Err(self.err(format!("expected ')' closing `{base}.has(...)`")));
                        }
                        self.pop();
                        let resolved = self.resolve_key_args(
                            &[raw_key],
                            &m.key_domains,
                            &ctx,
                            is_next,
                            true,
                        )?;
                        match &resolved[0] {
                            ResolvedKeyArg::Const(key) => {
                                let Some(kis) = m.key_indices(&[key.clone()]) else {
                                    return Err(self.err(format!(
                                        "unknown key {} for set {base:?} (domain: {})",
                                        key.display(),
                                        format_key_domain_preview(&m.key_domains[0])
                                    )));
                                };
                                let dn = m.cell_domain_name(&kis, None);
                                TargetRef::Decl(self.env.decl_idx_by_domain[&dn])
                            }
                            ResolvedKeyArg::Sym { var_name, .. } => {
                                let display = format!("{base}.has({var_name})");
                                let lookup = self.build_sym_lookup(
                                    display,
                                    &resolved,
                                    &m.key_domains,
                                    &ctx,
                                    is_next,
                                    |kis| m.cell_domain_name(kis, None),
                                )?;
                                self.target_ref_from_sym_lookup(lookup)
                            }
                        }
                    }
                    other => {
                        return Err(self.err(format!(
                            "unknown set attribute `{base}.{other}`{}",
                            did_you_mean(other, ["has", "empty", "full"])
                        )));
                    }
                }
            } else if (!had_parens || self.peek(0).map_or(false, |t| t.kind == TokKind::RParen))
                && self
                    .peek(usize::from(had_parens))
                    .map_or(false, |t| t.kind == TokKind::Op && matches!(t.text.as_str(), "==" | "!="))
            {
                TargetRef::MapWhole(base)
            } else if m.is_set {
                return Err(self.err(format!(
                    "set {base:?} requires `.has(<key>)`, `.empty`, `.full`, `[<key>]`, or `==`/`!=`"
                )));
            } else {
                return Err(self.err(format!(
                    "map {base:?} requires `[<key>...]` or `==`/`!=`"
                )));
            }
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
        } else if let Some(seq_idx) = self.env.sequences.iter().position(|s| s.name == base) {
            if self.peek(0).map_or(true, |t| t.kind != TokKind::Dot) {
                return Err(self.err(format!(
                    "sequence {base:?} requires `.pc` (`{base}.pc == at_<step>` or `{base}.pc == done`)"
                )));
            }
            self.pop();
            let Some(at) = self.peek(0).cloned() else {
                return Err(self.err(format!("expected `pc` after `{base}.`")));
            };
            if at.kind != TokKind::Ident || at.text != "pc" {
                return Err(self.err(format!(
                    "unknown sequence attribute `{base}.{}`; only `.pc` is supported",
                    at.text
                )));
            }
            self.pop();
            if is_next {
                return Err(self.err(format!(
                    "write/next reference to sequence PC `{base}.pc` is forbidden"
                )));
            }
            TargetRef::SequencePc(seq_idx)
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
                    for k in self.env.maps.keys() { cands.push(k.as_str()); }
                    for k in self.env.structs.keys() { cands.push(k.as_str()); }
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

    fn parse_raw_key_arg(&mut self, ctx: &str) -> Result<RawKeyArg, ExprErr> {
        if self
            .peek(0)
            .map_or(false, |t| t.kind == TokKind::Ident && t.text == "next")
            && self
                .peek(1)
                .map_or(false, |n| n.kind == TokKind::Dot || n.kind == TokKind::LParen)
        {
            return Err(self.err(format!(
                "symbolic index cannot use `next.` / `next(...)` in {ctx}"
            )));
        }
        let mut neg = false;
        if self.peek(0).map_or(false, |t| t.kind == TokKind::Op && t.text == "-") {
            neg = true;
            self.pop();
        }
        let Some(tok) = self.peek(0).cloned() else {
            return Err(self.err(format!("expected key in {ctx}, got '<eof>'")));
        };
        if tok.kind == TokKind::Int {
            self.pop();
            if self.peek(0).map_or(false, |n| n.kind == TokKind::Op) {
                return Err(self.err(format!(
                    "arithmetic index expression is not supported in {ctx}"
                )));
            }
            let iv = parse_signed_i64(&tok.text, neg)
                .ok_or_else(|| self.err(format!("integer overflow in {ctx}")))?;
            return Ok(RawKeyArg::Const(MapKey::Int(iv)));
        }
        if neg {
            return Err(self.err(format!(
                "arithmetic/negated index expression is not supported in {ctx}"
            )));
        }
        if tok.kind == TokKind::Ident {
            self.pop();
            if let Some(nxt) = self.peek(0) {
                if nxt.kind == TokKind::Op {
                    return Err(self.err(format!(
                        "arithmetic index expression is not supported in {ctx}"
                    )));
                }
                if nxt.kind == TokKind::LBrack {
                    return Err(self.err(format!(
                        "nested map indexing is not supported in {ctx}"
                    )));
                }
                if nxt.kind == TokKind::Dot {
                    return Err(self.err(format!(
                        "dotted/field expression is not supported as index in {ctx}"
                    )));
                }
                if nxt.kind == TokKind::LParen {
                    return Err(self.err(format!(
                        "call expression is not supported as index in {ctx}"
                    )));
                }
            }
            if let Some(bv) = self.bound_vars.get(&tok.text) {
                return Ok(RawKeyArg::Const(bv.key.clone()));
            }
            return Ok(RawKeyArg::Ident(tok.text));
        }
        Err(self.err(format!(
            "expected constant key, bound variable, or index variable in {ctx}, got {:?}",
            tok.text
        )))
    }

    fn parse_raw_bracket_key_list(&mut self, ctx: &str) -> Result<Vec<RawKeyArg>, ExprErr> {
        if self.peek(0).map_or(true, |t| t.kind != TokKind::LBrack) {
            return Err(self.err(format!("expected '[' in {ctx}")));
        }
        self.pop();
        let mut keys = Vec::new();
        loop {
            keys.push(self.parse_raw_key_arg(ctx)?);
            let Some(nxt) = self.peek(0).cloned() else {
                return Err(self.err(format!("expected ']' in {ctx}")));
            };
            if nxt.kind == TokKind::Comma {
                self.pop();
            } else if nxt.kind == TokKind::RBrack {
                self.pop();
                break;
            } else {
                return Err(self.err(format!(
                    "expected ',' or ']' in {ctx}, got {:?}",
                    nxt.text
                )));
            }
        }
        Ok(keys)
    }

    fn resolve_key_args(
        &self,
        raw_args: &[RawKeyArg],
        key_domains: &[Vec<MapKey>],
        ctx: &str,
        _is_next_owner: bool,
        allow_symbolic: bool,
    ) -> Result<Vec<ResolvedKeyArg>, ExprErr> {
        let mut out = Vec::with_capacity(raw_args.len());
        for (raw, dom) in raw_args.iter().zip(key_domains.iter()) {
            match raw {
                RawKeyArg::Const(k) => out.push(ResolvedKeyArg::Const(k.clone())),
                RawKeyArg::Ident(name) => {
                    let in_dom_label = dom
                        .iter()
                        .any(|k| matches!(k, MapKey::Label(s) if s == name));
                    let decl_opt = self
                        .env
                        .decl_idx_by_domain
                        .get(name)
                        .copied()
                        .filter(|&i| !self.env.decls[i].is_internal);
                    if in_dom_label && decl_opt.is_some() {
                        return Err(self.err(format!(
                            "ambiguous index {name:?} in {ctx}: matches both a declared variable and a key label"
                        )));
                    }
                    if in_dom_label {
                        out.push(ResolvedKeyArg::Const(MapKey::Label(name.clone())));
                    } else if let Some(didx) = decl_opt {
                        if !allow_symbolic {
                            return Err(self.err(format!(
                                "symbolic index variable {name:?} is not supported in {ctx}"
                            )));
                        }
                        if !self.env.maps_enabled {
                            return Err(self.err(format!(
                                "symbolic indexing with variable {name:?} requires `features.maps = true` in {ctx}"
                            )));
                        }
                        let decl = &self.env.decls[didx];
                        let is_label_axis =
                            dom.first().map_or(false, |k| matches!(k, MapKey::Label(_)));
                        if is_label_axis {
                            match decl.kind {
                                VarKind::Enum => {
                                    let VarValues::Strings(ref evals) = decl.values else {
                                        unreachable!()
                                    };
                                    let exact = evals.len() == dom.len()
                                        && evals.iter().zip(dom.iter()).all(
                                            |(ev, mk)| matches!(mk, MapKey::Label(l) if l == ev),
                                        );
                                    if !exact {
                                        return Err(self.err(format!(
                                            "enum index variable {name:?} values ({}) do not match key domain ({}) of {ctx}",
                                            evals.join(", "),
                                            format_key_domain_preview(dom),
                                        )));
                                    }
                                }
                                VarKind::Flag | VarKind::Var => {
                                    return Err(self.err(format!(
                                        "boolean variable {name:?} cannot be used as a symbolic index in {ctx}"
                                    )));
                                }
                                VarKind::Int | VarKind::Counter => {
                                    return Err(self.err(format!(
                                        "integer variable {name:?} cannot index label-keyed {ctx}"
                                    )));
                                }
                                other => {
                                    return Err(self.err(format!(
                                        "variable {name:?} of kind `{}` cannot be used as a symbolic index in {ctx}",
                                        other.as_str()
                                    )));
                                }
                            }
                        } else {
                            match decl.kind {
                                VarKind::Int | VarKind::Counter => {
                                    let VarValues::Ints(ref ivals) = decl.values else {
                                        unreachable!()
                                    };
                                    let all_in =
                                        ivals.iter().all(|&v| dom.contains(&MapKey::Int(v)));
                                    if !all_in {
                                        return Err(self.err(format!(
                                            "integer index variable {name:?} range {}..{} is out of range for key domain {} of {ctx}",
                                            ivals[0],
                                            ivals.last().unwrap(),
                                            format_key_domain_preview(dom),
                                        )));
                                    }
                                }
                                VarKind::Flag | VarKind::Var => {
                                    return Err(self.err(format!(
                                        "boolean variable {name:?} cannot be used as a symbolic index in {ctx}"
                                    )));
                                }
                                VarKind::Enum => {
                                    return Err(self.err(format!(
                                        "enum variable {name:?} cannot index integer-keyed {ctx}"
                                    )));
                                }
                                other => {
                                    return Err(self.err(format!(
                                        "variable {name:?} of kind `{}` cannot be used as a symbolic index in {ctx}",
                                        other.as_str()
                                    )));
                                }
                            }
                        }
                        out.push(ResolvedKeyArg::Sym {
                            var_name: decl.domain_name.clone(),
                            decl_idx: didx,
                        });
                    } else {
                        out.push(ResolvedKeyArg::Const(MapKey::Label(name.clone())));
                    }
                }
            }
        }
        Ok(out)
    }

    fn build_sym_lookup<F>(
        &self,
        display: String,
        resolved: &[ResolvedKeyArg],
        key_domains: &[Vec<MapKey>],
        ctx: &str,
        is_next: bool,
        mut cell_name_fn: F,
    ) -> Result<SymLookup, ExprErr>
    where
        F: FnMut(&[usize]) -> String,
    {
        // Validate any constant axes are within domain before building the table.
        let mut const_kidx: Vec<Option<usize>> = Vec::with_capacity(resolved.len());
        for (arg, dom) in resolved.iter().zip(key_domains.iter()) {
            match arg {
                ResolvedKeyArg::Const(k) => {
                    let Some(ki) = dom.iter().position(|x| x == k) else {
                        return Err(self.err(format!(
                            "key {} out of domain ({}) for {ctx}",
                            k.display(),
                            format_key_domain_preview(dom)
                        )));
                    };
                    const_kidx.push(Some(ki));
                }
                ResolvedKeyArg::Sym { .. } => const_kidx.push(None),
            }
        }

        let mut axes: Vec<SymIndexAxis> = Vec::new();
        let mut var_to_axis: HashMap<String, usize> = HashMap::new();
        for arg in resolved {
            if let ResolvedKeyArg::Sym { var_name, decl_idx } = arg {
                if !var_to_axis.contains_key(var_name) {
                    let decl = &self.env.decls[*decl_idx];
                    let values: Vec<SymIndexVal> = match &decl.values {
                        VarValues::Strings(vs) => {
                            vs.iter().cloned().map(SymIndexVal::Enum).collect()
                        }
                        VarValues::Ints(vs) => vs.iter().copied().map(SymIndexVal::Int).collect(),
                        VarValues::Empty => unreachable!("validated non-bool index var"),
                    };
                    var_to_axis.insert(var_name.clone(), axes.len());
                    axes.push(SymIndexAxis {
                        var: var_name.clone(),
                        values,
                    });
                }
            }
        }

        let total = checked_axes_product(&axes, ctx)?;
        let mut cells = Vec::with_capacity(total);
        let mut tuple_idx = vec![0usize; axes.len()];
        for _ in 0..total {
            let mut kis = Vec::with_capacity(resolved.len());
            for (j, (arg, dom)) in resolved.iter().zip(key_domains.iter()).enumerate() {
                match arg {
                    ResolvedKeyArg::Const(_) => kis.push(const_kidx[j].unwrap()),
                    ResolvedKeyArg::Sym { var_name, .. } => {
                        let ax_i = var_to_axis[var_name];
                        let val = &axes[ax_i].values[tuple_idx[ax_i]];
                        let mk = match val {
                            SymIndexVal::Enum(s) => MapKey::Label(s.clone()),
                            SymIndexVal::Int(n) => MapKey::Int(*n),
                        };
                        let ki = dom
                            .iter()
                            .position(|x| x == &mk)
                            .expect("validated index value must be in key domain");
                        kis.push(ki);
                    }
                }
            }
            cells.push(cell_name_fn(&kis));
            // Increment row-major counter
            for p in (0..axes.len()).rev() {
                tuple_idx[p] += 1;
                if tuple_idx[p] < axes[p].values.len() {
                    break;
                }
                tuple_idx[p] = 0;
            }
        }
        Ok(SymLookup {
            display,
            axes,
            cells,
            is_next,
        })
    }

    fn target_ref_from_sym_lookup(&self, lookup: SymLookup) -> TargetRef {
        let first_idx = self.env.decl_idx_by_domain[&lookup.cells[0]];
        let decl = &self.env.decls[first_idx];
        match decl.kind {
            VarKind::Flag | VarKind::Var => TargetRef::SymBool(lookup),
            VarKind::Enum => {
                let VarValues::Strings(ref vs) = decl.values else {
                    unreachable!()
                };
                TargetRef::SymEnum(lookup, vs.clone())
            }
            VarKind::Counter | VarKind::Int => TargetRef::SymInt(lookup),
            _ => unreachable!("map/pool cell must be bool, enum, or int"),
        }
    }

    fn parse_single_key(&mut self, ctx: &str) -> Result<MapKey, ExprErr> {
        let mut neg = false;
        if self.peek(0).map_or(false, |t| t.kind == TokKind::Op && t.text == "-") {
            neg = true;
            self.pop();
        }
        let Some(tok) = self.peek(0).cloned() else {
            return Err(self.err(format!("expected key in {ctx}, got '<eof>'")));
        };
        if tok.kind == TokKind::Int {
            self.pop();
            let iv = parse_signed_i64(&tok.text, neg)
                .ok_or_else(|| self.err(format!("integer overflow in {ctx}")))?;
            return Ok(MapKey::Int(iv));
        }
        if !neg && tok.kind == TokKind::Ident {
            self.pop();
            if let Some(bv) = self.bound_vars.get(&tok.text) {
                return Ok(bv.key.clone());
            }
            return Ok(MapKey::Label(tok.text));
        }
        Err(self.err(format!("expected constant key or bound variable in {ctx}, got {:?}", tok.text)))
    }

    fn parse_bracket_key_list(&mut self, ctx: &str) -> Result<Vec<MapKey>, ExprErr> {
        let raw_keys = self.parse_raw_bracket_key_list(ctx)?;
        let mut keys = Vec::with_capacity(raw_keys.len());
        for raw in raw_keys {
            match raw {
                RawKeyArg::Const(k) => keys.push(k),
                RawKeyArg::Ident(name) => {
                    if let Some(&didx) = self.env.decl_idx_by_domain.get(&name) {
                        if !self.env.decls[didx].is_internal {
                            return Err(self.err(format!(
                                "symbolic index variable {name:?} is not supported in {ctx}"
                            )));
                        }
                    }
                    keys.push(MapKey::Label(name));
                }
            }
        }
        Ok(keys)
    }

    fn parse_quantifier_body(&mut self, kind_kw: &str) -> Result<Vec<BoolExpr>, ExprErr> {
        if !self.env.pools_enabled && !self.env.maps_enabled {
            return Err(self.err(format!("`{kind_kw}(...)` requires `pools` or `maps` feature to be enabled")));
        }
        self.pop(); // kind_kw
        if self.peek(0).map_or(true, |t| t.kind != TokKind::LParen) {
            return Err(self.err(format!("`{kind_kw}` requires `(<var> in <domain>: <expr>)`")));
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
            || self.env.maps.contains_key(&vname)
            || self.env.structs.contains_key(&vname)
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
            return Err(self.err(format!("`{kind_kw}` expected `in <pool|map|set>` after {vname:?}")));
        }
        self.pop();
        let Some(pt) = self.peek(0).cloned() else {
            return Err(self.err(format!("`{kind_kw}`: unknown pool/map/set '<eof>'")));
        };
        if pt.kind != TokKind::Ident {
            return Err(self.err(format!("`{kind_kw}`: unknown pool/map/set {:?}", pt.text)));
        }
        let (source, keys): (BoundSource, Vec<MapKey>) = if let Some(pool) = self.env.pools.get(&pt.text) {
            (BoundSource::Pool(pool.name.clone()), pool.keys.clone())
        } else if let Some(m) = self.env.maps.get(&pt.text) {
            if m.arity() != 1 {
                return Err(self.err(format!(
                    "`{kind_kw}` cannot quantify directly over multi-key map/rel {:?} (arity {}); bind each single-key domain separately",
                    m.name, m.arity()
                )));
            }
            (BoundSource::Map(m.name.clone()), m.key_domains[0].clone())
        } else {
            let cands = self
                .env
                .pools
                .keys()
                .chain(self.env.maps.keys())
                .map(String::as_str);
            return Err(self.err(format!(
                "`{kind_kw}`: unknown pool {:?}{}",
                pt.text,
                did_you_mean(&pt.text, cands)
            )));
        };
        let dom_name = pt.text.clone();
        self.pop();
        if self.peek(0).map_or(true, |t| t.kind != TokKind::Colon) {
            return Err(self.err(format!("`{kind_kw}` expected `:` before body expression")));
        }
        self.pop();

        if self.quant_depth >= MAX_QUANT_DEPTH {
            return Err(DeclError::limit(format!(
                "quantifiers are nested more than {MAX_QUANT_DEPTH} deep (at `{kind_kw}({vname} in {dom_name}: ...)`)"
            ))
            .into());
        }
        let next_product = self.quant_product.saturating_mul(keys.len());
        if next_product > MAX_QUANT_PRODUCT {
            return Err(DeclError::limit(format!(
                "nested quantifiers range over more than {MAX_QUANT_PRODUCT} key combinations (at `{kind_kw}({vname} in {dom_name}: ...)`)"
            ))
            .into());
        }
        let next_exp = self.quant_expansion.saturating_add(keys.len() as u64);
        if next_exp > MAX_QUANT_EXPANSION {
            return Err(DeclError::limit(format!(
                "quantifiers in `{}` expand to more than {MAX_QUANT_EXPANSION} terms (at `{kind_kw}({vname} in {dom_name}: ...)`)",
                self.where_ctx
            ))
            .into());
        }
        *self.quant_expansion = next_exp;

        let prev_qdepth = self.quant_depth;
        let prev_qprod = self.quant_product;
        self.quant_depth += 1;
        self.quant_product = next_product;

        let body_start = self.pos;
        let mut results = Vec::with_capacity(keys.len());
        let mut body_end = None;
        for (idx, key) in keys.iter().enumerate() {
            self.pos = body_start;
            self.bound_vars.insert(
                vname.clone(),
                BoundVar {
                    source: source.clone(),
                    key_idx: idx,
                    key: key.clone(),
                    domain: keys.clone(),
                },
            );
            let res = self.parse_iff();
            if res.is_err() {
                self.bound_vars.remove(&vname);
                self.quant_depth = prev_qdepth;
                self.quant_product = prev_qprod;
                return Err(res.unwrap_err());
            }
            if body_end.is_none() {
                body_end = Some(self.pos);
            }
            results.push(res.unwrap());
        }
        self.bound_vars.remove(&vname);
        self.quant_depth = prev_qdepth;
        self.quant_product = prev_qprod;
        self.pos = body_end.unwrap();
        if self.peek(0).map_or(true, |t| t.kind != TokKind::RParen) {
            return Err(self.err(format!("missing ')' closing `{kind_kw}({vname} in {dom_name}: ...)`")));
        }
        self.pop();
        Ok(results)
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
        parse_signed_i64(&nt.text, neg).ok_or_else(|| self.err("integer overflow"))
    }

    fn try_parse_int_const_before_count(&mut self) -> Result<Option<BoolExpr>, ExprErr> {
        if !self.env.pools_enabled && !self.env.maps_enabled {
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
        let val = parse_signed_i64(&t.text, neg).ok_or_else(|| self.err("integer overflow"))?;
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
            let conds = self.parse_quantifier_body("count")?;
            return Ok(Some(desugar_count(&conds, flip_cmp(&op_text), val, self.ln, self.file)?));
        }
        self.pos = saved;
        Ok(None)
    }

    fn make_int_cmp(&self, op: String, lhs: IntExpr, rhs: IntExpr) -> Result<BoolExpr, ExprErr> {
        let check_bounds = |name: &str, disp_override: Option<&str>, cval: i64| -> Result<(), ExprErr> {
            let idx = self.env.decl_idx_by_domain[name];
            if let VarValues::Ints(ref vals) = self.env.decls[idx].values {
                let lo = *vals.first().unwrap();
                let hi = *vals.last().unwrap();
                if cval < lo || cval > hi {
                    let dname = disp_override
                        .or(self.env.decls[idx].display_name.as_deref())
                        .unwrap_or(name);
                    return Err(ExprErr::range(format!(
                        "{}{}: integer literal {cval} is outside `{dname}` bounds {lo}..{hi}",
                        self.format_loc_prefix(),
                        self.where_ctx
                    )));
                }
            }
            Ok(())
        };
        let mut sym_axes: Vec<SymIndexAxis> = Vec::new();
        collect_int_sym_axes(&lhs, &mut sym_axes);
        collect_int_sym_axes(&rhs, &mut sym_axes);
        if !sym_axes.is_empty() {
            let sym_prod = checked_axes_product(&sym_axes, self.where_ctx)?;
            let mut seen_vars = Vec::new();
            let mut sym_widths = Vec::new();
            let mut has_arith = false;
            collect_int_branch_vars(&lhs, self.env, &mut seen_vars, &mut sym_widths, &mut has_arith);
            collect_int_branch_vars(&rhs, self.env, &mut seen_vars, &mut sym_widths, &mut has_arith);
            let mut branch_prod: usize = 1;
            for (_, vname) in &seen_vars {
                let idx = self.env.decl_idx_by_domain[vname];
                if let VarValues::Ints(ref vals) = self.env.decls[idx].values {
                    branch_prod = branch_prod.saturating_mul(vals.len());
                }
            }
            for w in &sym_widths {
                branch_prod = branch_prod.saturating_mul(*w);
            }
            if branch_prod > MAX_INT_CMP_PRODUCT {
                return Err(DeclError::limit(format!(
                    "integer comparison covers {branch_prod} combinations (> MAX_INT_CMP_PRODUCT={MAX_INT_CMP_PRODUCT})"
                ))
                .into());
            }
            let num_int_leaves = seen_vars.len() + sym_widths.len();
            if sym_prod > 1 && (num_int_leaves >= 2 || has_arith) {
                let total_work = sym_prod.saturating_mul(branch_prod);
                if total_work > MAX_SYM_INT_CMP_EXPAND {
                    return Err(DeclError::limit(format!(
                        "symbolic integer comparison expansion covers {total_work} combinations (limit {MAX_SYM_INT_CMP_EXPAND})"
                    ))
                    .into());
                }
            }
        }
        match (&lhs, &rhs) {
            (IntExpr::Var { name, .. }, IntExpr::Const(v)) => check_bounds(name, None, *v)?,
            (IntExpr::Const(v), IntExpr::Var { name, .. }) => check_bounds(name, None, *v)?,
            (IntExpr::SymLookup(lk), IntExpr::Const(v)) => {
                check_bounds(&lk.cells[0], Some(&lk.display), *v)?;
            }
            (IntExpr::Const(v), IntExpr::SymLookup(lk)) => {
                check_bounds(&lk.cells[0], Some(&lk.display), *v)?;
            }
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
            let saved_sym = self.sym_writes.clone();
            let saved_conc = self.concrete_modified_cells.clone();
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
            self.sym_writes = saved_sym;
            self.concrete_modified_cells = saved_conc;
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
            let mut push_var = |dn: String, mod_xry: &mut HashSet<String>, conc: &mut Vec<String>| {
                let d = &self.env.decls[self.env.decl_idx_by_domain[&dn]];
                mod_xry.insert(d.xry_name.clone());
                if !conc.iter().any(|c| c == &dn) {
                    conc.push(dn.clone());
                }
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
                if let Some(bv) = self.bound_vars.get(&base).cloned() {
                    match bv.source {
                        BoundSource::Pool(pname) => {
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
                            let Some((fi, _)) = pool.field_index(&ft.text) else {
                                return Err(self.err(format!(
                                    "unknown field {:?} on pool {pname:?}{}",
                                    ft.text,
                                    did_you_mean(&ft.text, pool.fields.iter().map(|f| f.name.as_str()))
                                )));
                            };
                            push_var(pool.cell_domain_name(bv.key_idx, fi), &mut self.modified_xry, &mut self.concrete_modified_cells);
                        }
                        BoundSource::Map(mname) => {
                            return Err(self.err(format!(
                                "bound key variable {base:?} cannot be passed directly to `unchanged(...)`; use `unchanged({mname}[{base}])`"
                            )));
                        }
                    }
                } else if let Some(st) = self.env.structs.get(&base) {
                    if self.peek(0).map_or(false, |d| d.kind == TokKind::Dot) {
                        self.pop();
                        let Some(ft) = self.peek(0).cloned() else {
                            return Err(self.err(format!("expected field name after `{base}.` in `unchanged(...)`")));
                        };
                        if ft.kind != TokKind::Ident {
                            return Err(self.err(format!("expected field name after `{base}.` in `unchanged(...)`")));
                        }
                        self.pop();
                        let Some((fi, _)) = st.field_index(&ft.text) else {
                            return Err(self.err(format!(
                                "unknown field {:?} on struct {base:?}{}",
                                ft.text,
                                did_you_mean(&ft.text, st.fields.iter().map(|f| f.name.as_str()))
                            )));
                        };
                        push_var(st.field_domain_name(fi), &mut self.modified_xry, &mut self.concrete_modified_cells);
                    } else {
                        for fi in 0..st.fields.len() {
                            push_var(st.field_domain_name(fi), &mut self.modified_xry, &mut self.concrete_modified_cells);
                        }
                    }
                } else if let Some(pool) = self.env.pools.get(&base) {
                    if self.peek(0).map_or(false, |d| d.kind == TokKind::LBrack) {
                        let keys = self.parse_bracket_key_list(&format!("`unchanged({base}[...])`"))?;
                        if keys.len() != 1 {
                            return Err(self.err(format!("pool {base:?} expects 1 index key in `unchanged(...)`")));
                        }
                        let Some(ki) = pool.key_index(&keys[0]) else {
                            return Err(self.err(format!(
                                "pool {base:?} index {} out of bounds {}",
                                keys[0].display(),
                                format_key_domain_preview(&pool.keys)
                            )));
                        };
                        if self.peek(0).map_or(false, |d| d.kind == TokKind::Dot) {
                            self.pop();
                            let Some(ft) = self.peek(0).cloned() else {
                                return Err(self.err(format!("expected field name after `{base}[{}].`", keys[0].display())));
                            };
                            if ft.kind != TokKind::Ident {
                                return Err(self.err(format!("expected field name after `{base}[{}].`", keys[0].display())));
                            }
                            self.pop();
                            let Some((fi, _)) = pool.field_index(&ft.text) else {
                                return Err(self.err(format!("unknown field {:?} on pool {base:?}", ft.text)));
                            };
                            push_var(pool.cell_domain_name(ki, fi), &mut self.modified_xry, &mut self.concrete_modified_cells);
                        } else {
                            for fi in 0..pool.fields.len() {
                                push_var(pool.cell_domain_name(ki, fi), &mut self.modified_xry, &mut self.concrete_modified_cells);
                            }
                        }
                    } else {
                        for ki in 0..pool.keys.len() {
                            for fi in 0..pool.fields.len() {
                                push_var(pool.cell_domain_name(ki, fi), &mut self.modified_xry, &mut self.concrete_modified_cells);
                            }
                        }
                    }
                } else if let Some(m) = self.env.maps.get(&base) {
                    if self.peek(0).map_or(false, |d| d.kind == TokKind::LBrack) {
                        let keys = self.parse_bracket_key_list(&format!("`unchanged({base}[...])`"))?;
                        if keys.len() != m.arity() {
                            return Err(self.err(format!(
                                "map {base:?} expects {} key(s) in `unchanged(...)`, got {}",
                                m.arity(),
                                keys.len()
                            )));
                        }
                        let Some(kis) = m.key_indices(&keys) else {
                            let kdisp: Vec<String> = keys.iter().map(MapKey::display).collect();
                            return Err(self.err(format!(
                                "key [{}] out of domain for map {base:?}",
                                kdisp.join(", ")
                            )));
                        };
                        match &m.value {
                            MapValueKind::Scalar(_, _) => {
                                push_var(m.cell_domain_name(&kis, None), &mut self.modified_xry, &mut self.concrete_modified_cells);
                            }
                            MapValueKind::Record(fields) => {
                                if self.peek(0).map_or(false, |d| d.kind == TokKind::Dot) {
                                    self.pop();
                                    let Some(ft) = self.peek(0).cloned() else {
                                        return Err(self.err(format!("expected field name after `{base}[...].`")));
                                    };
                                    if ft.kind != TokKind::Ident {
                                        return Err(self.err(format!("expected field name after `{base}[...].`")));
                                    }
                                    self.pop();
                                    let Some((fi, _)) = m.field_index(&ft.text) else {
                                        return Err(self.err(format!(
                                            "unknown field {:?} on map {base:?}{}",
                                            ft.text,
                                            did_you_mean(&ft.text, fields.iter().map(|f| f.name.as_str()))
                                        )));
                                    };
                                    push_var(m.cell_domain_name(&kis, Some(fi)), &mut self.modified_xry, &mut self.concrete_modified_cells);
                                } else {
                                    for fi in 0..fields.len() {
                                        push_var(m.cell_domain_name(&kis, Some(fi)), &mut self.modified_xry, &mut self.concrete_modified_cells);
                                    }
                                }
                            }
                        }
                    } else {
                        for kis in m.all_key_combos() {
                            match &m.value {
                                MapValueKind::Scalar(_, _) => {
                                    push_var(m.cell_domain_name(&kis, None), &mut self.modified_xry, &mut self.concrete_modified_cells);
                                }
                                MapValueKind::Record(fields) => {
                                    for fi in 0..fields.len() {
                                        push_var(m.cell_domain_name(&kis, Some(fi)), &mut self.modified_xry, &mut self.concrete_modified_cells);
                                    }
                                }
                            }
                        }
                    }
                } else if let Some(q) = self.env.queues.get(&base) {
                    if self.peek(0).map_or(false, |d| d.kind == TokKind::Dot) {
                        return Err(self.err(format!("use `unchanged({base})` (not `{base}.len`) to preserve queue {base:?}")));
                    }
                    self.next_containers.insert(base.clone());
                    push_var(format!("{base}__len"), &mut self.modified_xry, &mut self.concrete_modified_cells);
                    for k in 0..q.cap {
                        push_var(format!("{base}__slot_{k}"), &mut self.modified_xry, &mut self.concrete_modified_cells);
                    }
                } else if let Some(b) = self.env.bags.get(&base) {
                    if self.peek(0).map_or(false, |d| d.kind == TokKind::Dot) {
                        return Err(self.err(format!("use `unchanged({base})` (not `{base}.len`) to preserve bag {base:?}")));
                    }
                    self.next_containers.insert(base.clone());
                    push_var(format!("{base}__len"), &mut self.modified_xry, &mut self.concrete_modified_cells);
                    for item in &b.items {
                        push_var(format!("{base}__cnt_{item}"), &mut self.modified_xry, &mut self.concrete_modified_cells);
                    }
                } else if self.env.sequences.iter().any(|s| s.name == base) {
                    return Err(self.err(format!(
                        "sequence PC `{base}.pc` is read-only and cannot appear in `unchanged(...)`"
                    )));
                } else {
                    match self.env.decl_idx_by_domain.get(&base) {
                        Some(&idx) if !self.env.decls[idx].is_internal => {
                            push_var(base, &mut self.modified_xry, &mut self.concrete_modified_cells);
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
            && (self.env.pools_enabled || self.env.maps_enabled)
        {
            let is_all = t.text == "forall";
            let items = self.parse_quantifier_body(&t.text)?;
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
            let conds = self.parse_quantifier_body("count")?;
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

        // Bound variable compile-time key/slot equality: `<v1> ==/!= <v2>` (or `<v1> ==/!= <const_key>` when maps enabled)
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
            let bv1 = self.bound_vars[&t.text].clone();
            let Some(rhs_tok) = self.peek(0).cloned() else {
                return Err(self.err(format!(
                    "expected bound pool variable after `{} {}`, got '<eof>'",
                    t.text, op_tok.text
                )));
            };
            if rhs_tok.kind == TokKind::Ident {
                if let Some(bv2) = self.bound_vars.get(&rhs_tok.text).cloned() {
                    self.pop();
                    if !self.env.maps_enabled {
                        if bv1.source != bv2.source {
                            let p1 = match &bv1.source {
                                BoundSource::Pool(p) | BoundSource::Map(p) => p,
                            };
                            let p2 = match &bv2.source {
                                BoundSource::Pool(p) | BoundSource::Map(p) => p,
                            };
                            return Err(self.err(format!(
                                "cannot compare bound variables {:?} (pool {p1:?}) and {:?} (pool {p2:?}) from different pools",
                                t.text, rhs_tok.text
                            )));
                        }
                    } else if bv1.domain != bv2.domain {
                        return Err(self.err(format!(
                            "cannot compare bound variables {:?} and {:?} with incompatible key domains ({} vs {})",
                            t.text,
                            rhs_tok.text,
                            format_key_domain_preview(&bv1.domain),
                            format_key_domain_preview(&bv2.domain),
                        )));
                    }
                    let eq = bv1.key == bv2.key;
                    return Ok(BoolExpr::Const(if op_tok.text == "==" { eq } else { !eq }));
                }
            }
            if self.env.maps_enabled {
                let rhs_key = self.parse_single_key(&format!("`{} {}`", t.text, op_tok.text))?;
                if !bv1.domain.contains(&rhs_key) {
                    return Err(self.err(format!(
                        "key {} is outside domain ({}) of bound variable {:?}",
                        rhs_key.display(),
                        format_key_domain_preview(&bv1.domain),
                        t.text
                    )));
                }
                let eq = bv1.key == rhs_key;
                return Ok(BoolExpr::Const(if op_tok.text == "==" { eq } else { !eq }));
            }
            return Err(self.err(format!(
                "expected bound pool variable after `{} {}`, got {:?}",
                t.text, op_tok.text, rhs_tok.text
            )));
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
                let qdepth = self.quant_depth;
                let qprod = self.quant_product;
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
                            qdepth,
                            qprod,
                            self.quant_expansion,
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
                    self.quant_depth,
                    self.quant_product,
                    self.quant_expansion,
                )?;
                self.modified_xry.extend(sub_res.modified_xry);
                self.next_containers.extend(sub_res.next_containers);
                self.sym_writes.extend(sub_res.sym_writes);
                for c in sub_res.concrete_modified_cells {
                    if !self.concrete_modified_cells.contains(&c) {
                        self.concrete_modified_cells.push(c);
                    }
                }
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
            let saved_sym = self.sym_writes.clone();
            let saved_conc = self.concrete_modified_cells.clone();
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
                TargetRef::SetEmpty(sname) => {
                    if let Some(nt) = self.peek(0) {
                        if nt.kind == TokKind::Op && matches!(nt.text.as_str(), "==" | "!=" | "<" | "<=" | ">" | ">=") {
                            return Err(self.err(format!("boolean `{sname}.empty` cannot be compared with `{}`", nt.text)));
                        }
                    }
                    let m = &self.env.maps[&sname];
                    let mut terms = Vec::with_capacity(m.key_domains[0].len());
                    for ki in 0..m.key_domains[0].len() {
                        let dn = m.cell_domain_name(&[ki], None);
                        if is_next {
                            self.record_concrete_mod(&dn);
                        }
                        terms.push(BoolExpr::BoolRef {
                            name: dn,
                            positive: false,
                            is_next,
                        });
                    }
                    return Ok(if terms.len() == 1 {
                        terms.into_iter().next().unwrap()
                    } else {
                        BoolExpr::And(terms)
                    });
                }
                TargetRef::SetFull(sname) => {
                    if let Some(nt) = self.peek(0) {
                        if nt.kind == TokKind::Op && matches!(nt.text.as_str(), "==" | "!=" | "<" | "<=" | ">" | ">=") {
                            return Err(self.err(format!("boolean `{sname}.full` cannot be compared with `{}`", nt.text)));
                        }
                    }
                    let m = &self.env.maps[&sname];
                    let mut terms = Vec::with_capacity(m.key_domains[0].len());
                    for ki in 0..m.key_domains[0].len() {
                        let dn = m.cell_domain_name(&[ki], None);
                        if is_next {
                            self.record_concrete_mod(&dn);
                        }
                        terms.push(BoolExpr::BoolRef {
                            name: dn,
                            positive: true,
                            is_next,
                        });
                    }
                    return Ok(if terms.len() == 1 {
                        terms.into_iter().next().unwrap()
                    } else {
                        BoolExpr::And(terms)
                    });
                }
                TargetRef::MapWhole(mname1) => {
                    let Some(op_tok) = self.peek(0).cloned() else {
                        return Err(self.err(format!("map {mname1:?} requires `[...]` or `==`/`!=`")));
                    };
                    if op_tok.kind != TokKind::Op || !matches!(op_tok.text.as_str(), "==" | "!=") {
                        return Err(self.err(format!("map {mname1:?} only supports `==` or `!=`")));
                    }
                    self.pop();
                    let (is_next2, had_parens2) = self.parse_next_prefix()?;
                    let Some(rhs_tok) = self.peek(0).cloned() else {
                        return Err(self.err(format!("expected map name after `{mname1} {}`", op_tok.text)));
                    };
                    if rhs_tok.kind != TokKind::Ident {
                        return Err(self.err(format!("expected map name after `{mname1} {}`", op_tok.text)));
                    }
                    self.pop();
                    if had_parens2 {
                        if self.peek(0).map_or(true, |r| r.kind != TokKind::RParen) {
                            return Err(self.err("expected ')' after variable inside `next(...)`"));
                        }
                        self.pop();
                    }
                    let Some(m2) = self.env.maps.get(&rhs_tok.text) else {
                        return Err(self.err(format!(
                            "unknown map {:?} in `{mname1} {}`{}",
                            rhs_tok.text,
                            op_tok.text,
                            did_you_mean(&rhs_tok.text, self.env.maps.keys().map(String::as_str))
                        )));
                    };
                    let m1 = &self.env.maps[&mname1];
                    if m1.key_domains != m2.key_domains {
                        return Err(self.err(format!(
                            "cannot compare maps {mname1:?} and {:?} with different key domains",
                            m2.name
                        )));
                    }
                    let cell_eq = |dn1: String, dn2: String, kind: &crate::ast::PoolFieldKind| -> BoolExpr {
                        match kind {
                            crate::ast::PoolFieldKind::Bool => BoolExpr::Iff(
                                Box::new(BoolExpr::BoolRef { name: dn1, positive: true, is_next }),
                                Box::new(BoolExpr::BoolRef { name: dn2, positive: true, is_next: is_next2 }),
                            ),
                            crate::ast::PoolFieldKind::Enum(_) => BoolExpr::EnumEqEnum {
                                var1: dn1,
                                var2: dn2,
                                positive: true,
                                is_next1: is_next,
                                is_next2,
                            },
                            crate::ast::PoolFieldKind::Int(_, _) => BoolExpr::IntCmp {
                                op: "==".to_string(),
                                lhs: IntExpr::Var { name: dn1, is_next },
                                rhs: IntExpr::Var { name: dn2, is_next: is_next2 },
                            },
                        }
                    };
                    let mut eq_terms = Vec::new();
                    match (&m1.value, &m2.value) {
                        (MapValueKind::Scalar(k1, _), MapValueKind::Scalar(k2, _)) => {
                            if k1 != k2 {
                                return Err(self.err(format!(
                                    "cannot compare maps {mname1:?} and {:?} with incompatible value types",
                                    m2.name
                                )));
                            }
                            for kis in m1.all_key_combos() {
                                let dn1 = m1.cell_domain_name(&kis, None);
                                let dn2 = m2.cell_domain_name(&kis, None);
                                if is_next {
                                    self.record_concrete_mod(&dn1);
                                }
                                if is_next2 {
                                    self.record_concrete_mod(&dn2);
                                }
                                eq_terms.push(cell_eq(dn1, dn2, k1));
                            }
                        }
                        (MapValueKind::Record(f1), MapValueKind::Record(f2)) => {
                            let compatible = f1.len() == f2.len()
                                && f1.iter().zip(f2.iter()).all(|(a, b)| a.name == b.name && a.kind == b.kind);
                            if !compatible {
                                return Err(self.err(format!(
                                    "cannot compare record maps {mname1:?} and {:?} with incompatible record fields",
                                    m2.name
                                )));
                            }
                            for kis in m1.all_key_combos() {
                                for (fi, fdef) in f1.iter().enumerate() {
                                    let dn1 = m1.cell_domain_name(&kis, Some(fi));
                                    let dn2 = m2.cell_domain_name(&kis, Some(fi));
                                    if is_next {
                                        self.record_concrete_mod(&dn1);
                                    }
                                    if is_next2 {
                                        self.record_concrete_mod(&dn2);
                                    }
                                    eq_terms.push(cell_eq(dn1, dn2, &fdef.kind));
                                }
                            }
                        }
                        _ => {
                            return Err(self.err(format!(
                                "cannot compare scalar map {mname1:?} and record map {:?}",
                                m2.name
                            )));
                        }
                    }
                    let conj = if eq_terms.len() == 1 {
                        eq_terms.into_iter().next().unwrap()
                    } else {
                        BoolExpr::And(eq_terms)
                    };
                    return Ok(if op_tok.text == "==" {
                        conj
                    } else {
                        BoolExpr::Not(Box::new(conj))
                    });
                }
                TargetRef::SequencePc(seq_idx) => {
                    let seq = &self.env.sequences[seq_idx];
                    let pc_name = seq.pc_domain_name();
                    let evals = seq.pc_enum_values();
                    let Some(op_tok) = self.peek(0).cloned() else {
                        return Err(self.enum_cmp_err(&pc_name, None));
                    };
                    if op_tok.kind != TokKind::Op || !matches!(op_tok.text.as_str(), "==" | "!=") {
                        return Err(self.enum_cmp_err(&pc_name, Some(op_tok.kind)));
                    }
                    self.pop();
                    let pos = op_tok.text == "==";
                    let Some(vt) = self.peek(0).cloned() else {
                        return Err(self.err(format!("expected PC value after `{pc_name} {}`", op_tok.text)));
                    };
                    if vt.kind != TokKind::Ident {
                        return Err(self.err(format!("expected PC value after `{pc_name} {}`", op_tok.text)));
                    }
                    if !evals.iter().any(|v| v == &vt.text) {
                        return Err(self.err(format!(
                            "unknown value {:?} for sequence PC `{pc_name}`{}",
                            vt.text,
                            did_you_mean(&vt.text, evals.iter().map(String::as_str))
                        )));
                    }
                    self.pop();
                    return Ok(BoolExpr::EnumEq {
                        var: pc_name,
                        value: vt.text,
                        positive: pos,
                        is_next: false,
                    });
                }
                TargetRef::SymBool(lookup) => {
                    if let Some(nt) = self.peek(0) {
                        if nt.kind == TokKind::Op
                            && matches!(nt.text.as_str(), "==" | "!=" | "<" | "<=" | ">" | ">=")
                        {
                            return Err(self.err(format!(
                                "boolean `{}` cannot be compared with `{}`",
                                lookup.display, nt.text
                            )));
                        }
                    }
                    self.record_sym_write(&lookup);
                    return Ok(BoolExpr::SymBoolRef { lookup });
                }
                TargetRef::SymInt(_) => {
                    self.pos = saved_pos;
                    self.modified_xry = saved_mod;
                    self.next_containers = saved_nc;
                    self.sym_writes = saved_sym;
                    self.concrete_modified_cells = saved_conc;
                }
                TargetRef::SymEnum(lookup, evals) => {
                    let Some(op_tok) = self.peek(0).cloned() else {
                        return Err(self.enum_cmp_err(&lookup.display, None));
                    };
                    if op_tok.kind != TokKind::Op || !matches!(op_tok.text.as_str(), "==" | "!=") {
                        return Err(self.enum_cmp_err(&lookup.display, Some(op_tok.kind)));
                    }
                    self.pop();
                    let pos = op_tok.text == "==";
                    let is_plain_lit_cand = self.peek(0).map_or(false, |t| {
                        (t.kind == TokKind::Ident || t.kind == TokKind::Int)
                            && !(t.text == "next"
                                && self.peek(1).map_or(false, |n| {
                                    n.kind == TokKind::Dot || n.kind == TokKind::LParen
                                }))
                            && self
                                .peek(1)
                                .map_or(true, |n| n.kind != TokKind::LBrack && n.kind != TokKind::Dot)
                    });
                    if is_plain_lit_cand {
                        let vt = self.peek(0).cloned().unwrap();
                        let lit_val: Option<String> = if let Some(bv) =
                            self.env.maps_enabled.then(|| self.bound_vars.get(&vt.text)).flatten()
                        {
                            match &bv.key {
                                MapKey::Label(lbl) if evals.contains(lbl) => Some(lbl.clone()),
                                _ => None,
                            }
                        } else if evals.contains(&vt.text) {
                            Some(vt.text)
                        } else {
                            None
                        };
                        if let Some(val) = lit_val {
                            self.pop();
                            self.record_sym_write(&lookup);
                            return Ok(BoolExpr::SymEnumEq {
                                lookup,
                                value: val,
                                positive: pos,
                            });
                        }
                    }
                    let rhs_saved = self.pos;
                    let rhs_saved_mod = self.modified_xry.clone();
                    let rhs_saved_nc = self.next_containers.clone();
                    let rhs_saved_sym = self.sym_writes.clone();
                    let rhs_saved_conc = self.concrete_modified_cells.clone();
                    let rhs_looks_like_ref = self.peek(0).map_or(false, |t| {
                        t.kind == TokKind::Ident
                            && ((t.text == "next"
                                && self.peek(1).map_or(false, |n| {
                                    n.kind == TokKind::Dot || n.kind == TokKind::LParen
                                }))
                                || self.env.maps.contains_key(&t.text)
                                || self.env.pools.contains_key(&t.text)
                                || self.env.structs.contains_key(&t.text)
                                || self.bound_vars.contains_key(&t.text)
                                || self.env.decl_idx_by_domain.contains_key(&t.text)
                                || self
                                    .peek(1)
                                    .map_or(false, |n| n.kind == TokKind::LBrack || n.kind == TokKind::Dot))
                    });
                    match self.parse_next_prefix() {
                        Ok((is_next2, had_parens2)) => {
                            match self.parse_target_ref(is_next2, had_parens2) {
                                Ok(TargetRef::Decl(didx2)) => {
                                    let decl2 = &self.env.decls[didx2];
                                    if decl2.kind == VarKind::Enum {
                                        if VarValues::Strings(evals.clone()) != decl2.values {
                                            return Err(self.err(format!(
                                                "cannot compare enum `{}` and `{}` with different value sets",
                                                lookup.display,
                                                decl2.display_name.as_deref().unwrap_or(&decl2.domain_name),
                                            )));
                                        }
                                        if is_next2 {
                                            self.record_concrete_mod(&decl2.domain_name);
                                        }
                                        self.record_sym_write(&lookup);
                                        return Ok(BoolExpr::SymEnumEqOp {
                                            lhs: EnumOperand::Sym(lookup),
                                            rhs: EnumOperand::Var {
                                                name: decl2.domain_name.clone(),
                                                is_next: is_next2,
                                            },
                                            positive: pos,
                                        });
                                    }
                                }
                                Ok(TargetRef::SymEnum(lookup2, evals2)) => {
                                    if evals != evals2 {
                                        return Err(self.err(format!(
                                            "cannot compare enum `{}` and `{}` with different value sets",
                                            lookup.display, lookup2.display
                                        )));
                                    }
                                    let mut merged = lookup.axes.clone();
                                    for ax in &lookup2.axes {
                                        if !merged.iter().any(|e| e.var == ax.var) {
                                            merged.push(ax.clone());
                                        }
                                    }
                                    checked_axes_product(&merged, self.where_ctx)?;
                                    self.record_sym_write(&lookup);
                                    self.record_sym_write(&lookup2);
                                    return Ok(BoolExpr::SymEnumEqOp {
                                        lhs: EnumOperand::Sym(lookup),
                                        rhs: EnumOperand::Sym(lookup2),
                                        positive: pos,
                                    });
                                }
                                Err(e) if rhs_looks_like_ref || e.fatal_backtrack => return Err(e),
                                _ => {}
                            }
                        }
                        Err(e) if rhs_looks_like_ref || e.fatal_backtrack => return Err(e),
                        Err(_) => {}
                    }
                    self.pos = rhs_saved;
                    self.modified_xry = rhs_saved_mod;
                    self.next_containers = rhs_saved_nc;
                    self.sym_writes = rhs_saved_sym;
                    self.concrete_modified_cells = rhs_saved_conc;
                    let Some(vt) = self.peek(0).cloned() else {
                        return Err(self.err(format!(
                            "expected value after `{} {}`",
                            lookup.display, op_tok.text
                        )));
                    };
                    if vt.kind != TokKind::Ident && vt.kind != TokKind::Int {
                        return Err(self.err(format!(
                            "expected value after `{} {}`",
                            lookup.display, op_tok.text
                        )));
                    }
                    return Err(self.err(format!(
                        "unknown value {:?} for `{}`{}",
                        vt.text,
                        lookup.display,
                        did_you_mean(&vt.text, evals.iter().map(String::as_str))
                    )));
                }
                TargetRef::Decl(didx) => {
                    let decl = &self.env.decls[didx];
                    let vname = &decl.domain_name;
                    let vdisp = decl.display_name.as_deref().unwrap_or(vname);
                    match decl.kind {
                        VarKind::Flag | VarKind::Var => {
                            if is_next {
                                self.record_concrete_mod(vname);
                            }
                            if let Some(nt) = self.peek(0) {
                                if nt.kind == TokKind::Op && matches!(nt.text.as_str(), "==" | "!=" | "<" | "<=" | ">" | ">=") {
                                    return Err(self.err(format!("boolean `{vdisp}` cannot be compared with `{}`", nt.text)));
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
                                return Err(self.enum_cmp_err(vdisp, None));
                            };
                            if op_tok.kind != TokKind::Op || !matches!(op_tok.text.as_str(), "==" | "!=") {
                                return Err(self.enum_cmp_err(vdisp, Some(op_tok.kind)));
                            }
                            self.pop();
                            let pos = op_tok.text == "==";
                            // First try literal value when not prefixed by `next.` / `next(` and not followed by `[` or `.`
                            let is_plain_lit_cand = self.peek(0).map_or(false, |t| {
                                (t.kind == TokKind::Ident || t.kind == TokKind::Int)
                                    && !(t.text == "next"
                                        && self.peek(1).map_or(false, |n| n.kind == TokKind::Dot || n.kind == TokKind::LParen))
                                    && self.peek(1).map_or(true, |n| n.kind != TokKind::LBrack && n.kind != TokKind::Dot)
                            });
                            if is_plain_lit_cand {
                                let vt = self.peek(0).cloned().unwrap();
                                let resolved_lit: Option<String> = if let Some(bv) =
                                    self.env.maps_enabled.then(|| self.bound_vars.get(&vt.text)).flatten()
                                {
                                    match (&decl.values, &bv.key) {
                                        (VarValues::Strings(vs), MapKey::Label(lbl))
                                            if vs.contains(lbl) =>
                                        {
                                            Some(lbl.clone())
                                        }
                                        _ => None,
                                    }
                                } else {
                                    match &decl.values {
                                        VarValues::Strings(vs) if vs.contains(&vt.text) => {
                                            Some(vt.text)
                                        }
                                        _ => None,
                                    }
                                };
                                if let Some(val) = resolved_lit {
                                    self.pop();
                                    if is_next {
                                        self.record_concrete_mod(vname);
                                    }
                                    if decl.kind == VarKind::State {
                                        return Ok(BoolExpr::StateEq {
                                            state: val,
                                            positive: pos,
                                            is_next,
                                        });
                                    }
                                    return Ok(BoolExpr::EnumEq {
                                        var: vname.clone(),
                                        value: val,
                                        positive: pos,
                                        is_next,
                                    });
                                }
                            }
                            // Allow enum-to-enum variable or symbolic lookup comparison when RHS has identical values
                            if decl.kind == VarKind::Enum {
                                let rhs_saved = self.pos;
                                let rhs_saved_mod = self.modified_xry.clone();
                                let rhs_saved_nc = self.next_containers.clone();
                                let rhs_saved_sym = self.sym_writes.clone();
                                let rhs_saved_conc = self.concrete_modified_cells.clone();
                                let rhs_looks_like_ref = self.peek(0).map_or(false, |t| {
                                    t.kind == TokKind::Ident
                                        && ((t.text == "next"
                                            && self.peek(1).map_or(false, |n| {
                                                n.kind == TokKind::Dot || n.kind == TokKind::LParen
                                            }))
                                            || self.env.maps.contains_key(&t.text)
                                            || self.env.pools.contains_key(&t.text)
                                            || self.env.structs.contains_key(&t.text)
                                            || self.bound_vars.contains_key(&t.text)
                                            || self.env.decl_idx_by_domain.contains_key(&t.text)
                                            || self.peek(1).map_or(false, |n| {
                                                n.kind == TokKind::LBrack || n.kind == TokKind::Dot
                                            }))
                                });
                                match self.parse_next_prefix() {
                                    Ok((is_next2, had_parens2)) => {
                                        match self.parse_target_ref(is_next2, had_parens2) {
                                            Ok(TargetRef::Decl(didx2)) => {
                                                let decl2 = &self.env.decls[didx2];
                                                if decl2.kind == VarKind::Enum {
                                                    if decl.values != decl2.values {
                                                        return Err(self.err(format!(
                                                            "cannot compare enum `{}` and `{}` with different value sets",
                                                            decl.display_name.as_deref().unwrap_or(vname),
                                                            decl2.display_name.as_deref().unwrap_or(&decl2.domain_name),
                                                        )));
                                                    }
                                                    if is_next {
                                                        self.record_concrete_mod(vname);
                                                    }
                                                    if is_next2 {
                                                        self.record_concrete_mod(&decl2.domain_name);
                                                    }
                                                    return Ok(BoolExpr::EnumEqEnum {
                                                        var1: vname.clone(),
                                                        var2: decl2.domain_name.clone(),
                                                        positive: pos,
                                                        is_next1: is_next,
                                                        is_next2,
                                                    });
                                                }
                                            }
                                            Ok(TargetRef::SymEnum(lookup2, evals2)) => {
                                                if decl.values != VarValues::Strings(evals2) {
                                                    return Err(self.err(format!(
                                                        "cannot compare enum `{}` and `{}` with different value sets",
                                                        decl.display_name.as_deref().unwrap_or(vname),
                                                        lookup2.display,
                                                    )));
                                                }
                                                if is_next {
                                                    self.record_concrete_mod(vname);
                                                }
                                                self.record_sym_write(&lookup2);
                                                return Ok(BoolExpr::SymEnumEqOp {
                                                    lhs: EnumOperand::Var {
                                                        name: vname.clone(),
                                                        is_next,
                                                    },
                                                    rhs: EnumOperand::Sym(lookup2),
                                                    positive: pos,
                                                });
                                            }
                                            Err(e) if rhs_looks_like_ref || e.fatal_backtrack => {
                                                return Err(e);
                                            }
                                            _ => {}
                                        }
                                    }
                                    Err(e) if rhs_looks_like_ref || e.fatal_backtrack => {
                                        return Err(e);
                                    }
                                    Err(_) => {}
                                }
                                self.pos = rhs_saved;
                                self.modified_xry = rhs_saved_mod;
                                self.next_containers = rhs_saved_nc;
                                self.sym_writes = rhs_saved_sym;
                                self.concrete_modified_cells = rhs_saved_conc;
                            }
                            let Some(vt) = self.peek(0).cloned() else {
                                return Err(self.err(format!("expected value after `{vdisp} {}`", op_tok.text)));
                            };
                            if vt.kind != TokKind::Ident && vt.kind != TokKind::Int {
                                return Err(self.err(format!("expected value after `{vdisp} {}`", op_tok.text)));
                            }
                            let cands: Vec<&str> = match &decl.values {
                                VarValues::Strings(vs) => vs.iter().map(String::as_str).collect(),
                                _ => Vec::new(),
                            };
                            return Err(self.err(format!(
                                "unknown value {:?} for `{}`{}",
                                vt.text,
                                decl.display_name.as_deref().unwrap_or(vname),
                                did_you_mean(&vt.text, cands)
                            )));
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
                                    self.record_concrete_mod(vname);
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
                                self.record_concrete_mod(vname);
                            }
                            if is_next2 {
                                self.record_concrete_mod(&rname);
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
                            self.sym_writes = saved_sym;
                            self.concrete_modified_cells = saved_conc;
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
            if let Some(nt) = self.peek(0).cloned() {
                if nt.kind == TokKind::Int {
                    self.pop();
                    let v = parse_signed_i64(&nt.text, true)
                        .ok_or_else(|| self.err("integer constant overflow"))?;
                    return Ok(IntExpr::Const(v));
                }
            }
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
            if self.env.maps_enabled
                && self.peek(1).map_or(true, |n| n.kind != TokKind::Dot)
            {
                if let Some(bv) = self.bound_vars.get(&t.text) {
                    if let MapKey::Int(iv) = bv.key {
                        self.pop();
                        return Ok(IntExpr::Const(iv));
                    }
                }
            }
            let (is_next, had_parens) = self.parse_next_prefix()?;
            let tr = self.parse_target_ref(is_next, had_parens)?;
            match tr {
                TargetRef::SymInt(lookup) => {
                    self.record_sym_write(&lookup);
                    return Ok(IntExpr::SymLookup(lookup));
                }
                TargetRef::SymBool(lookup) | TargetRef::SymEnum(lookup, _) => {
                    return Err(self.err(format!(
                        "{:?} is not an integer/counter variable",
                        lookup.display
                    )));
                }
                TargetRef::SequencePc(seq_idx) => {
                    return Err(self.err(format!(
                        "sequence PC `{}` is not an integer/counter variable",
                        self.env.sequences[seq_idx].pc_domain_name()
                    )));
                }
                TargetRef::Decl(didx) => {
                    let decl = &self.env.decls[didx];
                    if matches!(decl.kind, VarKind::Counter | VarKind::Int) {
                        if is_next && !decl.is_container_internal {
                            self.record_concrete_mod(&decl.domain_name);
                        }
                        return Ok(IntExpr::Var {
                            name: decl.domain_name.clone(),
                            is_next,
                        });
                    }
                    let vdisp = decl.display_name.as_deref().unwrap_or(&decl.domain_name);
                    let cands = self
                        .env
                        .decls
                        .iter()
                        .filter(|d| !d.is_internal && matches!(d.kind, VarKind::Counter | VarKind::Int))
                        .map(|d| d.display_name.as_deref().unwrap_or(d.domain_name.as_str()));
                    return Err(self.err(format!(
                        "{vdisp:?} is not an integer/counter variable{}",
                        did_you_mean(vdisp, cands)
                    )));
                }
                _ => return Err(self.err("container attribute is not an integer/counter variable")),
            }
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

/// Resolve a structured-clause target (`set`/`clear`/`inc`/`dec`/`reset`/`havoc`)
/// accepting either a concrete target or a valid symbolic index lookup.
pub fn resolve_sym_target_ref(
    tok: &str,
    what: &str,
    env: &ParseExprEnv<'_>,
    bound_vars: &HashMap<String, BoundVar>,
    ln: Option<usize>,
    file: Option<&str>,
) -> Result<ResolvedTargetRef, DeclError> {
    if !tok.contains('.') && !tok.contains('[') {
        if !is_ident(tok) {
            return Err(spec_err(
                &format!("invalid identifier {tok:?} in `{what}`"),
                ln,
                file,
            ));
        }
        if tok.contains("__") {
            return Err(spec_err(
                &format!("`{what}` target {tok:?} must not contain '__'"),
                ln,
                file,
            ));
        }
        return Ok(ResolvedTargetRef::Concrete(tok.to_string()));
    }
    let toks = tokenize_expr(tok, ln, file)?;
    let mut quant_expansion: u64 = 0;
    let mut p = ParserState {
        raw: tok,
        toks,
        pos: 0,
        depth: 0,
        nesting: 0,
        quant_depth: 0,
        quant_product: 1,
        quant_expansion: &mut quant_expansion,
        ln,
        file,
        where_ctx: what,
        env,
        allow_next: false,
        allow_actor: false,
        bound_vars: bound_vars.clone(),
        macro_stack: Vec::new(),
        modified_xry: HashSet::new(),
        next_containers: HashSet::new(),
        sym_writes: Vec::new(),
        concrete_modified_cells: Vec::new(),
        used_expr_macros: Vec::new(),
        fresh_bv_counter: &mut 0,
        existing_idents: HashSet::new(),
    };
    let tr = p.parse_target_ref(false, false).map_err(|e| e.decl)?;
    if p.pos != p.toks.len() {
        return Err(spec_err(
            &format!("invalid target reference {tok:?} in `{what}`"),
            ln,
            file,
        ));
    }
    match tr {
        TargetRef::Decl(didx) => Ok(ResolvedTargetRef::Concrete(
            env.decls[didx].domain_name.clone(),
        )),
        TargetRef::SymBool(lk) | TargetRef::SymEnum(lk, _) | TargetRef::SymInt(lk) => {
            Ok(ResolvedTargetRef::Sym(lk))
        }
        _ => Err(spec_err(
            &format!("`{what}` target {tok:?} must reference a mutable cell or field"),
            ln,
            file,
        )),
    }
}

/// Resolve a `set` element key in `insert <set> <key>` / `remove <set> <key>`,
/// accepting a constant key, bound variable, or symbolic index variable.
#[allow(clippy::too_many_arguments)]
pub fn resolve_sym_set_key(
    cname: &str,
    map_def: &MapDef,
    key_tok: &str,
    what: &str,
    env: &ParseExprEnv<'_>,
    bound_vars: &HashMap<String, BoundVar>,
    ln: Option<usize>,
    file: Option<&str>,
) -> Result<ResolvedTargetRef, DeclError> {
    let toks = tokenize_expr(key_tok, ln, file)?;
    let mut quant_expansion: u64 = 0;
    let mut p = ParserState {
        raw: key_tok,
        toks,
        pos: 0,
        depth: 0,
        nesting: 0,
        quant_depth: 0,
        quant_product: 1,
        quant_expansion: &mut quant_expansion,
        ln,
        file,
        where_ctx: what,
        env,
        allow_next: false,
        allow_actor: false,
        bound_vars: bound_vars.clone(),
        macro_stack: Vec::new(),
        modified_xry: HashSet::new(),
        next_containers: HashSet::new(),
        sym_writes: Vec::new(),
        concrete_modified_cells: Vec::new(),
        used_expr_macros: Vec::new(),
        fresh_bv_counter: &mut 0,
        existing_idents: HashSet::new(),
    };
    let raw_key = p.parse_raw_key_arg(what).map_err(|e| e.decl)?;
    if p.pos != p.toks.len() {
        return Err(spec_err(
            &format!("invalid key {key_tok:?} in `{what}`"),
            ln,
            file,
        ));
    }
    let resolved = p
        .resolve_key_args(&[raw_key], &map_def.key_domains, what, false, true)
        .map_err(|e| e.decl)?;
    match &resolved[0] {
        ResolvedKeyArg::Const(key) => {
            let Some(kis) = map_def.key_indices(&[key.clone()]) else {
                return Err(spec_err(
                    &format!(
                        "{what}: key {} is outside domain of set {cname:?}",
                        key.display()
                    ),
                    ln,
                    file,
                ));
            };
            Ok(ResolvedTargetRef::Concrete(
                map_def.cell_domain_name(&kis, None),
            ))
        }
        ResolvedKeyArg::Sym { var_name, .. } => {
            let display = format!("{cname}[{var_name}]");
            let lookup = p
                .build_sym_lookup(
                    display,
                    &resolved,
                    &map_def.key_domains,
                    what,
                    false,
                    |kis| map_def.cell_domain_name(kis, None),
                )
                .map_err(|e| e.decl)?;
            Ok(ResolvedTargetRef::Sym(lookup))
        }
    }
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
