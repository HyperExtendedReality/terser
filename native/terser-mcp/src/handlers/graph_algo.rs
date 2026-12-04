//! Call graph, call hierarchy, file import graph and Tarjan SCC (ports of
//! `_call_graph`, `_action_get_call_hierarchy`, `_file_graph`, `_strongly_connected`, `_cycle_path`).
use super::db::{Ctx, ImportMap, Sym};
use super::util::*;
use serde_json::{json, Value};
use std::cell::Cell;
use std::collections::{BTreeMap, BTreeSet, HashMap, HashSet, VecDeque};

pub type Graph = BTreeMap<String, BTreeSet<String>>;

/// symbol id -> names it calls (limited to indexed symbol names).
pub fn call_graph(ctx: &Ctx) -> BTreeMap<String, BTreeSet<String>> {
    let known: HashSet<String> = ctx.symbols.iter().map(Sym::simple).filter(|n| !n.is_empty()).collect();
    let mut by_file: BTreeMap<&str, Vec<&Sym>> = BTreeMap::new();
    for s in &ctx.symbols {
        by_file.entry(s.file.as_str()).or_default().push(s);
    }
    let mut calls: BTreeMap<String, BTreeSet<String>> = BTreeMap::new();
    for (rel, mut fsyms) in by_file {
        let Some(text) = ctx.text(rel) else { continue };
        if text.is_empty() {
            continue;
        }
        let lines = py_splitlines(&text);
        let mut owner: Vec<Option<usize>> = vec![None; lines.len() + 2];
        // Largest spans first so nested symbols overwrite their containers (stable sort).
        fsyms.sort_by_key(|s| -(s.end() - s.start()));
        for (si, s) in fsyms.iter().enumerate() {
            let lo = s.start_line.filter(|v| *v != 0).unwrap_or(1).max(1);
            let hi = (lines.len() as i64).min(s.end_line.filter(|v| *v != 0).unwrap_or(lo));
            let mut i = lo;
            while i <= hi {
                owner[i as usize] = Some(si);
                i += 1;
            }
        }
        let def_starts: HashSet<(i64, String)> = fsyms.iter().map(|s| (s.start(), s.simple())).collect();
        for (idx0, ln) in lines.iter().enumerate() {
            let idx = idx0 as i64 + 1;
            let Some(si) = owner[idx as usize] else { continue };
            if !ln.contains('(') {
                continue;
            }
            for m in call_re().captures_iter(ln) {
                let name = &m[1];
                if known.contains(name) && !def_starts.contains(&(idx, name.to_string())) {
                    calls.entry(fsyms[si].id.clone()).or_default().insert(name.to_string());
                }
            }
        }
    }
    calls
}

struct Walker<'a> {
    depth: i64,
    budget: Cell<i32>,
    by_id: HashMap<&'a str, &'a Sym>,
    by_name: HashMap<String, Vec<&'a str>>,
    callers_of: HashMap<&'a str, Vec<&'a str>>,
    calls: &'a BTreeMap<String, BTreeSet<String>>,
    imports: &'a ImportMap,
}

impl<'a> Walker<'a> {
    fn linked(&self, caller: &str, callee: &str) -> bool {
        let Some(callee_sym) = self.by_id.get(callee) else { return true };
        if self.by_name.get(&callee_sym.simple()).map_or(0, Vec::len) <= 1 {
            return true;
        }
        let c_file = self.by_id.get(caller).map_or("None", |s| s.file.as_str());
        let d_file = callee_sym.file.as_str();
        c_file == d_file || self.imports.get(c_file).is_some_and(|t| t.contains(&file_key(d_file)))
    }

    fn node(&self, sid: &str, children: Vec<Value>) -> Value {
        let line = self.by_id.get(sid).and_then(|s| s.start_line).map_or(Value::Null, |l| json!(l));
        json!({"id": sid, "line": line, "children": children})
    }

    fn walk_up(&self, sid: &str, level: i64, seen: &HashSet<String>) -> Vec<Value> {
        if level > self.depth {
            return vec![];
        }
        let name = self.by_id.get(sid).map(|s| s.simple()).unwrap_or_default();
        let callers: BTreeSet<&str> = self.callers_of.get(name.as_str()).into_iter().flatten().copied().collect();
        let mut out = vec![];
        for caller in callers {
            if seen.contains(caller) || self.budget.get() <= 0 || !self.linked(caller, sid) {
                continue;
            }
            self.budget.set(self.budget.get() - 1);
            let mut next = seen.clone();
            next.insert(caller.to_string());
            let kids = self.walk_up(caller, level + 1, &next);
            out.push(self.node(caller, kids));
        }
        out
    }

    fn walk_down(&self, sid: &str, level: i64, seen: &HashSet<String>) -> Vec<Value> {
        if level > self.depth {
            return vec![];
        }
        let mut out = vec![];
        let Some(names) = self.calls.get(sid) else { return out };
        for name in names {
            let cands: &[&str] = self.by_name.get(name).map_or(&[], |v| v.as_slice());
            let linked: Vec<&str> = cands.iter().copied().filter(|c| self.linked(sid, c)).collect();
            let plausible = if linked.is_empty() { cands.to_vec() } else { linked };
            for callee in plausible {
                if seen.contains(callee) || self.budget.get() <= 0 {
                    continue;
                }
                self.budget.set(self.budget.get() - 1);
                let mut next = seen.clone();
                next.insert(callee.to_string());
                let kids = self.walk_down(callee, level + 1, &next);
                out.push(self.node(callee, kids));
            }
        }
        out
    }
}

/// Outer `Err` is a FALLBACK; inner `Err` is a message for `{"error": ...}`.
pub fn call_hierarchy(ctx: &Ctx, raw: &str, depth: i64) -> Result<Result<Value, String>, String> {
    let mut roots: Vec<&Sym> =
        ctx.symbols.iter().filter(|s| s.id == raw || s.qualified_name.as_deref() == Some(raw)).collect();
    if roots.is_empty() {
        roots = ctx.defs_named(&simple_name(raw));
    }
    if roots.is_empty() {
        return Ok(Err(format!("Symbol `{raw}` not found in `{}`.", ctx.slug)));
    }
    let calls = call_graph(ctx);
    let imports = ctx.imports()?;
    let mut by_name: HashMap<String, Vec<&str>> = HashMap::new();
    let mut by_id: HashMap<&str, &Sym> = HashMap::new();
    for s in &ctx.symbols {
        by_id.insert(s.id.as_str(), s);
        by_name.entry(s.simple()).or_default().push(s.id.as_str());
    }
    let mut callers_of: HashMap<&str, Vec<&str>> = HashMap::new();
    for (sid, names) in &calls {
        for n in names {
            callers_of.entry(n.as_str()).or_default().push(sid.as_str());
        }
    }
    let w = Walker { depth, budget: Cell::new(80), by_id, by_name, callers_of, calls: &calls, imports: &imports };
    let rid = roots[0].id.clone();
    let seen: HashSet<String> = HashSet::from([rid.clone()]);
    let callers = w.walk_up(&rid, 1, &seen);
    let callees = w.walk_down(&rid, 1, &seen);
    Ok(Ok(json!({
        "repo": ctx.slug,
        "symbol": rid,
        "also": roots[1..].iter().map(|s| s.id.clone()).collect::<Vec<_>>(),
        "depth": depth,
        "callers": callers,
        "callees": callees,
        "truncated": w.budget.get() <= 0,
    })))
}

/// Resolve import tokens to indexed files (same language family, ambiguity dropped).
pub fn file_graph(ctx: &Ctx) -> Result<Graph, String> {
    let imports = ctx.imports()?;
    let mut keys: HashMap<String, Vec<&str>> = HashMap::new();
    for rel in &ctx.files {
        keys.entry(file_key(rel)).or_default().push(rel.as_str());
    }
    let fam = |p: &str| lang_family(&suffix(p).to_lowercase());
    let mut graph = Graph::new();
    for (src, toks) in imports.iter() {
        let src_fam = fam(src);
        let src_dir = parent(src);
        for tok in toks {
            let mut cands: Vec<&str> = keys
                .get(tok)
                .map(|v| v.iter().copied().filter(|c| *c != src.as_str() && fam(c) == src_fam).collect())
                .unwrap_or_default();
            if cands.len() > 1 {
                let narrowed: Vec<&str> = cands
                    .iter()
                    .copied()
                    .filter(|c| parent(c) == src_dir || (!is_generic_stem(stem(c)) && toks.contains(&parent_name(c))))
                    .collect();
                cands = if narrowed.len() == 1 { narrowed } else { vec![] };
            }
            if let Some(c) = cands.first() {
                graph.entry(src.clone()).or_default().insert((*c).to_string());
            }
        }
    }
    Ok(graph)
}

/// Iterative Tarjan; returns components with more than one node.
pub fn strongly_connected(graph: &Graph) -> Vec<Vec<String>> {
    let mut nodes: BTreeSet<&str> = graph.keys().map(String::as_str).collect();
    for ds in graph.values() {
        nodes.extend(ds.iter().map(String::as_str));
    }
    let succs = |v: &str| -> Vec<&str> {
        graph.get(v).map(|s| s.iter().map(String::as_str).collect()).unwrap_or_default()
    };
    let mut index: HashMap<&str, usize> = HashMap::new();
    let mut low: HashMap<&str, usize> = HashMap::new();
    let mut on_stack: HashSet<&str> = HashSet::new();
    let mut stack: Vec<&str> = vec![];
    let mut comps: Vec<Vec<String>> = vec![];
    let mut counter = 0usize;
    for start in nodes {
        if index.contains_key(start) {
            continue;
        }
        let mut work: Vec<(&str, Vec<&str>, usize)> = vec![(start, succs(start), 0)];
        index.insert(start, counter);
        low.insert(start, counter);
        counter += 1;
        stack.push(start);
        on_stack.insert(start);
        while let Some(top) = work.last_mut() {
            let v = top.0;
            let next = if top.2 < top.1.len() {
                top.2 += 1;
                Some(top.1[top.2 - 1])
            } else {
                None
            };
            match next {
                Some(w) => {
                    if !index.contains_key(w) {
                        index.insert(w, counter);
                        low.insert(w, counter);
                        counter += 1;
                        stack.push(w);
                        on_stack.insert(w);
                        work.push((w, succs(w), 0));
                    } else if on_stack.contains(w) {
                        let nl = low[v].min(index[w]);
                        low.insert(v, nl);
                    }
                }
                None => {
                    work.pop();
                    if let Some(parent) = work.last() {
                        let p = parent.0;
                        let nl = low[p].min(low[v]);
                        low.insert(p, nl);
                    }
                    if low[v] == index[v] {
                        let mut comp = vec![];
                        loop {
                            let w = stack.pop().unwrap();
                            on_stack.remove(w);
                            comp.push(w.to_string());
                            if w == v {
                                break;
                            }
                        }
                        if comp.len() > 1 {
                            comp.sort();
                            comps.push(comp);
                        }
                    }
                }
            }
        }
    }
    comps
}

/// Shortest cycle through the component's first node (BFS inside the component).
pub fn cycle_path(graph: &Graph, comp: &[String]) -> Vec<String> {
    let members: HashSet<&str> = comp.iter().map(String::as_str).collect();
    let start = comp[0].as_str();
    let mut prev: HashMap<&str, &str> = HashMap::new();
    let mut queue: VecDeque<&str> = VecDeque::from([start]);
    let mut seen: HashSet<&str> = HashSet::from([start]);
    while let Some(v) = queue.pop_front() {
        let Some(ws) = graph.get(v) else { continue };
        for w in ws.iter().map(String::as_str) {
            if !members.contains(w) {
                continue;
            }
            if w == start {
                let mut path = vec![v];
                while *path.last().unwrap() != start {
                    path.push(prev[path.last().unwrap()]);
                }
                path.reverse();
                path.push(start);
                return path.into_iter().map(String::from).collect();
            }
            if seen.insert(w) {
                prev.insert(w, v);
                queue.push_back(w);
            }
        }
    }
    let mut out: Vec<String> = comp.to_vec();
    out.push(start.to_string());
    out
}
