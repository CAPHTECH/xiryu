#!/usr/bin/env python3
"""Differential test: the Rust `xiryu-tt` binary vs the Lean model `TT.checkProgramImpl`.

Stdlib-only, deterministic for a given `--seed`.

    python3 xiryu-proof/tt_difftest.py --tt xiryu-kernel/target/release/xiryu-tt --seed 7 --count 2000 --extract-rust-tests xiryu-kernel/tests/tt_cli/bounded.rs
    python3 xiryu-proof/tt_difftest.py --tt ... --files examples/poc_theorem/add_zero.xrytt
    python3 xiryu-proof/tt_difftest.py --tt ... --extract-rust-tests xiryu-kernel/tests/tt_cli.rs
    python3 xiryu-proof/tt_difftest.py --tt ... --seed 7 --count 500 --mutant-model univ

Pipeline per case:
  1. `.xrytt` text (generated, or a given file, or extracted from tt_cli.rs).
  2. Rust: `xiryu-tt FILE`, exit 0 = accept, 1 = reject (other exit codes / timeouts are
     counted separately and treated as "not accepted").
  3. Converter: mirrors the Rust front end exactly (`tokenize`, `parse_term`, `parse_name`,
     the `(def name type body)` loop, duplicate-name check) and resolves names the way
     `rename_binders` + the name-keyed `ctx`/`defs` maps do: innermost binder first, then an
     EARLIER def (`const c`), otherwise unbound.
       * parse / def-structure errors and duplicate def names: "frontend-rejected"; such a case
         is NOT sent to Lean, its expected verdict is "reject", counted separately.
       * an unbound name (incl. forward and self references) becomes an out-of-scope
         `var (depth + 1000)`, which `inferImpl` rejects; these cases ARE sent to Lean.
  4. Lean: the model files (`--model`) are concatenated (the `import` lines of every file's header
     are hoisted to the top and deduplicated, since Lean only accepts `import` at the start of a
     file) and `#eval` lines are appended, one
     parseable line `R <id> <verdict@fuel> <verdict@low-fuel>` per case.
  5. Compare verdicts. Known intended divergence: a `(Type 18446744073709551615)` term makes
     Rust reject (`u + 1` overflows usize) while Lean's `Nat` does not; such cases are
     flagged "usize-overflow" and counted apart from unexplained mismatches.

`--mutant-model univ|nolift` evaluates a deliberately broken copy of the algorithm (defEq that
ignores universe levels / a context lookup that forgets to lift) instead of the model, to show
that the harness detects divergence. Exit status: 0 iff no unexplained mismatch (normal mode),
or iff at least one *verdict* mismatch (Lean returned a verdict that differs from Rust) was
detected and no Lean evaluation failed (mutant mode; lean-error / front-end-structure entries do
not count as detection).

With `--recheck-fuel`, a Lean rejection that turns into acceptance at the higher fuel replaces the
fuel-`--fuel` verdict in the comparison (Lean acceptance is sound at every fuel).
"""
import argparse
import os
import random
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

USIZE_MAX = 2**64 - 1  # xiryu-tt is built for 64-bit targets
MAX_NAT_LITERAL = 1024
UNBOUND_OFFSET = 1000

# ---------------------------------------------------------------------------------------------
# Front end: an exact mirror of xiryu-kernel/src/bin/xiryu-tt.rs (tokenize / parse_* / main)
# ---------------------------------------------------------------------------------------------

# Rust `char::is_whitespace` (Unicode White_Space), used by `str::split_whitespace`.
# NOT Python's str.isspace(): that also treats U+001C..U+001F as whitespace.
RUST_WS = frozenset(
    "\t\n\x0b\x0c\r \x85\xa0     　"
    + "".join(chr(c) for c in range(0x2000, 0x200B))
)


def tokenize(src):
    """`for line in s.lines() { line.split(';').next() ... split_whitespace }`.
    `str::lines` splits on "\\n" (and drops a preceding "\\r", which is whitespace anyway);
    a bare "\\r" does NOT end a line, so it does not end a `;` comment either."""
    toks = []
    for line in src.split("\n"):
        code = line.split(";", 1)[0]
        code = code.replace("(", " ( ").replace(")", " ) ")
        cur = []
        for ch in code:
            if ch in RUST_WS:
                if cur:
                    toks.append("".join(cur))
                    cur = []
            else:
                cur.append(ch)
        if cur:
            toks.append("".join(cur))
    return toks


def all_ascii_digits(s):
    # `s.chars().all(|c| c.is_ascii_digit())` (true for "", but tokens are never empty)
    return all("0" <= c <= "9" for c in s)


def rust_parse_usize(s):
    """`s.parse::<usize>()`: optional single leading '+', then >= 1 ASCII digits, <= usize::MAX
    (leading zeros allowed, no '-', no '_', no whitespace)."""
    if s.startswith("+"):
        s = s[1:]
    if not s or not all_ascii_digits(s):
        return None
    v = int(s)
    return v if v <= USIZE_MAX else None


class ParseError(Exception):
    pass


ZERO = ("Z",)
NAT = ("N",)


def lit(n):
    t = ZERO
    for _ in range(n):
        t = ("S", t)
    return t


class Parser:
    def __init__(self, toks, pos=0):
        self.toks = toks
        self.pos = pos

    def peek(self):
        return self.toks[self.pos] if self.pos < len(self.toks) else None

    def name(self):
        x = self.peek()
        if x is None:
            raise ParseError("Expected var")
        if x in ("(", ")") or all_ascii_digits(x):
            raise ParseError("Expected var, got '%s'" % x)
        self.pos += 1
        return x

    def expect_close(self):
        if self.peek() != ")":
            raise ParseError("Expected ')'")
        self.pos += 1

    def term(self):
        tok = self.peek()
        if tok is None:
            raise ParseError("Unexpected EOF")
        self.pos += 1
        if tok == "Nat":
            return NAT
        if tok == "Zero":
            return ZERO
        if tok == "(":
            head = self.peek()
            if head is None:
                raise ParseError("Expected head")
            self.pos += 1
            if head == "Type":
                lv = self.peek()
                if lv is None:
                    raise ParseError("Expected level")
                v = rust_parse_usize(lv)
                if v is None:
                    raise ParseError("Bad level")
                self.pos += 1
                res = ("T", v)
            elif head in ("Pi", "Lam"):
                tag = "P" if head == "Pi" else "L"
                if self.peek() == "(":
                    self.pos += 1
                    binders = []
                    while self.peek() == "(":
                        self.pos += 1
                        x = self.name()
                        a = self.term()
                        self.expect_close()
                        binders.append((x, a))
                    if not binders:
                        raise ParseError("Expected at least one (name Type) binder")
                    self.expect_close()
                    acc = self.term()
                    for x, a in reversed(binders):
                        acc = (tag, x, a, acc)
                    res = acc
                else:
                    x = self.name()
                    a = self.term()
                    b = self.term()
                    res = (tag, x, a, b)
            elif head == "->":
                tys = [self.term(), self.term()]
                while self.peek() != ")":
                    if self.peek() is None:
                        raise ParseError("Unexpected EOF")
                    tys.append(self.term())
                acc = tys.pop()
                for ty in reversed(tys):
                    acc = ("P", None, ty, acc)  # arrow binder: never referable by a user token
                res = acc
            elif head == "App":
                acc = self.term()
                acc = ("A", acc, self.term())
                while self.peek() != ")":
                    if self.peek() is None:
                        raise ParseError("Unexpected EOF")
                    acc = ("A", acc, self.term())
                res = acc
            elif head == "Succ":
                res = ("S", self.term())
            elif head == "NatRec":
                res = ("NR", self.term(), self.term(), self.term(), self.term())
            elif head == "Eq":
                res = ("E", self.term(), self.term(), self.term())
            elif head == "Refl":
                res = ("R", self.term(), self.term())
            elif head == "EqRec":
                res = ("ER",) + tuple(self.term() for _ in range(6))
            else:
                raise ParseError("Unknown form: %s" % head)
            self.expect_close()
            return res
        if tok == ")":
            raise ParseError("Unexpected ')'")
        if all_ascii_digits(tok):
            v = rust_parse_usize(tok)
            if v is None or v > MAX_NAT_LITERAL:
                raise ParseError("Natural number literal too large")
            return lit(v)
        return ("V", tok)  # any other token, including `Type`, `Pi`, `->`, `+5`


def parse_program(src):
    """Returns ("ok", [(name, ty, body)]) or ("frontend", reason, k) where k defs were read
    before the failing one. Mirrors `main`: every
    structural / parse error and a duplicate def name is a rejection (exit 1) of the whole
    program, whatever the earlier defs do."""
    toks = tokenize(src)
    pos = 0
    defs = []
    seen = set()

    def get(i):
        return toks[i] if i < len(toks) else None

    while pos < len(toks):
        if toks[pos] != "(" or get(pos + 1) != "def":
            return ("frontend", "Expected (def name type term)", len(defs))
        pos += 2
        n = get(pos)
        if n is None or n in ("(", ")") or all_ascii_digits(n):
            return ("frontend", "Expected (def name type term)", len(defs))
        pos += 1
        p = Parser(toks, pos)
        try:
            ty = p.term()
            body = p.term()
        except ParseError as e:
            return ("frontend", "Parse error: %s" % e, len(defs))
        pos = p.pos
        if get(pos) != ")":
            return ("frontend", "Expected ')' after def", len(defs))
        pos += 1
        if n in seen:
            return ("frontend", "duplicate definition %s" % n, len(defs))
        seen.add(n)
        defs.append((n, ty, body))
    return ("ok", defs)


# ---------------------------------------------------------------------------------------------
# Named AST -> de Bruijn `TT.Tm` (Lean syntax)
# ---------------------------------------------------------------------------------------------


class Conv:
    def __init__(self):
        self.unbound = False
        self.overflow = False  # a `Type usize::MAX` term: Rust rejects, Lean need not

    def tm(self, t, scope, defidx):
        tag = t[0]
        if tag == "S":
            k = 0
            while t[0] == "S":
                k += 1
                t = t[1]
            inner = self.tm(t, scope, defidx)
            return "(succ %s)" % inner if k == 1 else "(sc %d %s)" % (k, inner)
        if tag == "Z":
            return "zero"
        if tag == "N":
            return "nat"
        if tag == "T":
            if t[1] == USIZE_MAX:
                self.overflow = True
            return "(type %d)" % t[1]
        if tag == "V":
            x = t[1]
            for j in range(len(scope) - 1, -1, -1):
                if scope[j] == x:
                    return "(var %d)" % (len(scope) - 1 - j)
            if x in defidx:
                return "(const %d)" % defidx[x]
            self.unbound = True
            return "(var %d)" % (len(scope) + UNBOUND_OFFSET)
        if tag in ("P", "L"):
            a = self.tm(t[2], scope, defidx)
            scope.append(t[1])
            b = self.tm(t[3], scope, defidx)
            scope.pop()
            return "(%s %s %s)" % ("pi" if tag == "P" else "lam", a, b)
        name = {"A": "app", "NR": "natrec", "E": "eq", "R": "refl", "ER": "eqrec"}[tag]
        return "(%s %s)" % (name, " ".join(self.tm(c, scope, defidx) for c in t[1:]))


def convert(defs):
    """[(name, ty, body)] -> (lean list literal, unbound?, overflow?). A def's name is in
    scope only for LATER defs (no self / forward references)."""
    c = Conv()
    defidx = {}
    items = []
    for i, (n, ty, body) in enumerate(defs):
        items.append("(%s, %s)" % (c.tm(ty, [], defidx), c.tm(body, [], defidx)))
        defidx[n] = i
    return "[" + ", ".join(items) + "]", c.unbound, c.overflow


# ---------------------------------------------------------------------------------------------
# Lean side
# ---------------------------------------------------------------------------------------------

MUTANT_TEMPLATE = r"""
namespace TTMut
open TT.Tm

def whnfM (env : TT.Env) : Nat → TT.Tm → Option TT.Tm
  | 0, _ => none
  | f + 1, const c =>
    match env[c]? with
    | some (_, d) => whnfM env f d
    | none => some (const c)
  | f + 1, app g a =>
    match whnfM env f g with
    | some (lam _ b) => whnfM env f (TT.inst b a)
    | some g' => some (app g' a)
    | none => none
  | f + 1, natrec p b s n =>
    match whnfM env f n with
    | some zero => whnfM env f b
    | some (succ k) => whnfM env f (app (app s k) (natrec p b s k))
    | some n' => some (natrec p b s n')
    | none => none
  | f + 1, eqrec A x p px y e =>
    match whnfM env f e with
    | some (refl _ _) => whnfM env f px
    | some e' => some (eqrec A x p px y e')
    | none => none
  | _ + 1, t => some t

def defEqM (env : TT.Env) : Nat → TT.Tm → TT.Tm → Bool
  | 0, _, _ => false
  | f + 1, t1, t2 =>
    match whnfM env f t1, whnfM env f t2 with
    | some w1, some w2 =>
      match w1, w2 with
      @@TYPECASE@@
      | nat, nat => true
      | zero, zero => true
      | var i, var j => i == j
      | const c, const d => c == d
      | succ n1, succ n2 => defEqM env f n1 n2
      | app f1 a1, app f2 a2 => defEqM env f f1 f2 && defEqM env f a1 a2
      | pi A1 B1, pi A2 B2 => defEqM env f A1 A2 && defEqM env f B1 B2
      | lam A1 b1, lam A2 b2 => defEqM env f A1 A2 && defEqM env f b1 b2
      | natrec p1 b1 s1 n1, natrec p2 b2 s2 n2 =>
        defEqM env f p1 p2 && defEqM env f b1 b2 && defEqM env f s1 s2 && defEqM env f n1 n2
      | eq A1 x1 y1, eq A2 x2 y2 =>
        defEqM env f A1 A2 && defEqM env f x1 x2 && defEqM env f y1 y2
      | refl A1 x1, refl A2 x2 => defEqM env f A1 A2 && defEqM env f x1 x2
      | eqrec A1 x1 p1 px1 y1 e1, eqrec A2 x2 p2 px2 y2 e2 =>
        defEqM env f A1 A2 && defEqM env f x1 x2 && defEqM env f p1 p2 &&
          defEqM env f px1 px2 && defEqM env f y1 y2 && defEqM env f e1 e2
      | _, _ => false
    | _, _ => false

def checkWithM (env : TT.Env) (inf : TT.Ctx → TT.Tm → Option TT.Tm) (f : Nat) (Γ : TT.Ctx)
    (t T : TT.Tm) : Bool :=
  match inf Γ t with
  | some A => defEqM env f A T
  | none => false

def expectTypeWithM (env : TT.Env) (inf : TT.Ctx → TT.Tm → Option TT.Tm) (f : Nat)
    (Γ : TT.Ctx) (t : TT.Tm) : Option Nat :=
  match inf Γ t with
  | some A =>
    match whnfM env f A with
    | some (type u) => some u
    | _ => none
  | none => none

def motiveOkM (env : TT.Env) (f : Nat) (pTy dom : TT.Tm) : Bool :=
  match whnfM env f pTy with
  | some (pi D C) =>
    defEqM env f D dom &&
      (match whnfM env f C with
       | some (type _) => true
       | _ => false)
  | _ => false

def inferM (env : TT.Env) : Nat → TT.Ctx → TT.Tm → Option TT.Tm
  | 0, _, _ => none
  | f + 1, Γ, t =>
    let chk := checkWithM env (inferM env f) f
    let ety := expectTypeWithM env (inferM env f) f
    match t with
    | type u => some (type (u + 1))
    | nat => some (type 0)
    | zero => some nat
    @@VARCASE@@
    | const c => (env[c]?).map Prod.fst
    | succ n => if chk Γ n nat then some nat else none
    | pi A B =>
      match ety Γ A, ety (A :: Γ) B with
      | some u, some v => some (type (max u v))
      | _, _ => none
    | lam A b =>
      match ety Γ A, inferM env f (A :: Γ) b with
      | some _, some B => some (pi A B)
      | _, _ => none
    | app g a =>
      match inferM env f Γ g with
      | some T =>
        match whnfM env f T with
        | some (pi A B) => if chk Γ a A then some (TT.inst B a) else none
        | _ => none
      | none => none
    | natrec p b s n =>
      match inferM env f Γ p with
      | some pT =>
        if motiveOkM env f pT nat && chk Γ b (app p zero) &&
            chk Γ s (pi nat (pi (app (p.lift 1) (var 0)) (app (p.lift 2) (succ (var 1))))) &&
            chk Γ n nat
        then some (app p n) else none
      | none => none
    | eq A x y =>
      match ety Γ A with
      | some u => if chk Γ x A && chk Γ y A then some (type u) else none
      | none => none
    | refl A x =>
      match ety Γ A with
      | some _ => if chk Γ x A then some (eq A x x) else none
      | none => none
    | eqrec A x p px y e =>
      match ety Γ A, inferM env f Γ p with
      | some _, some pT =>
        if chk Γ x A && chk Γ y A && motiveOkM env f pT A && chk Γ px (app p x) &&
            chk Γ e (eq A x y)
        then some (app p y) else none
      | _, _ => none

def checkDefsM (f : Nat) : TT.Env → List (TT.Tm × TT.Tm) → Bool
  | _, [] => true
  | env, (T, d) :: rest =>
    match expectTypeWithM env (inferM env f) f [] T with
    | some _ => checkWithM env (inferM env f) f [] d T && checkDefsM f (env ++ [(T, d)]) rest
    | none => false

def checkProgramImpl (fuel : Nat) (prog : List (TT.Tm × TT.Tm)) : Bool :=
  checkDefsM fuel [] prog

end TTMut
"""

MUTANTS = {
    # defEq ignores universe levels
    "univ": ("| type _, type _ => true", "| var i => (Γ[i]?).map (TT.Tm.lift (i + 1))"),
    # the variable rule forgets to lift the context entry
    "nolift": ("| type u1, type u2 => u1 == u2", "| var i => Γ[i]?"),
}


# `import A B` (one or more module names); a trailing `--` / `/- -/` comment is left to the
# header loop, so `import Lean /- why -/` is recognised too.
_IMPORT_RE = re.compile(r"import[ \t]+([\w.«»'!?]+(?:[ \t]+(?!--|/-)[\w.«»'!?]+)*)")


def split_lean_header(text):
    """Split a Lean file into (header imports, rest). The header is the leading run of
    whitespace, `--` / nested `/- -/` comments and `import M` commands; the import commands are
    removed from the returned text (the comments stay). Raises ValueError on `prelude`, which
    cannot be combined with other files."""
    i, n = 0, len(text)
    imports = []
    out = []
    while i < n:
        if text[i].isspace():
            out.append(text[i])
            i += 1
        elif text.startswith("--", i):
            j = text.find("\n", i)
            j = n if j < 0 else j
            out.append(text[i:j])
            i = j
        elif text.startswith("/-", i):
            depth, j = 1, i + 2
            while j < n and depth:
                if text.startswith("/-", j):
                    depth, j = depth + 1, j + 2
                elif text.startswith("-/", j):
                    depth, j = depth - 1, j + 2
                else:
                    j += 1
            if depth:
                raise ValueError("unterminated block comment in Lean header")
            out.append(text[i:j])
            i = j
        else:
            m = _IMPORT_RE.match(text, i)
            if m:
                imports.extend(m.group(1).split())
                i = m.end()
                continue
            if re.match(r"prelude\b", text[i:i + 8]):
                raise ValueError("a `prelude` file cannot be combined with other model files")
            break
    return imports, "".join(out) + text[i:]


def merge_model_sources(texts):
    """Concatenate Lean model files into one. Lean only accepts `import` at the very start of a
    file, so the header imports of every file are hoisted to the top (first occurrence order,
    duplicates dropped) and removed from each file's text."""
    imports, bodies = [], []
    for t in texts:
        imps, body = split_lean_header(t)
        for m in imps:
            if m not in imports:
                imports.append(m)
        bodies.append(body.rstrip("\n") + "\n")
    return "".join("import %s\n" % m for m in imports) + "".join(bodies)


def mutant_source(kind):
    tcase, vcase = MUTANTS[kind]
    return MUTANT_TEMPLATE.replace("@@TYPECASE@@", tcase).replace("@@VARCASE@@", vcase)


def lean_harness(check_fn, fuel, low_fuel):
    return (
        "\nset_option maxRecDepth 100000\nset_option maxHeartbeats 0\n"
        "namespace TTDiff\nopen TT.Tm\n"
        "def sc : Nat → TT.Tm → TT.Tm\n  | 0, t => t\n  | k + 1, t => succ (sc k t)\n"
        "def run (i : Nat) (p : List (TT.Tm × TT.Tm)) : IO Unit :=\n"
        '  IO.println s!"R {i} {%s %d p} {%s %d p}"\n' % (check_fn, fuel, check_fn, low_fuel)
    )


def run_lean_batch(prefix, harness, cases, path, workdir, timeout):
    """cases: [(id, lean_list)]. Returns {id: (bool@fuel, bool@low)} and the raw output."""
    body = [prefix, harness]
    for cid, prog in cases:
        body.append("#eval run %d %s\n" % (cid, prog))
    body.append("end TTDiff\n")
    Path(path).write_text("".join(body), encoding="utf-8")
    try:
        r = subprocess.run(["lean", str(path)], cwd=workdir, capture_output=True, text=True,
                           timeout=timeout)
        out = r.stdout + r.stderr
        if r.returncode != 0:
            # An elaboration error anywhere in the file makes its `R` lines untrustworthy (Lean
            # still prints the #eval output before failing): the batch's cases become errors
            # (retried one per file, then reported as lean-error), never rejections.
            return {}, "LEAN EXIT %d\n%s" % (r.returncode, out)
    except subprocess.TimeoutExpired as e:
        out = "TIMEOUT\n" + ((e.stdout or b"").decode("utf-8", "replace")
                             if isinstance(e.stdout, bytes) else (e.stdout or ""))
        return {}, out
    res = {}
    for line in out.splitlines():
        m = re.match(r"^R (\d+) (true|false) (true|false)$", line.strip())
        if m:
            res[int(m.group(1))] = (m.group(2) == "true", m.group(3) == "true")
    return res, out


def lean_eval(prefix, harness, cases, workdir, tag, batch, jobs, timeout):
    """Evaluate all cases; batches that lose results are retried one case per file."""
    results = {}
    errors = {}
    chunks = [cases[i:i + batch] for i in range(0, len(cases), batch)]

    def do(ix_chunk):
        ix, chunk = ix_chunk
        return chunk, run_lean_batch(prefix, harness, chunk,
                                     Path(workdir) / ("%s_b%04d.lean" % (tag, ix)), workdir,
                                     timeout)

    retry = []
    with ThreadPoolExecutor(max_workers=jobs) as ex:
        for chunk, (res, out) in ex.map(do, enumerate(chunks)):
            results.update(res)
            missing = [c for c in chunk if c[0] not in res]
            if missing:
                if len(chunk) == 1:
                    errors[chunk[0][0]] = out[-2000:]
                else:
                    retry.extend(missing)
    if retry:
        def single(c):
            res, out = run_lean_batch(prefix, harness, [c],
                                      Path(workdir) / ("%s_s%06d.lean" % (tag, c[0])), workdir,
                                      timeout)
            return c, res, out
        with ThreadPoolExecutor(max_workers=jobs) as ex:
            for c, res, out in ex.map(single, retry):
                if c[0] in res:
                    results[c[0]] = res[c[0]]
                else:
                    errors[c[0]] = out[-2000:]
    return results, errors


# ---------------------------------------------------------------------------------------------
# Rust side
# ---------------------------------------------------------------------------------------------


FRONTEND_MSGS = ("Expected (def name type term)", "Parse error:", "Expected ')' after def")
# A program with no `(def ...)` (empty, whitespace or comments only) has no verdict (issue #74).
NO_DEFS_MSG = b"ERROR: no definitions to check (no verdict)\n"


def rust_no_verdict_kind(rust, lean_acc):
    """None if Rust gave a verdict (accept / reject); otherwise the mismatch kind. A run without a
    verdict (exit 2 = internal error / usage, another exit code, a signal, a timeout) must not
    count as agreeing with a Lean rejection. A stack-overflow abort (SIGABRT) on a term Lean also
    rejects is the documented row-12 behaviour (TT_MODEL_GAP.md §1), reported as known."""
    if rust in ("accept", "accept-no-banner", "reject"):
        return None
    if rust in ("crash(-6)", "crash(134)") and lean_acc is False:
        return "rust-abort (known: stack overflow)"
    return "RUST-NO-VERDICT"


def run_rust(tt, path, timeout):
    """-> (verdict, number of "QED [..]" lines, rejected-by-front-end?)"""
    try:
        r = subprocess.run([tt, str(path)], capture_output=True, timeout=timeout)
    except subprocess.TimeoutExpired as e:
        out = e.stdout or b""
        return "timeout", out.count(b"\nQED [") + out.startswith(b"QED ["), False
    out = r.stdout
    nqed = sum(1 for line in out.split(b"\n") if line.startswith(b"QED ["))
    err = r.stderr.decode("utf-8", "replace")
    fe = r.returncode == 1 and (err.startswith(FRONTEND_MSGS) or
                                (err.startswith("REJECTED [") and ": duplicate definition" in err))
    if r.returncode == 0:
        return ("accept" if b"VERIFIED" in out else "accept-no-banner"), nqed, fe
    if r.returncode == 1:
        return "reject", nqed, fe
    if r.returncode == 2 and r.stderr == NO_DEFS_MSG and not out:
        return "no-defs", nqed, fe
    return "crash(%d)" % r.returncode, nqed, fe


# ---------------------------------------------------------------------------------------------
# Generator: typed templates + boundary mutations
# ---------------------------------------------------------------------------------------------


def Ty(u):
    return ("T", u)


def V(x):
    return ("V", x)


def Pi(x, a, b):
    return ("P", x, a, b)


def Lam(x, a, b):
    return ("L", x, a, b)


def Arr(*ts):
    acc = ts[-1]
    for t in reversed(ts[:-1]):
        acc = ("P", None, t, acc)
    return acc


def App(f, *args):
    for a in args:
        f = ("A", f, a)
    return f


def S(n):
    return ("S", n)


def NR(p, b, s, n):
    return ("NR", p, b, s, n)


def Eq(a, x, y):
    return ("E", a, x, y)


def Refl(a, x):
    return ("R", a, x)


def ER(a, x, p, px, y, e):
    return ("ER", a, x, p, px, y, e)


def RAW(s):
    return ("RAW", s)


def children_ix(t):
    tag = t[0]
    if tag in ("P", "L"):
        return (2, 3)
    if tag in ("A", "R"):
        return (1, 2)
    if tag == "S":
        return (1,)
    if tag == "NR":
        return (1, 2, 3, 4)
    if tag == "E":
        return (1, 2, 3)
    if tag == "ER":
        return (1, 2, 3, 4, 5, 6)
    return ()


def free_vars(t, out=None, bound=()):
    if out is None:
        out = set()
    stack = [(t, bound)]
    while stack:
        t, bound = stack.pop()
        tag = t[0]
        if tag == "V":
            if t[1] not in bound:
                out.add(t[1])
        elif tag == "RAW":
            out.update(t[1].replace("(", " ").replace(")", " ").split())
        elif tag in ("P", "L"):
            stack.append((t[2], bound))
            stack.append((t[3], bound + (t[1],) if t[1] is not None else bound))
        else:
            for i in children_ix(t):
                stack.append((t[i], bound))
    return out


def subterms(t, path=(), scope=()):
    """yield (path, node, scope-of-binder-names)."""
    yield path, t, scope
    for i in children_ix(t):
        sc = scope
        if t[0] in ("P", "L") and i == 3 and t[1] is not None:
            sc = scope + (t[1],)
        yield from subterms(t[i], path + (i,), sc)


def replace_at(t, path, new):
    if not path:
        return new
    i = path[0]
    lst = list(t)
    lst[i] = replace_at(t[i], path[1:], new)
    return tuple(lst)


BINDER_POOL = ["x", "y", "z", "n", "m", "k", "a", "b", "h", "ih", "p", "q", "t", "u", "w",
               "e", "j", "x1", "v"]
WEIRD_NAMES = ["Type", "Pi", "Lam", "->", "App", "def", "Succ", "λ", "x'", "+5", "-1", "_",
               "Eq", "α₁", "07a"]


class Printer:
    def __init__(self, rng, fancy_ws=True):
        self.rng = rng
        self.fancy_ws = fancy_ws

    def toks(self, t, out):
        r = self.rng
        tag = t[0]
        if tag == "RAW":
            out.append(t[1])
        elif tag == "N":
            out.append("Nat")
        elif tag == "Z":
            x = r.random()
            out.append("Zero" if x < 0.6 else ("0" if x < 0.97 else "000"))
        elif tag == "V":
            out.append(t[1])
        elif tag == "T":
            x = r.random()
            lv = str(t[1]) if x < 0.95 else ("+%d" % t[1] if x < 0.975 else "0%d" % t[1])
            out += ["(", "Type", lv, ")"]
        elif tag == "S":
            k, inner = 0, t
            while inner[0] == "S":
                k += 1
                inner = inner[1]
            if inner[0] == "Z" and k <= MAX_NAT_LITERAL and r.random() < 0.65:
                out.append(("0" if r.random() < 0.05 else "") + str(k))
            else:
                out += ["(", "Succ"]
                self.toks(t[1], out)
                out.append(")")
        elif tag == "P" and t[1] is None:
            if r.random() < 0.15:
                fv = free_vars(t[3])
                fresh = "_" if "_" not in fv else next(
                    "w%d" % i for i in range(1000) if "w%d" % i not in fv)
                out += ["(", "Pi", fresh]
                self.toks(t[2], out)
                self.toks(t[3], out)
                out.append(")")
                return
            parts = []
            cur = t
            while cur[0] == "P" and cur[1] is None:
                parts.append(cur[2])
                cur = cur[3]
            cut = r.randint(1, len(parts)) if r.random() < 0.3 else len(parts)
            rest = cur
            for a in reversed(parts[cut:]):
                rest = ("P", None, a, rest)
            out += ["(", "->"]
            for a in parts[:cut]:
                self.toks(a, out)
            self.toks(rest, out)
            out.append(")")
        elif tag in ("P", "L"):
            head = "Pi" if tag == "P" else "Lam"
            if r.random() < 0.35:
                binders = []
                cur = t
                while cur[0] == tag and cur[1] is not None and (not binders or r.random() < 0.8):
                    binders.append((cur[1], cur[2]))
                    cur = cur[3]
                out += ["(", head, "("]
                for x, a in binders:
                    out += ["(", x]
                    self.toks(a, out)
                    out.append(")")
                out.append(")")
                self.toks(cur, out)
                out.append(")")
            else:
                out += ["(", head, t[1]]
                self.toks(t[2], out)
                self.toks(t[3], out)
                out.append(")")
        elif tag == "A":
            if r.random() < 0.75:
                args = []
                cur = t
                while cur[0] == "A":
                    args.append(cur[2])
                    cur = cur[1]
                out += ["(", "App"]
                self.toks(cur, out)
                for a in reversed(args):
                    self.toks(a, out)
                out.append(")")
            else:
                out += ["(", "App"]
                self.toks(t[1], out)
                self.toks(t[2], out)
                out.append(")")
        else:
            head = {"NR": "NatRec", "E": "Eq", "R": "Refl", "ER": "EqRec"}[tag]
            out += ["(", head]
            for i in children_ix(t):
                self.toks(t[i], out)
            out.append(")")

    def join(self, toks):
        r = self.rng
        out = [toks[0]] if toks else []
        for a, b in zip(toks, toks[1:]):
            x = r.random()
            if (a in "()" or b in "()") and x < 0.5:
                sep = ""
            elif x < 0.85 or not self.fancy_ws:
                sep = " "
            elif x < 0.93:
                sep = "\n  "
            elif x < 0.95:
                sep = "\t"
            elif x < 0.96:
                sep = "\r\n"
            elif x < 0.97:
                sep = " ; note (def hidden Nat Zero)\n"
            elif x < 0.985:
                sep = r.choice([" ", "　", " ", "\x0b", "\x0c", "\x85", " "])
            else:
                sep = " \n"
            out.append(sep)
            out.append(b)
        return "".join(out)


class Gen:
    def __init__(self, rng):
        self.rng = rng
        self.defs = []  # [(name, ty, body)]
        self.counter = 0
        self.fn1 = []  # (name, pyfun)
        self.fn2 = []  # (name, pyfun, rec, small)
        self.adds = []  # (name, rec)
        self.consts = []  # (name, val)
        self.eqs = []  # (name, e1, e2) proofs of Eq Nat e1 e2
        self.lib = {}

    # -- names
    def dname(self, base):
        self.counter += 1
        if self.rng.random() < 0.04:
            w = self.rng.choice(WEIRD_NAMES)
            if w not in [d[0] for d in self.defs]:
                return w
        return "%s%d" % (base, self.counter)

    def bnames(self, k):
        pool = list(BINDER_POOL)
        self.rng.shuffle(pool)
        names = pool[:k]
        if self.rng.random() < 0.05:
            names[self.rng.randrange(k)] = self.rng.choice(WEIRD_NAMES)
            if len(set(names)) < k:
                names = pool[:k]
        return names

    # -- Nat expressions with tracked values
    def nat_expr(self, d):
        r = self.rng
        opts = ["lit", "lit", "succ", "beta", "natrec"]
        if self.consts:
            opts += ["const"]
        if self.fn1:
            opts += ["fn1", "fn1"]
        if self.fn2:
            opts += ["fn2", "fn2"]
        if "id0" in self.lib:
            opts.append("id")
        if d <= 0:
            opts = ["lit"] + (["const"] if self.consts else [])
        k = r.choice(opts)
        if k == "lit":
            v = r.randint(0, 6)
            return lit(v), v
        if k == "const":
            n, v = r.choice(self.consts)
            return V(n), v
        if k == "succ":
            e, v = self.nat_expr(d - 1)
            return S(e), v + 1
        if k == "fn1":
            n, f = r.choice(self.fn1)
            e, v = self.nat_expr(d - 1)
            return App(V(n), e), f(v)
        if k == "fn2":
            n, f, _rec, small = r.choice(self.fn2)
            e1, v1 = self.nat_expr(d - 1)
            e2, v2 = self.nat_expr(d - 1)
            if small and (v1 > 5 or v2 > 5):
                v1, v2 = r.randint(0, 4), r.randint(0, 4)
                e1, e2 = lit(v1), lit(v2)
            return App(V(n), e1, e2), f(v1, v2)
        if k == "id":
            e, v = self.nat_expr(d - 1)
            return App(V(self.lib["id0"]), NAT, e), v
        if k == "beta":
            (x,) = self.bnames(1)
            e, v = self.nat_expr(d - 1)
            if r.random() < 0.5:
                return App(Lam(x, NAT, S(V(x))), e), v + 1
            return App(Lam(x, NAT, V(x)), e), v
        b, vb = self.nat_expr(d - 1)
        n, vn = self.nat_expr(d - 1)
        kk, ih, z = self.bnames(3)
        return NR(Lam(z, NAT, NAT), b, Lam(kk, NAT, Lam(ih, NAT, S(V(ih)))), n), vb + vn

    def small_nat(self, d=2):
        for _ in range(5):
            e, v = self.nat_expr(d)
            if v <= 40:
                return e, v
        v = self.rng.randint(0, 5)
        return lit(v), v

    # -- templates: each returns (name, ty, body) or None
    def t_add(self):
        x, y, k, ih, z = self.bnames(5)
        rec = self.rng.choice("xy")
        step = Lam(k, NAT, Lam(ih, NAT, S(V(ih))))
        if rec == "x":
            body = NR(Lam(z, NAT, NAT), V(y), step, V(x))
        else:
            body = NR(Lam(z, NAT, NAT), V(x), step, V(y))
        name = self.dname("add")
        ty = Arr(NAT, NAT, NAT) if self.rng.random() < 0.5 else Pi(x, NAT, Pi(y, NAT, NAT))
        self.fn2.append((name, lambda a, b: a + b, rec, False))
        self.adds.append((name, rec))
        return name, ty, Lam(x, NAT, Lam(y, NAT, body))

    def t_fn1(self):
        n, k, ih, z = self.bnames(4)
        kind = self.rng.choice(["double", "pred", "const", "succ"])
        mot = Lam(z, NAT, NAT)
        if kind == "double":
            body, f = NR(mot, ZERO, Lam(k, NAT, Lam(ih, NAT, S(S(V(ih))))), V(n)), (lambda v: 2 * v)
        elif kind == "pred":
            body, f = NR(mot, ZERO, Lam(k, NAT, Lam(ih, NAT, V(k))), V(n)), (lambda v: max(v - 1, 0))
            name = self.dname("pred")
            self.fn1.append((name, f))
            self.lib["pred"] = name
            return name, Arr(NAT, NAT), Lam(n, NAT, body)
        elif kind == "const":
            e, v = self.small_nat(1)
            body, f = e, (lambda _v, v=v: v)
        else:
            body, f = S(V(n)), (lambda v: v + 1)
        name = self.dname(kind)
        self.fn1.append((name, f))
        ty = Arr(NAT, NAT) if self.rng.random() < 0.6 else Pi(n, NAT, NAT)
        return name, ty, Lam(n, NAT, body)

    def t_mul(self):
        if not self.adds:
            return None
        add, _ = self.rng.choice(self.adds)
        x, y, k, ih, z = self.bnames(5)
        body = NR(Lam(z, NAT, NAT), ZERO, Lam(k, NAT, Lam(ih, NAT, App(V(add), V(y), V(ih)))), V(x))
        name = self.dname("mul")
        self.fn2.append((name, lambda a, b: a * b, "x", True))
        return name, Arr(NAT, NAT, NAT), Lam(x, NAT, Lam(y, NAT, body))

    def t_const(self):
        e, v = self.small_nat(3)
        name = self.dname("c")
        self.consts.append((name, v))
        return name, NAT, e

    def t_eqcomp(self):
        e1, v1 = self.small_nat(3)
        e2, v2 = self.small_nat(3)
        if self.rng.random() < 0.85:
            for _ in range(8):
                if v2 == v1:
                    break
                e2, v2 = self.small_nat(3)
            if v2 != v1:
                e2, v2 = lit(v1), v1
        pf = self.rng.choice([e1, e2, lit(v1)])
        name = self.dname("eq")
        if v1 == v2:
            self.eqs.append((name, e1, e2))
        return name, Eq(NAT, e1, e2), Refl(NAT, pf)

    def t_cong_succ(self):
        x, y, h, z = self.bnames(4)
        ty = Pi(x, NAT, Pi(y, NAT, Arr(Eq(NAT, V(x), V(y)), Eq(NAT, S(V(x)), S(V(y))))))
        body = Lam(x, NAT, Lam(y, NAT, Lam(h, Eq(NAT, V(x), V(y)),
                                         ER(NAT, V(x), Lam(z, NAT, Eq(NAT, S(V(x)), S(V(z)))),
                                            Refl(NAT, S(V(x))), V(y), V(h)))))
        name = self.dname("cong_succ")
        self.lib["cong_succ"] = name
        return name, ty, body

    def t_eq_symm(self):
        A, x, y, h, z = self.bnames(5)
        u = self.rng.choice([0, 0, 1])
        ty = Pi(A, Ty(u), Pi(x, V(A), Pi(y, V(A), Arr(Eq(V(A), V(x), V(y)), Eq(V(A), V(y), V(x))))))
        body = Lam(A, Ty(u), Lam(x, V(A), Lam(y, V(A), Lam(h, Eq(V(A), V(x), V(y)), ER(
            V(A), V(x), Lam(z, V(A), Eq(V(A), V(z), V(x))), Refl(V(A), V(x)), V(y), V(h))))))
        name = self.dname("eq_symm")
        if u == 0:
            self.lib["eq_symm"] = name
        return name, ty, body

    def t_eq_trans(self):
        A, x, y, z, h1, h2, w = self.bnames(7)
        ty = Pi(A, Ty(0), Pi(x, V(A), Pi(y, V(A), Pi(z, V(A), Arr(
            Eq(V(A), V(x), V(y)), Eq(V(A), V(y), V(z)), Eq(V(A), V(x), V(z)))))))
        body = Lam(A, Ty(0), Lam(x, V(A), Lam(y, V(A), Lam(z, V(A), Lam(
            h1, Eq(V(A), V(x), V(y)), Lam(h2, Eq(V(A), V(y), V(z)), ER(
                V(A), V(y), Lam(w, V(A), Eq(V(A), V(x), V(w))), V(h1), V(z), V(h2))))))))
        name = self.dname("eq_trans")
        self.lib["eq_trans"] = name
        return name, ty, body

    def t_cong(self):
        A, B, f, x, y, h, z = self.bnames(7)
        ty = Pi(A, Ty(0), Pi(B, Ty(0), Pi(f, Arr(V(A), V(B)), Pi(x, V(A), Pi(y, V(A), Arr(
            Eq(V(A), V(x), V(y)), Eq(V(B), App(V(f), V(x)), App(V(f), V(y)))))))))
        body = Lam(A, Ty(0), Lam(B, Ty(0), Lam(f, Arr(V(A), V(B)), Lam(x, V(A), Lam(y, V(A), Lam(
            h, Eq(V(A), V(x), V(y)), ER(V(A), V(x), Lam(z, V(A), Eq(V(B), App(V(f), V(x)),
                                                                     App(V(f), V(z)))),
                                        Refl(V(B), App(V(f), V(x))), V(y), V(h))))))))
        name = self.dname("cong")
        self.lib["cong"] = name
        return name, ty, body

    def t_add_zero(self):
        if not self.adds:
            return None
        add, rec = self.rng.choice(self.adds)
        n, k, ih, z = self.bnames(4)
        easy_left = rec == "x"
        if self.rng.random() < 0.5:
            # the definitional side (sometimes deliberately the wrong one)
            left = easy_left if self.rng.random() < 0.85 else not easy_left
            lhs = (lambda m: App(V(add), ZERO, m)) if left else (lambda m: App(V(add), m, ZERO))
            return self.dname("add_zero"), Pi(n, NAT, Eq(NAT, lhs(V(n)), V(n))), Lam(n, NAT, Refl(NAT, V(n)))
        # the inductive side
        lhs = (lambda m: App(V(add), m, ZERO)) if easy_left else (lambda m: App(V(add), ZERO, m))
        mot = Lam(k, NAT, Eq(NAT, lhs(V(k)), V(k)))
        if "cong_succ" in self.lib and self.rng.random() < 0.6:
            step_body = App(V(self.lib["cong_succ"]), lhs(V(k)), V(k), V(ih))
        else:
            step_body = ER(NAT, lhs(V(k)), Lam(z, NAT, Eq(NAT, S(lhs(V(k))), S(V(z)))),
                           Refl(NAT, S(lhs(V(k)))), V(k), V(ih))
        if self.rng.random() < 0.1:
            step_body = V(ih)  # false induction step
        body = Lam(n, NAT, NR(mot, Refl(NAT, ZERO), Lam(k, NAT, Lam(ih, Eq(NAT, lhs(V(k)), V(k)), step_body)), V(n)))
        name = self.dname("add_zero_ind")
        self.lib["thm_n"] = (name, lhs)
        return name, Pi(n, NAT, Eq(NAT, lhs(V(n)), V(n))), body

    def t_use_thm(self):
        r = self.rng
        if "thm_n" in self.lib and r.random() < 0.5:
            thm, lhs = self.lib["thm_n"]
            e, v = self.small_nat(2)
            e2 = e if r.random() < 0.8 else self.small_nat(2)[0]
            return self.dname("use"), Eq(NAT, lhs(e2), e2), App(V(thm), e)
        if self.eqs and "eq_symm" in self.lib:
            pf, e1, e2 = r.choice(self.eqs)
            a, b = (e2, e1) if r.random() < 0.85 else (e1, e2)
            return self.dname("sym"), Eq(NAT, a, b), App(V(self.lib["eq_symm"]), NAT, e1, e2, V(pf))
        if "cong" in self.lib and self.fn1:
            fn, f = r.choice(self.fn1)
            e, v = self.small_nat(2)
            x, = self.bnames(1)
            return (self.dname("cg"), Pi(x, NAT, Arr(Eq(NAT, V(x), e), Eq(NAT, App(V(fn), V(x)), App(V(fn), e)))),
                    Lam(x, NAT, App(V(self.lib["cong"]), NAT, NAT, V(fn), V(x), e)))
        return None

    def t_id(self):
        A, x = self.bnames(2)
        u = self.rng.choice([0, 0, 1, 2])
        name = self.dname("id")
        self.lib["id%d" % u] = name
        return name, Pi(A, Ty(u), Arr(V(A), V(A))), Lam(A, Ty(u), Lam(x, V(A), V(x)))

    def t_id_use(self):
        ids = [(k, v) for k, v in self.lib.items() if re.match(r"id\d$", k)]
        if not ids:
            return None
        k, name = self.rng.choice(ids)
        u = int(k[2:])
        if self.rng.random() < 0.5:
            e, v = self.small_nat(2)
            return self.dname("idn"), NAT, App(V(name), NAT, e)
        # (App id (Type v) X) : Type v, needs v + 1 == u
        v = max(u - 1, 0) if self.rng.random() < 0.8 else u
        X = NAT if v == 0 else Ty(v - 1)
        return self.dname("idt"), Ty(v), App(V(name), Ty(v), X)

    def t_univ(self):
        r = self.rng
        u = r.randint(0, 2)
        A, B, a, b = self.bnames(4)
        c = r.randrange(8)
        if c == 0:
            return self.dname("U"), Ty(u + 1), Ty(u)
        if c == 1:
            return self.dname("P"), Ty(u + 2), Pi(A, Ty(u + 1), V(A))
        if c == 2:
            return self.dname("F"), Ty(1), Arr(NAT, Ty(0))
        if c == 3:
            return self.dname("NN"), Ty(0), Arr(NAT, NAT)
        if c == 4:
            return self.dname("EqT"), Ty(1), Eq(Ty(0), NAT, NAT)
        if c == 5:
            v = r.randint(0, 2)
            return (self.dname("K"), Pi(A, Ty(u), Pi(B, Ty(v), Arr(V(A), V(B), V(A)))),
                    Lam(A, Ty(u), Lam(B, Ty(v), Lam(a, V(A), Lam(b, V(B), V(a))))))
        if c == 6:  # Type u : Type u is false
            return self.dname("TT"), Ty(u), Ty(u)
        return self.dname("PU"), Ty(max(u + 1, 1)), Pi(A, Ty(u), Arr(V(A), NAT))

    def t_family(self):
        n, z, k, ih = self.bnames(4)
        body = Lam(n, NAT, NR(Lam(z, NAT, Ty(0)), NAT, Lam(k, NAT, Lam(ih, Ty(0), Arr(NAT, V(ih)))), V(n)))
        name = self.dname("Fam")
        self.lib["fam"] = name
        return name, Arr(NAT, Ty(0)), body

    def t_rep(self):
        if "fam" not in self.lib:
            return None
        T = self.lib["fam"]
        n, k, ih, x = self.bnames(4)
        body = Lam(n, NAT, NR(V(T), ZERO, Lam(k, NAT, Lam(ih, App(V(T), V(k)), Lam(x, NAT, V(ih)))), V(n)))
        name = self.dname("rep")
        self.lib["rep"] = name
        return name, Pi(n, NAT, App(V(T), V(n))), body

    def t_rep_use(self):
        if "rep" not in self.lib:
            return None
        j = self.rng.randint(0, 3)
        nargs = j if self.rng.random() < 0.8 else j + self.rng.choice([-1, 1])
        args = [self.small_nat(1)[0] for _ in range(max(nargs, 0))]
        if self.rng.random() < 0.5 and "fam" in self.lib:
            ty = App(V(self.lib["fam"]), lit(j - len(args) if j >= len(args) else 0))
        else:
            ty = NAT
        return self.dname("ru"), ty, App(V(self.lib["rep"]), lit(j), *args)

    def t_transport(self):
        if "fam" not in self.lib:
            return None
        T = self.lib["fam"]
        n, m, h, t = self.bnames(4)
        ty = Pi(n, NAT, Pi(m, NAT, Arr(Eq(NAT, V(n), V(m)), App(V(T), V(n)), App(V(T), V(m)))))
        body = Lam(n, NAT, Lam(m, NAT, Lam(h, Eq(NAT, V(n), V(m)), Lam(t, App(V(T), V(n)),
                                                                     ER(NAT, V(n), V(T), V(t), V(m), V(h))))))
        return self.dname("transp"), ty, body

    def t_eq_type(self):
        if "fam" in self.lib:
            j = self.rng.randint(0, 2)
            rhs = Arr(*([NAT] * (j + 1)))
            if self.rng.random() < 0.2:
                rhs = Arr(*([NAT] * (j + 2)))
            return (self.dname("eqT"), Eq(Ty(0), App(V(self.lib["fam"]), lit(j)), rhs),
                    Refl(Ty(0), Arr(*([NAT] * (j + 1)))))
        return self.dname("eqT"), Eq(Ty(0), NAT, NAT), Refl(Ty(0), NAT)

    def t_shadow(self):
        r = self.rng
        c = r.randrange(4)
        x, A, B = self.bnames(3)
        if c == 0:
            return self.dname("sh"), Pi(x, NAT, Pi(x, NAT, NAT)), Lam(x, NAT, Lam(x, NAT, V(x)))
        if c == 1 and self.defs:
            d = r.choice(self.defs)[0]
            return self.dname("shd"), Pi(d, NAT, NAT), Lam(d, NAT, S(V(d)))
        if c == 2:
            # K combinator with a shadowed type binder (accepted) / the coerce variant (rejected)
            inner = V(A) if r.random() < 0.7 else V(B)
            return (self.dname("kc"), Pi(A, Ty(0), Pi(x, V(A), Pi(B, Ty(0), inner))),
                    Lam(A, Ty(0), Lam(x, V(A), Lam(A if r.random() < 0.5 else B, Ty(0), V(x)))))
        w = r.choice(["Type", "->", "App", "Pi", "_", "λ", "+5"])
        return (self.dname("wd"), Pi(w, Ty(0), Arr(V(w), V(w))), Lam(w, Ty(0), Lam(x, V(w), V(x))))

    def t_keyword_names(self):
        r = self.rng
        c = r.randrange(4)
        if c == 0:  # binder named Nat: occurrences of `Nat` stay the keyword
            return self.dname("kn"), ("P", "Nat", NAT, NAT), ("L", "Nat", NAT, ZERO)
        if c == 1 and "Type" not in [d[0] for d in self.defs]:
            # (def Type (Type 1) (Type 0)) then `Type` as a bare token is that def
            self.defs.append(("Type", Ty(1), Ty(0)))
            return self.dname("kt"), V("Type"), NAT
        if c == 2 and "Nat" not in [d[0] for d in self.defs]:
            return "Nat", Ty(1), Ty(0)
        return self.dname("kz"), ("P", "Zero", NAT, NAT), ("L", "Zero", NAT, ZERO)

    def t_eqrec_misuse(self):
        """`EqRec` whose every premise holds except (usually) the equality premise: `e` is
        well-typed but is not a proof of `Eq A x y` (wrong endpoints, reversed or unrelated
        hypothesis, a non-equality, an equality at another type). A checker that skips
        `check(eq, Eq A x y)` accepts these, the model rejects them. About 1 in 7 is the
        correct use (accepted by both), so the template is not reject-only."""
        r = self.rng
        x, y, h, z, A = self.bnames(5)
        c = r.randrange(7)
        if c in (0, 1, 2):
            # closed: transport `Refl Nat e1 : Eq Nat e1 e1` along a bogus proof of e1 = e2
            e1, v1 = self.small_nat(2)
            e2, v2 = self.small_nat(2)
            if v2 == v1:
                e2, v2 = S(e2), v2 + 1
            mot = Lam(z, NAT, Eq(NAT, e1, V(z)))
            if c == 0:
                bad = Refl(NAT, r.choice([e1, e2]))  # Eq Nat e1 e1 or Eq Nat e2 e2
            elif c == 1:
                bad = r.choice([e1, ZERO, Refl(Ty(0), NAT), Refl(NAT, S(e2))])  # not Eq Nat e1 e2
            else:
                good = [(pf, a, b) for pf, a, b in self.eqs]
                bad = V(r.choice(good)[0]) if good else Refl(NAT, e2)  # proves some other equation
            return self.dname("erm"), Eq(NAT, e1, e2), ER(NAT, e1, mot, Refl(NAT, e1), e2, bad)
        if c in (3, 4):
            # open: from a hypothesis about the wrong pair (x = x, y = x, x = y at Type 0 ...)
            hyp = r.choice([Eq(NAT, V(x), V(x)), Eq(NAT, V(y), V(y)), Eq(NAT, V(y), V(x)),
                            Eq(NAT, V(x), S(V(y)))])
            mot = Lam(z, NAT, Eq(NAT, V(x), V(z)))
            ty = Pi(x, NAT, Pi(y, NAT, Arr(hyp, Eq(NAT, V(x), V(y)))))
            return (self.dname("erh"), ty,
                    Lam(x, NAT, Lam(y, NAT, Lam(h, hyp, ER(NAT, V(x), mot, Refl(NAT, V(x)), V(y), V(h))))))
        if c == 5:
            # polymorphic: `h : Eq A y x` (reversed) used where `Eq A x y` is required
            u = r.choice([0, 0, 1])
            ty = Pi(A, Ty(u), Pi(x, V(A), Pi(y, V(A), Arr(Eq(V(A), V(y), V(x)), Eq(V(A), V(x), V(y))))))
            mot = Lam(z, V(A), Eq(V(A), V(x), V(z)))
            return (self.dname("erp"), ty,
                    Lam(A, Ty(u), Lam(x, V(A), Lam(y, V(A), Lam(h, Eq(V(A), V(y), V(x)),
                                                                ER(V(A), V(x), mot, Refl(V(A), V(x)), V(y), V(h)))))))
        # control: the correct use (accepted)
        mot = Lam(z, NAT, Eq(NAT, V(x), V(z)))
        ty = Pi(x, NAT, Pi(y, NAT, Arr(Eq(NAT, V(x), V(y)), Eq(NAT, V(x), V(y)))))
        return (self.dname("erok"), ty,
                Lam(x, NAT, Lam(y, NAT, Lam(h, Eq(NAT, V(x), V(y)),
                                            ER(NAT, V(x), mot, Refl(NAT, V(x)), V(y), V(h))))))

    def t_pred_succ(self):
        if "pred" not in self.lib:
            return None
        n, = self.bnames(1)
        rhs = V(n) if self.rng.random() < 0.85 else S(V(n))
        return (self.dname("ps"), Pi(n, NAT, Eq(NAT, App(V(self.lib["pred"]), S(V(n))), rhs)),
                Lam(n, NAT, Refl(NAT, V(n))))

    # -- random simply-typed higher-order terms (beta redexes under binders, shadowing,
    #    NatRec into function types), plus a computed equation about them
    RT_NAMES = ["x", "y", "f", "g", "k"]

    def rt_type(self, d):
        if d <= 0 or self.rng.random() < 0.55:
            return "N"
        return ("->", self.rt_type(d - 1), self.rt_type(d - 1))

    def rt_ast(self, ty):
        if ty == "N":
            return NAT
        a, b = self.rt_ast(ty[1]), self.rt_ast(ty[2])
        if self.rng.random() < 0.15:
            fv = free_vars(b)
            nm = next(n for n in ["q", "r", "s", "w"] if n not in fv)
            return Pi(nm, a, b)
        return Arr(a, b)

    def rt_term(self, ctx, ty, d):
        r = self.rng
        visible = {}
        for n, t in ctx:
            visible[n] = t  # innermost binding wins
        vs = [n for n, t in visible.items() if t == ty]
        ds = [n for n, t in self.lib.get("rt", []) if t == ty and n not in visible]
        opts = []
        if vs:
            opts += ["var"] * 3
        if ds:
            opts += ["def"] * 2
        if ty == "N":
            opts += ["lit", "succ"] + (["app", "natrec", "beta"] if d > 0 else [])
        else:
            opts += ["lam", "lam"] + (["app", "natrec", "beta"] if d > 0 else [])
        k = r.choice(opts)
        if k == "var":
            return V(r.choice(vs))
        if k == "def":
            return V(r.choice(ds))
        if k == "lit":
            return lit(r.randint(0, 3))
        if k == "succ":
            return S(self.rt_term(ctx, "N", d - 1))
        if k == "lam":
            x = r.choice(self.RT_NAMES)
            return Lam(x, self.rt_ast(ty[1]), self.rt_term(ctx + [(x, ty[1])], ty[2], d - 1))
        if k == "app":
            sig = self.rt_type(1)
            return App(self.rt_term(ctx, ("->", sig, ty), d - 1), self.rt_term(ctx, sig, d - 1))
        if k == "beta":
            sig = self.rt_type(1)
            x = r.choice(self.RT_NAMES)
            return App(Lam(x, self.rt_ast(sig), self.rt_term(ctx + [(x, sig)], ty, d - 1)),
                       self.rt_term(ctx, sig, d - 1))
        z, kk, ih = r.choice(self.RT_NAMES), r.choice(self.RT_NAMES), r.choice(self.RT_NAMES)
        if kk == ih and r.random() < 0.7:
            ih = "ih"
        step = Lam(kk, NAT, Lam(ih, self.rt_ast(ty),
                                self.rt_term(ctx + [(kk, "N"), (ih, ty)], ty, d - 1)))
        return NR(Lam(z, NAT, self.rt_ast(ty)), self.rt_term(ctx, ty, d - 1), step,
                  lit(r.randint(0, 3)) if r.random() < 0.6 else self.rt_term(ctx, "N", d - 1))

    def rt_eval(self, t, env):
        tag = t[0]
        if tag == "Z":
            return 0
        if tag == "S":
            return self.rt_eval(t[1], env) + 1
        if tag == "V":
            return env[t[1]] if t[1] in env else self.lib["rtval"][t[1]]
        if tag == "L":
            x, b = t[1], t[3]
            return lambda v: self.rt_eval(b, dict(env, **{x: v}))
        if tag == "A":
            return self.rt_eval(t[1], env)(self.rt_eval(t[2], env))
        if tag == "NR":
            acc = self.rt_eval(t[2], env)
            st = self.rt_eval(t[3], env)
            n = self.rt_eval(t[4], env)
            if n > 50:
                raise OverflowError
            for i in range(n):
                acc = st(i)(acc)
            return acc
        raise ValueError(tag)

    def t_random_term(self):
        ty = self.rt_type(2)
        body = self.rt_term([], ty, self.rng.randint(1, 4))
        name = self.dname("rt")
        self.lib.setdefault("rt", []).append((name, ty))
        try:
            val = self.rt_eval(body, {})
            # apply to literal arguments to get a number
            args = []
            t = ty
            while t != "N":
                if t[1] != "N":
                    raise ValueError("higher-order argument")
                a = self.rng.randint(0, 3)
                args.append(a)
                val = val(a)
                t = t[2]
            if val > 300:
                raise OverflowError
            self.lib.setdefault("rtval", {})[name] = self.rt_eval(body, {})
            self.lib.setdefault("rteq", []).append((name, args, val))
        except (ValueError, OverflowError, RecursionError, TypeError):
            self.lib.setdefault("rtval", {})[name] = None
        return name, self.rt_ast(ty), body

    def t_random_eq(self):
        cands = self.lib.get("rteq", [])
        if not cands:
            return self.t_random_term()
        name, args, val = self.rng.choice(cands)
        v2 = val if self.rng.random() < 0.8 else max(0, val + self.rng.choice([-1, 1]))
        return (self.dname("rteq"), Eq(NAT, App(V(name), *[lit(a) for a in args]) if args else V(name), lit(v2)),
                Refl(NAT, lit(val) if self.rng.random() < 0.5 else (App(V(name), *[lit(a) for a in args]) if args else V(name))))

    TEMPLATES = [
        ("t_random_term", 4), ("t_random_eq", 3),
        ("t_add", 4), ("t_fn1", 4), ("t_mul", 1), ("t_const", 3), ("t_eqcomp", 5),
        ("t_cong_succ", 2), ("t_eq_symm", 2), ("t_eq_trans", 1), ("t_cong", 1),
        ("t_add_zero", 3), ("t_use_thm", 3), ("t_id", 2), ("t_id_use", 2), ("t_univ", 3),
        ("t_family", 2), ("t_rep", 2), ("t_rep_use", 2), ("t_transport", 1), ("t_eq_type", 2),
        ("t_shadow", 2), ("t_keyword_names", 1), ("t_pred_succ", 1), ("t_eqrec_misuse", 2),
    ]

    def build(self, ndefs):
        names, weights = zip(*self.TEMPLATES)
        tries = 0
        while len(self.defs) < ndefs and tries < ndefs * 10:
            tries += 1
            t = self.rng.choices(names, weights)[0]
            res = getattr(self, t)()
            if res is not None and res[0] not in [d[0] for d in self.defs]:
                self.defs.append(res)
        return self.defs


# ---- mutations ----

MALFORMED = [
    "(Pi (x Nat) Nat)", "(Pi () Nat)", "(Lam () Nat)", "(-> Nat)", "(App Zero)", "(Succ)",
    "(Type)", "(Type -1)", "(Type x)", "(Nat)", "(Foo Zero)", "(Lam 0 Nat Zero)", "1025",
    "99999999999999999999999", "(Type 18446744073709551616)", "(Lam ((x Nat) y) x)",
    "(Pi ((x Nat)) x Nat)", "(Succ Zero Zero)", "(Type ++1)", "(Type +)", ")", "(", "(Zero)",
]
VALID_ODD = [
    "(Type +1)", "(Type 01)", "0001024", "1024", "007", "(Pi ((x Nat)) Nat)", "(-> Nat Nat Nat)",
    "(Lam ((x Nat) (y Nat)) x)", "+5", "(Type 18446744073709551614)", "(Lam Type (Type 0) Type)",
    "(Pi Nat Nat Nat)", "(Lam -> Nat ->)", "(Eq Nat 0 1)", "(Refl Nat 0)", "(Type 0)", "(Type 2)",
    "Type", "->", "_",
]


def mutate(gen, defs, rng):
    """Apply one boundary mutation; returns (defs, label)."""
    if not defs:
        return defs, "none"
    defs = list(defs)
    i = min(len(defs) - 1, max(0, len(defs) - 1 - int(rng.expovariate(1.0))))
    name, ty, body = defs[i]
    part = 2 if rng.random() < 0.65 else 1
    tgt = defs[i][part]
    subs = list(subterms(tgt))
    earlier = [d[0] for d in defs[:i]]
    later = [d[0] for d in defs[i + 1:]]

    def put(path, new, label):
        d = list(defs[i])
        d[part] = replace_at(tgt, path, new)
        defs[i] = tuple(d)
        return defs, label

    def pick(pred):
        c = [s for s in subs if pred(s[1])]
        return rng.choice(c) if c else None

    def atom(scope):
        c = [ZERO, NAT, Ty(0), Ty(1), lit(rng.randint(1, 3)), Eq(NAT, ZERO, lit(1)),
             Refl(NAT, ZERO), Arr(NAT, NAT)]
        c += [V(x) for x in scope if x is not None] + [V(x) for x in earlier]
        return rng.choice(c)

    ops = ["swap", "swap", "univ", "lit", "binder_rename", "var_rename", "drop_binder",
           "binder_type", "eq", "motive", "arity", "dup", "selfref", "fwdref", "unbound",
           "type_in_type", "malformed", "valid_odd", "valid_odd"]
    op = rng.choice(ops)
    path, node, scope = rng.choice(subs)
    if op == "swap":
        if rng.random() < 0.5:
            dj = rng.choice(defs)
            pool = list(subterms(dj[rng.choice((1, 2))]))
            new = rng.choice(pool)[1]
        else:
            new = atom(scope)
        return put(path, new, "swap")
    if op == "univ":
        s = pick(lambda t: t[0] == "T")
        if s:
            u = s[1][1]
            return put(s[0], Ty(max(0, u + rng.choice([-1, 1, 1, 2]))), "univ")
        return put(path, Ty(rng.randint(0, 2)), "univ-insert")
    if op == "lit":
        s = pick(lambda t: t[0] in ("S", "Z"))
        if s:
            k, t = 0, s[1]
            while t[0] == "S":
                k += 1
                t = t[1]
            c = rng.random()
            if c < 0.6:
                return put(s[0], lit(max(0, k + rng.choice([-1, 1]))), "lit+-1")
            return put(s[0], RAW(rng.choice(["1024", "1025", "0001024", "01", "+1"])), "lit-raw")
        return put(path, lit(rng.randint(0, 3)), "lit-insert")
    if op == "binder_rename":
        s = pick(lambda t: t[0] in ("P", "L") and t[1] is not None)
        if s:
            t = s[1]
            cands = earlier + [x for x in s[2] if x] + ["Nat", "Zero", "Type", "_", "fresh", "->"]
            return put(s[0], (t[0], rng.choice(cands), t[2], t[3]), "binder-rename")
    if op == "var_rename":
        s = pick(lambda t: t[0] == "V")
        if s:
            cands = earlier + later + [name, "Nat", "Zero", "undefined_q"] + [x for x in s[2] if x]
            return put(s[0], V(rng.choice(cands)), "var-rename")
    if op == "drop_binder":
        s = pick(lambda t: t[0] in ("P", "L"))
        if s:
            return put(s[0], s[1][3], "drop-binder")
    if op == "binder_type":
        s = pick(lambda t: t[0] in ("P", "L"))
        if s:
            t = s[1]
            nt = rng.choice([NAT, Ty(0), Ty(1), Eq(NAT, ZERO, ZERO), Arr(NAT, NAT), ZERO])
            return put(s[0], (t[0], t[1], nt, t[3]), "binder-type")
    if op == "eq":
        s = pick(lambda t: t[0] in ("E", "R"))
        if s:
            t = s[1]
            if t[0] == "E":
                if rng.random() < 0.5:
                    return put(s[0], ("E", t[1], t[3], t[2]), "eq-flip")
                return put(s[0], Eq(NAT, ZERO, lit(1)), "eq-0-1")
            return put(s[0], Refl(t[1], rng.choice([ZERO, lit(1), S(t[2])])), "refl-arg")
    if op == "motive":
        s = pick(lambda t: t[0] in ("NR", "ER"))
        if s:
            t = s[1]
            z, e = "zz", "ee"
            if t[0] == "NR":
                mot = rng.choice([Lam(z, Ty(0), NAT), NAT, Lam(z, NAT, ZERO), Lam(z, NAT, Ty(0)),
                                  Lam(z, NAT, Lam(e, NAT, NAT)), Arr(NAT, NAT)])
                return put(s[0], ("NR", mot) + t[2:], "natrec-motive")
            A = t[1]
            mot = rng.choice([Lam(z, Ty(0), Eq(NAT, ZERO, ZERO)), Lam(z, A, V(z)), A,
                              Lam(z, A, Lam(e, Eq(A, t[2], V(z)), Eq(A, V(z), t[2]))),
                              Lam(z, A, Eq(A, t[2], t[2]))])
            return put(s[0], ("ER", A, t[2], mot) + t[4:], "eqrec-motive")
    if op == "arity":
        s = pick(lambda t: t[0] == "A")
        if s:
            if rng.random() < 0.5:
                return put(s[0], s[1][1], "app-drop-arg")
            return put(s[0], App(s[1], atom(s[2])), "app-extra-arg")
        return put(path, App(node, ZERO), "app-insert")
    if op == "dup" and i > 0:
        d = list(defs[i])
        d[0] = rng.choice(earlier)
        defs[i] = tuple(d)
        return defs, "dup-name"
    if op == "selfref":
        return put(path, V(name), "self-ref")
    if op == "fwdref" and later:
        return put(path, V(rng.choice(later)), "forward-ref")
    if op == "unbound":
        return put(path, V(rng.choice(["q_unbound", "Nat'", "zero", "nat"])), "unbound")
    if op == "type_in_type":
        u = rng.randint(0, 2)
        defs.insert(i, (gen.dname("tit"), Ty(u), Ty(u + rng.choice([0, 0, -1 if u else 0, 1]))))
        return defs, "type-in-type"
    if op == "malformed":
        return put(path, RAW(rng.choice(MALFORMED)), "malformed")
    if op == "valid_odd":
        return put(path, RAW(rng.choice(VALID_ODD)), "valid-odd")
    return put(path, atom(scope), "swap-fallback")


def text_mutation(toks, rng):
    toks = list(toks)
    if len(toks) < 3:
        return toks, "none"
    j = rng.randrange(len(toks))
    c = rng.randrange(7)
    if c == 0:
        del toks[j]
        return toks, "tok-delete"
    if c == 1:
        toks.insert(j, toks[j])
        return toks, "tok-dup"
    if c == 2 and j + 1 < len(toks):
        toks[j], toks[j + 1] = toks[j + 1], toks[j]
        return toks, "tok-swap"
    if c == 3:
        toks.insert(j, rng.choice(["(", ")", "Zero", "Nat", "(Type 0)"]))
        return toks, "tok-insert"
    if c == 4 and j + 1 < len(toks) and toks[j] not in "()" and toks[j + 1] not in "()":
        toks[j:j + 2] = [toks[j] + rng.choice(["\x1c", "​", ""]) + toks[j + 1]]
        return toks, "tok-merge(non-ws)"
    if c == 5:
        toks.insert(j, rng.choice([";c\r", "; c\r\n", ";\n"]))
        return toks, "comment-cr"
    toks.insert(j, rng.choice(["\x1f", "᠎", "﻿"]))
    return toks, "non-rust-ws"


def gen_case(rng, mutate_p):
    gen = Gen(rng)
    ndefs = rng.choice([1, 2, 2, 3, 3, 4, 4, 5, 6, 8])
    defs = gen.build(ndefs)
    labels = []
    if rng.random() < mutate_p:
        nm = 1 if rng.random() < 0.85 else 2
        for _ in range(nm):
            defs, lab = mutate(gen, defs, rng)
            labels.append(lab)
        if rng.random() < 0.3:
            more = Gen(rng)
            more.counter = 500
            more.defs = list(defs)
            more.fn1, more.fn2, more.adds = gen.fn1, gen.fn2, gen.adds
            more.consts, more.eqs, more.lib = gen.consts, gen.eqs, gen.lib
            defs = more.build(len(defs) + rng.randint(1, 2))
    pr = Printer(rng)
    toks = []
    for n, ty, body in defs:
        toks += ["(", "def", n]
        pr.toks(ty, toks)
        pr.toks(body, toks)
        toks.append(")")
    if rng.random() < 0.06:
        toks, lab = text_mutation(toks, rng)
        labels.append(lab)
    text = pr.join(toks)
    if rng.random() < 0.05:
        text = "; generated\n" + text + rng.choice(["\n", "", " ; tail", "\r\n"])
    return text, labels or ["unmutated"]


# ---------------------------------------------------------------------------------------------
# Extraction of programs embedded in xiryu-kernel/tests/tt_cli.rs
# ---------------------------------------------------------------------------------------------

def rust_string_literals(src):
    """Yield (start, end, value, is_raw) for every string literal (skipping comments)."""
    i, n = 0, len(src)
    while i < n:
        c = src[i]
        if src.startswith("//", i):
            j = src.find("\n", i)
            i = n if j < 0 else j
            continue
        if src.startswith("/*", i):
            j = src.find("*/", i + 2)
            i = n if j < 0 else j + 2
            continue
        m = re.match(r'r(#*)"', src[i:i + 20])
        if m and (i == 0 or not (src[i - 1].isalnum() or src[i - 1] == "_")):
            hashes = m.group(1)
            start = i
            i += len(m.group(0))
            j = src.find('"' + hashes, i)
            yield start, j + 1 + len(hashes), src[i:j], True
            i = j + 1 + len(hashes)
            continue
        if c == "'":
            m = re.match(r"'(\\.|[^\\'])'", src[i:i + 4])
            if m:
                i += len(m.group(0))
                continue
            i += 1
            continue
        if c == '"':
            start = i
            i += 1
            buf = []
            while src[i] != '"':
                if src[i] == "\\":
                    e = src[i + 1]
                    if e == "\n":
                        i += 2
                        while i < n and src[i] in " \t\n\r":
                            i += 1
                        continue
                    if e == "u":
                        j = src.index("}", i)
                        buf.append(chr(int(src[i + 3:j], 16)))
                        i = j + 1
                        continue
                    if e == "x":
                        buf.append(chr(int(src[i + 2:i + 4], 16)))
                        i += 4
                        continue
                    buf.append({"n": "\n", "t": "\t", "r": "\r", "0": "\0", "\\": "\\",
                                '"': '"', "'": "'"}[e])
                    i += 2
                    continue
                buf.append(src[i])
                i += 1
            yield start, i + 1, "".join(buf), False
            i += 1
            continue
        i += 1


def extract_rust_tests(path):
    src = Path(path).read_text(encoding="utf-8")
    lits = list(rust_string_literals(src))
    bindings = []  # (pos, name, value)
    programs = []
    skipped = 0

    def lookup(name, pos):
        val = None
        for p, nm, v in bindings:
            if p < pos and nm == name:
                val = v
        return val

    def fmt_resolve(tmpl, pos, args):
        out, k, ai = [], 0, 0
        while k < len(tmpl):
            if tmpl.startswith("{{", k):
                out.append("{")
                k += 2
            elif tmpl.startswith("}}", k):
                out.append("}")
                k += 2
            elif tmpl[k] == "{":
                j = tmpl.index("}", k)
                key = tmpl[k + 1:j]
                if key == "":
                    if ai >= len(args):
                        return None
                    v = args[ai]
                    ai += 1
                else:
                    v = lookup(key, pos)
                if v is None:
                    return None
                out.append(v)
                k = j + 1
            else:
                out.append(tmpl[k])
                k += 1
        return "".join(out)

    add_val = None
    for start, end, val, _raw in lits:
        before = src[max(0, start - 200):start]
        after = src[end:end + 200]
        is_fmt = re.search(r"format!\(\s*$", before) is not None
        text = val
        if is_fmt:
            args = []
            m = re.match(r"\s*((?:,\s*[A-Za-z_][A-Za-z0-9_]*\s*)*)\)", after)
            if m:
                args = [lookup(a.strip(), start) for a in m.group(1).split(",") if a.strip()]
                if any(a is None for a in args):
                    args = []
            text = fmt_resolve(val, start, args)
        mb = re.search(r"(?:let|const)\s+([A-Za-z_][A-Za-z0-9_]*)\s*(?::\s*&str\s*)?=\s*(?:&?format!\(\s*)?$",
                       before)
        if mb and text is not None:
            bindings.append((start, mb.group(1), text))
            if mb.group(1) == "ADD":
                add_val = text
        tuple_first = re.search(r"\(\s*$", before) and re.match(r"\s*,\s*\"", after) and \
            not re.search(r"[A-Za-z_!]\s*\(\s*$", before)
        if not (("(def" in val) or tuple_first):
            continue
        if text is None:
            skipped += 1
            continue
        if re.search(r"with_add\(\s*&?(?:format!\(\s*)?$", before) and add_val is not None:
            text = "%s\n%s" % (add_val, text)
        programs.append(text)
    uniq = []
    for p in programs:
        if p not in uniq:
            uniq.append(p)
    return uniq, skipped


# ---------------------------------------------------------------------------------------------
# Driver
# ---------------------------------------------------------------------------------------------


def main():
    here = Path(__file__).resolve().parent
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--tt", default=str(here.parent / "xiryu-kernel" / "target" / "release" / "xiryu-tt"),
                    help="path to the xiryu-tt binary")
    ap.add_argument("--model", nargs="+", default=[str(here / "XiryuTTSoundness.lean")],
                    help="Lean files concatenated as the model prefix (header imports hoisted; must define TT.checkProgramImpl)")
    ap.add_argument("--toolchain", default=str(here / "lean-toolchain"))
    ap.add_argument("--seed", type=int, default=7)
    ap.add_argument("--count", type=int, default=0, help="number of random programs")
    ap.add_argument("--mutate-p", type=float, default=0.45)
    ap.add_argument("--files", nargs="*", default=[], help=".xrytt files to add as cases")
    ap.add_argument("--extract-rust-tests", nargs="*", default=[],
                    help="Rust test sources whose embedded .xrytt strings become cases")
    ap.add_argument("--targeted", action="store_true",
                    help="add the targeted usize-overflow cases (known divergence)")
    ap.add_argument("--fuel", type=int, default=100000)
    ap.add_argument("--low-fuel", type=int, default=1000)
    ap.add_argument("--recheck-fuel", type=int, default=400000,
                    help="re-evaluate Lean rejections at this fuel (0 = off)")
    ap.add_argument("--mutant-model", choices=sorted(MUTANTS), default=None)
    ap.add_argument("--batch", type=int, default=100)
    ap.add_argument("--jobs", type=int, default=max(1, (os.cpu_count() or 2) // 2))
    ap.add_argument("--rust-timeout", type=float, default=20.0)
    ap.add_argument("--lean-timeout", type=float, default=1800.0)
    ap.add_argument("--out", default=None, help="directory for cases, Lean files, mismatches")
    ap.add_argument("--save-mismatches", type=int, default=10)
    args = ap.parse_args()

    t_all = time.time()
    out = Path(args.out or tempfile.mkdtemp(prefix="tt_difftest_")).resolve()
    (out / "cases").mkdir(parents=True, exist_ok=True)
    (out / "mismatch").mkdir(exist_ok=True)
    lean_dir = out / "lean"
    lean_dir.mkdir(exist_ok=True)
    shutil.copy(args.toolchain, lean_dir / "lean-toolchain")
    elan = Path.home() / ".elan" / "bin"
    if elan.is_dir():
        os.environ["PATH"] = str(elan) + os.pathsep + os.environ.get("PATH", "")
    for m in args.model:
        if not Path(m).is_file():
            sys.exit("model file not found: %s (pass --model Core.lean AlgoDefs.lean ...)" % m)
    try:
        prefix = merge_model_sources([Path(m).read_text(encoding="utf-8") for m in args.model])
    except ValueError as e:
        sys.exit("cannot combine --model files: %s" % e)
    if args.mutant_model:
        prefix += mutant_source(args.mutant_model)
        check_fn = "TTMut.checkProgramImpl"
    else:
        check_fn = "TT.checkProgramImpl"

    # ---- cases
    t0 = time.time()
    cases = []  # dict(id, src, origin, labels)
    rng = random.Random(args.seed)
    for k in range(args.count):
        text, labels = gen_case(rng, args.mutate_p)
        cases.append({"src": text, "origin": "random#%d" % k, "labels": labels})
    for f in args.files:
        cases.append({"src": Path(f).read_text(encoding="utf-8"), "origin": f, "labels": ["file"]})
    n_extracted = 0
    for f in args.extract_rust_tests:
        progs, skipped = extract_rust_tests(f)
        n_extracted += len(progs)
        print("extracted %d distinct programs from %s (%d literals skipped: unresolved format! placeholders)"
              % (len(progs), f, skipped))
        for j, p in enumerate(progs):
            cases.append({"src": p, "origin": "%s#%d" % (f, j), "labels": ["extracted"]})
    if args.targeted:
        for src in ["(def t (Type 0) (Type 18446744073709551615))",
                    "(def t (Type 18446744073709551615) Nat)",
                    "(def t (Type 18446744073709551615) (Type 18446744073709551614))",
                    "(def t (Type 18446744073709551614) (Type 18446744073709551613))"]:
            cases.append({"src": src, "origin": "targeted-overflow", "labels": ["targeted"]})
    for i, c in enumerate(cases):
        c["id"] = i
        p = out / "cases" / ("c%05d.xrytt" % i)
        p.write_bytes(c["src"].encode("utf-8"))
        c["path"] = p
        res = parse_program(c["src"])
        if res[0] == "frontend":
            c["frontend"], c["fe_at"] = res[1], res[2]
        else:
            c["frontend"] = None
            c["ndefs"] = len(res[1])
            c["lean"], c["unbound"], c["overflow"] = convert(res[1])
    t_gen = time.time() - t0

    # ---- Rust
    t0 = time.time()
    with ThreadPoolExecutor(max_workers=os.cpu_count() or 4) as ex:
        rres = list(ex.map(lambda c: run_rust(args.tt, c["path"], args.rust_timeout), cases))
    for c, r in zip(cases, rres):
        c["rust"], c["nqed"], c["rust_fe"] = r
    t_rust = time.time() - t0

    # ---- Lean
    t0 = time.time()
    # A program with no def is not sent to Lean: the binary must give no verdict (TT_MODEL_GAP.md
    # row 15), which is compared below without the model.
    to_lean = [(c["id"], c["lean"]) for c in cases if c["frontend"] is None and c["ndefs"] > 0]
    harness = lean_harness(check_fn, args.fuel, args.low_fuel)
    lres, lerr = lean_eval(prefix, harness, to_lean, lean_dir, "main", args.batch, args.jobs,
                           args.lean_timeout)
    t_lean = time.time() - t0
    recheck_changed = []
    t_recheck = 0.0
    n_rechecked = 0
    if args.recheck_fuel:
        t0 = time.time()
        rej = [(cid, prog) for cid, prog in to_lean if cid in lres and not lres[cid][0]]
        n_rechecked = len(rej)
        if rej:
            h2 = lean_harness(check_fn, args.recheck_fuel, args.fuel)
            r2, _e2 = lean_eval(prefix, h2, rej, lean_dir, "recheck", args.batch, args.jobs,
                                args.lean_timeout)
            recheck_changed = [cid for cid in r2 if r2[cid][0] != lres[cid][0]]
            n_rechecked = len(r2)
            # Use the higher-fuel verdict in the comparison (acceptance is sound at any fuel).
            for cid in recheck_changed:
                lres[cid] = (r2[cid][0], lres[cid][1])
        t_recheck = time.time() - t0

    # ---- compare
    cnt = {}

    def inc(k):
        cnt[k] = cnt.get(k, 0) + 1

    mismatches = []
    lowfuel_ids = []
    structural = []
    for c in cases:
        # Front-end mirror check, independent of Lean: Rust prints one "QED [name]" per def
        # before stopping, so the converter's def count / failure position must match it.
        nq, fe, verdict = c["nqed"], c["rust_fe"], c["rust"]
        if c["frontend"] is None:
            n = c["ndefs"]
            ok = ((verdict.startswith("accept") and nq == n and not fe) or
                  (verdict == "reject" and nq < n and not fe) or
                  (verdict not in ("reject",) and not verdict.startswith("accept") and nq <= n))
        else:
            k = c["fe_at"]
            ok = ((verdict == "reject" and ((fe and nq == k) or (not fe and nq < k))) or
                  (verdict not in ("reject",) and not verdict.startswith("accept") and nq <= k))
        if not ok:
            structural.append(c)
        rust_acc = c["rust"] in ("accept", "accept-no-banner")
        inc("rust:" + c["rust"])
        if c["frontend"] is None and c["ndefs"] == 0:
            inc("no-defs")
            if c["rust"] == "no-defs":
                inc("agree:no-defs")
            else:
                mismatches.append((c, "NO-DEFS-NOT-NO-VERDICT"))
            continue
        if c["frontend"] is not None:
            inc("frontend-rejected")
            lean_acc = False
            inc("lean:frontend-reject")
        elif c["id"] in lres:
            lean_acc, low_acc = lres[c["id"]]
            inc("lean:accept" if lean_acc else "lean:reject")
            if lean_acc != low_acc:
                inc("lean:low-fuel-differs")
                lowfuel_ids.append(c["id"])
            if c["unbound"]:
                inc("unbound-name cases (sent to Lean)")
        else:
            inc("lean:error")
            lean_acc = None
        if lean_acc is None:
            mismatches.append((c, "lean-error"))
            continue
        nv = rust_no_verdict_kind(c["rust"], lean_acc)
        if nv is not None:
            mismatches.append((c, nv))
            continue
        if rust_acc != lean_acc:
            # Known divergence is one-directional: Rust rejects (u + 1 overflows), Lean accepts.
            known = c["frontend"] is None and c["overflow"] and not rust_acc and lean_acc
            kind = "usize-overflow (known)" if known else "UNEXPLAINED"
            mismatches.append((c, kind))
        else:
            inc("agree:" + ("accept" if rust_acc else "reject"))
        for lab in c["labels"]:
            inc("label:%s:%s" % (lab, "acc" if rust_acc else "rej"))

    for c in structural:
        mismatches.append((c, "FRONTEND-STRUCTURE"))
    unexplained = [m for m in mismatches if not m[1].endswith("(known)") and "(known:" not in m[1]]
    for j, (c, kind) in enumerate(mismatches[:args.save_mismatches]):
        d = out / "mismatch" / ("m%02d_c%05d" % (j, c["id"]))
        d.mkdir(exist_ok=True)
        (d / "prog.xrytt").write_bytes(c["src"].encode("utf-8"))
        (d / "info.txt").write_text(
            "origin: %s\nlabels: %s\nkind: %s\nrust: %s\nlean: %s\nfrontend: %s\nlean term: %s\n%s\n"
            % (c["origin"], c["labels"], kind, c["rust"],
               lres.get(c["id"]), c["frontend"], c.get("lean"), lerr.get(c["id"], "")),
            encoding="utf-8")

    total = len(cases)
    print("=== tt_difftest: seed=%d count=%d files=%d extracted=%d targeted=%s model=%s%s ==="
          % (args.seed, args.count, len(args.files), n_extracted, args.targeted,
             " ".join(args.model), (" MUTANT=" + args.mutant_model) if args.mutant_model else ""))
    print("out dir: %s" % out)
    print("total cases          %d" % total)
    print("rust                 accept=%d reject=%d other=%s" % (
        cnt.get("rust:accept", 0), cnt.get("rust:reject", 0),
        {k[5:]: v for k, v in cnt.items() if k.startswith("rust:") and k not in ("rust:accept", "rust:reject")}))
    for c in cases:
        if c["rust"] not in ("accept", "reject"):
            print("  rust %s on case %d (%s); lean=%s" % (c["rust"], c["id"], c["origin"],
                                                        lres.get(c["id"], "frontend-rejected" if c["frontend"]
                                                                 is not None else "not sent (no defs)")))
    print("frontend-rejected    %d (not sent to Lean; expected verdict reject)" % cnt.get("frontend-rejected", 0))
    print("no defs              %d (not sent to Lean; expected no verdict, exit 2): agree=%d"
          % (cnt.get("no-defs", 0), cnt.get("agree:no-defs", 0)))
    print("sent to Lean         %d (of which with unbound names: %d)" % (
        len(to_lean), cnt.get("unbound-name cases (sent to Lean)", 0)))
    print("front-end structure  %d mismatches (Rust QED count / parse-error position vs converter)"
          % len(structural))
    print("lean                 accept=%d reject=%d error=%d" % (
        cnt.get("lean:accept", 0), cnt.get("lean:reject", 0), cnt.get("lean:error", 0)))
    print("agree                accept=%d reject=%d" % (cnt.get("agree:accept", 0), cnt.get("agree:reject", 0)))
    print("mismatches           %d (unexplained=%d, known: usize-overflow / stack-overflow abort=%d)" % (
        len(mismatches), len(unexplained), len(mismatches) - len(unexplained)))
    for c, kind in mismatches[:10]:
        print("  - case %d [%s] %s rust=%s lean=%s labels=%s" % (
            c["id"], kind, c["origin"], c["rust"], lres.get(c["id"]), c["labels"]))
    print("fuel                 fuel=%d: verdict differs at low fuel %d in %d cases; "
          "%d Lean rejections re-evaluated at fuel %d: %d changed"
          % (args.fuel, args.low_fuel, cnt.get("lean:low-fuel-differs", 0), n_rechecked,
             args.recheck_fuel, len(recheck_changed)))
    for cid in lowfuel_ids[:10]:
        print("  low-fuel differs: case %d (%s) rust=%s lean=%s" % (
            cid, cases[cid]["origin"], cases[cid]["rust"], lres[cid]))
    for cid in recheck_changed[:10]:
        print("  recheck changed: case %d (%s)" % (cid, cases[cid]["origin"]))
    labs = sorted(k for k in cnt if k.startswith("label:"))
    if labs:
        agg = {}
        for k in labs:
            _, lab, v = k.split(":")
            agg.setdefault(lab, [0, 0])[0 if v == "acc" else 1] += cnt[k]
        print("rust verdict by mutation label (acc/rej): " + ", ".join(
            "%s=%d/%d" % (k, a, r) for k, (a, r) in sorted(agg.items())))
    print("wall time            gen+convert=%.1fs rust=%.1fs lean=%.1fs recheck=%.1fs total=%.1fs"
          % (t_gen, t_rust, t_lean, t_recheck, time.time() - t_all))
    if args.mutant_model:
        verdict_mm = [m for m in mismatches if m[1] not in ("lean-error", "FRONTEND-STRUCTURE")]
        n_lean_err = sum(1 for m in mismatches if m[1] == "lean-error")
        print("mutant detection     verdict mismatches=%d (lean-error=%d, front-end-structure=%d)"
              % (len(verdict_mm), n_lean_err, len(structural)))
        return 0 if verdict_mm and not n_lean_err else 1
    return 1 if unexplained else 0


if __name__ == "__main__":
    sys.setrecursionlimit(1_000_000)
    threading.stack_size(512 * 1024 * 1024)
    result = []

    def _main():
        try:
            result.append(main())
        except SystemExit as e:  # sys.exit() inside a thread would be swallowed silently
            if e.code not in (None, 0):
                print(e.code, file=sys.stderr)
            result.append(1 if e.code else 0)
        except BaseException:
            import traceback
            traceback.print_exc()
            result.append(2)

    th = threading.Thread(target=_main)
    th.start()
    th.join()
    sys.exit(result[0] if result else 1)
