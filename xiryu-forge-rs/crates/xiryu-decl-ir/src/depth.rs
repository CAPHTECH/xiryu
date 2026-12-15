//! Expression nesting depth (Issue #126), shared by the `.xry` parser and the DSFL expression parser.
//! Mirrors `bmc_compiler._expr_depth` / `MAX_EXPR_DEPTH`.

/// Largest nesting depth of one expression; deeper is a spec error, checked on the tokens before
/// any recursive parsing.
pub const EXPR_NESTING_LIMIT: usize = 100;

/// The spec-error text for an expression of nesting depth `depth` (without the location prefix).
pub fn nesting_message(depth: usize) -> String {
    format!(
        "Expression nesting depth {depth} exceeds the limit of {EXPR_NESTING_LIMIT} \
         (each `(`, `not`, `->`, `<->`, `+` and `-` adds a level)"
    )
}

/// Nesting depth of an expression, from its tokens. A parenthesized group, and the whole
/// expression, has depth 1 + (its `->` and `<->` tokens) + the largest, over the operands that its
/// own `and` / `or` / `->` / `<->` separate, of (that operand's `not` / `!` / `+` / `-` tokens + its
/// deepest group). A `-` that is the sign of an integer literal (directly before digits, and at the
/// start or after `(`, `,`, a comparison, `+`, `-`, `and`, `or`, `not`, `!`, `->` or `<->`) does
/// not count. An unmatched `)` is ignored and an unclosed `(` ends with the expression. Iterative.
pub fn expr_nesting_depth<'a, I: IntoIterator<Item = &'a str>>(tokens: I) -> usize {
    // Per open group: `->`/`<->` count, current operand's `not`/`!`/`+`/`-` count, current
    // operand's deepest group, deepest finished operand.
    #[derive(Default)]
    struct Group {
        low: usize,
        high: usize,
        child: usize,
        best: usize,
    }
    fn close(g: &Group) -> usize {
        1 + g.low + g.best.max(g.high + g.child)
    }
    fn end_group(stack: &mut Vec<Group>) {
        if stack.len() > 1 {
            let g = stack.pop().expect("len > 1");
            let outer = stack.last_mut().expect("len >= 1");
            outer.child = outer.child.max(close(&g));
        }
    }
    fn is_sign_context(prev: Option<&str>) -> bool {
        matches!(
            prev,
            None | Some(
                "(" | "," | "==" | "!=" | "<" | "<=" | ">" | ">=" | "+" | "-" | "and" | "or" | "not" | "!" | "->" | "<->"
            )
        )
    }
    let toks: Vec<&str> = tokens.into_iter().collect();
    let mut stack = vec![Group::default()];
    for (i, &tok) in toks.iter().enumerate() {
        match tok {
            "(" => stack.push(Group::default()),
            ")" => end_group(&mut stack),
            "and" | "or" | "->" | "<->" => {
                let g = stack.last_mut().expect("len >= 1");
                g.best = g.best.max(g.high + g.child);
                g.high = 0;
                g.child = 0;
                if tok == "->" || tok == "<->" {
                    g.low += 1;
                }
            }
            "-" if toks.get(i + 1).is_some_and(|n| !n.is_empty() && n.bytes().all(|b| b.is_ascii_digit()))
                && is_sign_context(if i == 0 { None } else { Some(toks[i - 1]) }) => {}
            "not" | "!" | "+" | "-" => stack.last_mut().expect("len >= 1").high += 1,
            _ => {}
        }
    }
    while stack.len() > 1 {
        end_group(&mut stack);
    }
    close(&stack[0])
}

#[cfg(test)]
mod tests {
    use super::expr_nesting_depth;
    use crate::schema::tokenize_expr;

    /// `DSFL_DEPTHS` in tests/test_expr_depth.py: the measure on DSFL tokens (`!` is `not`).
    const DSFL_DEPTHS: &[(&str, usize)] = &[
        ("!a", 2),
        ("! !a", 3),
        ("not !a and !b", 3),
        ("!(a)", 3),
        ("forall(i in p: !i)", 3),
        ("n + 1 > -1", 2),
    ];

    #[test]
    fn dsfl_depths() {
        for (expr, want) in DSFL_DEPTHS {
            let toks = tokenize_expr(expr, Some(1), None).unwrap();
            assert_eq!(expr_nesting_depth(toks.iter().map(|t| t.text.as_str())), *want, "{expr}");
        }
    }
}
