//! NNF, Tseitin CNF emitter, DIMACS serializer, and BMC/k-Induction/LTL CNF builders.
//! Exact semantic mirror of `xiryu-forge/bmc_compiler.py` (untrusted frontend).

use std::fmt::Write as _;
use std::io::Write as _;

use crate::json::Json;

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Mode {
    Bmc,
    Induction,
    Ltl,
    LtlComplete,
}

impl Mode {
    pub fn parse(s: &str) -> Result<Self, String> {
        match s {
            "bmc" => Ok(Mode::Bmc),
            "induction" => Ok(Mode::Induction),
            "ltl" => Ok(Mode::Ltl),
            "ltl_complete" => Ok(Mode::LtlComplete),
            other => Err(format!("unknown mode {other:?}")),
        }
    }

    pub fn as_str(self) -> &'static str {
        match self {
            Mode::Bmc => "bmc",
            Mode::Induction => "induction",
            Mode::Ltl => "ltl",
            Mode::LtlComplete => "ltl_complete",
        }
    }
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub enum Val {
    Bool(bool),
    Enum(String),
    Int(i64),
}

impl Val {
    pub fn from_json(j: &Json) -> Result<Self, String> {
        match j {
            Json::Bool(b) => Ok(Val::Bool(*b)),
            Json::Str(s) => Ok(Val::Enum(s.clone())),
            Json::Int(n) => Ok(Val::Int(*n)),
            other => Err(format!("invalid domain value JSON: {other:?}")),
        }
    }

    pub fn to_json(&self) -> Json {
        match self {
            Val::Bool(b) => Json::Bool(*b),
            Val::Enum(s) => Json::Str(s.clone()),
            Val::Int(n) => Json::Int(*n),
        }
    }
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum DeclKind {
    Bool,
    Enum,
    Int,
}

#[derive(Debug, Clone)]
pub struct Decl {
    pub name: String,
    pub kind: DeclKind,
    /// For Enum/Int: declared domain values; empty for Bool.
    pub values: Vec<Val>,
    /// Precomputed `spec.atoms` indices matching `values` (or single index for Bool).
    pub atom_slots: Vec<usize>,
}

#[derive(Debug, Clone)]
pub enum BoolAst {
    Const(bool),
    Lit {
        positive: bool,
        is_next: bool,
        atom_idx: usize,
    },
    ActionTaken {
        positive: bool,
        name: String,
        act_idx: usize,
    },
    Not(Box<BoolAst>),
    And(Vec<BoolAst>),
    Or(Vec<BoolAst>),
    Imp(Box<BoolAst>, Box<BoolAst>),
    Iff {
        lhs: Box<BoolAst>,
        rhs: Box<BoolAst>,
        negated: bool,
    },
}

impl BoolAst {
    pub fn from_json(j: &Json) -> Result<Self, String> {
        let arr = j
            .as_array()
            .ok_or_else(|| "BoolAst node must be JSON array".to_string())?;
        let tag = arr
            .first()
            .and_then(Json::as_str)
            .ok_or_else(|| "BoolAst missing string tag".to_string())?;
        match tag {
            "const" => {
                let v = arr
                    .get(1)
                    .and_then(Json::as_bool)
                    .ok_or_else(|| "invalid const BoolAst".to_string())?;
                Ok(BoolAst::Const(v))
            }
            "lit" => {
                let pos = arr
                    .get(1)
                    .and_then(Json::as_bool)
                    .ok_or_else(|| "invalid lit pos".to_string())?;
                let is_next = arr
                    .get(2)
                    .and_then(Json::as_bool)
                    .ok_or_else(|| "invalid lit is_next".to_string())?;
                let atom_idx = arr
                    .get(3)
                    .and_then(Json::as_i64)
                    .and_then(|x| usize::try_from(x).ok())
                    .ok_or_else(|| "invalid lit atom_idx".to_string())?;
                Ok(BoolAst::Lit {
                    positive: pos,
                    is_next,
                    atom_idx,
                })
            }
            "act" => {
                let pos = arr
                    .get(1)
                    .and_then(Json::as_bool)
                    .ok_or_else(|| "invalid act pos".to_string())?;
                let name = arr
                    .get(2)
                    .and_then(Json::as_str)
                    .ok_or_else(|| "invalid act name".to_string())?
                    .to_string();
                let act_idx = arr
                    .get(3)
                    .and_then(Json::as_i64)
                    .and_then(|x| usize::try_from(x).ok())
                    .ok_or_else(|| "invalid act_idx".to_string())?;
                Ok(BoolAst::ActionTaken {
                    positive: pos,
                    name,
                    act_idx,
                })
            }
            "not" => {
                let sub = arr.get(1).ok_or_else(|| "missing not sub".to_string())?;
                Ok(BoolAst::Not(Box::new(BoolAst::from_json(sub)?)))
            }
            "and" => {
                let items_j = arr
                    .get(1)
                    .and_then(Json::as_array)
                    .ok_or_else(|| "missing and items".to_string())?;
                let mut items = Vec::with_capacity(items_j.len());
                for item in items_j {
                    items.push(BoolAst::from_json(item)?);
                }
                Ok(BoolAst::And(items))
            }
            "or" => {
                let items_j = arr
                    .get(1)
                    .and_then(Json::as_array)
                    .ok_or_else(|| "missing or items".to_string())?;
                let mut items = Vec::with_capacity(items_j.len());
                for item in items_j {
                    items.push(BoolAst::from_json(item)?);
                }
                Ok(BoolAst::Or(items))
            }
            "imp" => {
                let lhs = arr.get(1).ok_or_else(|| "missing imp lhs".to_string())?;
                let rhs = arr.get(2).ok_or_else(|| "missing imp rhs".to_string())?;
                Ok(BoolAst::Imp(
                    Box::new(BoolAst::from_json(lhs)?),
                    Box::new(BoolAst::from_json(rhs)?),
                ))
            }
            "iff" => {
                let lhs = arr.get(1).ok_or_else(|| "missing iff lhs".to_string())?;
                let rhs = arr.get(2).ok_or_else(|| "missing iff rhs".to_string())?;
                let negated = arr.get(3).and_then(Json::as_bool).unwrap_or(false);
                Ok(BoolAst::Iff {
                    lhs: Box::new(BoolAst::from_json(lhs)?),
                    rhs: Box::new(BoolAst::from_json(rhs)?),
                    negated,
                })
            }
            other => Err(format!("unknown BoolAst tag {other:?}")),
        }
    }
}

#[derive(Debug, Clone)]
pub struct ActionSpec {
    pub name: String,
    pub guard: BoolAst,
    pub effect: BoolAst,
}

#[derive(Debug, Clone)]
pub struct Spec {
    pub mode: Mode,
    pub steps: usize,
    pub decls: Vec<Decl>,
    pub num_atoms: usize,
    pub inits: Vec<BoolAst>,
    pub rules: Vec<BoolAst>,
    pub transitions: Vec<BoolAst>,
    pub actions: Vec<ActionSpec>,
    pub forbids: Vec<BoolAst>,
    pub eventuallies: Vec<BoolAst>,
    pub always_eventuallies: Vec<(BoolAst, BoolAst)>,
    pub justices: Vec<BoolAst>,
    pub compassions: Vec<(BoolAst, BoolAst)>,
}

fn parse_ast_list(j: Option<&Json>) -> Result<Vec<BoolAst>, String> {
    let arr = j
        .and_then(Json::as_array)
        .ok_or_else(|| "expected JSON array of BoolAst".to_string())?;
    let mut out = Vec::with_capacity(arr.len());
    for item in arr {
        out.push(BoolAst::from_json(item)?);
    }
    Ok(out)
}

fn parse_pair_list(j: Option<&Json>) -> Result<Vec<(BoolAst, BoolAst)>, String> {
    let arr = j
        .and_then(Json::as_array)
        .ok_or_else(|| "expected JSON array of BoolAst pairs".to_string())?;
    let mut out = Vec::with_capacity(arr.len());
    for item in arr {
        let pair = item
            .as_array()
            .ok_or_else(|| "pair item must be array".to_string())?;
        if pair.len() != 2 {
            return Err("pair item must have length 2".to_string());
        }
        out.push((BoolAst::from_json(&pair[0])?, BoolAst::from_json(&pair[1])?));
    }
    Ok(out)
}

pub(crate) fn validate_ast(root: &BoolAst, num_atoms: usize, num_actions: usize) -> Result<(), String> {
    let mut stack = vec![root];
    while let Some(node) = stack.pop() {
        match node {
            BoolAst::Const(_) => {}
            BoolAst::Lit { atom_idx, .. } => {
                if *atom_idx >= num_atoms {
                    return Err(format!("atom index {atom_idx} out of range (num_atoms={num_atoms})"));
                }
            }
            BoolAst::ActionTaken { act_idx, .. } => {
                if *act_idx >= num_actions {
                    return Err(format!(
                        "action index {act_idx} out of range (num_actions={num_actions})"
                    ));
                }
            }
            BoolAst::Not(sub) => stack.push(sub),
            BoolAst::And(items) | BoolAst::Or(items) => {
                for it in items {
                    stack.push(it);
                }
            }
            BoolAst::Imp(lhs, rhs) | BoolAst::Iff { lhs, rhs, .. } => {
                stack.push(lhs);
                stack.push(rhs);
            }
        }
    }
    Ok(())
}

pub(crate) fn checked_vid(v: usize) -> Result<i32, String> {
    i32::try_from(v).map_err(|_| format!("DIMACS variable id {v} overflows i32"))
}

impl Spec {
    pub fn from_json(j: &Json) -> Result<Self, String> {
        let mode_str = j
            .get("mode")
            .and_then(Json::as_str)
            .ok_or_else(|| "missing spec.mode".to_string())?;
        let mode = Mode::parse(mode_str)?;
        let steps_i = j
            .get("steps")
            .and_then(Json::as_i64)
            .ok_or_else(|| "missing spec.steps".to_string())?;
        let steps = usize::try_from(steps_i).map_err(|_| "negative spec.steps".to_string())?;

        let raw_atoms = j
            .get("atoms")
            .and_then(Json::as_array)
            .ok_or_else(|| "missing spec.atoms".to_string())?;
        let raw_decls = j
            .get("decls")
            .and_then(Json::as_array)
            .ok_or_else(|| "missing spec.decls".to_string())?;

        let mut decls = Vec::with_capacity(raw_decls.len());
        let mut decl_by_name = std::collections::HashMap::with_capacity(raw_decls.len());
        for (di, dj) in raw_decls.iter().enumerate() {
            let name = dj
                .get("name")
                .and_then(Json::as_str)
                .ok_or_else(|| "decl missing name".to_string())?
                .to_string();
            let kind = match dj.get("kind").and_then(Json::as_str) {
                Some("bool") => DeclKind::Bool,
                Some("enum") => DeclKind::Enum,
                Some("int") => DeclKind::Int,
                other => return Err(format!("invalid decl kind {other:?}")),
            };
            let raw_vals = dj
                .get("values")
                .and_then(Json::as_array)
                .ok_or_else(|| "decl missing values".to_string())?;
            let mut values = Vec::with_capacity(raw_vals.len());
            for vj in raw_vals {
                values.push(Val::from_json(vj)?);
            }
            decl_by_name.insert(name.clone(), di);
            decls.push(Decl {
                name,
                kind,
                values,
                atom_slots: Vec::new(),
            });
        }

        let mut atom_meta = Vec::with_capacity(raw_atoms.len());
        for (slot, aj) in raw_atoms.iter().enumerate() {
            let pair = aj
                .as_array()
                .ok_or_else(|| "atom entry must be [decl_name, val_or_null]".to_string())?;
            if pair.len() != 2 {
                return Err("atom entry length != 2".to_string());
            }
            let dname = pair[0]
                .as_str()
                .ok_or_else(|| "atom decl name must be string".to_string())?;
            let &di = decl_by_name
                .get(dname)
                .ok_or_else(|| format!("unknown atom decl {dname:?}"))?;
            if matches!(pair[1], Json::Null) {
                if decls[di].kind != DeclKind::Bool {
                    return Err(format!("non-bool decl {dname:?} has null atom value"));
                }
                decls[di].atom_slots.push(slot);
                atom_meta.push((di, None));
            } else {
                let v = Val::from_json(&pair[1])?;
                let vi = decls[di]
                    .values
                    .iter()
                    .position(|x| x == &v)
                    .ok_or_else(|| format!("atom value missing in decl {dname:?}"))?;
                atom_meta.push((di, Some(vi)));
            }
        }
        // Populate `atom_slots` for enum/int in exact `decl.values` order.
        for (di, d) in decls.iter_mut().enumerate() {
            if d.kind != DeclKind::Bool {
                d.atom_slots = (0..d.values.len())
                    .map(|vi| {
                        atom_meta
                            .iter()
                            .position(|&(adi, avi)| adi == di && avi == Some(vi))
                            .ok_or_else(|| format!("missing atom slot for decl {}", d.name))
                    })
                    .collect::<Result<Vec<_>, _>>()?;
            }
        }

        let raw_actions = j
            .get("actions")
            .and_then(Json::as_array)
            .ok_or_else(|| "missing spec.actions".to_string())?;
        let mut actions = Vec::with_capacity(raw_actions.len());
        for aj in raw_actions {
            let name = aj
                .get("name")
                .and_then(Json::as_str)
                .ok_or_else(|| "action missing name".to_string())?
                .to_string();
            let guard = BoolAst::from_json(
                aj.get("guard")
                    .ok_or_else(|| "action missing guard".to_string())?,
            )?;
            let effect = BoolAst::from_json(
                aj.get("effect")
                    .ok_or_else(|| "action missing effect".to_string())?,
            )?;
            for step in [&guard, &effect] {
                validate_ast(step, raw_atoms.len(), raw_actions.len())?;
            }
            actions.push(ActionSpec {
                name,
                guard,
                effect,
            });
        }

        let num_atoms = raw_atoms.len();
        let num_actions = actions.len();
        let inits = parse_ast_list(j.get("inits"))?;
        let rules = parse_ast_list(j.get("rules"))?;
        let transitions = parse_ast_list(j.get("transitions"))?;
        let forbids = parse_ast_list(j.get("forbids"))?;
        let eventuallies = parse_ast_list(j.get("eventuallies"))?;
        let always_eventuallies = parse_pair_list(j.get("always_eventuallies"))?;
        let justices = parse_ast_list(j.get("justices"))?;
        let compassions = parse_pair_list(j.get("compassions"))?;

        for ast in inits
            .iter()
            .chain(rules.iter())
            .chain(transitions.iter())
            .chain(forbids.iter())
            .chain(eventuallies.iter())
            .chain(justices.iter())
        {
            validate_ast(ast, num_atoms, num_actions)?;
        }
        for (a, b) in always_eventuallies.iter().chain(compassions.iter()) {
            validate_ast(a, num_atoms, num_actions)?;
            validate_ast(b, num_atoms, num_actions)?;
        }

        Ok(Spec {
            mode,
            steps,
            decls,
            num_atoms,
            inits,
            rules,
            transitions,
            actions,
            forbids,
            eventuallies,
            always_eventuallies,
            justices,
            compassions,
        })
    }
}

#[derive(Debug, Clone)]
pub struct CompiledCnf {
    pub steps: usize,
    pub num_atoms: usize,
    pub num_vars: usize,
    pub clauses: Vec<Vec<i32>>,
    pub loop_vars: Vec<(usize, i32)>,
}

impl CompiledCnf {
    /// Writes DIMACS CNF directly into a byte buffer without intermediate string per clause.
    pub fn to_dimacs_bytes(&self) -> Vec<u8> {
        let mut buf = Vec::with_capacity(64 + self.clauses.len() * 16);
        let _ = writeln!(buf, "p cnf {} {}", self.num_vars, self.clauses.len());
        let mut tmp = String::with_capacity(64);
        for clause in &self.clauses {
            tmp.clear();
            for &lit in clause {
                let _ = write!(tmp, "{lit} ");
            }
            tmp.push_str("0\n");
            buf.extend_from_slice(tmp.as_bytes());
        }
        buf
    }

    pub fn decode_state(&self, decls: &[Decl], assignment: &[bool], t: usize) -> Result<Vec<Val>, String> {
        let base = t * self.num_atoms;
        let mut out = Vec::with_capacity(decls.len());
        for d in decls {
            if d.kind == DeclKind::Bool {
                let vid = base + d.atom_slots[0] + 1;
                out.push(Val::Bool(assignment[vid]));
            } else {
                let mut picked: Option<usize> = None;
                let mut count = 0usize;
                for (vi, &slot) in d.atom_slots.iter().enumerate() {
                    let vid = base + slot + 1;
                    if assignment[vid] {
                        count += 1;
                        if picked.is_none() {
                            picked = Some(vi);
                        }
                    }
                }
                if count != 1 {
                    return Err(format!("step {t}: decl '{}' has {count} values set", d.name));
                }
                out.push(d.values[picked.unwrap()].clone());
            }
        }
        Ok(out)
    }

    pub fn decode_trace(
        &self,
        decls: &[Decl],
        assignment: &[bool],
    ) -> Result<(Vec<Vec<Val>>, Option<usize>), String> {
        let mut trace = Vec::with_capacity(self.steps + 1);
        for t in 0..=self.steps {
            trace.push(self.decode_state(decls, assignment, t)?);
        }
        let loop_start = if self.loop_vars.is_empty() {
            None
        } else {
            let mut starts = Vec::new();
            for &(l, lv) in &self.loop_vars {
                if assignment[lv as usize] {
                    starts.push(l);
                }
            }
            if starts.len() != 1 {
                return Err(format!("CaDiCaL model selects {} loop starts", starts.len()));
            }
            Some(starts[0])
        };
        Ok((trace, loop_start))
    }
}

pub fn make_and(items: Vec<BoolAst>) -> BoolAst {
    let mut flat = Vec::with_capacity(items.len());
    for x in items {
        match x {
            BoolAst::Const(false) => return BoolAst::Const(false),
            BoolAst::Const(true) => {}
            BoolAst::And(sub) => flat.extend(sub),
            other => flat.push(other),
        }
    }
    match flat.len() {
        0 => BoolAst::Const(true),
        1 => flat.into_iter().next().unwrap(),
        _ => BoolAst::And(flat),
    }
}

pub fn make_or(items: Vec<BoolAst>) -> BoolAst {
    let mut flat = Vec::with_capacity(items.len());
    for x in items {
        match x {
            BoolAst::Const(true) => return BoolAst::Const(true),
            BoolAst::Const(false) => {}
            BoolAst::Or(sub) => flat.extend(sub),
            other => flat.push(other),
        }
    }
    match flat.len() {
        0 => BoolAst::Const(false),
        1 => flat.into_iter().next().unwrap(),
        _ => BoolAst::Or(flat),
    }
}

fn is_simple(node: &BoolAst) -> bool {
    matches!(node, BoolAst::Lit { .. } | BoolAst::ActionTaken { .. })
}

pub fn to_nnf(node: &BoolAst, neg: bool) -> BoolAst {
    match node {
        BoolAst::Const(v) => BoolAst::Const(if neg { !*v } else { *v }),
        BoolAst::Lit {
            positive,
            is_next,
            atom_idx,
        } => BoolAst::Lit {
            positive: if neg { !*positive } else { *positive },
            is_next: *is_next,
            atom_idx: *atom_idx,
        },
        BoolAst::ActionTaken {
            positive,
            name,
            act_idx,
        } => BoolAst::ActionTaken {
            positive: if neg { !*positive } else { *positive },
            name: name.clone(),
            act_idx: *act_idx,
        },
        BoolAst::Not(sub) => to_nnf(sub, !neg),
        BoolAst::Imp(lhs, rhs) => {
            if !neg {
                make_or(vec![to_nnf(lhs, true), to_nnf(rhs, false)])
            } else {
                make_and(vec![to_nnf(lhs, false), to_nnf(rhs, true)])
            }
        }
        BoolAst::And(items) => {
            let conv: Vec<BoolAst> = items.iter().map(|x| to_nnf(x, neg)).collect();
            if neg {
                make_or(conv)
            } else {
                make_and(conv)
            }
        }
        BoolAst::Or(items) => {
            let conv: Vec<BoolAst> = items.iter().map(|x| to_nnf(x, neg)).collect();
            if neg {
                make_and(conv)
            } else {
                make_or(conv)
            }
        }
        BoolAst::Iff {
            lhs,
            rhs,
            negated: _,
        } => {
            if is_simple(lhs) && is_simple(rhs) {
                let a_pos = to_nnf(lhs, false);
                let a_neg = to_nnf(lhs, true);
                let b_pos = to_nnf(rhs, false);
                let b_neg = to_nnf(rhs, true);
                if !neg {
                    make_and(vec![
                        make_or(vec![a_neg, b_pos]),
                        make_or(vec![a_pos, b_neg]),
                    ])
                } else {
                    make_and(vec![
                        make_or(vec![a_pos, b_pos]),
                        make_or(vec![a_neg, b_neg]),
                    ])
                }
            } else {
                BoolAst::Iff {
                    lhs: lhs.clone(),
                    rhs: rhs.clone(),
                    negated: neg,
                }
            }
        }
    }
}

pub trait EmitterEnv {
    fn lit_id(&self, t: usize, positive: bool, is_next: bool, atom_idx: usize) -> Result<i32, String>;
    fn act_id(&self, t: usize, positive: bool, act_idx: usize) -> Result<i32, String>;
}

pub struct CnfEmitter<'a, E: EmitterEnv> {
    pub next_id: i32,
    pub env: &'a E,
    pub clauses: Vec<Vec<i32>>,
}

impl<'a, E: EmitterEnv> CnfEmitter<'a, E> {
    pub fn new(next_id: i32, env: &'a E) -> Self {
        Self {
            next_id,
            env,
            clauses: Vec::new(),
        }
    }

    pub fn fresh(&mut self) -> i32 {
        let v = self.next_id;
        self.next_id += 1;
        v
    }

    fn leaf_id(&self, node: &BoolAst, t: usize) -> Result<i32, String> {
        match node {
            BoolAst::Lit {
                positive,
                is_next,
                atom_idx,
            } => self.env.lit_id(t, *positive, *is_next, *atom_idx),
            BoolAst::ActionTaken {
                positive, act_idx, ..
            } => self.env.act_id(t, *positive, *act_idx),
            _ => Err("expected leaf AST node".to_string()),
        }
    }

    pub fn tseitin_bool(&mut self, ast: &BoolAst, t: usize) -> Result<i32, String> {
        let z = self.fresh();
        let pos_nnf = to_nnf(ast, false);
        let neg_nnf = to_nnf(ast, true);
        self.emit_implies(&[-z], &pos_nnf, t)?;
        self.emit_implies(&[z], &neg_nnf, t)?;
        Ok(z)
    }

    pub fn emit_implies(&mut self, guards: &[i32], nnf_node: &BoolAst, t: usize) -> Result<(), String> {
        match nnf_node {
            BoolAst::Const(v) => {
                if !*v {
                    self.clauses.push(guards.to_vec());
                }
                Ok(())
            }
            BoolAst::Lit { .. } | BoolAst::ActionTaken { .. } => {
                let mut c = Vec::with_capacity(guards.len() + 1);
                c.extend_from_slice(guards);
                c.push(self.leaf_id(nnf_node, t)?);
                self.clauses.push(c);
                Ok(())
            }
            BoolAst::And(items) => {
                let owned;
                let eff_guards = if guards.len() > 1 && items.len() > 1 {
                    let g = self.fresh();
                    let mut c = Vec::with_capacity(guards.len() + 1);
                    c.extend_from_slice(guards);
                    c.push(g);
                    self.clauses.push(c);
                    owned = [-g];
                    &owned[..]
                } else {
                    guards
                };
                for item in items {
                    self.emit_implies(eff_guards, item, t)?;
                }
                Ok(())
            }
            BoolAst::Or(items) => {
                let mut simple_lits = Vec::new();
                let mut compounds = Vec::new();
                for item in items {
                    match item {
                        BoolAst::Const(true) => return Ok(()),
                        BoolAst::Const(false) => {}
                        BoolAst::Lit { .. } | BoolAst::ActionTaken { .. } => {
                            simple_lits.push(self.leaf_id(item, t)?);
                        }
                        other => compounds.push(other),
                    }
                }
                if compounds.is_empty() {
                    let mut c = Vec::with_capacity(guards.len() + simple_lits.len());
                    c.extend_from_slice(guards);
                    c.extend_from_slice(&simple_lits);
                    self.clauses.push(c);
                    return Ok(());
                }
                if compounds.len() == 1 {
                    if let BoolAst::And(children) = compounds[0] {
                        if children.iter().all(is_simple)
                            && guards.len() + simple_lits.len() <= 4
                        {
                            let mut base = Vec::with_capacity(guards.len() + simple_lits.len() + 1);
                            base.extend_from_slice(guards);
                            base.extend_from_slice(&simple_lits);
                            for child in children {
                                let mut c = base.clone();
                                c.push(self.leaf_id(child, t)?);
                                self.clauses.push(c);
                            }
                            return Ok(());
                        }
                    }
                }
                let mut z_vars = Vec::with_capacity(compounds.len());
                for comp in compounds {
                    let z = self.fresh();
                    z_vars.push(z);
                    self.emit_implies(&[-z], comp, t)?;
                }
                let mut c = Vec::with_capacity(guards.len() + simple_lits.len() + z_vars.len());
                c.extend_from_slice(guards);
                c.extend_from_slice(&simple_lits);
                c.extend_from_slice(&z_vars);
                self.clauses.push(c);
                Ok(())
            }
            BoolAst::Iff { lhs, rhs, negated } => {
                let za = self.tseitin_bool(lhs, t)?;
                let zb = self.tseitin_bool(rhs, t)?;
                let (c1_lits, c2_lits) = if !*negated {
                    ([-za, zb], [za, -zb])
                } else {
                    ([za, zb], [-za, -zb])
                };
                for pair in [c1_lits, c2_lits] {
                    let mut c = Vec::with_capacity(guards.len() + 2);
                    c.extend_from_slice(guards);
                    c.extend_from_slice(&pair);
                    self.clauses.push(c);
                }
                Ok(())
            }
            other => Err(format!("unexpected NNF node: {other:?}")),
        }
    }
}

struct BaseEnv {
    width: usize,
    num_actions: usize,
    act_base: i32,
}

impl BaseEnv {
    fn act_vid(&self, t: usize, act_idx: usize) -> i32 {
        self.act_base + (t * self.num_actions + act_idx) as i32
    }
}

impl EmitterEnv for BaseEnv {
    fn lit_id(&self, t: usize, positive: bool, is_next: bool, atom_idx: usize) -> Result<i32, String> {
        let step = if is_next { t + 1 } else { t };
        let vid = checked_vid(step * self.width + atom_idx + 1)?;
        Ok(if positive { vid } else { -vid })
    }

    fn act_id(&self, t: usize, positive: bool, act_idx: usize) -> Result<i32, String> {
        if self.num_actions == 0 || act_idx >= self.num_actions {
            return Err("action index out of range".to_string());
        }
        let vid = self.act_vid(t, act_idx);
        Ok(if positive { vid } else { -vid })
    }
}

fn build_base_system<'a>(
    steps: usize,
    spec: &Spec,
    include_init: bool,
    env: &'a BaseEnv,
) -> Result<CnfEmitter<'a, BaseEnv>, String> {
    let total_act = if !spec.actions.is_empty() && steps > 0 {
        steps
            .checked_mul(spec.actions.len())
            .ok_or_else(|| "DIMACS action variable count overflow".to_string())?
    } else {
        0
    };
    let next_id_usize = (env.act_base as usize)
        .checked_add(total_act)
        .ok_or_else(|| "DIMACS variable count overflow".to_string())?;
    let next_id = checked_vid(next_id_usize)?;
    let mut emitter = CnfEmitter::new(next_id, env);

    if include_init {
        for expr in &spec.inits {
            emitter.emit_implies(&[], &to_nnf(expr, false), 0)?;
        }
    }
    for t in 0..=steps {
        for expr in &spec.rules {
            emitter.emit_implies(&[], &to_nnf(expr, false), t)?;
        }
    }
    for t in 0..steps {
        for expr in &spec.transitions {
            emitter.emit_implies(&[], &to_nnf(expr, false), t)?;
        }
        if !spec.actions.is_empty() {
            let step_acts: Vec<i32> = (0..spec.actions.len())
                .map(|ai| env.act_vid(t, ai))
                .collect();
            emitter.clauses.push(step_acts.clone());
            for i in 0..step_acts.len() {
                for j in (i + 1)..step_acts.len() {
                    emitter.clauses.push(vec![-step_acts[i], -step_acts[j]]);
                }
            }
            for (ai, act) in spec.actions.iter().enumerate() {
                let av = env.act_vid(t, ai);
                emitter.emit_implies(&[-av], &to_nnf(&act.guard, false), t)?;
                emitter.emit_implies(&[-av], &to_nnf(&act.effect, false), t)?;
            }
        }
    }
    Ok(emitter)
}

fn make_base_env(spec: &Spec, steps: usize) -> Result<BaseEnv, String> {
    let width = spec.num_atoms;
    let base_val = (steps + 1)
        .checked_mul(width)
        .and_then(|v| v.checked_add(1))
        .ok_or_else(|| "DIMACS variable count overflow".to_string())?;
    Ok(BaseEnv {
        width,
        num_actions: spec.actions.len(),
        act_base: checked_vid(base_val)?,
    })
}

pub fn sanity_cnf(spec: &Spec) -> Result<CompiledCnf, String> {
    let env = make_base_env(spec, 0)?;
    let emitter = build_base_system(0, spec, true, &env)?;
    Ok(CompiledCnf {
        steps: 0,
        num_atoms: spec.num_atoms,
        num_vars: (emitter.next_id - 1) as usize,
        clauses: emitter.clauses,
        loop_vars: Vec::new(),
    })
}

pub fn build_safety(
    spec: &Spec,
    k: usize,
    include_init: bool,
    inductive_step: bool,
) -> Result<CompiledCnf, String> {
    let env = make_base_env(spec, k)?;
    let mut emitter = build_base_system(k, spec, include_init, &env)?;
    if inductive_step {
        for forbid_expr in &spec.forbids {
            let neg_forbid = to_nnf(forbid_expr, true);
            for t in 0..k {
                emitter.emit_implies(&[], &neg_forbid, t)?;
            }
        }
    }
    let mut bad_vars = Vec::with_capacity(spec.forbids.len());
    for forbid_expr in &spec.forbids {
        let bv = emitter.fresh();
        bad_vars.push(bv);
        emitter.emit_implies(&[-bv], &to_nnf(forbid_expr, false), k)?;
    }
    emitter.clauses.push(bad_vars);
    Ok(CompiledCnf {
        steps: k,
        num_atoms: spec.num_atoms,
        num_vars: (emitter.next_id - 1) as usize,
        clauses: emitter.clauses,
        loop_vars: Vec::new(),
    })
}

/// Assert that action `action_idx` fires at least once within steps `0..k`.
pub fn build_action_reachability_cnf(
    spec: &Spec,
    k: usize,
    action_idx: usize,
) -> Result<CompiledCnf, String> {
    let env = make_base_env(spec, k)?;
    let mut emitter = build_base_system(k, spec, true, &env)?;
    let fire_clause: Vec<i32> = (0..k).map(|t| env.act_vid(t, action_idx)).collect();
    emitter.clauses.push(fire_clause);
    Ok(CompiledCnf {
        steps: k,
        num_atoms: spec.num_atoms,
        num_vars: (emitter.next_id - 1) as usize,
        clauses: emitter.clauses,
        loop_vars: Vec::new(),
    })
}

pub fn build_ltl_lasso_cnf(spec: &Spec, with_property: bool) -> Result<CompiledCnf, String> {
    let steps = spec.steps;
    let env = make_base_env(spec, steps)?;
    let mut emitter = build_base_system(steps, spec, true, &env)?;
    let width = spec.num_atoms;

    let mut loop_vars: Vec<(usize, i32)> = Vec::with_capacity(steps);
    for l in 0..steps {
        let lv = emitter.fresh();
        loop_vars.push((l, lv));
        for i in 0..width {
            let vl = (l * width + i + 1) as i32;
            let vk = (steps * width + i + 1) as i32;
            emitter.clauses.push(vec![-lv, -vl, vk]);
            emitter.clauses.push(vec![-lv, vl, -vk]);
        }
    }

    let lvs: Vec<i32> = loop_vars.iter().map(|&(_, lv)| lv).collect();
    for i in 0..lvs.len() {
        for j in (i + 1)..lvs.len() {
            emitter.clauses.push(vec![-lvs[i], -lvs[j]]);
        }
    }
    emitter.clauses.push(lvs.clone());

    let mut in_loop: Vec<i32> = Vec::with_capacity(steps);
    in_loop.push(lvs[0]);
    for t in 1..steps {
        let il = emitter.fresh();
        let prev = in_loop[t - 1];
        let lvt = lvs[t];
        in_loop.push(il);
        emitter.clauses.push(vec![-prev, il]);
        emitter.clauses.push(vec![-lvt, il]);
        emitter.clauses.push(vec![-il, prev, lvt]);
    }

    for justice in &spec.justices {
        let j_nnf = to_nnf(justice, false);
        let j_sats: Vec<i32> = (0..steps).map(|_| emitter.fresh()).collect();
        emitter.clauses.push(j_sats.clone());
        for (t, &jv) in j_sats.iter().enumerate() {
            emitter.clauses.push(vec![-jv, in_loop[t]]);
            emitter.emit_implies(&[-jv], &j_nnf, t)?;
        }
    }

    for (enabled, taken) in &spec.compassions {
        let e_neg_nnf = to_nnf(enabled, true);
        let t_pos_nnf = to_nnf(taken, false);
        let no_e = emitter.fresh();
        let t_sats: Vec<i32> = (0..steps).map(|_| emitter.fresh()).collect();
        let mut disj = Vec::with_capacity(1 + steps);
        disj.push(no_e);
        disj.extend_from_slice(&t_sats);
        emitter.clauses.push(disj);
        for t in 0..steps {
            emitter.emit_implies(&[-no_e, -in_loop[t]], &e_neg_nnf, t)?;
            emitter.clauses.push(vec![-t_sats[t], in_loop[t]]);
            emitter.emit_implies(&[-t_sats[t]], &t_pos_nnf, t)?;
        }
    }

    if !with_property {
        return Ok(CompiledCnf {
            steps,
            num_atoms: spec.num_atoms,
            num_vars: (emitter.next_id - 1) as usize,
            clauses: emitter.clauses,
            loop_vars,
        });
    }

    let mut bad_vars = Vec::new();
    for goal in &spec.eventuallies {
        let bv = emitter.fresh();
        bad_vars.push(bv);
        let neg_goal = to_nnf(goal, true);
        for t in 0..=steps {
            emitter.emit_implies(&[-bv], &neg_goal, t)?;
        }
    }

    for (trig, goal) in &spec.always_eventuallies {
        let pos_trig = to_nnf(trig, false);
        let neg_goal = to_nnf(goal, true);
        let ngf: Vec<i32> = (0..=steps).map(|_| emitter.fresh()).collect();
        emitter.emit_implies(&[-ngf[steps]], &neg_goal, steps)?;
        for t in 0..steps {
            emitter.emit_implies(&[-ngf[t]], &neg_goal, t)?;
            emitter.clauses.push(vec![-ngf[t], ngf[t + 1]]);
        }
        let ngf_loop = emitter.fresh();
        for &(l, lv) in &loop_vars {
            emitter.clauses.push(vec![-ngf_loop, -lv, ngf[l]]);
        }
        for t in 0..steps {
            let bv_pre = emitter.fresh();
            bad_vars.push(bv_pre);
            emitter.clauses.push(vec![-bv_pre, -in_loop[t]]);
            emitter.emit_implies(&[-bv_pre], &pos_trig, t)?;
            emitter.clauses.push(vec![-bv_pre, ngf[t]]);

            let bv_cyc = emitter.fresh();
            bad_vars.push(bv_cyc);
            emitter.clauses.push(vec![-bv_cyc, in_loop[t]]);
            emitter.emit_implies(&[-bv_cyc], &pos_trig, t)?;
            emitter.clauses.push(vec![-bv_cyc, ngf_loop]);
        }
    }

    emitter.clauses.push(bad_vars);
    Ok(CompiledCnf {
        steps,
        num_atoms: spec.num_atoms,
        num_vars: (emitter.next_id - 1) as usize,
        clauses: emitter.clauses,
        loop_vars,
    })
}

pub enum CompProp<'a> {
    Eventually(&'a BoolAst),
    AlwaysEventually(&'a BoolAst, &'a BoolAst),
}

pub fn build_ltl_completeness_cnf(spec: &Spec, prop: CompProp<'_>) -> Result<CompiledCnf, String> {
    let steps = spec.steps;
    let env = make_base_env(spec, steps)?;
    let mut emitter = build_base_system(steps, spec, true, &env)?;
    let width = spec.num_atoms;

    let mut extra_bools: Vec<Vec<i32>> = vec![Vec::new(); steps + 1];
    let mut extra_onehots: Vec<Vec<Vec<i32>>> = vec![Vec::new(); steps + 1];

    let mut tr: Vec<i32> = Vec::new();
    let is_ae = matches!(prop, CompProp::AlwaysEventually(_, _));
    match prop {
        CompProp::Eventually(goal) => {
            let neg_goal = to_nnf(goal, true);
            for t in 0..=steps {
                emitter.emit_implies(&[], &neg_goal, t)?;
            }
        }
        CompProp::AlwaysEventually(trig, goal) => {
            let pos_trig = to_nnf(trig, false);
            let neg_goal = to_nnf(goal, true);
            tr = (0..=steps).map(|_| emitter.fresh()).collect();
            for t in 0..=steps {
                extra_bools[t].push(tr[t]);
            }
            emitter.emit_implies(&[-tr[0]], &pos_trig, 0)?;
            for t in 0..=steps {
                emitter.emit_implies(&[-tr[t]], &neg_goal, t)?;
            }
            for t in 0..steps {
                emitter.clauses.push(vec![-tr[t], tr[t + 1]]);
                emitter.emit_implies(&[tr[t], -tr[t + 1]], &pos_trig, t + 1)?;
            }
        }
    }

    let r = spec.compassions.len();
    let m = spec.justices.len();
    let mut in_cyc: Vec<i32> = Vec::new();
    let mut avoid: Vec<Vec<i32>> = Vec::new();
    if r > 0 {
        in_cyc = (0..=steps).map(|_| emitter.fresh()).collect();
        avoid = (0..=steps)
            .map(|_| (0..r).map(|_| emitter.fresh()).collect())
            .collect();
        for t in 0..=steps {
            extra_bools[t].push(in_cyc[t]);
            extra_bools[t].extend_from_slice(&avoid[t]);
            if is_ae {
                emitter.clauses.push(vec![-in_cyc[t], tr[t]]);
            }
            for j in 0..r {
                emitter.clauses.push(vec![in_cyc[t], -avoid[t][j]]);
            }
        }
        for t in 0..steps {
            emitter.clauses.push(vec![-in_cyc[t], in_cyc[t + 1]]);
            for j in 0..r {
                emitter
                    .clauses
                    .push(vec![-in_cyc[t], -avoid[t][j], avoid[t + 1][j]]);
                emitter
                    .clauses
                    .push(vec![-in_cyc[t], avoid[t][j], -avoid[t + 1][j]]);
                let e_neg = to_nnf(&spec.compassions[j].0, true);
                emitter.emit_implies(&[-in_cyc[t], -avoid[t][j]], &e_neg, t)?;
            }
        }
    }

    let total_obs = m + r;
    if total_obs >= 2 {
        let ph: Vec<Vec<i32>> = (0..=steps)
            .map(|_| (0..total_obs).map(|_| emitter.fresh()).collect())
            .collect();
        for t in 0..=steps {
            extra_onehots[t].push(ph[t].clone());
            emitter.clauses.push(ph[t].clone());
            for i in 0..total_obs {
                for j in (i + 1)..total_obs {
                    emitter.clauses.push(vec![-ph[t][i], -ph[t][j]]);
                }
            }
        }
        emitter.clauses.push(vec![ph[0][0]]);

        let act_flag: Option<&Vec<i32>> = if r > 0 {
            Some(&in_cyc)
        } else if is_ae {
            Some(&tr)
        } else {
            None
        };
        if let Some(af) = act_flag {
            for t in 0..=steps {
                emitter.clauses.push(vec![af[t], ph[t][0]]);
            }
            for t in 0..steps {
                emitter.clauses.push(vec![af[t], ph[t + 1][0]]);
            }
        }

        for t in 0..steps {
            let mut guard_buf: Vec<i32> = Vec::with_capacity(4);
            for p in 0..total_obs {
                let nxt_p = (p + 1) % total_obs;
                guard_buf.clear();
                if let Some(af) = act_flag {
                    guard_buf.push(-af[t]);
                }
                let base_len = guard_buf.len();

                let mut cyc_clause = guard_buf.clone();
                cyc_clause.extend_from_slice(&[-ph[t][p], ph[t + 1][p], ph[t + 1][nxt_p]]);
                emitter.clauses.push(cyc_clause);

                if p < m {
                    let o_pos = to_nnf(&spec.justices[p], false);
                    let o_neg = to_nnf(&spec.justices[p], true);
                    guard_buf.extend_from_slice(&[-ph[t][p], ph[t + 1][nxt_p]]);
                    emitter.emit_implies(&guard_buf, &o_neg, t)?;
                    guard_buf.truncate(base_len);
                    guard_buf.extend_from_slice(&[-ph[t][p], ph[t + 1][p]]);
                    emitter.emit_implies(&guard_buf, &o_pos, t)?;
                } else {
                    let j = p - m;
                    let t_pos = to_nnf(&spec.compassions[j].1, false);
                    let t_neg = to_nnf(&spec.compassions[j].1, true);
                    let mut c_skip = guard_buf[..base_len].to_vec();
                    c_skip.extend_from_slice(&[-ph[t][p], ph[t + 1][nxt_p], -avoid[t][j]]);
                    emitter.clauses.push(c_skip);

                    guard_buf.truncate(base_len);
                    guard_buf.extend_from_slice(&[-ph[t][p], ph[t + 1][nxt_p]]);
                    emitter.emit_implies(&guard_buf, &t_neg, t)?;

                    guard_buf.truncate(base_len);
                    guard_buf.extend_from_slice(&[-ph[t][p], ph[t + 1][p], avoid[t][j]]);
                    emitter.emit_implies(&guard_buf, &t_pos, t)?;
                }
            }
        }
    }

    let bool_slots: Vec<usize> = spec
        .decls
        .iter()
        .filter(|d| d.kind == DeclKind::Bool)
        .map(|d| d.atom_slots[0])
        .collect();
    let onehot_slots: Vec<&Vec<usize>> = spec
        .decls
        .iter()
        .filter(|d| d.kind != DeclKind::Bool)
        .map(|d| &d.atom_slots)
        .collect();

    struct Vert {
        bools: Vec<i32>,
        onehots: Vec<Vec<i32>>,
    }
    let mut verts = Vec::with_capacity(steps + 1);
    for t in 0..=steps {
        let base = (t * width + 1) as i32;
        let mut bools: Vec<i32> = bool_slots.iter().map(|&s| base + s as i32).collect();
        bools.extend_from_slice(&extra_bools[t]);
        let mut onehots: Vec<Vec<i32>> = onehot_slots
            .iter()
            .map(|grp| grp.iter().map(|&s| base + s as i32).collect())
            .collect();
        onehots.extend(extra_onehots[t].iter().cloned());
        verts.push(Vert { bools, onehots });
    }

    for i in 0..=steps {
        for j in (i + 1)..=steps {
            let mut diffs = Vec::new();
            for (&bi, &bj) in verts[i].bools.iter().zip(verts[j].bools.iter()) {
                let d = emitter.fresh();
                diffs.push(d);
                emitter.clauses.push(vec![-d, bi, bj]);
                emitter.clauses.push(vec![-d, -bi, -bj]);
            }
            for (gi, gj) in verts[i].onehots.iter().zip(verts[j].onehots.iter()) {
                let d = emitter.fresh();
                diffs.push(d);
                for (&bi, &bj) in gi.iter().zip(gj.iter()) {
                    emitter.clauses.push(vec![-d, -bi, -bj]);
                }
            }
            emitter.clauses.push(diffs);
        }
    }

    Ok(CompiledCnf {
        steps,
        num_atoms: spec.num_atoms,
        num_vars: (emitter.next_id - 1) as usize,
        clauses: emitter.clauses,
        loop_vars: Vec::new(),
    })
}

/// Concrete evaluation matching `domain_tv._eval_a` (used on SAT witnesses in `tv.rs`).
pub fn eval_ast(
    node: &BoolAst,
    s_atoms: &[bool],
    s2_atoms: Option<&[bool]>,
    action: Option<&str>,
) -> Result<bool, String> {
    match node {
        BoolAst::Const(v) => Ok(*v),
        BoolAst::Lit {
            positive,
            is_next,
            atom_idx,
        } => {
            let layer = if *is_next {
                s2_atoms.ok_or_else(|| "next-state literal evaluated without s'".to_string())?
            } else {
                s_atoms
            };
            let raw = layer[*atom_idx];
            Ok(if *positive { raw } else { !raw })
        }
        BoolAst::ActionTaken { positive, name, .. } => {
            let eq = action == Some(name.as_str());
            Ok(if *positive { eq } else { !eq })
        }
        BoolAst::Not(sub) => Ok(!eval_ast(sub, s_atoms, s2_atoms, action)?),
        BoolAst::And(items) => {
            for x in items {
                if !eval_ast(x, s_atoms, s2_atoms, action)? {
                    return Ok(false);
                }
            }
            Ok(true)
        }
        BoolAst::Or(items) => {
            for x in items {
                if eval_ast(x, s_atoms, s2_atoms, action)? {
                    return Ok(true);
                }
            }
            Ok(false)
        }
        BoolAst::Imp(lhs, rhs) => {
            if !eval_ast(lhs, s_atoms, s2_atoms, action)? {
                Ok(true)
            } else {
                eval_ast(rhs, s_atoms, s2_atoms, action)
            }
        }
        BoolAst::Iff { lhs, rhs, negated } => {
            let l = eval_ast(lhs, s_atoms, s2_atoms, action)?;
            let r = eval_ast(rhs, s_atoms, s2_atoms, action)?;
            Ok((l == r) != *negated)
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::json::parse_json;

    #[test]
    fn nnf_and_safety_dimacs_sanity() {
        let j = parse_json(
            r#"{
                "mode":"bmc","steps":1,
                "decls":[{"name":"ok","kind":"bool","values":[]}],
                "atoms":[["ok",null]],
                "inits":[["lit",true,false,0]],
                "rules":[["const",true]],
                "transitions":[["lit",true,true,0]],
                "actions":[],
                "forbids":[["lit",false,false,0]],
                "eventuallies":[],
                "always_eventuallies":[],
                "justices":[],
                "compassions":[]
            }"#,
        )
        .unwrap();
        let sp = Spec::from_json(&j).unwrap();
        let c0 = build_safety(&sp, 0, true, false).unwrap();
        let dim = String::from_utf8(c0.to_dimacs_bytes()).unwrap();
        assert!(dim.starts_with("p cnf "));
        assert!(c0.num_vars >= 2);
    }
}
