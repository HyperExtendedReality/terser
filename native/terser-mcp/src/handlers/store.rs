//! Index-store handlers (unit: store). Native where output can match the Python
//! `dispatch_action` payload exactly; otherwise `Err("FALLBACK: <why>")` so the
//! core defers to the Python engine. The implementation lives in `src/store/`.
#[path = "../store/mod.rs"]
pub mod store_impl;

use crate::registry::{Args, Registry};
use regex::Regex;
use serde_json::{json, Map, Value};
use std::collections::{BTreeSet, HashMap, HashSet};
use std::path::{Path, PathBuf};
use store_impl::db;
use store_impl::extract::Sym;
use store_impl::paths::{self, truthy};
use store_impl::query;
use store_impl::source::{assemble_sources, fallback, read_symbol_code, ReadOpts};

pub fn register(r: &mut Registry) {
    r.add("index_folder", index_folder);
    r.add("list_repos", list_repos);
    r.add("get_file_tree", get_file_tree);
    r.add("get_repo_outline", get_repo_outline);
    r.add("get_file_outline", get_file_outline);
    r.add("search_symbols", search_symbols);
    r.add("get_symbol_source", get_symbol_source);
    r.add("get_symbols", get_symbols);
    r.add("search_text", search_text);
    r.add("assemble_task_context", assemble_task_context);
    r.add("get_blast_radius", get_blast_radius);
    r.add("invalidate_cache", invalidate_cache);
}

// ---------------------------------------------------------------- arg helpers

/// Python `str(args.get(key) or "")`.
fn py_str(args: &Args, key: &str) -> Result<String, String> {
    match args.get(key) {
        None | Some(Value::Null) => Ok(String::new()),
        Some(Value::String(s)) => Ok(s.clone()),
        Some(Value::Bool(false)) => Ok(String::new()),
        Some(Value::Bool(true)) => Ok("True".into()),
        Some(Value::Number(n)) => {
            if n.as_f64() == Some(0.0) {
                Ok(String::new())
            } else {
                Ok(n.to_string())
            }
        }
        Some(Value::Array(a)) if a.is_empty() => Ok(String::new()),
        Some(Value::Object(o)) if o.is_empty() => Ok(String::new()),
        Some(_) => fallback(&format!("non-scalar `{key}`")),
    }
}

/// Python `int(args.get(key) or default)`.
fn py_int_or(args: &Args, key: &str, default: i64) -> Result<i64, String> {
    match args.get(key) {
        None | Some(Value::Null) | Some(Value::Bool(false)) => Ok(default),
        Some(Value::Bool(true)) => Ok(1),
        Some(Value::Number(n)) => {
            if n.as_f64() == Some(0.0) {
                return Ok(default);
            }
            n.as_i64().or_else(|| n.as_f64().map(|f| f as i64)).map_or_else(|| fallback("integer range"), Ok)
        }
        Some(Value::String(s)) => {
            if s.is_empty() {
                return Ok(default);
            }
            match s.trim().parse::<i64>() {
                Ok(0) => Ok(default),
                Ok(v) => Ok(v),
                Err(_) => fallback(&format!("`{key}` is not an integer")),
            }
        }
        Some(_) => fallback(&format!("non-scalar `{key}`")),
    }
}

fn err(msg: impl Into<String>) -> Result<Value, String> {
    Ok(json!({ "error": msg.into() }))
}

fn legacy_json_present() -> bool {
    let idir = paths::index_dir();
    paths::glob_suffix(&idir, ".json").iter().any(|p| !paths::fname(p).ends_with(".meta.json"))
}

enum Prep {
    Ready(String, Map<String, Value>, rusqlite::Connection),
    Done(Value),
}

fn not_indexed(repo: &str) -> Result<Prep, String> {
    if legacy_json_present() {
        return fallback("legacy JSON index present");
    }
    Ok(Prep::Done(json!({"error": format!("Repository `{repo}` not indexed. Call `index_folder` first.")})))
}

/// Resolve `repo` and open its DB, or produce the Python error payload.
fn prep(args: &Args) -> Result<Prep, String> {
    let repo = py_str(args, "repo")?.trim().to_string();
    match paths::resolve_repo_slug(&repo) {
        Err(msg) => Ok(Prep::Done(json!({"error": msg}))),
        Ok(None) => not_indexed(&repo),
        Ok(Some((slug, meta))) => match db::open_existing(&slug, 3000) {
            Ok(Some(conn)) => Ok(Prep::Ready(slug, meta, conn)),
            Ok(None) => not_indexed(&repo),
            Err(e) => fallback(&e),
        },
    }
}

macro_rules! ready {
    ($args:expr) => {
        match prep($args)? {
            Prep::Ready(s, m, c) => (s, m, c),
            Prep::Done(v) => return Ok(v),
        }
    };
}

fn sym_list(v: Vec<Sym>) -> Value {
    Value::Array(v.iter().map(|s| s.to_json()).collect())
}

// ------------------------------------------------------------------- handlers

pub fn index_folder(args: &Args) -> Result<Value, String> {
    let p = py_str(args, "path")?;
    let p = if p.is_empty() { std::env::current_dir().unwrap_or_default().to_string_lossy().to_string() } else { p };
    store_impl::index::index_folder(&p)
}

pub fn list_repos(_args: &Args) -> Result<Value, String> {
    let idir = paths::index_dir();
    let mut repos: Vec<Value> = vec![];
    let mut seen: HashSet<String> = HashSet::new();
    if idir.is_dir() {
        let get = |d: &Map<String, Value>, k: &str, dflt: Value| d.get(k).cloned().unwrap_or(dflt);
        for p in paths::glob_suffix(&idir, ".meta.json") {
            let Some(d) = paths::read_meta(&p) else { continue };
            let slug = match d.get("repo") {
                Some(v) if truthy(Some(v)) => v.as_str().map(|s| s.to_string()).unwrap_or_else(|| v.to_string()),
                _ => paths::fname(&p).trim_end_matches(".meta.json").to_string(),
            };
            seen.insert(slug.clone());
            repos.push(json!({
                "repo": slug, "source_root": get(&d, "source_root", json!("")),
                "files": get(&d, "file_count", json!(0)), "symbols": get(&d, "symbol_count", json!(0)),
            }));
        }
        for p in paths::glob_suffix(&idir, ".json") {
            let name = paths::fname(&p);
            let stem = name.trim_end_matches(".json").to_string();
            if name.ends_with(".meta.json") || seen.contains(&stem) {
                continue;
            }
            let Some(d) = paths::read_meta(&p) else { continue };
            repos.push(json!({
                "repo": get(&d, "repo", json!(stem)), "source_root": get(&d, "source_root", json!("")),
                "files": get(&d, "file_count", json!(0)), "symbols": get(&d, "symbol_count", json!(0)),
            }));
        }
    }
    Ok(json!({ "repos": repos }))
}

pub fn get_file_tree(args: &Args) -> Result<Value, String> {
    let (slug, _meta, conn) = ready!(args);
    let files = db::query_files(&conn).or_else(|e| fallback(&e))?;
    Ok(json!({"repo": slug, "files": files}))
}

pub fn get_repo_outline(args: &Args) -> Result<Value, String> {
    let (slug, meta, conn) = ready!(args);
    let outline = db::query_repo_outline(&conn).or_else(|e| fallback(&e))?;
    Ok(json!({
        "repo": slug,
        "files": meta.get("file_count").cloned().unwrap_or(json!(0)),
        "symbols": meta.get("symbol_count").cloned().unwrap_or(json!(0)),
        "outline": outline,
    }))
}

pub fn get_file_outline(args: &Args) -> Result<Value, String> {
    if truthy(args.get("overlay_session")) {
        return fallback("editor overlays live in the Python engine");
    }
    let (_slug, _meta, conn) = ready!(args);
    let fp = py_str(args, "file_path")?.replace('\\', "/");
    let syms = db::query_file_outline(&conn, &fp).or_else(|e| fallback(&e))?;
    Ok(json!({"file": fp, "symbols": sym_list(syms)}))
}

pub fn search_symbols(args: &Args) -> Result<Value, String> {
    if truthy(args.get("refresh")) {
        return fallback("refresh-on-read reindexes through the Python extractor");
    }
    let (slug, meta, conn) = ready!(args);
    let q_raw = py_str(args, "query")?.trim().to_string();
    let q = q_raw.to_lowercase();
    let terms: Vec<String> = q.split_whitespace().map(|s| s.to_string()).collect();
    let limit = py_int_or(args, "limit", 20)?;
    let scope = py_str(args, "path")?;
    let matches = db::query_search_symbols(&conn, &terms, limit, &scope).or_else(|e| fallback(&e))?;
    let shape = query::detect_query_shape(&q_raw);
    let lex_hits: Vec<String> = matches.iter().map(|m| m.id.clone()).collect();
    let mut id_hits: Vec<String> = vec![];
    if !shape.is_empty() {
        let low: HashSet<String> = shape.iter().map(|t| t.to_lowercase()).collect();
        for m in &matches {
            if low.contains(&m.name.to_lowercase()) || low.contains(&m.qualified_name.to_lowercase()) {
                id_hits.push(m.id.clone());
            }
        }
    }
    let identity_hit = !id_hits.is_empty();
    let fused = query::wrr_fuse_channels(&[("identity", id_hits), ("lexical", lex_hits)]);
    let mut ordered: Vec<&Sym> = matches.iter().collect();
    ordered.sort_by(|a, b| {
        let fa = -fused.get(&a.id).copied().unwrap_or(0.0);
        let fb = -fused.get(&b.id).copied().unwrap_or(0.0);
        fa.partial_cmp(&fb).unwrap_or(std::cmp::Ordering::Equal)
    });
    let mut top: Vec<f64> = ordered.iter().map(|m| fused.get(&m.id).copied().unwrap_or(0.0)).collect();
    top.sort_by(|a, b| b.partial_cmp(a).unwrap_or(std::cmp::Ordering::Equal));
    let conf = query::calibrated_confidence(&top, identity_hit, false);
    let truncated = truthy(meta.get("truncated"));
    let withheld = match meta.get("size_withheld") {
        Some(v) if truthy(Some(v)) => v.as_i64().or_else(|| v.as_f64().map(|f| f as i64)).unwrap_or(0),
        _ => 0,
    };
    let mut verdict = query::compute_verdict(!ordered.is_empty(), conf, truncated, withheld, false);
    verdict["freshness"] = json!("cached");
    Ok(json!({
        "repo": slug,
        "matches": ordered.iter().map(|s| s.to_json()).collect::<Vec<_>>(),
        "_meta": verdict,
    }))
}

fn positive_int(v: &Value) -> Option<i64> {
    match v {
        Value::Number(n) if n.is_i64() || n.is_u64() => n.as_i64().filter(|x| *x >= 1),
        _ => None,
    }
}

pub fn get_symbol_source(args: &Args) -> Result<Value, String> {
    let mut start = None;
    let mut end = None;
    for key in ["start_line", "end_line"] {
        if let Some(v) = args.get(key).filter(|v| !v.is_null()) {
            match positive_int(v) {
                Some(n) => {
                    if key == "start_line" {
                        start = Some(n)
                    } else {
                        end = Some(n)
                    }
                }
                None => return err("start_line and end_line must be positive integers."),
            }
        }
    }
    if let (Some(s), Some(e)) = (start, end) {
        if e < s {
            return err("end_line must be at least start_line.");
        }
    } else if let (None, Some(e)) = (start, end) {
        if e < 1 {
            return err("end_line must be at least start_line.");
        }
    }
    let (slug, meta, conn) = ready!(args);
    let sid = py_str(args, "symbol_id")?;
    let session = py_str(args, "session_id")?;
    let max_lines = match args.get("max_lines") {
        Some(v) if truthy(Some(v)) => Some(py_int_or(args, "max_lines", 0)?),
        _ => None,
    };
    let max_lines = match max_lines {
        Some(n) if n < 0 => return fallback("negative max_lines"),
        Some(n) => Some(n as usize),
        None => None,
    };
    let sym = db::query_symbol_by_id(&conn, &sid).or_else(|e| fallback(&e))?;
    let Some(sym) = sym else { return err(format!("Symbol `{sid}` not found in `{slug}`.")) };
    let if_rev = args.get("if_revision").filter(|v| !v.is_null());
    let opts = ReadOpts {
        start_line: start,
        end_line: end,
        if_revision: if_rev,
        session_id: &session,
        max_lines,
        raw_mode: truthy(args.get("raw")),
    };
    drop(conn);
    read_symbol_code(&meta, &sym, &opts, &mut HashMap::new())
}

pub fn get_symbols(args: &Args) -> Result<Value, String> {
    let (_slug, meta, conn) = ready!(args);
    let ids: Vec<String> = match args.get("symbol_ids") {
        None | Some(Value::Null) => vec![],
        Some(Value::Array(a)) => {
            let mut v = vec![];
            for x in a {
                if truthy(Some(x)) {
                    match x {
                        Value::String(s) => v.push(s.clone()),
                        _ => return fallback("non-string symbol id"),
                    }
                }
            }
            v
        }
        Some(_) => return fallback("symbol_ids is not a list"),
    };
    let syms = db::query_symbols_by_ids(&conn, &ids).or_else(|e| fallback(&e))?;
    drop(conn);
    let mut snaps = HashMap::new();
    let mut out = vec![];
    for s in &syms {
        out.push(read_symbol_code(&meta, s, &ReadOpts::default(), &mut snaps)?);
    }
    Ok(json!({ "symbols": out }))
}

pub fn assemble_task_context(args: &Args) -> Result<Value, String> {
    let (_slug, meta, conn) = ready!(args);
    let terms = query::task_search_terms(&py_str(args, "task")?);
    let budget = py_int_or(args, "token_budget", 4000)?;
    let matches = db::query_search_symbols(&conn, &terms, 12, "").or_else(|e| fallback(&e))?;
    drop(conn);
    assemble_sources(&meta, &matches, budget, &py_str(args, "session_id")?, truthy(args.get("raw")))
}

// ---------------------------------------------------------------- search_text

fn lexical_normalize(p: &Path) -> PathBuf {
    let mut out = PathBuf::new();
    for c in p.components() {
        match c {
            std::path::Component::ParentDir => {
                out.pop();
            }
            std::path::Component::CurDir => {}
            other => out.push(other.as_os_str()),
        }
    }
    out
}

/// `(root/scope).resolve().relative_to(root.resolve()).as_posix()`; `None` when outside.
fn scope_rel(root: &Path, scope: &str) -> Option<String> {
    let sp = Path::new(scope);
    let joined = if sp.is_absolute() { sp.to_path_buf() } else { root.join(sp) };
    let cand = if joined.exists() { paths::realpath(&joined) } else { lexical_normalize(&joined) };
    let root_real = paths::realpath(root);
    let (c, r) = (cand.to_string_lossy().replace('\\', "/"), root_real.to_string_lossy().replace('\\', "/"));
    let (cc, rr) = if cfg!(windows) { (c.to_lowercase(), r.to_lowercase()) } else { (c.clone(), r.clone()) };
    if cc == rr {
        return Some(".".into());
    }
    let prefix = format!("{}/", rr.trim_end_matches('/'));
    if cc.starts_with(&prefix) {
        return Some(c[prefix.len()..].to_string());
    }
    None
}

fn universal_lines(text: &str) -> Vec<&str> {
    let mut out = vec![];
    let b = text.as_bytes();
    let mut start = 0;
    let mut i = 0;
    while i < b.len() {
        if b[i] == b'\n' || b[i] == b'\r' {
            out.push(&text[start..i]);
            if b[i] == b'\r' && i + 1 < b.len() && b[i + 1] == b'\n' {
                i += 1;
            }
            start = i + 1;
        }
        i += 1;
    }
    if start < text.len() {
        out.push(&text[start..]);
    }
    out
}

pub fn search_text(args: &Args) -> Result<Value, String> {
    if args.get("regex") == Some(&Value::Bool(true))
        || truthy(args.get("glob"))
        || args.get("live") == Some(&Value::Bool(true))
    {
        return fallback("regex/glob/live search uses the Python grep engine");
    }
    if truthy(args.get("overlay_session")) {
        return fallback("editor overlays live in the Python engine");
    }
    let (slug, meta, conn) = ready!(args);
    let files = db::query_files(&conn).or_else(|e| fallback(&e))?;
    drop(conn);
    let q = py_str(args, "query")?;
    if q.is_empty() {
        return Ok(json!({"matches": []}));
    }
    let limit = py_int_or(args, "limit", 40)?.clamp(1, 100) as usize;
    let root = PathBuf::from(meta.get("source_root").and_then(|v| v.as_str()).unwrap_or(""));
    let mut scope = py_str(args, "path")?;
    if !scope.is_empty() {
        match scope_rel(&root, &scope) {
            Some(s) => scope = s,
            None => return err("Search path must stay within the indexed repo."),
        }
    }
    if store_impl::files::contextignore_present(&root) {
        return fallback(".contextignore filtering");
    }
    let files: Vec<String> = if !scope.is_empty() && scope != "." {
        files.into_iter().filter(|r| *r == scope || r.starts_with(&format!("{scope}/"))).collect()
    } else {
        files
    };
    let exact = args.get("case_sensitive") == Some(&Value::Bool(true));
    let needle = if exact { q.clone() } else { q.to_lowercase() };
    let mut hits: Vec<Value> = vec![];
    for rel in &files {
        let Ok(raw) = std::fs::read(root.join(rel)) else { continue };
        let text = String::from_utf8_lossy(&raw).to_string();
        for (i, line) in universal_lines(&text).into_iter().enumerate() {
            let hay: std::borrow::Cow<str> = if exact { line.into() } else { line.to_lowercase().into() };
            let Some(off) = hay.find(&needle) else { continue };
            if hits.len() == limit {
                return Ok(json!({"repo": slug, "matches": hits, "truncated": true}));
            }
            let found = hay[..off].chars().count();
            let start = if found >= 160 { found - 48 } else { 0 };
            let chars: Vec<char> = line.chars().collect();
            let s: String = chars.iter().skip(start).take(160).collect();
            hits.push(json!({"file": rel, "line": i + 1, "text": s}));
        }
    }
    Ok(json!({"repo": slug, "matches": hits}))
}

// --------------------------------------------------------------- blast radius

pub fn get_blast_radius(args: &Args) -> Result<Value, String> {
    let (slug, meta, conn) = ready!(args);
    let mut sym_name = py_str(args, "symbol")?.trim().to_string();
    if sym_name.is_empty() {
        sym_name = py_str(args, "query")?.trim().to_string();
    }
    if sym_name.is_empty() {
        return err("Provide `symbol` name.");
    }
    let files = db::query_files(&conn).or_else(|e| fallback(&e))?;
    let defs = db::query_def_files(&conn, &sym_name).or_else(|e| fallback(&e))?;
    let esc = regex::escape(&sym_name);
    let pat = Regex::new(&format!(r"\b{esc}\b")).map_err(|e| format!("FALLBACK: {e}"))?;
    let call_pat = Regex::new(&format!(r"(?:\.|::|\b){esc}\s*\(")).map_err(|e| format!("FALLBACK: {e}"))?;
    let root = PathBuf::from(meta.get("source_root").and_then(|v| v.as_str()).unwrap_or(""));
    let mut imp_tokens: BTreeSet<String> = BTreeSet::new();
    imp_tokens.insert(sym_name.clone());
    for df in &defs {
        let leaf = df.rsplit('/').next().unwrap_or(df);
        let stem = match leaf.rfind('.') {
            Some(i) if i > 0 => &leaf[..i],
            _ => leaf,
        };
        if !matches!(stem, "__init__" | "index" | "mod" | "main") {
            imp_tokens.insert(stem.to_string());
        }
    }
    let importers = db::query_importers(&conn, &imp_tokens);
    let has_graph = !importers.is_empty();
    let mut impacted: Vec<(bool, bool, usize, Value)> = vec![];
    for rel in &files {
        let Ok(raw) = std::fs::read(root.join(rel)) else { continue };
        let text = String::from_utf8_lossy(&raw);
        if !text.contains(sym_name.as_str()) {
            continue;
        }
        let count = pat.find_iter(&text).count();
        if count == 0 {
            continue;
        }
        let is_def = defs.contains(rel);
        let is_imp = importers.contains(rel);
        if has_graph && !is_def && !is_imp && !call_pat.is_match(&text) {
            continue;
        }
        let mut e = json!({"file": rel, "references": count});
        if is_def {
            e["defines"] = json!(true);
        }
        if is_imp {
            e["importer"] = json!(true);
        }
        impacted.push((!is_def, !is_imp, count, e));
    }
    impacted.sort_by(|a, b| a.0.cmp(&b.0).then(a.1.cmp(&b.1)).then(b.2.cmp(&a.2)));
    let top: Vec<Value> = impacted.into_iter().take(30).map(|x| x.3).collect();
    Ok(json!({"repo": slug, "symbol": sym_name, "impacted_files": top}))
}

// ----------------------------------------------------------- invalidate_cache

fn cancel_dirty_queue(slug: &str) {
    let ok_name = !slug.is_empty()
        && slug.len() <= 160
        && slug != "."
        && slug != ".."
        && slug.chars().all(|c| c.is_alphanumeric() || c == '_' || c == '.' || c == '-');
    let p = paths::index_dir().join("dirty").join(format!("{slug}.db"));
    if !ok_name || !p.is_file() {
        return;
    }
    if let Ok(conn) = rusqlite::Connection::open(&p) {
        let _ = conn.busy_timeout(std::time::Duration::from_millis(1000));
        for t in ["worker", "dirty", "reconciliation"] {
            let _ = conn.execute(&format!("DELETE FROM {t}"), []);
        }
    }
}

pub fn invalidate_cache(args: &Args) -> Result<Value, String> {
    let repo = py_str(args, "repo")?.trim().to_string();
    if repo.is_empty() {
        return err("Provide explicit `repo` name to invalidate.");
    }
    match paths::resolve_repo_slug(&repo) {
        Err(msg) => err(msg),
        Ok(None) => not_indexed_value(&repo),
        Ok(Some((slug, _))) => {
            cancel_dirty_queue(&slug);
            let idir = paths::index_dir();
            for ext in [".meta.json", ".json", ".db", ".db-wal", ".db-shm"] {
                let _ = std::fs::remove_file(idir.join(format!("{slug}{ext}")));
            }
            Ok(json!({"invalidated": slug}))
        }
    }
}

fn not_indexed_value(repo: &str) -> Result<Value, String> {
    match not_indexed(repo)? {
        Prep::Done(v) => Ok(v),
        Prep::Ready(..) => unreachable!(),
    }
}

#[cfg(test)]
#[path = "../store/tests.rs"]
mod tests;
