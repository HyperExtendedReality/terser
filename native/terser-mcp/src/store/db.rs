//! SQLite index store, schema-compatible with `runtime/index_mcp.py`.
use super::extract::Sym;
use super::paths::db_path;
use rusqlite::{params, params_from_iter, Connection, OpenFlags};
use std::collections::{BTreeSet, HashMap, HashSet};
use std::time::Duration;

pub const SYM_COLS: &str = "id, name, qualified_name, kind, file, start_line, end_line, signature, doc";

fn row_sym(r: &rusqlite::Row) -> rusqlite::Result<Sym> {
    let s = |i: usize| -> rusqlite::Result<String> {
        Ok(r.get::<_, Option<String>>(i)?.unwrap_or_default())
    };
    let n = |i: usize| -> rusqlite::Result<i64> { Ok(r.get::<_, Option<i64>>(i)?.unwrap_or(0)) };
    Ok(Sym {
        id: s(0)?,
        name: s(1)?,
        qualified_name: s(2)?,
        kind: s(3)?,
        file: s(4)?,
        start_line: n(5)?,
        end_line: n(6)?,
        signature: s(7)?,
        doc: s(8)?,
    })
}

/// Open an existing index DB read/write (like `sqlite3.connect`); `None` when absent.
pub fn open_existing(slug: &str, timeout_ms: u64) -> Result<Option<Connection>, String> {
    let p = db_path(slug);
    if !p.is_file() {
        return Ok(None);
    }
    let conn = Connection::open_with_flags(&p, OpenFlags::SQLITE_OPEN_READ_WRITE | OpenFlags::SQLITE_OPEN_NO_MUTEX)
        .map_err(|e| format!("sqlite: {e}"))?;
    conn.busy_timeout(Duration::from_millis(timeout_ms)).map_err(|e| e.to_string())?;
    Ok(Some(conn))
}

fn e<T>(r: rusqlite::Result<T>) -> Result<T, String> {
    r.map_err(|x| format!("sqlite: {x}"))
}

pub fn query_files(conn: &Connection) -> Result<Vec<String>, String> {
    let mut st = e(conn.prepare("SELECT path FROM files ORDER BY path ASC"))?;
    let rows = e(st.query_map([], |r| r.get::<_, String>(0)))?;
    rows.map(|x| e(x)).collect()
}

pub fn query_file_outline(conn: &Connection, fp: &str) -> Result<Vec<Sym>, String> {
    let mut st = e(conn.prepare(&format!("SELECT {SYM_COLS} FROM symbols WHERE file = ? ORDER BY start_line ASC")))?;
    let rows = e(st.query_map([fp], row_sym))?;
    rows.map(|x| e(x)).collect()
}

/// `_db_query_search_symbols`: SQL prefilter then Python-identical scoring.
pub fn query_search_symbols(conn: &Connection, terms: &[String], limit: i64, scope: &str) -> Result<Vec<Sym>, String> {
    if terms.is_empty() {
        return Ok(vec![]);
    }
    let one = "(lower(name) LIKE ? OR lower(qualified_name) LIKE ? OR lower(signature) LIKE ? OR lower(file) LIKE ?)";
    let where_clause = vec![one; terms.len()].join(" OR ");
    let mut params: Vec<String> = vec![];
    for t in terms {
        let like = format!("%{t}%");
        for _ in 0..4 {
            params.push(like.clone());
        }
    }
    let mut st = e(conn.prepare(&format!("SELECT {SYM_COLS} FROM symbols WHERE {where_clause}")))?;
    let rows = e(st.query_map(params_from_iter(params.iter()), row_sym))?;
    let mut scored: Vec<(i64, Sym)> = vec![];
    for r in rows {
        let s = e(r)?;
        if !scope.is_empty() && scope != "." && s.file != scope && !s.file.starts_with(&format!("{scope}/")) {
            continue;
        }
        let hay = format!("{} {} {}", s.qualified_name, s.signature, s.file).to_lowercase();
        let name_low = s.name.to_lowercase();
        let score: i64 = terms
            .iter()
            .map(|t| if name_low.contains(t.as_str()) { 3 } else if hay.contains(t.as_str()) { 1 } else { 0 })
            .sum();
        if score > 0 {
            scored.push((score, s));
        }
    }
    scored.sort_by(|a, b| b.0.cmp(&a.0).then_with(|| a.1.file.cmp(&b.1.file)).then_with(|| a.1.start_line.cmp(&b.1.start_line)));
    let n = scored.len() as i64;
    // Python slice `[:limit]` semantics (negative limit drops from the end).
    let take = if limit >= 0 { limit.min(n) } else { (n + limit).max(0) };
    Ok(scored.into_iter().take(take as usize).map(|(_, s)| s).collect())
}

pub fn query_symbol_by_id(conn: &Connection, sid: &str) -> Result<Option<Sym>, String> {
    let mut st = e(conn.prepare(&format!("SELECT {SYM_COLS} FROM symbols WHERE id = ? OR qualified_name = ? LIMIT 1")))?;
    let mut rows = e(st.query_map(params![sid, sid], row_sym))?;
    match rows.next() {
        Some(r) => Ok(Some(e(r)?)),
        None => Ok(None),
    }
}

pub fn query_symbols_by_ids(conn: &Connection, ids: &[String]) -> Result<Vec<Sym>, String> {
    if ids.is_empty() {
        return Ok(vec![]);
    }
    let ph = vec!["?"; ids.len()].join(",");
    let mut st = e(conn.prepare(&format!(
        "SELECT {SYM_COLS} FROM symbols WHERE id IN ({ph}) ORDER BY file ASC, start_line ASC"
    )))?;
    let rows = e(st.query_map(params_from_iter(ids.iter()), row_sym))?;
    rows.map(|x| e(x)).collect()
}

pub fn query_repo_outline(conn: &Connection) -> Result<Vec<String>, String> {
    let mut st = e(conn.prepare("SELECT file, name FROM symbols ORDER BY file ASC, start_line ASC"))?;
    let rows = e(st.query_map([], |r| {
        Ok((r.get::<_, Option<String>>(0)?.unwrap_or_default(), r.get::<_, Option<String>>(1)?.unwrap_or_default()))
    }))?;
    let mut by_file: std::collections::BTreeMap<String, Vec<String>> = Default::default();
    for r in rows {
        let (f, n) = e(r)?;
        let l = by_file.entry(f).or_default();
        if l.len() < 8 {
            l.push(n);
        }
    }
    Ok(by_file.into_iter().take(80).map(|(f, n)| format!("{f}: {}", n.join(", "))).collect())
}

pub fn query_def_files(conn: &Connection, name: &str) -> Result<HashSet<String>, String> {
    let mut st = e(conn.prepare("SELECT DISTINCT file FROM symbols WHERE name = ?"))?;
    let rows = e(st.query_map([name], |r| r.get::<_, String>(0)))?;
    rows.map(|x| e(x)).collect()
}

pub fn query_importers(conn: &Connection, tokens: &BTreeSet<String>) -> HashSet<String> {
    if tokens.is_empty() {
        return HashSet::new();
    }
    let ph = vec!["?"; tokens.len()].join(",");
    let run = || -> rusqlite::Result<HashSet<String>> {
        let mut st = conn.prepare(&format!("SELECT DISTINCT src_file FROM imports WHERE token IN ({ph})"))?;
        let rows = st.query_map(params_from_iter(tokens.iter()), |r| r.get::<_, Option<String>>(0))?;
        let mut out = HashSet::new();
        for r in rows {
            if let Some(f) = r? {
                if !f.is_empty() {
                    out.insert(f);
                }
            }
        }
        Ok(out)
    };
    run().unwrap_or_default()
}

pub fn query_digest(conn: &Connection, rel: &str) -> Option<String> {
    conn.query_row("SELECT digest FROM file_digests WHERE path = ?", [rel], |r| r.get::<_, String>(0)).ok()
}

pub fn meta_value(conn: &Connection, k: &str) -> Option<String> {
    conn.query_row("SELECT v FROM meta WHERE k = ?", [k], |r| r.get::<_, String>(0)).ok()
}

pub fn content_fts_ready(conn: &Connection) -> bool {
    conn.query_row("SELECT 1 FROM sqlite_master WHERE type='table' AND name='content_fts'", [], |_| Ok(()))
        .is_ok()
}

/// Port of `_init_index_db`. Journal mode is left as found (new DBs stay in the
/// default mode; Python switches them to WAL on its next write).
pub fn init_index_db(conn: &Connection) -> rusqlite::Result<()> {
    conn.busy_timeout(Duration::from_millis(5000))?;
    let _ = conn.pragma_update(None, "synchronous", "NORMAL");
    let _ = conn.pragma_update(None, "temp_store", "MEMORY");
    conn.execute_batch(
        "CREATE TABLE IF NOT EXISTS meta (k TEXT PRIMARY KEY, v TEXT);
         CREATE TABLE IF NOT EXISTS files (path TEXT PRIMARY KEY);
         CREATE TABLE IF NOT EXISTS file_digests (path TEXT PRIMARY KEY, digest TEXT NOT NULL);
         CREATE TABLE IF NOT EXISTS symbols (
            id TEXT PRIMARY KEY,
            name TEXT,
            qualified_name TEXT,
            kind TEXT,
            file TEXT,
            start_line INTEGER,
            end_line INTEGER,
            signature TEXT,
            doc TEXT
         );
         CREATE INDEX IF NOT EXISTS idx_sym_name ON symbols(name);
         CREATE INDEX IF NOT EXISTS idx_sym_file ON symbols(file);
         CREATE TABLE IF NOT EXISTS imports (src_file TEXT, token TEXT);
         CREATE INDEX IF NOT EXISTS idx_imp_token ON imports(token);
         CREATE INDEX IF NOT EXISTS idx_imp_src ON imports(src_file);
         CREATE TABLE IF NOT EXISTS file_stats (path TEXT PRIMARY KEY, mtime_ns INTEGER NOT NULL, size INTEGER NOT NULL);",
    )?;
    let _ = conn.execute(
        "CREATE VIRTUAL TABLE IF NOT EXISTS content_fts USING fts5(path UNINDEXED, body, tokenize='trigram')",
        [],
    );
    Ok(())
}

pub struct ParsedFile {
    pub rel: String,
    pub symbols: Vec<Sym>,
    pub imports: Vec<String>,
    pub digest: String,
    pub stat: (i64, i64),
    pub body: String,
}

pub struct WriteOutcome {
    pub files: i64,
    pub symbols: i64,
}

fn now_secs_1dp() -> String {
    let t = std::time::SystemTime::now().duration_since(std::time::UNIX_EPOCH).map(|d| d.as_secs_f64()).unwrap_or(0.0);
    format!("{:.1}", t)
}

pub fn current_stat(path: &std::path::Path) -> Option<(i64, i64)> {
    let md = std::fs::metadata(path).ok()?;
    let m = md.modified().ok()?;
    let ns = match m.duration_since(std::time::UNIX_EPOCH) {
        Ok(d) => d.as_nanos() as i64,
        Err(e) => -(e.duration().as_nanos() as i64),
    };
    Some((ns, md.len() as i64))
}

/// Full-refresh write (`_write_index_db` with `full_refresh=True`).
pub fn write_index_db(
    slug: &str,
    source_root: &str,
    files: &[String],
    parsed: &[ParsedFile],
    observed: &HashSet<String>,
    extractor_tag: &str,
) -> Result<WriteOutcome, String> {
    let p = db_path(slug);
    if let Some(parent) = p.parent() {
        std::fs::create_dir_all(parent).map_err(|x| x.to_string())?;
    }
    let mut conn = e(Connection::open(&p))?;
    e(init_index_db(&conn))?;
    let fts = content_fts_ready(&conn);
    let tx = e(conn.transaction_with_behavior(rusqlite::TransactionBehavior::Immediate))?;
    let fresh: HashSet<&String> = files.iter().collect();
    let before: HashSet<String> = {
        let mut st = e(tx.prepare("SELECT path FROM files"))?;
        let rows = e(st.query_map([], |r| r.get::<_, String>(0)))?;
        let mut s = HashSet::new();
        for r in rows {
            s.insert(e(r)?);
        }
        s
    };
    let mut changed: HashSet<String> = HashSet::new();
    for b in &before {
        if observed.contains(b) && !fresh.contains(b) {
            changed.insert(b.clone());
        }
    }
    for f in files {
        if !before.contains(f) {
            changed.insert(f.clone());
        }
    }
    for pf in parsed {
        changed.insert(pf.rel.clone());
    }
    let root = std::path::Path::new(source_root);
    for pf in parsed {
        match current_stat(&root.join(&pf.rel)) {
            Some(cur) if cur == pf.stat => {}
            _ => {
                changed.remove(&pf.rel);
            }
        }
    }
    let previous_tag = meta_value(&tx, "extractor");
    if previous_tag.as_deref() != Some(extractor_tag) && parsed.iter().any(|pf| !changed.contains(&pf.rel)) {
        return Err("Source changed during extractor refresh; retry indexing".into());
    }
    let has_repo = meta_value(&tx, "repo").is_some();
    if changed.is_empty() && has_repo {
        let f: i64 = e(tx.query_row("SELECT COUNT(*) FROM files", [], |r| r.get(0)))?;
        let s: i64 = e(tx.query_row("SELECT COUNT(*) FROM symbols", [], |r| r.get(0)))?;
        return Ok(WriteOutcome { files: f, symbols: s });
    }
    for table_col in [("files", "path"), ("file_digests", "path"), ("symbols", "file"), ("imports", "src_file"), ("file_stats", "path")] {
        let sql = format!("DELETE FROM {} WHERE {} = ?", table_col.0, table_col.1);
        let mut st = e(tx.prepare(&sql))?;
        for c in &changed {
            e(st.execute([c]))?;
        }
    }
    if fts {
        let mut st = e(tx.prepare("DELETE FROM content_fts WHERE path = ?"))?;
        for c in &changed {
            e(st.execute([c]))?;
        }
    }
    {
        let mut st_stat = e(tx.prepare("INSERT INTO file_stats VALUES (?,?,?)"))?;
        let mut st_fts = e(tx.prepare("INSERT INTO content_fts(path, body) VALUES (?, ?)"))?;
        let mut sorted: Vec<&ParsedFile> = parsed.iter().filter(|p| changed.contains(&p.rel)).collect();
        sorted.sort_by(|a, b| a.rel.cmp(&b.rel));
        for pf in &sorted {
            e(st_stat.execute(params![pf.rel, pf.stat.0, pf.stat.1]))?;
        }
        if fts {
            for pf in &sorted {
                e(st_fts.execute(params![pf.rel, pf.body]))?;
            }
        }
    }
    let mut meta: Vec<(&str, String)> = vec![("indexed_at", now_secs_1dp())];
    meta.push(("repo", slug.to_string()));
    meta.push(("source_root", source_root.to_string()));
    meta.push(("extractor", extractor_tag.to_string()));
    meta.push(("fts_engine", if fts { "trigram".to_string() } else { format!("unavailable:{}", rusqlite::version()) }));
    for (k, v) in meta {
        e(tx.execute("INSERT OR REPLACE INTO meta(k, v) VALUES (?, ?)", params![k, v]))?;
    }
    for f in files {
        if changed.contains(f) {
            e(tx.execute("INSERT INTO files(path) VALUES (?)", [f]))?;
        }
    }
    for pf in parsed {
        if changed.contains(&pf.rel) && !pf.digest.is_empty() {
            e(tx.execute("INSERT INTO file_digests VALUES (?,?)", params![pf.rel, pf.digest]))?;
        }
    }
    {
        let mut st = e(tx.prepare("INSERT OR REPLACE INTO symbols VALUES (?,?,?,?,?,?,?,?,?)"))?;
        for pf in parsed {
            if !changed.contains(&pf.rel) {
                continue;
            }
            for s in &pf.symbols {
                e(st.execute(params![s.id, s.name, s.qualified_name, s.kind, s.file, s.start_line, s.end_line, s.signature, s.doc]))?;
            }
        }
        let mut st = e(tx.prepare("INSERT INTO imports(src_file, token) VALUES (?, ?)"))?;
        for pf in parsed {
            if changed.contains(&pf.rel) {
                for t in &pf.imports {
                    e(st.execute(params![pf.rel, t]))?;
                }
            }
        }
    }
    let f: i64 = e(tx.query_row("SELECT COUNT(*) FROM files", [], |r| r.get(0)))?;
    let s: i64 = e(tx.query_row("SELECT COUNT(*) FROM symbols", [], |r| r.get(0)))?;
    e(tx.commit())?;
    Ok(WriteOutcome { files: f, symbols: s })
}

/// Port of `_update_index_db_file`.
pub fn update_index_db_file(
    slug: &str,
    rel: &str,
    syms: &[Sym],
    imports: &BTreeSet<String>,
    digest: &str,
    stat: Option<(i64, i64)>,
    body: Option<&str>,
) -> bool {
    let p = db_path(slug);
    if !p.is_file() {
        return false;
    }
    let run = || -> rusqlite::Result<()> {
        let mut conn = Connection::open(&p)?;
        init_index_db(&conn)?;
        let fts = content_fts_ready(&conn);
        let tx = conn.transaction()?;
        tx.execute("DELETE FROM symbols WHERE file = ?", [rel])?;
        tx.execute("DELETE FROM imports WHERE src_file = ?", [rel])?;
        tx.execute("DELETE FROM file_digests WHERE path = ?", [rel])?;
        tx.execute("DELETE FROM file_stats WHERE path = ?", [rel])?;
        if fts {
            tx.execute("DELETE FROM content_fts WHERE path = ?", [rel])?;
        }
        tx.execute("INSERT OR IGNORE INTO files(path) VALUES (?)", [rel])?;
        if !digest.is_empty() {
            tx.execute("INSERT INTO file_digests VALUES (?,?)", params![rel, digest])?;
        }
        if let Some(st) = stat {
            if body.is_some() || !fts {
                tx.execute("INSERT INTO file_stats VALUES (?,?,?)", params![rel, st.0, st.1])?;
            }
        }
        if fts {
            if let Some(b) = body {
                tx.execute("INSERT INTO content_fts(path, body) VALUES (?, ?)", params![rel, b])?;
            }
        }
        for s in syms {
            tx.execute(
                "INSERT OR REPLACE INTO symbols VALUES (?,?,?,?,?,?,?,?,?)",
                params![s.id, s.name, s.qualified_name, s.kind, s.file, s.start_line, s.end_line, s.signature, s.doc],
            )?;
        }
        for t in imports {
            tx.execute("INSERT INTO imports(src_file, token) VALUES (?, ?)", params![rel, t])?;
        }
        tx.commit()
    };
    run().is_ok()
}

/// Existing `(mtime_ns, size, digest)` rows when the extractor tag and FTS state allow reuse.
pub fn load_existing_rows(slug: &str, tag: &str) -> HashMap<String, (i64, i64, String)> {
    let Ok(Some(conn)) = open_existing(slug, 5000) else { return HashMap::new() };
    if meta_value(&conn, "extractor").as_deref() != Some(tag) {
        return HashMap::new();
    }
    if !content_fts_ready(&conn) {
        let want = format!("unavailable:{}", rusqlite::version());
        if meta_value(&conn, "fts_engine").as_deref() != Some(want.as_str()) {
            return HashMap::new();
        }
    }
    let run = || -> rusqlite::Result<HashMap<String, (i64, i64, String)>> {
        let mut st = conn.prepare(
            "SELECT s.path, s.mtime_ns, s.size, d.digest FROM file_stats s JOIN file_digests d ON d.path = s.path",
        )?;
        let rows = st.query_map([], |r| Ok((r.get::<_, String>(0)?, (r.get::<_, i64>(1)?, r.get::<_, i64>(2)?, r.get::<_, String>(3)?))))?;
        let mut m = HashMap::new();
        for r in rows {
            let (p, v) = r?;
            m.insert(p, v);
        }
        Ok(m)
    };
    run().unwrap_or_default()
}
