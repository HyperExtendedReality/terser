//! Port of `index_folder` (full/incremental refresh) writing the shared SQLite schema.
use super::db::{self, ParsedFile};
use super::extract::{extract_source, needs_tree_sitter};
use super::files::{self, read_indexable_handle, tree_sitter_available};
use super::paths::{self, sha256_hex};
use serde_json::{json, Value};
use std::collections::HashSet;
use std::path::Path;

/// Stamped into `meta.extractor`. Python compares its own tag, so Python reparses
/// natively-written rows on its next full refresh (never mixing extractors).
pub const EXTRACTOR_TAG: &str = "rust-native-v1";

fn md_stat(md: &std::fs::Metadata) -> Option<(i64, i64)> {
    let m = md.modified().ok()?;
    let ns = match m.duration_since(std::time::UNIX_EPOCH) {
        Ok(d) => d.as_nanos() as i64,
        Err(e) => -(e.duration().as_nanos() as i64),
    };
    Some((ns, md.len() as i64))
}

fn parse_one(root: &Path, rel: &str) -> Option<ParsedFile> {
    let f = std::fs::File::open(root.join(rel)).ok()?;
    let md = f.metadata().ok()?;
    let stat = md_stat(&md)?;
    let raw = read_indexable_handle(f).ok()?;
    let text = String::from_utf8_lossy(&raw).to_string();
    let (symbols, imports) = extract_source(rel, &text);
    Some(ParsedFile {
        rel: rel.to_string(),
        symbols,
        imports: imports.into_iter().collect(),
        digest: sha256_hex(&raw),
        stat,
        body: text.to_lowercase(),
    })
}

fn current_digest(p: &Path) -> Option<String> {
    let f = std::fs::File::open(p).ok()?;
    read_indexable_handle(f).ok().map(|raw| sha256_hex(&raw))
}

fn atomic_write_json(path: &Path, value: &Value) {
    if let Some(parent) = path.parent() {
        let _ = std::fs::create_dir_all(parent);
    }
    let tmp = path.with_extension(format!("tmp{}", std::process::id()));
    if std::fs::write(&tmp, serde_json::to_vec(value).unwrap_or_default()).is_ok() {
        if std::fs::rename(&tmp, path).is_err() {
            let _ = std::fs::remove_file(&tmp);
        }
    }
}

/// `Ok(payload)` as Python returns it; `Err("FALLBACK: ...")` when Python must index.
pub fn index_folder(path_arg: &str) -> Result<Value, String> {
    let root = paths::resolve_dir(path_arg);
    if !root.is_dir() {
        return Ok(json!({"error": format!("Directory not found: {path_arg}")}));
    }
    if let Some(why) = files::unsupported_filters(&root) {
        return super::source::fallback(why);
    }
    let slug = paths::repo_slug(&root);
    let observed: HashSet<String> = match db::open_existing(&slug, 5000) {
        Ok(Some(c)) => db::query_files(&c).unwrap_or_default().into_iter().collect(),
        _ => HashSet::new(),
    };
    let existing = db::load_existing_rows(&slug, EXTRACTOR_TAG);
    let rels = files::list_source_files(&root, 0);
    if rels.iter().any(|r| needs_tree_sitter(r)) && tree_sitter_available() {
        return super::source::fallback("tree-sitter extraction is Python-only");
    }
    let mut reused: HashSet<String> = HashSet::new();
    let mut to_parse: Vec<String> = vec![];
    for rel in &rels {
        if let Some(prev) = existing.get(rel) {
            let cur = std::fs::metadata(root.join(rel)).ok().and_then(|m| md_stat(&m));
            let Some(cur) = cur else { continue };
            if (prev.0, prev.1) == cur && current_digest(&root.join(rel)).as_deref() == Some(prev.2.as_str()) {
                reused.insert(rel.clone());
                continue;
            }
        }
        to_parse.push(rel.clone());
    }
    let mut parsed: Vec<ParsedFile> = vec![];
    let mut ok: HashSet<String> = reused.clone();
    for rel in &to_parse {
        if let Some(pf) = parse_one(&root, rel) {
            ok.insert(rel.clone());
            parsed.push(pf);
        }
    }
    if rels.iter().any(|r| !ok.contains(r)) {
        return Ok(json!({"error": "Some source files could not be indexed; retry the refresh"}));
    }
    let root_s = root.to_string_lossy().to_string();
    let out = match db::write_index_db(&slug, &root_s, &rels, &parsed, &observed, EXTRACTOR_TAG) {
        Ok(o) => o,
        Err(e) => return Ok(json!({"error": format!("Cannot update index for {root_s}: {e}")})),
    };
    let indexed_at = (std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)
        .map(|d| d.as_secs_f64())
        .unwrap_or(0.0)
        * 10.0)
        .round()
        / 10.0;
    atomic_write_json(
        &paths::meta_path(&slug),
        &json!({
            "repo": slug, "source_root": root_s, "indexed_at": indexed_at,
            "file_count": out.files, "symbol_count": out.symbols,
        }),
    );
    let _ = std::fs::remove_file(paths::index_dir().join(format!("{slug}.json")));
    Ok(json!({
        "repo": slug,
        "source_root": root_s,
        "files": out.files,
        "symbols": out.symbols,
        "reparsed": to_parse.len(),
        "reused": reused.len(),
    }))
}
