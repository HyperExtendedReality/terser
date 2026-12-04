//! Port of `_read_symbol_code`, `_assemble_sources` and `classify_offloadable`.
use super::db::{self, current_stat};
use super::extract::{extract_source, needs_tree_sitter, py_splitlines, Sym};
use super::files::{read_indexable, tree_sitter_available, ReadErr};
use super::paths::sha256_hex;
use serde_json::{json, Map, Value};
use std::collections::HashMap;
use std::path::PathBuf;

pub fn fallback<T>(why: &str) -> Result<T, String> {
    Err(format!("FALLBACK: {why}"))
}

#[derive(Default)]
pub struct ReadOpts<'a> {
    pub start_line: Option<i64>,
    pub end_line: Option<i64>,
    pub if_revision: Option<&'a Value>,
    pub session_id: &'a str,
    pub max_lines: Option<usize>,
    pub raw_mode: bool,
}

fn display_path(root: &str, rel: &str) -> String {
    if cfg!(windows) {
        format!("{}\\{}", root.trim_end_matches(['\\', '/']), rel.replace('/', "\\"))
    } else {
        format!("{}/{}", root.trim_end_matches('/'), rel)
    }
}

fn err(msg: String) -> Result<Value, String> {
    Ok(json!({ "error": msg }))
}

/// `Ok(payload)` mirrors the Python dict (including `{"error": ...}` payloads);
/// `Err("FALLBACK: ...")` means the Python engine must answer.
pub fn read_symbol_code(
    meta: &Map<String, Value>,
    sym: &Sym,
    opts: &ReadOpts,
    snapshots: &mut HashMap<PathBuf, Vec<u8>>,
) -> Result<Value, String> {
    let root = meta.get("source_root").and_then(|v| v.as_str()).unwrap_or("").to_string();
    let rel = sym.file.clone();
    if needs_tree_sitter(&rel) && tree_sitter_available() {
        return fallback("tree-sitter spans are produced by the Python engine");
    }
    if !opts.session_id.is_empty() && !opts.raw_mode && opts.start_line.is_none() && opts.end_line.is_none() {
        return fallback("per-session symbol dedup is Python state");
    }
    let fp = PathBuf::from(&root).join(&rel);
    let raw = match snapshots.get(&fp) {
        Some(r) => r.clone(),
        None => match read_indexable(&fp) {
            Ok(r) => {
                snapshots.insert(fp.clone(), r.clone());
                r
            }
            Err(ReadErr::Io) => return err(format!("Cannot read {}", display_path(&root, &rel))),
            Err(ReadErr::Invalid) => {
                return err(format!("Cannot verify indexed source for {rel}. Read the file directly."))
            }
        },
    };
    let text = String::from_utf8_lossy(&raw).to_string();
    let lines = py_splitlines(&text);
    let (symbols, imports) = extract_source(&rel, &text);
    let slug = meta.get("repo").and_then(|v| v.as_str()).unwrap_or("").to_string();
    let digest = sha256_hex(&raw);
    let is_py = rel.to_lowercase().ends_with(".py");
    let mut matches: Vec<&Sym> = symbols
        .iter()
        .filter(|c| {
            if is_py {
                c.id == sym.id
            } else {
                c.qualified_name == sym.qualified_name && c.kind == sym.kind && c.signature == sym.signature
            }
        })
        .collect();
    if matches.len() > 1 {
        let fingerprint = if slug.is_empty() {
            None
        } else {
            db::open_existing(&slug, 3000).ok().flatten().and_then(|c| db::query_digest(&c, &rel))
        };
        matches = if fingerprint.as_deref() == Some(digest.as_str()) {
            matches.into_iter().filter(|m| **m == *sym).collect()
        } else {
            vec![]
        };
        if matches.len() != 1 {
            return err(format!("Ambiguous symbol in {rel}. Refresh the index or read the exact range."));
        }
    }
    if matches.len() != 1 {
        return err(format!("Symbol `{}` changed in {rel}. Refresh the index or read the file directly.", sym.id));
    }
    let current = matches[0].clone();
    if current != *sym && !slug.is_empty() {
        let cur_stat = current_stat(&fp).filter(|(_, size)| *size == raw.len() as i64);
        let body = cur_stat.map(|_| text.to_lowercase());
        db::update_index_db_file(&slug, &rel, &symbols, &imports, &digest, cur_stat, body.as_deref());
    }
    let nlines = lines.len() as i64;
    let s = current.start_line.max(opts.start_line.unwrap_or(1));
    let e = current.end_line.min(opts.end_line.unwrap_or(nlines)).min(nlines);
    if e < s {
        return err(format!(
            "Requested range does not overlap `{}` (lines {}-{}).",
            current.id, current.start_line, current.end_line
        ));
    }
    let mut payload = json!({"id": current.id, "file": rel, "start_line": s, "end_line": e, "_revision": digest});
    if opts.if_revision.map(|v| v.as_str() == Some(digest.as_str())).unwrap_or(false) {
        payload["unchanged"] = json!(true);
        return Ok(payload);
    }
    let count = (e - s + 1) as usize;
    if !opts.raw_mode {
        if let Some(m) = opts.max_lines.filter(|m| *m > 0) {
            if count > m {
                let body_only = lines[(s - 1) as usize..e as usize].join("\n");
                payload["pruned"] = json!(true);
                payload["source"] = json!(super::prune::entropy_prune(&body_only, m));
                return Ok(payload);
            }
        }
    }
    let src: Vec<String> = (s..=e).map(|ln| format!("{ln}: {}", lines[(ln - 1) as usize])).collect();
    payload["source"] = json!(src.join("\n"));
    Ok(payload)
}

/// `task_router.classify_offloadable` over assembled evidence.
pub fn classify_offloadable(symbols: &[Value]) -> Value {
    if symbols.is_empty() {
        return json!({"status": "not_evaluated", "reason": "no_symbol_units"});
    }
    let mut containers: Vec<String> = symbols
        .iter()
        .filter_map(|s| s.get("file").and_then(|f| f.as_str()).filter(|f| !f.is_empty()).map(|f| f.to_string()))
        .collect();
    containers.sort();
    containers.dedup();
    if containers.len() > 2 {
        return json!({"status": "not_offloadable", "reason": format!("too_many_containers:{}", containers.len())});
    }
    json!({"status": "offloadable", "containers": containers, "units": symbols.len(), "reason": "localized_fresh_evidence"})
}

pub fn assemble_sources(
    meta: &Map<String, Value>,
    matches: &[Sym],
    budget: i64,
    session_id: &str,
    raw_mode: bool,
) -> Result<Value, String> {
    let mut snapshots: HashMap<PathBuf, Vec<u8>> = HashMap::new();
    let mut chunks: Vec<Value> = vec![];
    let mut deferred: Vec<Value> = vec![];
    let mut used: i64 = 0;
    let budget = budget.min(16_000).max(1);
    let per_sym = if raw_mode { None } else { Some(25.max(budget as usize / (matches.len() * 6).max(1))) };
    for sym in matches {
        let opts = ReadOpts { session_id, max_lines: per_sym, raw_mode, ..Default::default() };
        let code = read_symbol_code(meta, sym, &opts, &mut snapshots)?;
        let src_len = code.get("source").and_then(|s| s.as_str()).map(|s| s.chars().count()).unwrap_or(0);
        let tokens = ((src_len / 4) as i64).max(1);
        if used + tokens > budget {
            let mut d = Map::new();
            for k in ["id", "file", "start_line", "end_line"] {
                d.insert(k.to_string(), code.get(k).cloned().unwrap_or(Value::Null));
            }
            deferred.push(Value::Object(d));
            continue;
        }
        used += tokens;
        chunks.push(code);
    }
    let off = classify_offloadable(&chunks);
    Ok(json!({
        "repo": meta.get("repo").cloned().unwrap_or(Value::Null),
        "approx_tokens": used,
        "symbols": chunks,
        "deferred": deferred,
        "offloadable": off,
    }))
}
