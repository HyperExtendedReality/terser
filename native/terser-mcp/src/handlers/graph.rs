//! Graph actions (unit: graph). Ports `_graph_action` and friends from
//! `runtime/index_mcp.py`: references, importers, call hierarchy, edit/delete/
//! rename safety, dead code and dependency cycles, read straight from the
//! Python-written SQLite index.
//!
//! Native: find_references (text mode), find_importers, get_call_hierarchy,
//! check_edit_safe, check_delete_safe, check_rename_safe, find_dead_code,
//! get_dependency_cycles.
//! FALLBACK (Python answers): get_changed_symbols (needs the Python symbol
//! extractors), SCIP-backed find_references, legacy-JSON or missing-SQLite
//! indexes, unreadable `imports` tables, exotic argument types.
use crate::registry::{Args, Registry};
use serde_json::{json, Value};
use std::collections::{HashMap, HashSet};

#[path = "graph_algo.rs"]
mod algo;
#[path = "graph_db.rs"]
mod db;
#[path = "graph_util.rs"]
mod util;

#[cfg(test)]
#[path = "graph_tests.rs"]
mod tests;

use db::{Ctx, Env, Loaded};
use util::*;

const SAFE_CAUTION_FILES: usize = 5;
const DEAD_SKIP_NAMES: [&str; 7] =
    ["main", "setUp", "tearDown", "setUpClass", "tearDownClass", "setUpModule", "tearDownModule"];

pub fn register(r: &mut Registry) {
    r.add("find_references", |a| run("find_references", a));
    r.add("find_importers", |a| run("find_importers", a));
    r.add("get_call_hierarchy", |a| run("get_call_hierarchy", a));
    r.add("check_edit_safe", |a| run("check_edit_safe", a));
    r.add("check_delete_safe", |a| run("check_delete_safe", a));
    r.add("check_rename_safe", |a| run("check_rename_safe", a));
    r.add("get_changed_symbols", |a| run("get_changed_symbols", a));
    r.add("find_dead_code", |a| run("find_dead_code", a));
    r.add("get_dependency_cycles", |a| run("get_dependency_cycles", a));
}

fn run(action: &str, args: &Args) -> Result<Value, String> {
    run_with(&Env::from_process(), action, args)
}

fn err(msg: impl Into<String>) -> Value {
    json!({ "error": msg.into() })
}

pub(crate) fn run_with(env: &Env, action: &str, args: &Args) -> Result<Value, String> {
    if action == "get_changed_symbols" {
        // Python re-extracts symbols from the working copy with its own parsers; not reproducible here.
        return fallback("get_changed_symbols needs the Python symbol extractors");
    }
    let ctx = match db::load(env, args)? {
        Loaded::Ctx(c) => c,
        Loaded::Error(m) => return Ok(err(m)),
    };
    match action {
        "find_references" => find_references(&ctx, args),
        "find_importers" => find_importers(&ctx, args),
        "get_call_hierarchy" => get_call_hierarchy(&ctx, args),
        "check_edit_safe" | "check_delete_safe" | "check_rename_safe" => check_safe(env, &ctx, action, args),
        "find_dead_code" => find_dead_code(&ctx, args),
        "get_dependency_cycles" => get_dependency_cycles(&ctx),
        _ => fallback("unknown graph action"),
    }
}

struct RefHit {
    file: String,
    lines: Vec<usize>,
}

/// Every line where `name` appears as a whole word, minus its own definition lines.
fn references(ctx: &Ctx, name: &str) -> Vec<RefHit> {
    let mut def_lines: HashMap<&str, HashSet<i64>> = HashMap::new();
    for s in ctx.defs_named(name) {
        def_lines.entry(s.file.as_str()).or_default().insert(s.start());
    }
    let mut out = Vec::new();
    for rel in ctx.candidates(name) {
        let Some(text) = ctx.text(&rel) else { continue };
        if text.is_empty() || !text.contains(name) {
            continue;
        }
        let defs = def_lines.get(rel.as_str());
        let lines: Vec<usize> = py_splitlines(&text)
            .iter()
            .enumerate()
            .filter(|(i, ln)| !defs.is_some_and(|d| d.contains(&(*i as i64 + 1))) && word_match(ln, name))
            .map(|(i, _)| i + 1)
            .collect();
        if !lines.is_empty() {
            out.push(RefHit { file: rel, lines });
        }
    }
    out.sort_by(|a, b| (std::cmp::Reverse(a.lines.len()), &a.file).cmp(&(std::cmp::Reverse(b.lines.len()), &b.file)));
    out
}

fn find_references(ctx: &Ctx, args: &Args) -> Result<Value, String> {
    let r = arg_str(args, &["symbol", "symbol_id", "name", "query"])?;
    let r = r.trim();
    if !r.is_empty() && args.get("precise") != Some(&Value::Bool(false)) {
        // index_analysis.scip_reference_result: any SCIP rows -> Python's resolver owns the answer.
        if ctx.scip_has("symbol", r) {
            return fallback("SCIP symbol match");
        }
        if r.split_whitespace().count() >= 5 {
            return Ok(err(format!("SCIP symbol not found: {r}")));
        }
        if ctx.scip_has("name", &simple_name(r)) {
            return fallback("SCIP name match");
        }
    }
    let name = simple_name(r);
    if name.is_empty() {
        return Ok(err("Provide `symbol` name."));
    }
    let defs: Vec<&str> = ctx.defs_named(&name).iter().map(|s| s.id.as_str()).collect();
    let refs: Vec<Value> =
        references(ctx, &name).into_iter().map(|h| json!({"file": h.file, "lines": h.lines})).collect();
    Ok(json!({"repo": ctx.slug, "symbol": name, "definitions": defs, "references": refs, "source": "text"}))
}

fn module_parts(module: &str) -> Vec<String> {
    let mut raw = module.trim().replace('\\', "/");
    let suf = suffix(&raw).to_lowercase();
    if CODE_EXTS.contains(&suf.as_str()) {
        raw.truncate(raw.len() - suf.len());
    }
    let mut parts: Vec<String> =
        raw.split(['/', '.', ':']).filter(|p| !p.is_empty() && *p != "@").map(String::from).collect();
    if parts.len() > 1 && is_generic_stem(parts.last().unwrap()) {
        parts.pop();
    }
    parts
}

fn find_importers(ctx: &Ctx, args: &Args) -> Result<Value, String> {
    let module = arg_str(args, &["module", "file_path", "symbol"])?;
    let module = module.trim().to_string();
    let parts = module_parts(&module);
    if parts.is_empty() {
        return Ok(err("Provide `module` (dotted name or repo-relative path)."));
    }
    let last = parts.last().unwrap().as_str();
    let tail = parts.join("/");
    let mut targets: Vec<&str> = Vec::new();
    for rel in &ctx.files {
        let suf = suffix(rel);
        let mut stem_path = if suf.is_empty() { rel.as_str() } else { &rel[..rel.len() - suf.len()] };
        if let Some(pos) = stem_path.rfind('/') {
            if is_generic_stem(&stem_path[pos + 1..]) {
                stem_path = &stem_path[..pos];
            }
        }
        if stem_path == tail || stem_path.ends_with(&format!("/{tail}")) {
            targets.push(rel);
        }
    }
    let target_dirs: HashSet<String> = targets.iter().map(|t| parent(t)).collect();
    let imports = ctx.imports()?;
    let mut importers: Vec<(u8, &str, &str)> = Vec::new();
    for (rel, toks) in imports.iter() {
        if targets.contains(&rel.as_str()) || !toks.contains(last) {
            continue;
        }
        let (rank, m) = if parts.iter().all(|p| toks.contains(p)) {
            (0, "exact")
        } else if target_dirs.contains(&parent(rel)) {
            (1, "relative")
        } else {
            (2, "name")
        };
        importers.push((rank, rel, m));
    }
    importers.sort_by(|a, b| (a.0, a.1).cmp(&(b.0, b.1)));
    let importers: Vec<Value> = importers.iter().map(|(_, f, m)| json!({"file": f, "match": m})).collect();
    Ok(json!({"repo": ctx.slug, "module": module, "targets": targets, "importers": importers}))
}

fn get_call_hierarchy(ctx: &Ctx, args: &Args) -> Result<Value, String> {
    let raw = arg_str(args, &["symbol", "symbol_id"])?;
    let raw = raw.trim();
    if raw.is_empty() {
        return Ok(err("Provide `symbol` (name or symbol id)."));
    }
    let depth = match arg_int(args, "depth", 2)? {
        PyInt::Val(d) => d.clamp(1, 4),
        PyInt::Invalid => return Ok(err("`depth` must be an integer.")),
    };
    Ok(algo::call_hierarchy(ctx, raw, depth)?.unwrap_or_else(err))
}

fn check_safe(env: &Env, ctx: &Ctx, action: &str, args: &Args) -> Result<Value, String> {
    let name = simple_name(&arg_str(args, &["symbol", "name"])?);
    if name.is_empty() {
        return Ok(err("Provide `symbol` name."));
    }
    let blast = db::blast_radius(env, ctx, &name)?;
    let impacted: HashMap<&str, bool> = blast.iter().map(|i| (i.file.as_str(), i.importer)).collect();
    let refs = references(ctx, &name);
    let defs = ctx.defs_named(&name);
    let def_files: HashSet<&str> = defs.iter().map(|s| s.file.as_str()).collect();
    let ref_files: HashMap<&str, usize> = refs.iter().map(|r| (r.file.as_str(), r.lines.len())).collect();
    let mut all: Vec<&str> = impacted.keys().chain(ref_files.keys()).chain(def_files.iter()).copied().collect();
    all.sort_unstable();
    all.dedup();
    struct Aff<'a> {
        file: &'a str,
        refs: usize,
        defines: bool,
        importer: bool,
    }
    let mut affected: Vec<Aff> = all
        .into_iter()
        .map(|f| Aff {
            file: f,
            refs: ref_files.get(f).copied().unwrap_or(0),
            defines: def_files.contains(f),
            importer: impacted.get(f).copied().unwrap_or(false),
        })
        .collect();
    affected.sort_by(|a, b| (!a.defines, std::cmp::Reverse(a.refs), a.file).cmp(&(!b.defines, std::cmp::Reverse(b.refs), b.file)));
    let external = affected.iter().filter(|a| !a.defines && a.refs > 0).count();
    let total_refs: usize = ref_files.values().sum();
    let def_ids: Vec<&str> = defs.iter().map(|s| s.id.as_str()).collect();
    let mut result = json!({"repo": ctx.slug, "symbol": name, "definitions": def_ids});
    let (verdict, reason): (&str, String) = if defs.is_empty() {
        ("UNKNOWN", format!("`{name}` is not an indexed symbol; {total_refs} textual refs."))
    } else if action == "check_edit_safe" {
        if external == 0 {
            ("SAFE", "No references outside the defining file(s).".into())
        } else if external <= SAFE_CAUTION_FILES {
            ("CAUTION", format!("Signature changes must update {external} other file(s)."))
        } else {
            ("RISKY", format!("{external} other files reference it; keep the signature stable."))
        }
    } else if action == "check_delete_safe" {
        if total_refs == 0 {
            ("SAFE", "No references anywhere besides the definition.".into())
        } else {
            ("UNSAFE", format!("{total_refs} reference(s) in {} file(s) would break.", ref_files.len()))
        }
    } else {
        let new_name = simple_name(&arg_str(args, &["new_name"])?);
        result["new_name"] = json!(new_name);
        let clash: Vec<&str> =
            if new_name.is_empty() { vec![] } else { ctx.defs_named(&new_name).iter().map(|s| s.id.as_str()).collect() };
        if !clash.is_empty() {
            let shown: Vec<&str> = clash.iter().take(5).copied().collect();
            ("CONFLICT", format!("`{new_name}` is already defined: {}.", shown.join(", ")))
        } else if external == 0 {
            ("SAFE", "Only the defining file(s) need the rename.".into())
        } else {
            ("REVIEW", format!("Rename touches {} file(s), {total_refs} reference(s).", external + def_files.len()))
        }
    };
    result["verdict"] = json!(verdict);
    result["reason"] = json!(reason);
    result["affected_files"] = Value::Array(
        affected
            .iter()
            .take(40)
            .map(|a| json!({"file": a.file, "refs": a.refs, "defines": a.defines, "importer": a.importer}))
            .collect(),
    );
    let terminal = matches!(verdict, "SAFE" | "UNSAFE" | "CONFLICT");
    result["stop_rule"] = json!({
        "terminal": terminal,
        "reason": if terminal {
            format!("Verdict {verdict} is definitive for the indexed corpus; no extra verification query needed.")
        } else {
            format!("Verdict {verdict} requires inspecting affected files or refreshing the index.")
        },
    });
    Ok(result)
}

/// A decorator/attribute (`@x`, `#[test]`) sits above the symbol: likely registered dynamically.
fn is_marked(ctx: &Ctx, s: &db::Sym) -> bool {
    let Some(text) = ctx.text(&s.file) else { return false };
    let lines = py_splitlines(&text);
    let mut i = s.start_line.filter(|v| *v != 0).unwrap_or(1) - 2;
    while i >= 0 && (i as usize) < lines.len() && lines[i as usize].trim().is_empty() {
        i -= 1;
    }
    if !(i >= 0 && (i as usize) < lines.len()) {
        return false;
    }
    let prev = lines[i as usize].trim();
    prev.starts_with('@') || prev.starts_with("#[")
}

fn find_dead_code(ctx: &Ctx, args: &Args) -> Result<Value, String> {
    let include_tests = args.get("include_tests") == Some(&Value::Bool(true));
    let limit = match arg_int(args, "limit", 50)? {
        PyInt::Val(l) => l.clamp(1, 200) as usize,
        PyInt::Invalid => return fallback("limit is not an int"),
    };
    let names: Vec<String> = ctx.symbols.iter().map(|s| s.simple()).collect();
    let mut def_counts: HashMap<&str, usize> = HashMap::new();
    for n in &names {
        *def_counts.entry(n.as_str()).or_default() += 1;
    }
    let mut counts: HashMap<&str, usize> = def_counts.keys().map(|k| (*k, 0)).collect();
    for rel in &ctx.files {
        let Some(text) = ctx.text(rel) else { continue };
        for m in ident_re().find_iter(&text) {
            if let Some(c) = counts.get_mut(m.as_str()) {
                *c += 1;
            }
        }
    }
    let mut dead: Vec<(&str, &db::Sym)> = Vec::new();
    for (s, name) in ctx.symbols.iter().zip(&names) {
        let kind = s.kind.as_deref();
        if name.chars().count() < 2
            || (name.starts_with("__") && name.ends_with("__"))
            || DEAD_SKIP_NAMES.contains(&name.as_str())
            || name.to_lowercase().starts_with("test")
            || matches!(kind, Some("impl") | Some("module"))
            || (!include_tests && is_test_path(&s.file))
        {
            continue;
        }
        if counts[name.as_str()] <= def_counts[name.as_str()] && !is_marked(ctx, s) {
            dead.push((s.id.as_str(), s));
        }
    }
    dead.sort_by(|a, b| a.0.cmp(b.0));
    let total = dead.len();
    let cands: Vec<Value> = dead
        .iter()
        .take(limit)
        .map(|(id, s)| json!({"id": id, "kind": s.kind, "start_line": s.start_line, "end_line": s.end_line}))
        .collect();
    Ok(json!({"repo": ctx.slug, "candidates": cands, "total": total}))
}

fn get_dependency_cycles(ctx: &Ctx) -> Result<Value, String> {
    let graph = algo::file_graph(ctx)?;
    let mut comps = algo::strongly_connected(&graph);
    comps.sort_by(|a, b| (std::cmp::Reverse(a.len()), &a[0]).cmp(&(std::cmp::Reverse(b.len()), &b[0])));
    let cycles: Vec<Value> = comps
        .iter()
        .take(20)
        .map(|c| json!({"files": c.len(), "cycle": algo::cycle_path(&graph, c), "members": &c[..c.len().min(30)]}))
        .collect();
    let edges: usize = graph.values().map(|v| v.len()).sum();
    Ok(json!({"repo": ctx.slug, "edges": edges, "cycles": cycles}))
}
