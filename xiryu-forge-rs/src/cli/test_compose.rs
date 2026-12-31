//! `xiryu test plan generate --compose`: a complete deterministic product as a protocol spec with a plan that requests
//! every action in every reachable state or replays shared distinguishing sequences.
pub(super) mod summary;
#[cfg(test)]
mod summary_conformance;
pub(super) mod summary_impl;
mod summary_spec;
pub(super) mod witness;
use std::collections::{HashMap, HashSet};
use std::path::Path;

use super::composition;
use super::fired_spec::{planned, Planned, Source};
use super::judgment::to_pretty_json;
use super::test_plan::Doc;
use crate::conformance::evidence::{at, list, string};
use crate::conformance::{int, obj, strings, text, ConfErr, MAX_CHECKS, MAX_DEPTH, MAX_EPISODES, SCHEMA};
use crate::json::{parse_json, Json};

type Values = Vec<Json>;

struct Sequence<'a> {
    id: String,
    groups: &'a [Vec<String>],
}

fn identifier(name: &str) -> Result<String, ConfErr> {
    let plain = name.starts_with(|c: char| c.is_ascii_alphabetic()) && name.bytes().all(|b| b.is_ascii_alphanumeric() || b == b'_');
    if plain && !name.contains("__") {
        return Ok(name.to_owned());
    }
    ConfErr::fail(format!("unsupported protocol identifier {}", crate::py_text::py_repr(name)))
}

struct Product {
    /// Column of the product and name in the protocol.
    fields: Vec<(String, String)>,
    /// Name in the protocol and the operations fired together.
    actions: Vec<(String, Vec<String>)>,
    start: Values,
    /// From, action, to; in the order explored.
    edges: Vec<(Values, usize, Values)>,
}

impl Product {
    fn read(graph: &Json) -> Result<Product, ConfErr> {
        let [Json::Object(start)] = list(graph, &["initial"])? else { return ConfErr::fail("a fixed plan needs a unique reset state") };
        let fields = start.iter().map(|(k, _)| Ok((k.clone(), identifier(&k.replace('.', "_"))?))).collect::<Result<Vec<_>, ConfErr>>()?;
        let group = |g: &Json| -> Result<Vec<String>, ConfErr> {
            let ops = g.as_array().map(|ops| ops.iter().map(|o| o.as_str().map(str::to_owned)).collect::<Option<Vec<_>>>());
            ops.flatten().ok_or_else(|| ConfErr::msg("invalid action group"))
        };
        let actions = list(graph, &["groups"])?.iter().map(|g| {
            let ops = group(g)?;
            Ok((identifier(&ops.iter().map(|o| o.replace('.', "_")).collect::<Vec<_>>().join("_and_"))?, ops))
        }).collect::<Result<Vec<_>, ConfErr>>()?;
        let names: HashSet<&String> = fields.iter().map(|f| &f.1).chain(actions.iter().map(|a| &a.0)).collect();
        if names.len() != fields.len() + actions.len() || fields.is_empty() {
            return ConfErr::fail("empty or colliding protocol names");
        }
        let state = |raw: &Json| fields.iter().map(|(k, _)| Ok(at(raw, &[k.as_str()])?.clone())).collect::<Result<Values, ConfErr>>();
        let mut edges: Vec<(Values, usize, Values)> = vec![];
        let mut known: HashMap<(String, usize), usize> = HashMap::new();
        for row in list(graph, &["edges"])? {
            let ops = group(at(row, &["actions"])?)?;
            let Some(a) = actions.iter().position(|x| x.1 == ops) else { return ConfErr::fail("an edge has an unknown action") };
            let (from, to) = (state(at(row, &["from"])?)?, state(at(row, &["to"])?)?);
            let key = (Json::Array(from.clone()).to_json_string(), a);
            match known.get(&key) {
                Some(&i) if edges[i].2 != to => return ConfErr::fail("a fixed plan needs deterministic transitions"),
                Some(_) => {}
                None => {
                    known.insert(key, edges.len());
                    edges.push((from, a, to));
                }
            }
        }
        let start = state(&Json::Object(start.clone()))?;
        Ok(Product { fields, actions, start, edges })
    }

    /// The spec text and its observation contract.
    fn protocol(&self, domains: &Json) -> Result<(String, String), ConfErr> {
        let mut lines = vec!["mode bmc".to_owned(), "steps 1".into()];
        for ((key, name), value) in self.fields.iter().zip(&self.start) {
            lines.push(match value {
                Json::Bool(_) => format!("var {name}"),
                Json::Int(_) => {
                    let values: Vec<i64> = list(domains, &[key])?.iter().filter_map(Json::as_i64).collect();
                    let (Some(lo), Some(hi)) = (values.iter().min(), values.iter().max()) else { return ConfErr::fail("empty integer domain") };
                    format!("int {name} {lo}..{hi}")
                }
                _ => {
                    let values = list(domains, &[key])?.iter().map(|v| identifier(v.as_str().unwrap_or("")));
                    format!("enum {name} = {}", values.collect::<Result<Vec<_>, _>>()?.join(" | "))
                }
            });
        }
        let condition = |state: &Values, prefix: &str, only: &dyn Fn(usize) -> bool| {
            let part = |i: usize| {
                let name = format!("{prefix}{}", self.fields[i].1);
                match &state[i] {
                    Json::Bool(true) => name,
                    Json::Bool(false) => format!("not {name}"),
                    Json::Str(s) => format!("{name} == {s}"),
                    v => format!("{name} == {}", v.to_json_string()),
                }
            };
            let parts: Vec<String> = (0..state.len()).filter(|&i| only(i)).map(part).collect();
            if parts.is_empty() { "true".to_owned() } else { format!("({})", parts.join(" and ")) }
        };
        lines.push(format!("init {}", condition(&self.start, "", &|_| true)));
        for (a, (name, _)) in self.actions.iter().enumerate() {
            let own: Vec<_> = self.edges.iter().filter(|e| e.1 == a).collect();
            // A field keeps its automatic frame only if no edge of this action changes it.
            let written = |i: usize| own.iter().any(|(from, _, to)| from[i] != to[i]);
            let pairs: Vec<(String, String)> =
                own.iter().map(|(from, _, to)| (condition(from, "", &|_| true), condition(to, "next.", &written))).collect();
            let guard = pairs.iter().map(|p| p.0.clone()).collect::<Vec<_>>().join(" or ");
            let effect = pairs.iter().map(|(from, to)| format!("({from} and {to})")).collect::<Vec<_>>().join(" or ");
            let or = |s: String, empty: &str| if s.is_empty() { empty.to_owned() } else { s };
            lines.push(format!("action {name}: {} => {}", or(guard, "false"), or(effect, "true")));
        }
        lines.push("forbid false".into());
        let map = self.fields.iter().map(|(_, n)| format!("{n} = \"$.{n}\"\n")).collect::<String>();
        Ok((lines.join("\n") + "\n", format!("schema = \"xiryu-obs/v1\"\n[map]\n{map}")))
    }

    /// A case per reachable state and action, or one per fixed sequence. The parsed protocol is checked against the product on the way,
    /// refused requests included.
    fn cases(&self, p: &mut Planned, sequences: Option<&[Sequence<'_>]>) -> Result<Vec<Json>, ConfErr> {
        let m = &mut p.model;
        let vars: Vec<Option<usize>> = self.fields.iter().map(|(_, n)| m.names.vars.iter().position(|v| v == n)).collect();
        let acts: Vec<Option<usize>> = self.actions.iter().map(|(n, _)| m.names.actions.iter().position(|a| a == n)).collect();
        let (Some(vars), Some(acts)) = (vars.into_iter().collect::<Option<Vec<_>>>(), acts.into_iter().collect::<Option<Vec<_>>>()) else {
            return ConfErr::fail("generated protocol names mismatch");
        };
        let key = |values: &Values| Json::Array(values.clone()).to_json_string();
        let edges: HashMap<(String, usize), String> = self.edges.iter().map(|(from, a, to)| ((key(from), *a), key(to))).collect();
        let first = m.only_start("generated protocol")?;
        let show = |m: &crate::conformance::Model, s: &Vec<u32>| key(&vars.iter().map(|&v| m.value(v, s[v])).collect());
        if show(m, &first) != key(&self.start) {
            return ConfErr::fail("generated protocol reset mismatch");
        }
        m.renew();
        let mut search = MAX_CHECKS;
        let multiple = sequences.is_some_and(|cases| cases.len() > 1);
        let mut advance = |s: &Vec<u32>, a: usize, cost: u64, i: usize| {
            let act = acts[a];
            let name = &self.actions[a].0;
            let to = edges.get(&(show(m, s), a));
            let next = m.aside(&mut search, |m| m.successors(act, s))?;
            if next.iter().map(|n| show(m, n)).collect::<Vec<_>>().iter().ne(to) {
                return ConfErr::fail(format!("generated transition mismatch for {name}"));
            }
            // What a conforming, fully observed target costs. Each fresh case pays for its whole path.
            let before = m.left();
            let enabled = (|| {
                m.charge(cost)?;
                let enabled = m.can_fire(act, s)?;
                Ok(enabled == !next.is_empty() && (!enabled || m.step_ok(act, s, &next[0])?))
            })();
            match enabled {
                Ok(true) => {}
                Ok(false) => return ConfErr::fail(format!("generated replay mismatch for {name}")),
                Err(e) => {
                    let e: crate::conformance::Stop = e;
                    let (ConfErr::Limit(_, why) | ConfErr::Msg(why)) = e.into() else { return ConfErr::fail("plan replay stopped") };
                    if multiple {
                        // The sequence loop supplies the case ID and step.
                        return ConfErr::fail(format!("plan replay at {name}: {why}"));
                    }
                    return ConfErr::fail(format!("plan replay at product/{i}/{name}: {why}"));
                }
            }
            Ok(to.cloned().zip(next.into_iter().next()).map(|(to, n)| (to, n, before - m.left())))
        };
        let probe = |id: String, path: &[usize]| {
            let steps = path.iter().map(|&a| obj(vec![("action", text(self.actions[a].0.clone()))])).collect();
            obj(vec![("id", text(id)), ("purpose", text("strict_probe")), ("steps", Json::Array(steps))])
        };
        if let Some(sequences) = sequences {
            if sequences.len() > MAX_EPISODES || sequences.iter().any(|s| s.groups.len() > MAX_DEPTH) {
                return ConfErr::fail("product exceeds plan limits");
            }
            // Each episode resets the product. Both check budgets span the entire plan.
            let mut cases = Vec::with_capacity(sequences.len());
            for sequence in sequences {
                let mut state = first.clone();
                let mut path = vec![];
                for (i, group) in sequence.groups.iter().enumerate() {
                    let a = self.actions.iter().position(|(_, ops)| ops == group)
                        .ok_or_else(|| ConfErr::msg("unknown witness operation group"))?;
                    let successor = advance(&state, a, 0, i).map_err(|err| {
                        if !multiple {
                            return err;
                        }
                        let at = |msg| format!("{} step {}: {msg}", sequence.id, i + 1);
                        match err {
                            ConfErr::Limit(kind, msg) => ConfErr::Limit(kind, at(msg)),
                            ConfErr::Msg(msg) => ConfErr::msg(at(msg)),
                            other => other,
                        }
                    })?;
                    if let Some((_, next, _)) = successor {
                        state = next;
                    }
                    path.push(a);
                }
                cases.push(probe(sequence.id.clone(), &path));
            }
            return Ok(cases);
        }

        let mut seen = HashSet::from([key(&self.start)]);
        let mut queue: Vec<(Vec<u32>, Vec<usize>, u64)> = vec![(first, vec![], 0)];
        let mut cases = vec![];
        let mut i = 0;
        while let Some((s, prefix, cost)) = queue.get(i).cloned() {
            for a in 0..acts.len() {
                let name = &self.actions[a].0;
                if cases.len() >= MAX_EPISODES || prefix.len() >= MAX_DEPTH {
                    return ConfErr::fail("product exceeds plan limits");
                }
                let successor = advance(&s, a, cost, i)?;
                let path = [&prefix[..], &[a]].concat();
                cases.push(probe(format!("product/{i}/{name}"), &path));
                if let Some((to, n, paid)) = successor {
                    if seen.insert(to) {
                        queue.push((n, path, paid));
                    }
                }
            }
            i += 1;
        }
        if !edges.values().all(|to| seen.contains(to)) {
            return ConfErr::fail("unreachable exported states");
        }
        Ok(cases)
    }
}

pub(super) fn generate(model: &str, out: &str, depth: Option<&str>, tuples: Option<&str>) -> Result<(u8, String), ConfErr> {
    let mut args = vec!["--json", "--graph"];
    args.extend(depth.iter().flat_map(|d| ["--depth", d]).chain(tuples.iter().flat_map(|t| ["--max-tuples", t])));
    args.extend(["--", model]);
    let (code, report) = composition::parse(&args.into_iter().map(str::to_owned).collect::<Vec<_>>())?;
    if code != 0 {
        return Ok((code, report));
    }
    let doc = parse_json(&report).map_err(ConfErr::msg)?;
    if string(&doc, &["result"])? != "SAFE" {
        return ConfErr::fail("expected complete SAFE product");
    }
    let graph = at(&doc, &["model", "graph"])?;
    let product = Product::read(graph)?;
    let suite = prepare(&product, graph, None)?;
    suite.write(Path::new(out))?;
    let done = obj(vec![("states", at(&doc, &["model", "states"])?.clone()), ("edges", int(product.edges.len())), ("cases", int(suite.count))]);
    Ok((0, done.to_json_string() + "\n"))
}

struct Suite {
    count: usize,
    files: [(&'static str, String); 4],
}

impl Suite {
    fn write(&self, folder: &Path) -> Result<(), ConfErr> {
        std::fs::create_dir(folder).and_then(|()| {
            self.files.iter().try_for_each(|(name, text)| std::fs::write(folder.join(name), text))
        }).map_err(|e| ConfErr::msg(format!("cannot write {}: {}", folder.display(), crate::py_text::py_strerror(&e))))
    }
}

fn prepare(product: &Product, graph: &Json, sequences: Option<&[Sequence<'_>]>) -> Result<Suite, ConfErr> {
    let (spec, obs) = product.protocol(at(graph, &["domains"])?)?;
    let mut p = planned("protocol", Source { text: &spec, base: None, name: Some("model.dsl") }, (&obs, "obs.toml"))?;
    let cases = product.cases(&mut p, sequences)?;
    let count = cases.len();
    let inputs = Json::Object(p.domain.identity.iter().map(|(k, v)| ((*k).to_owned(), text(v.clone()))).collect());
    let plan = to_pretty_json(&obj(vec![
        ("schema", text(SCHEMA)), ("domain", text("protocol")), ("inputs", inputs), ("cases", Json::Array(cases)),
    ]));
    Doc::parse(&p, &plan, "generated plan")?;
    let mapping = to_pretty_json(&obj(vec![
        ("fields", Json::Object(product.fields.iter().map(|(k, n)| (k.clone(), text(n.clone()))).collect())),
        ("actions", Json::Object(product.actions.iter().map(|(n, ops)| (n.clone(), strings(ops.iter().cloned()))).collect())),
    ]));
    Ok(Suite { count, files: [("model.dsl", spec), ("obs.toml", obs), ("plan.json", plan), ("mapping.json", mapping)] })
}
