//! Explicit-state BFS & Fair-SCC LTL explorer using integer-indexed state vectors (`Vec<usize>`).
//! Semantic 1:1 mirror of `domain_tv.{_models, explore, explore_induction, explore_ltl}`.

use std::collections::{HashMap, HashSet, VecDeque};
use std::time::{Duration, Instant};

use crate::json::Json;
use crate::tv::{eval_b, BExpr, BSemantics, BTransition};

#[derive(Debug)]
pub enum ExploreError {
    Budget(String),
    Tool(String),
}

impl ExploreError {
    pub fn kind(&self) -> &'static str {
        match self {
            ExploreError::Budget(_) => "budget",
            ExploreError::Tool(_) => "tool",
        }
    }

    pub fn message(&self) -> &str {
        match self {
            ExploreError::Budget(m) | ExploreError::Tool(m) => m,
        }
    }
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub(crate) enum Layer {
    Cur,
    Next,
}

pub(crate) fn check_deadline(deadline: Option<Instant>) -> Result<(), ExploreError> {
    if let Some(dl) = deadline {
        if Instant::now() > dl {
            return Err(ExploreError::Budget("explicit search timed out".to_string()));
        }
    }
    Ok(())
}

pub(crate) fn fold(e: &BExpr) -> BExpr {
    subst(e, None, &[])
}

pub(crate) fn subst(e: &BExpr, layer: Option<Layer>, s: &[usize]) -> BExpr {
    match e {
        BExpr::Const(v) => BExpr::Const(*v),
        BExpr::Cur(vi, vali) => {
            if layer == Some(Layer::Cur) {
                BExpr::Const(s[*vi] == *vali)
            } else {
                BExpr::Cur(*vi, *vali)
            }
        }
        BExpr::Next(vi, vali) => {
            if layer == Some(Layer::Next) {
                BExpr::Const(s[*vi] == *vali)
            } else {
                BExpr::Next(*vi, *vali)
            }
        }
        BExpr::Action(ai) => BExpr::Action(*ai),
        BExpr::Not(sub) => {
            let x = subst(sub, layer, s);
            match x {
                BExpr::Const(v) => BExpr::Const(!v),
                other => BExpr::Not(Box::new(other)),
            }
        }
        BExpr::And(args) | BExpr::Or(args) => {
            let is_and = matches!(e, BExpr::And(_));
            let mut items = Vec::new();
            for sub in args {
                let y = subst(sub, layer, s);
                match y {
                    BExpr::Const(v) if v != is_and => return BExpr::Const(v),
                    BExpr::Const(_) => {}
                    BExpr::And(inner) if is_and => items.extend(inner),
                    BExpr::Or(inner) if !is_and => items.extend(inner),
                    other => items.push(other),
                }
            }
            if items.is_empty() {
                return BExpr::Const(is_and);
            }
            if items.len() == 1 {
                return items.into_iter().next().unwrap();
            }
            if is_and {
                BExpr::And(items)
            } else {
                BExpr::Or(items)
            }
        }
    }
}

fn atom_vars(e: &BExpr, layer: Layer, out: &mut Vec<usize>) {
    match e {
        BExpr::Cur(vi, _) if layer == Layer::Cur => out.push(*vi),
        BExpr::Next(vi, _) if layer == Layer::Next => out.push(*vi),
        BExpr::Not(sub) => atom_vars(sub, layer, out),
        BExpr::And(args) | BExpr::Or(args) => {
            for s in args {
                atom_vars(s, layer, out);
            }
        }
        _ => {}
    }
}

fn eval3(e: &BExpr, layer: Layer, asg: &[Option<usize>]) -> Result<Option<bool>, ExploreError> {
    match e {
        BExpr::Const(v) => Ok(Some(*v)),
        BExpr::Cur(vi, vali) => {
            if layer != Layer::Cur {
                return Err(ExploreError::Tool("unexpected cur atom".to_string()));
            }
            Ok(asg[*vi].map(|v| v == *vali))
        }
        BExpr::Next(vi, vali) => {
            if layer != Layer::Next {
                return Err(ExploreError::Tool("unexpected next atom".to_string()));
            }
            Ok(asg[*vi].map(|v| v == *vali))
        }
        BExpr::Action(_) => Ok(None),
        BExpr::Not(sub) => Ok(eval3(sub, layer, asg)?.map(|x| !x)),
        BExpr::And(args) => {
            let mut unknown = false;
            for sub in args {
                match eval3(sub, layer, asg)? {
                    None => unknown = true,
                    Some(false) => return Ok(Some(false)),
                    Some(true) => {}
                }
            }
            Ok(if unknown { None } else { Some(true) })
        }
        BExpr::Or(args) => {
            let mut unknown = false;
            for sub in args {
                match eval3(sub, layer, asg)? {
                    None => unknown = true,
                    Some(true) => return Ok(Some(true)),
                    Some(false) => {}
                }
            }
            Ok(if unknown { None } else { Some(false) })
        }
    }
}

pub(crate) fn models(
    sem: &BSemantics,
    e: &BExpr,
    layer: Layer,
    cap: usize,
    deadline: Option<Instant>,
) -> Result<Vec<Vec<usize>>, ExploreError> {
    check_deadline(deadline)?;
    if matches!(e, BExpr::Const(false)) {
        return Ok(Vec::new());
    }

    let nvars = sem.vars.len();
    let mut dom: Vec<Vec<usize>> = sem
        .vars
        .iter()
        .map(|v| (0..v.values.len()).collect())
        .collect();

    let empty_conj: [BExpr; 0] = [];
    let single_conj;
    let conj: &[BExpr] = match e {
        BExpr::And(items) => items.as_slice(),
        BExpr::Const(_) => &empty_conj,
        other => {
            single_conj = [other.clone()];
            &single_conj
        }
    };

    let mut rest: Vec<&BExpr> = Vec::new();
    for c in conj {
        match (layer, c) {
            (Layer::Cur, BExpr::Cur(vi, vali)) | (Layer::Next, BExpr::Next(vi, vali)) => {
                if dom[*vi].contains(vali) {
                    dom[*vi].clear();
                    dom[*vi].push(*vali);
                } else {
                    dom[*vi].clear();
                }
            }
            (Layer::Cur, BExpr::Not(sub)) => {
                if let BExpr::Cur(vi, vali) = sub.as_ref() {
                    dom[*vi].retain(|x| x != vali);
                } else {
                    rest.push(c);
                }
            }
            (Layer::Next, BExpr::Not(sub)) => {
                if let BExpr::Next(vi, vali) = sub.as_ref() {
                    dom[*vi].retain(|x| x != vali);
                } else {
                    rest.push(c);
                }
            }
            _ => rest.push(c),
        }
    }

    if dom.iter().any(|d| d.is_empty()) {
        return Ok(Vec::new());
    }

    let mut parent: Vec<usize> = (0..nvars).collect();
    fn find(parent: &mut [usize], mut x: usize) -> usize {
        while parent[x] != x {
            parent[x] = parent[parent[x]];
            x = parent[x];
        }
        x
    }

    let mut cvars: Vec<Vec<usize>> = Vec::with_capacity(rest.len());
    for c in &rest {
        let mut vs = Vec::new();
        atom_vars(c, layer, &mut vs);
        vs.sort_unstable();
        vs.dedup();
        if let Some(&first) = vs.first() {
            for &a in &vs[1..] {
                let ra = find(&mut parent, first);
                let rb = find(&mut parent, a);
                if ra != rb {
                    parent[rb] = ra;
                }
            }
        }
        cvars.push(vs);
    }

    // Group conjunct indices by connected component root, preserving first-seen insertion order
    // (mirroring Python dict insertion order in `domain_tv._models`).
    let mut groups_map: HashMap<usize, Vec<usize>> = HashMap::new();
    let mut group_roots: Vec<usize> = Vec::new();
    for (i, vs) in cvars.iter().enumerate() {
        if vs.is_empty() {
            let empty_asg = vec![None; nvars];
            if eval3(rest[i], layer, &empty_asg)? != Some(true) {
                return Ok(Vec::new());
            }
            continue;
        }
        let root = find(&mut parent, vs[0]);
        groups_map
            .entry(root)
            .or_insert_with(|| {
                group_roots.push(root);
                Vec::new()
            })
            .push(i);
    }

    // Each part is (component vars, Vec<Vec<usize>> assignments for those vars).
    let mut parts: Vec<(Vec<usize>, Vec<Vec<usize>>)> = Vec::new();
    let mut constrained = vec![false; nvars];
    let mut search_ticks: usize = 0;

    for root in group_roots {
        let idxs = &groups_map[&root];
        let mut gvars: Vec<usize> = idxs
            .iter()
            .flat_map(|&i| cvars[i].iter().copied())
            .collect();
        gvars.sort_by(|&a, &b| sem.vars[a].name.cmp(&sem.vars[b].name));
        gvars.dedup();
        for &v in &gvars {
            constrained[v] = true;
        }
        let gcon: Vec<&BExpr> = idxs.iter().map(|&i| rest[i]).collect();

        let mut sols: Vec<Vec<usize>> = Vec::new();
        let mut cur_part = vec![0usize; gvars.len()];
        let mut asg: Vec<Option<usize>> = vec![None; nvars];

        fn search(
            k: usize,
            gvars: &[usize],
            gcon: &[&BExpr],
            dom: &[Vec<usize>],
            layer: Layer,
            cap: usize,
            deadline: Option<Instant>,
            search_ticks: &mut usize,
            cur_part: &mut [usize],
            asg: &mut [Option<usize>],
            sols: &mut Vec<Vec<usize>>,
        ) -> Result<(), ExploreError> {
            *search_ticks += 1;
            if (*search_ticks & 255) == 0 {
                check_deadline(deadline)?;
            }
            if k == gvars.len() {
                sols.push(cur_part.to_vec());
                if sols.len() > cap {
                    return Err(ExploreError::Budget(format!("more than {cap} assignments")));
                }
                return Ok(());
            }
            let vi = gvars[k];
            for &val in &dom[vi] {
                cur_part[k] = val;
                asg[vi] = Some(val);
                let mut ok = true;
                for &c in gcon {
                    if eval3(c, layer, asg)? == Some(false) {
                        ok = false;
                        break;
                    }
                }
                if ok {
                    search(k + 1, gvars, gcon, dom, layer, cap, deadline, search_ticks, cur_part, asg, sols)?;
                }
                asg[vi] = None;
            }
            Ok(())
        }

        search(
            0,
            &gvars,
            &gcon,
            &dom,
            layer,
            cap,
            deadline,
            &mut search_ticks,
            &mut cur_part,
            &mut asg,
            &mut sols,
        )?;
        if sols.is_empty() {
            return Ok(Vec::new());
        }
        parts.push((gvars, sols));
    }

    for vi in 0..nvars {
        if !constrained[vi] {
            let sols: Vec<Vec<usize>> = dom[vi].iter().map(|&val| vec![val]).collect();
            parts.push((vec![vi], sols));
        }
    }

    let mut total: usize = 1;
    for (_, p_sols) in &parts {
        total = total
            .checked_mul(p_sols.len())
            .filter(|&t| t <= cap)
            .ok_or_else(|| ExploreError::Budget(format!("more than {cap} assignments")))?;
    }

    let mut out: Vec<Vec<usize>> = vec![vec![0usize; nvars]; total];
    let mut repeat = total;
    for (p_vars, p_sols) in &parts {
        let block = p_sols.len();
        repeat /= block;
        let stride = block * repeat;
        for (idx, row) in out.iter_mut().enumerate() {
            let choice = (idx % stride) / repeat;
            for (&vi, &val) in p_vars.iter().zip(p_sols[choice].iter()) {
                row[vi] = val;
            }
        }
    }
    Ok(out)
}

#[derive(Debug, Clone)]
pub struct ExploreOutput {
    pub status: &'static str,
    pub depth: Option<usize>,
    pub states: usize,
}

impl ExploreOutput {
    pub fn to_json(&self) -> Json {
        Json::Object(vec![
            ("status".to_string(), Json::Str(self.status.to_string())),
            (
                "depth".to_string(),
                self.depth.map(|d| Json::Int(d as i64)).unwrap_or(Json::Null),
            ),
            ("states".to_string(), Json::Int(self.states as i64)),
        ])
    }
}

fn safety_bfs(
    sem: &BSemantics,
    max_states: usize,
    max_depth: Option<usize>,
    deadline: Option<Instant>,
) -> Result<ExploreOutput, ExploreError> {
    check_deadline(deadline)?;
    let init_expr = fold(&BExpr::And(vec![sem.init.clone(), sem.assume.clone()]));
    let init_states = models(sem, &init_expr, Layer::Cur, max_states, deadline)?;
    if init_states.is_empty() {
        return Ok(ExploreOutput {
            status: "VACUOUS",
            depth: None,
            states: 0,
        });
    }

    let trans = &sem.transitions;
    let eval_err = |e: String| ExploreError::Tool(e);

    let mut seen: HashSet<Vec<usize>> = HashSet::with_capacity(init_states.len().min(max_states));
    let mut frontier: Vec<Vec<usize>> = Vec::with_capacity(init_states.len());
    for st in init_states {
        if !seen.insert(st.clone()) {
            continue;
        }
        if eval_b(&sem.bad, &st, None, None, trans).map_err(eval_err)? {
            return Ok(ExploreOutput {
                status: "VIOLATION",
                depth: Some(0),
                states: seen.len(),
            });
        }
        frontier.push(st);
    }

    let mut depth = 0usize;
    while !frontier.is_empty() && max_depth.map_or(true, |md| depth < md) {
        depth += 1;
        check_deadline(deadline)?;
        let mut nxt: Vec<Vec<usize>> = Vec::new();
        for st in &frontier {
            check_deadline(deadline)?;
            for t in trans {
                let res = subst(&t.rel, Some(Layer::Cur), st);
                for st2 in models(sem, &res, Layer::Next, max_states, deadline)? {
                    if seen.contains(&st2)
                        || !eval_b(&sem.assume, &st2, None, None, trans).map_err(eval_err)?
                    {
                        continue;
                    }
                    if seen.len() >= max_states {
                        return Err(ExploreError::Budget(format!("more than {max_states} states")));
                    }
                    seen.insert(st2.clone());
                    if eval_b(&sem.bad, &st2, None, None, trans).map_err(eval_err)? {
                        return Ok(ExploreOutput {
                            status: "VIOLATION",
                            depth: Some(depth),
                            states: seen.len(),
                        });
                    }
                    nxt.push(st2);
                }
            }
        }
        frontier = nxt;
    }

    Ok(ExploreOutput {
        status: "VERIFIED",
        depth: None,
        states: seen.len(),
    })
}

fn tarjan_sccs(
    nodes: &[usize],
    cur_adj: &HashMap<usize, Vec<(usize, usize)>>,
    deadline: Option<Instant>,
) -> Result<Vec<Vec<usize>>, ExploreError> {
    let mut index: usize = 0;
    let mut indices: HashMap<usize, usize> = HashMap::with_capacity(nodes.len());
    let mut lowlink: HashMap<usize, usize> = HashMap::with_capacity(nodes.len());
    let mut stack: Vec<usize> = Vec::new();
    let mut on_stack: HashSet<usize> = HashSet::new();
    let mut sccs: Vec<Vec<usize>> = Vec::new();
    let mut ticks: usize = 0;

    for &start in nodes {
        if indices.contains_key(&start) {
            continue;
        }
        let mut call_stack: Vec<(usize, usize, bool)> = vec![(start, 0, true)];
        while let Some((v, mut ei, entering)) = call_stack.pop() {
            ticks += 1;
            if (ticks & 255) == 0 {
                check_deadline(deadline)?;
            }
            if entering {
                indices.insert(v, index);
                lowlink.insert(v, index);
                index += 1;
                stack.push(v);
                on_stack.insert(v);
            } else {
                let (_, w) = cur_adj[&v][ei - 1];
                let lw = lowlink[&w];
                let lv = lowlink[&v];
                if lw < lv {
                    lowlink.insert(v, lw);
                }
            }

            let edges_v = &cur_adj[&v];
            let mut broke = false;
            while ei < edges_v.len() {
                let (_, w) = edges_v[ei];
                ei += 1;
                if !indices.contains_key(&w) {
                    call_stack.push((v, ei, false));
                    call_stack.push((w, 0, true));
                    broke = true;
                    break;
                } else if on_stack.contains(&w) {
                    let iw = indices[&w];
                    let lv = lowlink[&v];
                    if iw < lv {
                        lowlink.insert(v, iw);
                    }
                }
            }
            if !broke && lowlink[&v] == indices[&v] {
                let mut comp = Vec::new();
                while let Some(w) = stack.pop() {
                    on_stack.remove(&w);
                    comp.push(w);
                    if w == v {
                        break;
                    }
                }
                sccs.push(comp);
            }
        }
    }
    Ok(sccs)
}

fn check_fair_scc(
    comp: &[usize],
    cur_adj: &HashMap<usize, Vec<(usize, usize)>>,
    states: &[Vec<usize>],
    sem: &BSemantics,
    deadline: Option<Instant>,
) -> Result<bool, ExploreError> {
    check_deadline(deadline)?;
    let cset: HashSet<usize> = comp.iter().copied().collect();
    let mut sub_adj: HashMap<usize, Vec<(usize, usize)>> = HashMap::with_capacity(comp.len());
    for &u in comp {
        let filtered: Vec<(usize, usize)> = cur_adj[&u]
            .iter()
            .copied()
            .filter(|&(_, v)| cset.contains(&v))
            .collect();
        sub_adj.insert(u, filtered);
    }
    if comp.len() == 1 && sub_adj[&comp[0]].is_empty() {
        return Ok(false);
    }

    let trans: &[BTransition] = &sem.transitions;
    let eval_err = |e: String| ExploreError::Tool(e);

    for jexpr in &sem.justices {
        let mut sat = false;
        'outer_j: for &u in comp {
            for &(act_idx, v) in &sub_adj[&u] {
                let act_name = trans[act_idx].name.as_str();
                if eval_b(jexpr, &states[u], Some(&states[v]), Some(act_name), trans)
                    .map_err(eval_err)?
                {
                    sat = true;
                    break 'outer_j;
                }
            }
        }
        if !sat {
            return Ok(false);
        }
    }

    for (en_expr, tk_expr) in &sem.compassions {
        let mut taken_sat = false;
        'outer_tk: for &u in comp {
            for &(act_idx, v) in &sub_adj[&u] {
                let act_name = trans[act_idx].name.as_str();
                if eval_b(tk_expr, &states[u], Some(&states[v]), Some(act_name), trans)
                    .map_err(eval_err)?
                {
                    taken_sat = true;
                    break 'outer_tk;
                }
            }
        }
        if taken_sat {
            continue;
        }
        let mut enabled_seen = false;
        'outer_en: for &u in comp {
            for &(act_idx, v) in &sub_adj[&u] {
                let act_name = trans[act_idx].name.as_str();
                if eval_b(en_expr, &states[u], Some(&states[v]), Some(act_name), trans)
                    .map_err(eval_err)?
                {
                    enabled_seen = true;
                    break 'outer_en;
                }
            }
        }
        if enabled_seen {
            let mut pruned: HashMap<usize, Vec<(usize, usize)>> = HashMap::with_capacity(comp.len());
            for &u in comp {
                let mut edges = Vec::new();
                for &(act_idx, v) in &sub_adj[&u] {
                    let act_name = trans[act_idx].name.as_str();
                    if !eval_b(en_expr, &states[u], Some(&states[v]), Some(act_name), trans)
                        .map_err(eval_err)?
                    {
                        edges.push((act_idx, v));
                    }
                }
                pruned.insert(u, edges);
            }
            for sub in tarjan_sccs(comp, &pruned, deadline)? {
                if check_fair_scc(&sub, &pruned, states, sem, deadline)? {
                    return Ok(true);
                }
            }
            return Ok(false);
        }
    }

    Ok(true)
}

fn has_fair_scc(
    subset: &HashSet<usize>,
    starts: &HashSet<usize>,
    adj: &[Vec<(usize, usize)>],
    states: &[Vec<usize>],
    sem: &BSemantics,
    deadline: Option<Instant>,
) -> Result<bool, ExploreError> {
    let mut seeds: Vec<usize> = starts.iter().copied().filter(|u| subset.contains(u)).collect();
    seeds.sort_unstable();
    if seeds.is_empty() {
        return Ok(false);
    }
    let mut reach: HashSet<usize> = seeds.iter().copied().collect();
    let mut rq: VecDeque<usize> = seeds.into_iter().collect();
    while let Some(u) = rq.pop_front() {
        for &(_, v) in &adj[u] {
            if subset.contains(&v) && reach.insert(v) {
                rq.push_back(v);
            }
        }
    }
    let mut rlist: Vec<usize> = reach.iter().copied().collect();
    rlist.sort_unstable();
    let mut s_adj: HashMap<usize, Vec<(usize, usize)>> = HashMap::with_capacity(rlist.len());
    for &u in &rlist {
        let filtered: Vec<(usize, usize)> = adj[u]
            .iter()
            .copied()
            .filter(|&(_, v)| reach.contains(&v))
            .collect();
        s_adj.insert(u, filtered);
    }
    for scc in tarjan_sccs(&rlist, &s_adj, deadline)? {
        if check_fair_scc(&scc, &s_adj, states, sem, deadline)? {
            return Ok(true);
        }
    }
    Ok(false)
}

fn explore_ltl(
    sem: &BSemantics,
    max_states: usize,
    deadline: Option<Instant>,
) -> Result<ExploreOutput, ExploreError> {
    check_deadline(deadline)?;
    let init_expr = fold(&BExpr::And(vec![sem.init.clone(), sem.assume.clone()]));
    let init_states = models(sem, &init_expr, Layer::Cur, max_states, deadline)?;
    if init_states.is_empty() {
        return Ok(ExploreOutput {
            status: "VACUOUS",
            depth: None,
            states: 0,
        });
    }

    let trans = &sem.transitions;
    let eval_err = |e: String| ExploreError::Tool(e);

    let mut states: Vec<Vec<usize>> = Vec::new();
    let mut idx_by_key: HashMap<Vec<usize>, usize> = HashMap::new();
    let mut init_nodes: HashSet<usize> = HashSet::new();
    let mut queue: VecDeque<usize> = VecDeque::new();

    for st in init_states {
        let idx = match idx_by_key.get(&st) {
            Some(&i) => i,
            None => {
                if states.len() >= max_states {
                    return Err(ExploreError::Budget(format!("more than {max_states} states")));
                }
                let i = states.len();
                idx_by_key.insert(st.clone(), i);
                states.push(st);
                queue.push_back(i);
                i
            }
        };
        init_nodes.insert(idx);
    }

    let mut adj: Vec<Vec<(usize, usize)>> = Vec::new();
    while let Some(u) = queue.pop_front() {
        check_deadline(deadline)?;
        if adj.len() <= u {
            adj.resize_with(states.len(), Vec::new);
        }
        let mut out_edges: Vec<(usize, usize)> = Vec::new();
        let mut seen_edges: HashSet<(usize, usize)> = HashSet::new();
        for (ti, t) in trans.iter().enumerate() {
            let res = subst(&t.rel, Some(Layer::Cur), &states[u]);
            for st2 in models(sem, &res, Layer::Next, max_states, deadline)? {
                let v = match idx_by_key.get(&st2) {
                    Some(&i) => i,
                    None => {
                        if !eval_b(&sem.assume, &st2, None, None, trans).map_err(eval_err)? {
                            continue;
                        }
                        if states.len() >= max_states {
                            return Err(ExploreError::Budget(format!("more than {max_states} states")));
                        }
                        let i = states.len();
                        idx_by_key.insert(st2.clone(), i);
                        states.push(st2);
                        queue.push_back(i);
                        i
                    }
                };
                if seen_edges.insert((ti, v)) {
                    out_edges.push((ti, v));
                }
            }
        }
        adj[u] = out_edges;
    }
    if adj.len() < states.len() {
        adj.resize_with(states.len(), Vec::new);
    }

    let all_nodes: HashSet<usize> = (0..states.len()).collect();
    if !has_fair_scc(&all_nodes, &init_nodes, &adj, &states, sem, deadline)? {
        return Ok(ExploreOutput {
            status: "VACUOUS",
            depth: None,
            states: states.len(),
        });
    }

    for goal in &sem.eventuallies {
        let mut sub = HashSet::new();
        for u in 0..states.len() {
            if !eval_b(goal, &states[u], None, None, trans).map_err(eval_err)? {
                sub.insert(u);
            }
        }
        let starts: HashSet<usize> = init_nodes.intersection(&sub).copied().collect();
        if has_fair_scc(&sub, &starts, &adj, &states, sem, deadline)? {
            return Ok(ExploreOutput {
                status: "VIOLATION",
                depth: None,
                states: states.len(),
            });
        }
    }

    for (trig, goal) in &sem.always_eventuallies {
        let mut sub = HashSet::new();
        let mut starts = HashSet::new();
        for u in 0..states.len() {
            if !eval_b(goal, &states[u], None, None, trans).map_err(eval_err)? {
                sub.insert(u);
                if eval_b(trig, &states[u], None, None, trans).map_err(eval_err)? {
                    starts.insert(u);
                }
            }
        }
        if has_fair_scc(&sub, &starts, &adj, &states, sem, deadline)? {
            return Ok(ExploreOutput {
                status: "VIOLATION",
                depth: None,
                states: states.len(),
            });
        }
    }

    Ok(ExploreOutput {
        status: "VERIFIED",
        depth: None,
        states: states.len(),
    })
}

pub fn run_explore(
    sem: &BSemantics,
    explore_mode: &str,
    max_states: usize,
    timeout_ms: Option<u64>,
) -> Result<ExploreOutput, ExploreError> {
    let deadline = timeout_ms.map(|ms| Instant::now() + Duration::from_millis(ms));
    match explore_mode {
        "explore" => safety_bfs(sem, max_states, Some(sem.horizon), deadline),
        "explore_induction" => safety_bfs(sem, max_states, None, deadline),
        "explore_ltl" => explore_ltl(sem, max_states, deadline),
        other => Err(ExploreError::Tool(format!("unknown explore mode {other:?}"))),
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::json::parse_json;

    #[test]
    fn explore_bmc_and_vacuous_and_budget() {
        let j = parse_json(
            r#"{
                "mode":"bmc","horizon":3,
                "vars":[{"name":"x","kind":"int","values":[0,1,2,3]}],
                "init":["cur","x",0],
                "assume":["const",true],
                "bad":["cur","x",2],
                "transitions":[
                    {"name":"inc","label":"inc","rel":["or",[
                        ["and",[["cur","x",0],["next","x",1]]],
                        ["and",[["cur","x",1],["next","x",2]]]
                    ]]}
                ],
                "eventuallies":[],"always_eventuallies":[],"justices":[],"compassions":[]
            }"#,
        )
        .unwrap();
        let sem = BSemantics::from_json(&j).unwrap();
        let out = run_explore(&sem, "explore", 1000, None).unwrap();
        assert_eq!(out.status, "VIOLATION");
        assert_eq!(out.depth, Some(2));

        let err = run_explore(&sem, "explore", 2, None).unwrap_err();
        assert!(err.message().contains("more than 2"));
    }

    #[test]
    fn explore_ltl_fair_scc() {
        let j = parse_json(
            r#"{
                "mode":"ltl_complete","horizon":4,
                "vars":[{"name":"s","kind":"enum","values":["wait","done"]}],
                "init":["cur","s","wait"],
                "assume":["const",true],
                "bad":["const",false],
                "transitions":[
                    {"name":"loop_w","label":"loop_w","rel":["and",[["cur","s","wait"],["next","s","wait"]]]},
                    {"name":"finish","label":"finish","rel":["and",[["cur","s","wait"],["next","s","done"]]]},
                    {"name":"stay_d","label":"stay_d","rel":["and",[["cur","s","done"],["next","s","done"]]]}
                ],
                "eventuallies":[["cur","s","done"]],
                "always_eventuallies":[],
                "justices":[["or",[["cur","s","done"],["action","finish"]]]],
                "compassions":[]
            }"#,
        )
        .unwrap();
        let sem = BSemantics::from_json(&j).unwrap();
        let out = run_explore(&sem, "explore_ltl", 1000, None).unwrap();
        // wait->wait loops infinitely without taking `finish`, so `finish` justice fails there.
        // Every fair SCC must reach `done`!
        assert_eq!(out.status, "VERIFIED");
    }
}
