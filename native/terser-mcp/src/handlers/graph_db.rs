//! Read-only loader for the Python-written index DB (`<slug>.db` + `.meta.json`),
//! mirroring `_resolve_repo_slug`, `_load_repo`, `_text_candidates` and the
//! SQLite `get_blast_radius` path. Anything not reproducible exactly returns a
//! `FALLBACK:` error so the Python engine answers instead.
use super::util::{fallback, read_text, stem};
use crate::registry::Args;
use rusqlite::{Connection, OpenFlags, OptionalExtension};
use serde_json::Value;
use sha2::{Digest, Sha256};
use std::cell::RefCell;
use std::collections::{BTreeMap, BTreeSet, HashMap, HashSet};
use std::io::Read;
use std::path::{Path, PathBuf};
use std::rc::Rc;

const MAX_FILE_BYTES: usize = 512 * 1024;

pub struct Env {
    pub index_dir: PathBuf,
    pub cwd: PathBuf,
}

fn home_dir() -> PathBuf {
    let get = |k: &str| std::env::var(k).ok().filter(|v| !v.is_empty());
    if cfg!(windows) {
        if let Some(h) = get("USERPROFILE") {
            return PathBuf::from(h);
        }
    }
    get("HOME").map(PathBuf::from).unwrap_or_else(|| PathBuf::from("~"))
}

fn expanduser(raw: &str) -> PathBuf {
    if raw == "~" {
        return home_dir();
    }
    if let Some(rest) = raw.strip_prefix("~/").or_else(|| raw.strip_prefix("~\\")) {
        return home_dir().join(rest);
    }
    PathBuf::from(raw)
}

impl Env {
    pub fn from_process() -> Env {
        let get = |k: &str| std::env::var(k).ok().map(|v| v.trim().to_string()).filter(|v| !v.is_empty());
        let index_dir = if let Some(p) = get("TERSER_INDEX_PATH") {
            expanduser(&p)
        } else {
            let home = get("TERSER_HOME").map(|p| expanduser(&p)).unwrap_or_else(|| home_dir().join(".terser"));
            home.join("code-index")
        };
        Env { index_dir, cwd: std::env::current_dir().unwrap_or_default() }
    }
    pub fn db_path(&self, slug: &str) -> PathBuf {
        self.index_dir.join(format!("{slug}.db"))
    }
}

fn percent_decode(s: &str) -> String {
    let b = s.as_bytes();
    let mut out = Vec::with_capacity(b.len());
    let mut i = 0;
    while i < b.len() {
        if b[i] == b'%' && i + 2 < b.len() {
            let hex = std::str::from_utf8(&b[i + 1..i + 3]).ok().and_then(|h| u8::from_str_radix(h, 16).ok());
            if let Some(v) = hex {
                out.push(v);
                i += 3;
                continue;
            }
        }
        out.push(b[i]);
        i += 1;
    }
    String::from_utf8_lossy(&out).into_owned()
}

/// `config.normalize_workspace`.
pub fn normalize_workspace(raw: &str) -> String {
    let mut text = raw.trim().to_string();
    if text.is_empty() {
        return text;
    }
    if let Some(r) = text.strip_prefix("file://") {
        text = r.to_string();
    }
    if text.contains('%') {
        text = percent_decode(&text);
    }
    let b: Vec<char> = text.chars().collect();
    if b.len() >= 3 && b[0] == '/' && b[2] == ':' && b[1].is_alphabetic() {
        text = text[1..].to_string();
    }
    if Path::new(&text).exists() {
        if let Ok(p) = std::fs::canonicalize(&text) {
            let s = p.to_string_lossy().to_string();
            text = if let Some(r) = s.strip_prefix(r"\\?\UNC\") {
                format!(r"\\{r}")
            } else if let Some(r) = s.strip_prefix(r"\\?\") {
                r.to_string()
            } else {
                s
            };
        }
    }
    text = text.replace('\\', "/").trim_end_matches('/').to_string();
    let c: Vec<char> = text.chars().collect();
    if cfg!(windows) || (c.len() >= 2 && c[1] == ':') {
        text.to_lowercase()
    } else {
        text
    }
}

fn read_meta(p: &Path) -> Option<Value> {
    let v: Value = serde_json::from_str(&std::fs::read_to_string(p).ok()?).ok()?;
    v.is_object().then_some(v)
}

fn meta_files(idir: &Path) -> Vec<(String, PathBuf)> {
    let mut v: Vec<(String, PathBuf)> = std::fs::read_dir(idir)
        .into_iter()
        .flatten()
        .flatten()
        .filter_map(|e| {
            let n = e.file_name().to_string_lossy().to_string();
            n.strip_suffix(".meta.json").map(|s| (s.to_string(), e.path()))
        })
        .collect();
    v.sort_by(|a, b| a.0.cmp(&b.0));
    v
}

fn has_source_root(m: &Value) -> bool {
    m.get("source_root").and_then(Value::as_str).is_some_and(|s| !s.is_empty())
}

fn meta_slug(m: &Value, stem: &str) -> String {
    match m.get("repo").and_then(Value::as_str) {
        Some(s) if !s.is_empty() => s.to_string(),
        _ => stem.to_string(),
    }
}

pub enum Resolve {
    Found(String, Value),
    NotFound,
    Ambiguous(String),
}

/// `_resolve_repo_slug`.
pub fn resolve_repo_slug(env: &Env, repo: &str) -> Resolve {
    let idir = &env.index_dir;
    if !idir.is_dir() {
        return Resolve::NotFound;
    }
    if repo.is_empty() {
        let norm_cwd = normalize_workspace(&env.cwd.to_string_lossy());
        let mut all: Vec<(String, Value)> = Vec::new();
        for (stem, p) in meta_files(idir) {
            if let Some(m) = read_meta(&p) {
                if has_source_root(&m) {
                    all.push((meta_slug(&m, &stem), m));
                }
            }
        }
        let mut best: Option<usize> = None;
        for (i, (_, m)) in all.iter().enumerate() {
            let raw = m["source_root"].as_str().unwrap_or("");
            let sr = normalize_workspace(raw);
            if !sr.is_empty() && (norm_cwd == sr || norm_cwd.starts_with(&format!("{sr}/"))) {
                let len = raw.chars().count();
                if best.map_or(true, |b| len > all[b].1["source_root"].as_str().unwrap_or("").chars().count()) {
                    best = Some(i);
                }
            }
        }
        if let Some(i) = best {
            let (s, m) = all.swap_remove(i);
            return Resolve::Found(s, m);
        }
        if all.len() == 1 {
            let (s, m) = all.remove(0);
            return Resolve::Found(s, m);
        }
        return Resolve::NotFound;
    }
    let low = repo.to_lowercase();
    let exact = idir.join(format!("{repo}.meta.json"));
    let mut candidates: Vec<(String, PathBuf)> = Vec::new();
    if exact.is_file() {
        candidates.push((repo.to_string(), exact));
    } else {
        let mut casefold = Vec::new();
        for (stem, p) in meta_files(idir) {
            let sl = stem.to_lowercase();
            if sl == low {
                casefold.push((stem, p));
            } else if sl.starts_with(&format!("{low}-")) {
                candidates.push((stem, p));
            }
        }
        if !casefold.is_empty() {
            candidates = casefold;
        }
    }
    let mut valid: Vec<(String, Value)> = Vec::new();
    for (stem, p) in candidates {
        if let Some(m) = read_meta(&p) {
            if has_source_root(&m) {
                valid.push((meta_slug(&m, &stem), m));
            }
        }
    }
    if valid.len() > 1 {
        let mut names: Vec<String> = valid.into_iter().map(|(s, _)| s).collect();
        names.sort();
        let more = if names.len() > 20 { " (more omitted)" } else { "" };
        names.truncate(20);
        return Resolve::Ambiguous(format!(
            "Ambiguous repository `{repo}`; use an exact repository ID: {}{more}",
            names.join(", ")
        ));
    }
    match valid.pop() {
        Some((s, m)) => Resolve::Found(s, m),
        None => Resolve::NotFound,
    }
}

pub struct Sym {
    pub id: String,
    pub name: String,
    pub qualified_name: Option<String>,
    pub kind: Option<String>,
    pub file: String,
    pub start_line: Option<i64>,
    pub end_line: Option<i64>,
}

impl Sym {
    pub fn simple(&self) -> String {
        super::util::simple_name(&self.name)
    }
    pub fn start(&self) -> i64 {
        self.start_line.unwrap_or(0)
    }
    pub fn end(&self) -> i64 {
        self.end_line.unwrap_or(0)
    }
}

pub type ImportMap = BTreeMap<String, BTreeSet<String>>;

pub struct Ctx {
    pub slug: String,
    pub root: PathBuf,
    pub db: PathBuf,
    /// Files after `path_prefix` scoping.
    pub files: Vec<String>,
    /// Every indexed file (what `_db_query_files` returns).
    pub all_files: Vec<String>,
    pub symbols: Vec<Sym>,
    texts: RefCell<HashMap<String, Option<Rc<String>>>>,
    imports: RefCell<Option<Rc<ImportMap>>>,
}

pub enum Loaded {
    Ctx(Ctx),
    /// Payload for `{"error": ...}`.
    Error(String),
}

pub fn open_ro(path: &Path) -> rusqlite::Result<Connection> {
    let c = Connection::open_with_flags(path, OpenFlags::SQLITE_OPEN_READ_ONLY | OpenFlags::SQLITE_OPEN_NO_MUTEX)?;
    c.busy_timeout(std::time::Duration::from_millis(3000))?;
    Ok(c)
}

/// `_graph_ctx` (+ `_load_repo` SQLite branch).
pub fn load(env: &Env, args: &Args) -> Result<Loaded, String> {
    let repo_name = match args.get("repo") {
        Some(v) if super::util::truthy(v) => match v {
            Value::String(s) => s.trim().to_string(),
            _ => return fallback("non-string repo"),
        },
        _ => String::new(),
    };
    let not_indexed = || Loaded::Error(format!("Repository `{repo_name}` not indexed. Call `index_folder` first."));
    if !env.index_dir.is_dir() {
        return Ok(not_indexed());
    }
    let (slug, meta) = match resolve_repo_slug(env, &repo_name) {
        Resolve::Ambiguous(msg) => return Ok(Loaded::Error(msg)),
        Resolve::Found(s, m) => (s, m),
        Resolve::NotFound => {
            let legacy = std::fs::read_dir(&env.index_dir).into_iter().flatten().flatten().any(|e| {
                let n = e.file_name().to_string_lossy().to_string();
                n.ends_with(".json") && !n.ends_with(".meta.json")
            });
            return if legacy { fallback("legacy json index") } else { Ok(not_indexed()) };
        }
    };
    let db = env.db_path(&slug);
    if !db.is_file() {
        return fallback("no sqlite index");
    }
    let conn = open_ro(&db).map_err(|e| format!("FALLBACK: sqlite open: {e}"))?;
    let all_files = (|| -> rusqlite::Result<Vec<String>> {
        let mut st = conn.prepare("SELECT path FROM files ORDER BY path ASC")?;
        let rows = st.query_map([], |r| r.get::<_, String>(0))?;
        rows.collect()
    })()
    .map_err(|e| format!("FALLBACK: sqlite files: {e}"))?;
    let symbols = (|| -> rusqlite::Result<Vec<Option<Sym>>> {
        let mut st = conn.prepare(
            "SELECT id, name, qualified_name, kind, file, start_line, end_line FROM symbols ORDER BY rowid",
        )?;
        let rows = st.query_map([], |r| {
            let id: Option<String> = r.get(0)?;
            let file: Option<String> = r.get(4)?;
            let name: Option<String> = r.get(1)?;
            Ok(match (id, file) {
                (Some(id), Some(file)) => Some(Sym {
                    id,
                    name: name.unwrap_or_default(),
                    qualified_name: r.get(2)?,
                    kind: r.get(3)?,
                    file,
                    start_line: r.get(5)?,
                    end_line: r.get(6)?,
                }),
                _ => None,
            })
        })?;
        rows.collect()
    })()
    .map_err(|e| format!("FALLBACK: sqlite symbols: {e}"))?;
    let mut syms = Vec::with_capacity(symbols.len());
    for s in symbols {
        syms.push(s.ok_or_else(|| "FALLBACK: NULL id/file in symbols".to_string())?);
    }
    let root = PathBuf::from(meta.get("source_root").and_then(Value::as_str).unwrap_or(""));
    let mut ctx = Ctx {
        slug,
        root,
        db,
        files: all_files.clone(),
        all_files,
        symbols: syms,
        texts: RefCell::new(HashMap::new()),
        imports: RefCell::new(None),
    };
    let prefix = match args.get("path_prefix") {
        Some(v) if super::util::truthy(v) => match v {
            Value::String(s) => s.trim().trim_matches('/').to_string(),
            _ => return fallback("non-string path_prefix"),
        },
        _ => String::new(),
    };
    if !prefix.is_empty() {
        let under = |f: &str| f == prefix || f.starts_with(&format!("{prefix}/"));
        ctx.files.retain(|f| under(f));
        ctx.symbols.retain(|s| under(&s.file));
    }
    Ok(Loaded::Ctx(ctx))
}

impl Ctx {
    pub fn text(&self, rel: &str) -> Option<Rc<String>> {
        if let Some(t) = self.texts.borrow().get(rel) {
            return t.clone();
        }
        let t = read_text(&self.root.join(rel)).map(Rc::new);
        self.texts.borrow_mut().insert(rel.to_string(), t.clone());
        t
    }

    pub fn candidates(&self, needle: &str) -> Vec<String> {
        text_candidates(&self.db, &self.root, &self.files, needle)
    }

    pub fn defs_named(&self, name: &str) -> Vec<&Sym> {
        self.symbols.iter().filter(|s| s.simple() == name).collect()
    }

    /// Import tokens per file; FALLBACK when the table is unreadable (Python would re-extract).
    pub fn imports(&self) -> Result<Rc<ImportMap>, String> {
        if let Some(i) = self.imports.borrow().as_ref() {
            return Ok(i.clone());
        }
        let conn = open_ro(&self.db).map_err(|e| format!("FALLBACK: sqlite open: {e}"))?;
        let rows: Vec<(Option<String>, Option<String>)> = (|| -> rusqlite::Result<_> {
            let mut st = conn.prepare("SELECT src_file, token FROM imports")?;
            let r = st.query_map([], |r| Ok((r.get(0)?, r.get(1)?)))?;
            r.collect()
        })()
        .map_err(|e| format!("FALLBACK: imports table: {e}"))?;
        let mut out = ImportMap::new();
        for (s, t) in rows {
            match (s, t) {
                (Some(s), Some(t)) => {
                    out.entry(s).or_default().insert(t);
                }
                _ => return fallback("NULL in imports"),
            }
        }
        let rc = Rc::new(out);
        *self.imports.borrow_mut() = Some(rc.clone());
        Ok(rc)
    }

    /// True when the (optional) SCIP table has rows for `column = value`.
    pub fn scip_has(&self, column: &str, value: &str) -> bool {
        let Ok(conn) = open_ro(&self.db) else { return false };
        let sql = format!("SELECT 1 FROM scip_occ WHERE {column} = ?1 LIMIT 1");
        conn.query_row(&sql, [value], |_| Ok(())).optional().ok().flatten().is_some()
    }
}

fn current_digest(p: &Path) -> Option<String> {
    let f = std::fs::File::open(p).ok()?;
    let mut buf = Vec::new();
    f.take(MAX_FILE_BYTES as u64 + 1).read_to_end(&mut buf).ok()?;
    if buf.len() > MAX_FILE_BYTES || buf[..buf.len().min(2048)].contains(&0) {
        return None;
    }
    Some(format!("{:x}", Sha256::digest(&buf)))
}

/// `_text_candidates`: keep files that may contain `needle`.
pub fn text_candidates(db: &Path, root: &Path, files: &[String], needle: &str) -> Vec<String> {
    let low = needle.to_lowercase();
    if low.chars().count() < 3 || files.is_empty() || !db.is_file() {
        return files.to_vec();
    }
    let run = || -> rusqlite::Result<Option<(HashMap<String, String>, HashSet<String>)>> {
        let conn = open_ro(db)?;
        let ready = conn
            .query_row("SELECT 1 FROM sqlite_master WHERE type='table' AND name='content_fts'", [], |_| Ok(()))
            .optional()?
            .is_some();
        if !ready {
            return Ok(None);
        }
        let mut st = conn.prepare("SELECT path, digest FROM file_digests")?;
        let digests: HashMap<String, String> =
            st.query_map([], |r| Ok((r.get::<_, String>(0)?, r.get::<_, String>(1)?)))?.collect::<Result<_, _>>()?;
        let phrase = format!("\"{}\"", low.replace('"', "\"\""));
        let mut st = conn.prepare("SELECT path FROM content_fts WHERE content_fts MATCH ?1")?;
        let matched: HashSet<String> = st.query_map([phrase], |r| r.get::<_, String>(0))?.collect::<Result<_, _>>()?;
        Ok(Some((digests, matched)))
    };
    let Ok(Some((digests, matched))) = run() else { return files.to_vec() };
    files
        .iter()
        .filter(|rel| match digests.get(rel.as_str()) {
            None => true,
            Some(d) => matched.contains(rel.as_str()) || current_digest(&root.join(rel)).as_deref() != Some(d.as_str()),
        })
        .cloned()
        .collect()
}

pub struct Impacted {
    pub file: String,
    pub references: usize,
    pub defines: bool,
    pub importer: bool,
}

/// `dispatch_action("get_blast_radius", {repo: slug, symbol})` over the SQLite path.
pub fn blast_radius(env: &Env, ctx: &Ctx, sym_name: &str) -> Result<Vec<Impacted>, String> {
    // Python re-resolves the slug by name; only an exact `<slug>.meta.json` is guaranteed to match.
    if !env.index_dir.join(format!("{}.meta.json", ctx.slug)).is_file() {
        return fallback("slug does not match meta file");
    }
    let conn = open_ro(&ctx.db).map_err(|e| format!("FALLBACK: sqlite open: {e}"))?;
    let def_files: HashSet<String> = (|| -> rusqlite::Result<_> {
        let mut st = conn.prepare("SELECT DISTINCT file FROM symbols WHERE name = ?1")?;
        let r = st.query_map([sym_name], |r| r.get::<_, Option<String>>(0))?;
        Ok(r.collect::<Result<Vec<_>, _>>()?.into_iter().map(|f| f.unwrap_or_else(|| "None".into())).collect())
    })()
    .map_err(|e| format!("FALLBACK: blast defs: {e}"))?;
    let mut tokens: BTreeSet<String> = BTreeSet::new();
    tokens.insert(sym_name.to_string());
    for df in &def_files {
        let st = stem(df);
        if !matches!(st, "__init__" | "index" | "mod" | "main") {
            tokens.insert(st.to_string());
        }
    }
    let importers: HashSet<String> = (|| -> rusqlite::Result<HashSet<String>> {
        let q = vec!["?"; tokens.len()].join(",");
        let mut st = conn.prepare(&format!("SELECT DISTINCT src_file FROM imports WHERE token IN ({q})"))?;
        let rows = st.query_map(rusqlite::params_from_iter(tokens.iter()), |r| r.get::<_, Option<String>>(0))?;
        Ok(rows.filter_map(|r| r.ok().flatten()).filter(|s| !s.is_empty()).collect())
    })()
    .unwrap_or_default();
    let has_graph = !importers.is_empty();
    let esc = regex::escape(sym_name);
    let pat = regex::Regex::new(&format!(r"\b{esc}\b")).map_err(|e| format!("FALLBACK: regex: {e}"))?;
    let call_pat =
        regex::Regex::new(&format!(r"(?:\.|::|\b){esc}\s*\(")).map_err(|e| format!("FALLBACK: regex: {e}"))?;
    let mut out: Vec<Impacted> = Vec::new();
    for rel in text_candidates(&ctx.db, &ctx.root, &ctx.all_files, sym_name) {
        let is_def = def_files.contains(&rel);
        let is_imp = importers.contains(&rel);
        let Some(text) = read_text(&ctx.root.join(&rel)) else { continue };
        let count = pat.find_iter(&text).count();
        if count == 0 {
            continue;
        }
        if has_graph && !is_def && !is_imp && !call_pat.is_match(&text) {
            continue;
        }
        out.push(Impacted { file: rel, references: count, defines: is_def, importer: is_imp });
    }
    out.sort_by(|a, b| {
        (!a.defines, !a.importer, std::cmp::Reverse(a.references)).cmp(&(!b.defines, !b.importer, std::cmp::Reverse(b.references)))
    });
    out.truncate(30);
    Ok(out)
}
