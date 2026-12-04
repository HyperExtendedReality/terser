//! Native port of `runtime/index_bridge.py::try_answer_large_grep`.
//!
//! A plain, repo-wide, literal Grep is answered from the SQLite code index (trigram
//! `content_fts` pre-filter, then a verifying scan of the candidate files on disk) the first
//! time a session sees the pattern. The once-per-session ledger is the same
//! `grep-answer/<sid>.json` file Python uses, so both runtimes agree on what was answered.
//!
//! Anything this port cannot prove identical to Python (legacy JSON indexes, `.contextignore`,
//! non-ASCII patterns, invalid UTF-8 in a scanned file, SQLite errors) yields `Delegate`.

use crate::config::{atomic_write_json, now_secs, state_home};
use crate::gates;
use crate::session_cache;
use rusqlite::{Connection, OpenFlags};
use serde_json::{json, Map, Value};
use sha2::{Digest, Sha256};
use std::collections::{HashMap, HashSet};
use std::fs;
use std::path::{Path, PathBuf};

pub enum Outcome {
    /// Let the real Grep run.
    Pass,
    /// Deny the Grep with this index answer as the reason.
    Answer(String),
    /// Native cannot prove parity; run the Python handler.
    Delegate,
}

const MIN_HITS: usize = 25;
const SEARCH_LIMIT: usize = 40;
const MAX_FILE_BYTES: usize = 512 * 1024;
const LEDGER_KEEP: usize = 200;

fn index_dir() -> PathBuf {
    gates::code_index_dir()
}

/// Mirrors Python's `"".join(c if c.isalnum() or c in "-_" else "_" ...)[:80]`.
fn ledger_path(sid: &str) -> PathBuf {
    let safe: String = sid
        .chars()
        .map(|c| if c.is_alphanumeric() || c == '-' || c == '_' { c } else { '_' })
        .take(80)
        .collect();
    state_home().join("grep-answer").join(format!("{safe}.json"))
}

fn read_ledger(sid: &str) -> Vec<String> {
    fs::read_to_string(ledger_path(sid))
        .ok()
        .and_then(|t| serde_json::from_str::<Value>(&t).ok())
        .and_then(|v| match v {
            Value::Array(items) => Some(
                items
                    .into_iter()
                    .filter_map(|i| i.as_str().map(str::to_owned))
                    .collect(),
            ),
            _ => None,
        })
        .unwrap_or_default()
}

fn ledger_has(sid: &str, key: &str) -> bool {
    read_ledger(sid).iter().any(|k| k == key)
}

/// Record `key`; false when the ledger could not be written (Python then answers nothing).
fn ledger_record(sid: &str, key: &str) -> bool {
    let mut seen = read_ledger(sid);
    if seen.iter().any(|k| k == key) {
        return false;
    }
    seen.push(key.to_owned());
    let skip = seen.len().saturating_sub(LEDGER_KEEP);
    let kept: Vec<Value> = seen.into_iter().skip(skip).map(Value::String).collect();
    let path = ledger_path(sid);
    if let Some(parent) = path.parent() {
        if fs::create_dir_all(parent).is_err() {
            return false;
        }
    }
    atomic_write_json(&path, &Value::Array(kept));
    path.is_file()
}

/// `(repo, source_root_raw)` for the index covering `ws`, resolved through the session cache.
/// `Ok(None)` means no index covers the workspace root exactly.
fn resolve_index(ws: &str) -> Result<Option<(String, String)>, ()> {
    let dir = index_dir();
    let scope = format!("{}|{}", dir.display(), gates::normalize_ws(ws));
    let root = state_home();
    let deps = [dir.clone()];
    let cfg_digest = "v1";
    if let Some(v) = session_cache::get(
        &root,
        "index_summary",
        &scope,
        cfg_digest,
        &deps,
        session_cache::DEFAULT_TTL_S,
        now_secs(),
    ) {
        if let (Some(repo), Some(sr), Some(meta_sr)) = (
            v.get("repo").and_then(Value::as_str),
            v.get("sr").and_then(Value::as_str),
            v.get("meta_sr").and_then(Value::as_str),
        ) {
            // The cached resolution is only valid while its own files are unchanged.
            if dir.join(format!("{repo}.db")).is_file() && dir.join(format!("{repo}.meta.json")).is_file() {
                return Ok(Some((repo.to_owned(), format!("{sr}\u{0}{meta_sr}"))));
            }
        }
        if v.get("none").and_then(Value::as_bool) == Some(true) {
            return Ok(None);
        }
    }
    // Legacy `*.json` indexes are consulted by Python's summary but not by gates'.
    if let Ok(rd) = fs::read_dir(&dir) {
        for e in rd.flatten() {
            let name = e.file_name().to_string_lossy().into_owned();
            if name.ends_with(".json")
                && !name.ends_with(".meta.json")
                && !name.starts_with('_')
                && name != "config.json"
                && name != "session_stats.json"
            {
                return Err(());
            }
        }
    }
    let Some((repo, sr)) = gates::workspace_index_summary(ws) else {
        let _ = session_cache::put(&root, "index_summary", &scope, cfg_digest, &deps, &json!({"none": true}), now_secs());
        return Ok(None);
    };
    let Ok(text) = fs::read_to_string(dir.join(format!("{repo}.meta.json"))) else {
        return Err(());
    };
    let Ok(Value::Object(meta)) = serde_json::from_str::<Value>(&text) else {
        return Err(());
    };
    let meta_repo = meta.get("repo").and_then(Value::as_str).filter(|s| !s.is_empty());
    if meta_repo.is_some_and(|r| r != repo) {
        return Err(());
    }
    let Some(meta_sr) = meta.get("source_root").and_then(Value::as_str).filter(|s| !s.is_empty()) else {
        return Err(());
    };
    if !dir.join(format!("{repo}.db")).is_file() {
        return Err(());
    }
    let _ = session_cache::put(
        &root,
        "index_summary",
        &scope,
        cfg_digest,
        &deps,
        &json!({"repo": repo, "sr": sr, "meta_sr": meta_sr}),
        now_secs(),
    );
    Ok(Some((repo, format!("{sr}\u{0}{meta_sr}"))))
}

struct Hit {
    file: String,
    line: usize,
    text: String,
}

/// Python `hashlib.sha256(_read_indexable_file(p)).hexdigest()`, `None` when unreadable,
/// oversized or binary (which forces a real scan of that file).
fn current_digest(path: &Path) -> Option<String> {
    let raw = fs::read(path).ok()?;
    if raw.len() > MAX_FILE_BYTES || raw.iter().take(2048).any(|b| *b == 0) {
        return None;
    }
    Some(Sha256::digest(&raw).iter().map(|b| format!("{b:02x}")).collect())
}

/// Files that may contain `pattern`, in index order (`_text_candidates`).
fn candidates(conn: &Connection, root: &Path, files: Vec<String>, pattern: &str) -> Result<Vec<String>, ()> {
    let low = pattern.to_ascii_lowercase();
    if low.chars().count() < 3 || files.is_empty() {
        return Ok(files);
    }
    let fts: i64 = conn
        .query_row(
            "SELECT count(*) FROM sqlite_master WHERE type='table' AND name='content_fts'",
            [],
            |r| r.get(0),
        )
        .map_err(|_| ())?;
    if fts == 0 {
        return Ok(files);
    }
    let mut digests: HashMap<String, String> = HashMap::new();
    {
        let mut st = conn.prepare("SELECT path, digest FROM file_digests").map_err(|_| ())?;
        let rows = st
            .query_map([], |r| Ok((r.get::<_, String>(0)?, r.get::<_, String>(1)?)))
            .map_err(|_| ())?;
        for row in rows {
            let (p, d) = row.map_err(|_| ())?;
            digests.insert(p, d);
        }
    }
    let phrase = format!("\"{}\"", low.replace('"', "\"\""));
    let mut matched: HashSet<String> = HashSet::new();
    {
        let mut st = conn
            .prepare("SELECT path FROM content_fts WHERE content_fts MATCH ?1")
            .map_err(|_| ())?;
        let rows = st.query_map([&phrase], |r| r.get::<_, String>(0)).map_err(|_| ())?;
        for row in rows {
            matched.insert(row.map_err(|_| ())?);
        }
    }
    Ok(files
        .into_iter()
        .filter(|rel| {
            matched.contains(rel)
                || !digests.contains_key(rel)
                || current_digest(&root.join(rel)).as_deref() != digests.get(rel).map(String::as_str)
        })
        .collect())
}

/// Python `str.splitlines`-free universal-newline iteration: `\n`, `\r\n` and lone `\r`.
fn universal_lines(text: &str) -> Vec<&str> {
    let bytes = text.as_bytes();
    let mut out = Vec::new();
    let (mut start, mut i) = (0usize, 0usize);
    while i < bytes.len() {
        match bytes[i] {
            b'\n' => {
                out.push(&text[start..i]);
                start = i + 1;
            }
            b'\r' => {
                out.push(&text[start..i]);
                if bytes.get(i + 1) == Some(&b'\n') {
                    i += 1;
                }
                start = i + 1;
            }
            _ => {}
        }
        i += 1;
    }
    if start < bytes.len() {
        out.push(&text[start..]);
    }
    out
}

/// Search like `_search_repo_text` (case-sensitive, limit 40). `(hits, truncated)`.
fn search(root: &Path, files: Vec<String>, pattern: &str) -> Result<(Vec<Hit>, bool), ()> {
    let mut hits: Vec<Hit> = Vec::new();
    for rel in files {
        let Ok(raw) = fs::read(root.join(&rel)) else {
            continue; // OSError: Python skips the file
        };
        let Ok(text) = String::from_utf8(raw) else {
            return Err(()); // Python would substitute U+FFFD; do not guess
        };
        for (n, line) in universal_lines(&text).into_iter().enumerate() {
            let Some(byte_at) = line.find(pattern) else { continue };
            if hits.len() == SEARCH_LIMIT {
                return Ok((hits, true));
            }
            let found = line[..byte_at].chars().count();
            let start = if found >= 160 { found - 48 } else { 0 };
            let snippet: String = line.chars().skip(start).take(160).collect();
            hits.push(Hit { file: rel.clone(), line: n + 1, text: snippet });
        }
    }
    Ok((hits, false))
}

pub fn answer(payload: &Map<String, Value>, tool_input: &Map<String, Value>, sid: &str) -> Outcome {
    let pattern = match tool_input.get("pattern") {
        Some(Value::String(s)) => s.as_str(),
        _ => return Outcome::Delegate,
    };
    // Case folding and char-window arithmetic are only proven identical for ASCII patterns.
    if !pattern.is_ascii() {
        return Outcome::Delegate;
    }
    if sid.is_empty() {
        return Outcome::Pass; // Python's ledger refuses to answer without a session
    }
    let path = match tool_input.get("path") {
        None | Some(Value::Null) => "",
        Some(Value::String(s)) => s.trim(),
        _ => return Outcome::Delegate,
    };
    let ws = gates::workspace(payload);
    if gates::contextignore_present(&ws) {
        return Outcome::Delegate;
    }
    let (repo, packed) = match resolve_index(&ws) {
        Ok(Some(v)) => v,
        Ok(None) => return Outcome::Pass,
        Err(()) => return Outcome::Delegate,
    };
    let (sr, meta_sr) = packed.split_once('\u{0}').unwrap_or((&packed, &packed));
    if gates::normalize_ws(&ws) != sr {
        return Outcome::Pass; // index of a sub- or parent folder
    }
    if !path.is_empty() && gates::normalize_ws(path) != sr {
        return Outcome::Pass;
    }
    let key = format!("{repo}:{pattern}");
    if ledger_has(sid, &key) {
        return Outcome::Pass;
    }
    let root = PathBuf::from(meta_sr);
    let db = index_dir().join(format!("{repo}.db"));
    let Ok(conn) = Connection::open_with_flags(&db, OpenFlags::SQLITE_OPEN_READ_ONLY) else {
        return Outcome::Delegate;
    };
    let _ = conn.busy_timeout(std::time::Duration::from_secs(3));
    let files: Vec<String> = {
        let Ok(mut st) = conn.prepare("SELECT path FROM files ORDER BY path ASC") else {
            return Outcome::Delegate;
        };
        let Ok(rows) = st.query_map([], |r| r.get::<_, String>(0)) else {
            return Outcome::Delegate;
        };
        let mut v = Vec::new();
        for row in rows {
            match row {
                Ok(p) => v.push(p),
                Err(_) => return Outcome::Delegate,
            }
        }
        v
    };
    let Ok(cands) = candidates(&conn, &root, files, pattern) else {
        return Outcome::Delegate;
    };
    let Ok((hits, truncated)) = search(&root, cands, pattern) else {
        return Outcome::Delegate;
    };
    // The snippet window can cut a very long pattern; Python drops such hits.
    let hits: Vec<Hit> = hits.into_iter().filter(|h| h.text.contains(pattern)).collect();
    if hits.len() < MIN_HITS || !ledger_record(sid, &key) {
        return Outcome::Pass;
    }
    let more = if truncated { "at least " } else { "" };
    let mut lines = vec![format!(
        "[Terser Index] First {} of {more}{} hits for `{pattern}` in `{repo}` (index snapshot). \
         Narrow with `path`/`glob`, or repeat this exact Grep to run it for real:",
        MIN_HITS.min(hits.len()),
        hits.len()
    )];
    for h in hits.iter().take(MIN_HITS) {
        lines.push(format!("  {}:{}: {}", h.file, h.line, h.text));
    }
    Outcome::Answer(lines.join("\n"))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn universal_lines_match_python_newline_translation() {
        assert_eq!(universal_lines("a\r\nb\rc\nd"), vec!["a", "b", "c", "d"]);
        assert_eq!(universal_lines("a\n\nb\n"), vec!["a", "", "b"]);
        assert!(universal_lines("").is_empty());
    }

    #[test]
    fn search_windows_long_lines_like_python() {
        let dir = std::env::temp_dir().join(format!("terser-ig-{}", std::process::id()));
        let _ = fs::remove_dir_all(&dir);
        fs::create_dir_all(&dir).unwrap();
        let long = format!("{}needle{}", "x".repeat(200), "y".repeat(50));
        fs::write(dir.join("a.txt"), format!("short needle\r\n{long}\n")).unwrap();
        let (hits, trunc) = search(&dir, vec!["a.txt".into()], "needle").unwrap();
        assert!(!trunc);
        assert_eq!(hits.len(), 2);
        assert_eq!((hits[0].line, hits[0].text.as_str()), (1, "short needle"));
        assert_eq!(hits[1].line, 2);
        assert!(hits[1].text.starts_with(&format!("{}needle", "x".repeat(48))) && hits[1].text.chars().count() == 104);
        let _ = fs::remove_dir_all(&dir);
    }

    #[test]
    fn invalid_utf8_forces_delegation() {
        let dir = std::env::temp_dir().join(format!("terser-ig-bad-{}", std::process::id()));
        let _ = fs::remove_dir_all(&dir);
        fs::create_dir_all(&dir).unwrap();
        fs::write(dir.join("b.bin"), [b'n', 0xff, b'e']).unwrap();
        assert!(search(&dir, vec!["b.bin".into()], "needle").is_err());
        let _ = fs::remove_dir_all(&dir);
    }

    #[test]
    fn search_truncates_after_limit() {
        let dir = std::env::temp_dir().join(format!("terser-ig-lim-{}", std::process::id()));
        let _ = fs::remove_dir_all(&dir);
        fs::create_dir_all(&dir).unwrap();
        fs::write(dir.join("c.txt"), "needle\n".repeat(SEARCH_LIMIT + 5)).unwrap();
        let (hits, trunc) = search(&dir, vec!["c.txt".into()], "needle").unwrap();
        assert!(trunc && hits.len() == SEARCH_LIMIT);
        let _ = fs::remove_dir_all(&dir);
    }
}
