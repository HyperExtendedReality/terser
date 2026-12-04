//! Index directory, repo slug and repo resolution (port of `index_dir`, `_repo_slug`,
//! `normalize_workspace`, `_resolve_repo_slug`, `repo_slug_for_path`).
use serde_json::{Map, Value};
use sha2::{Digest, Sha256};
use std::path::{Path, PathBuf};

pub fn env_trim(key: &str) -> String {
    std::env::var(key).unwrap_or_default().trim().to_string()
}

pub fn home_dir() -> PathBuf {
    let key = if cfg!(windows) { "USERPROFILE" } else { "HOME" };
    let v = std::env::var(key).or_else(|_| std::env::var("HOME")).unwrap_or_default();
    PathBuf::from(v)
}

pub fn expanduser(s: &str) -> PathBuf {
    if s == "~" {
        return home_dir();
    }
    if let Some(rest) = s.strip_prefix("~/").or_else(|| s.strip_prefix("~\\")) {
        return home_dir().join(rest);
    }
    PathBuf::from(s)
}

pub fn state_home() -> PathBuf {
    let raw = env_trim("TERSER_HOME");
    if !raw.is_empty() {
        return expanduser(&raw);
    }
    home_dir().join(".terser")
}

pub fn index_dir() -> PathBuf {
    let raw = env_trim("TERSER_INDEX_PATH");
    if !raw.is_empty() {
        return expanduser(&raw);
    }
    state_home().join("code-index")
}

/// `\\?\C:\x` -> `C:\x` (Rust canonicalize adds the verbatim prefix; Python does not).
pub fn strip_verbatim(p: PathBuf) -> PathBuf {
    let s = p.to_string_lossy().to_string();
    if let Some(rest) = s.strip_prefix(r"\\?\UNC\") {
        return PathBuf::from(format!(r"\\{rest}"));
    }
    if let Some(rest) = s.strip_prefix(r"\\?\") {
        return PathBuf::from(rest);
    }
    p
}

pub fn realpath(p: &Path) -> PathBuf {
    match std::fs::canonicalize(p) {
        Ok(c) => strip_verbatim(c),
        Err(_) => p.to_path_buf(),
    }
}

/// `Path(x).resolve()` for a possibly-relative directory.
pub fn resolve_dir(raw: &str) -> PathBuf {
    let p = expanduser(raw);
    let abs = if p.is_absolute() {
        p
    } else {
        std::env::current_dir().unwrap_or_default().join(p)
    };
    realpath(&abs)
}

fn percent_decode(s: &str) -> String {
    let b = s.as_bytes();
    let mut out = Vec::with_capacity(b.len());
    let mut i = 0;
    while i < b.len() {
        if b[i] == b'%' && i + 2 < b.len() {
            let h = std::str::from_utf8(&b[i + 1..i + 3]).ok().and_then(|x| u8::from_str_radix(x, 16).ok());
            if let Some(v) = h {
                out.push(v);
                i += 3;
                continue;
            }
        }
        out.push(b[i]);
        i += 1;
    }
    String::from_utf8_lossy(&out).to_string()
}

pub fn normalize_workspace(raw: &str) -> String {
    let mut text = raw.trim().to_string();
    if text.is_empty() {
        return String::new();
    }
    if let Some(r) = text.strip_prefix("file://") {
        text = r.to_string();
    }
    if text.contains('%') {
        text = percent_decode(&text);
    }
    let c: Vec<char> = text.chars().collect();
    if c.len() >= 3 && c[0] == '/' && c[2] == ':' && c[1].is_alphabetic() {
        text = c[1..].iter().collect();
    }
    if Path::new(&text).exists() {
        text = realpath(Path::new(&text)).to_string_lossy().to_string();
    }
    text = text.replace('\\', "/");
    while text.ends_with('/') {
        text.pop();
    }
    let c: Vec<char> = text.chars().collect();
    if cfg!(windows) || (c.len() >= 2 && c[1] == ':') {
        text.to_lowercase()
    } else {
        text
    }
}

pub fn sha256_hex(data: &[u8]) -> String {
    let d = Sha256::digest(data);
    let mut s = String::with_capacity(64);
    for b in d {
        s.push_str(&format!("{b:02x}"));
    }
    s
}

pub fn repo_slug(root: &Path) -> String {
    let norm = normalize_workspace(&root.to_string_lossy());
    let name = root.file_name().map(|n| n.to_string_lossy().to_string()).unwrap_or_default();
    let mut base = String::new();
    let mut prev_dash = false;
    for ch in name.chars() {
        if ch.is_ascii_alphanumeric() || ch == '_' || ch == '-' {
            base.push(ch);
            prev_dash = false;
        } else if !prev_dash {
            base.push('-');
            prev_dash = true;
        }
    }
    let base = base.trim_matches('-').to_string();
    let base = if base.is_empty() { "repo".to_string() } else { base };
    format!("{}-{}", base, &sha256_hex(norm.as_bytes())[..8])
}

pub fn db_path(slug: &str) -> PathBuf {
    index_dir().join(format!("{slug}.db"))
}

pub fn meta_path(slug: &str) -> PathBuf {
    index_dir().join(format!("{slug}.meta.json"))
}

/// Sorted like Python's `sorted(Path.glob(...))` (case-folded on Windows).
pub fn glob_suffix(dir: &Path, suffix: &str) -> Vec<PathBuf> {
    let mut v: Vec<PathBuf> = match std::fs::read_dir(dir) {
        Ok(rd) => rd
            .filter_map(|e| e.ok())
            .map(|e| e.path())
            .filter(|p| {
                p.file_name()
                    .map(|n| n.to_string_lossy().ends_with(suffix))
                    .unwrap_or(false)
            })
            .collect(),
        Err(_) => vec![],
    };
    v.sort_by_key(|p| {
        let n = p.file_name().map(|n| n.to_string_lossy().to_string()).unwrap_or_default();
        if cfg!(windows) {
            n.to_lowercase()
        } else {
            n
        }
    });
    v
}

pub fn fname(p: &Path) -> String {
    p.file_name().map(|n| n.to_string_lossy().to_string()).unwrap_or_default()
}

pub fn read_meta(p: &Path) -> Option<Map<String, Value>> {
    let txt = std::fs::read_to_string(p).ok()?;
    match serde_json::from_str::<Value>(&txt).ok()? {
        Value::Object(m) => Some(m),
        _ => None,
    }
}

pub fn truthy(v: Option<&Value>) -> bool {
    match v {
        None | Some(Value::Null) => false,
        Some(Value::Bool(b)) => *b,
        Some(Value::Number(n)) => n.as_f64().map(|f| f != 0.0).unwrap_or(true),
        Some(Value::String(s)) => !s.is_empty(),
        Some(Value::Array(a)) => !a.is_empty(),
        Some(Value::Object(o)) => !o.is_empty(),
    }
}

fn meta_str(m: &Map<String, Value>, k: &str) -> String {
    match m.get(k) {
        Some(Value::String(s)) => s.clone(),
        _ => String::new(),
    }
}

pub fn meta_slug(m: &Map<String, Value>, file_name: &str) -> String {
    let r = meta_str(m, "repo");
    if r.is_empty() {
        file_name.trim_end_matches(".meta.json").to_string()
    } else {
        r
    }
}

/// `Ok(Some((slug, meta)))`, `Ok(None)` when nothing matches, `Err(msg)` for the ambiguity error.
pub fn resolve_repo_slug(repo: &str) -> Result<Option<(String, Map<String, Value>)>, String> {
    let idir = index_dir();
    if !idir.is_dir() {
        return Ok(None);
    }
    if repo.is_empty() {
        let norm_cwd = normalize_workspace(&std::env::current_dir().unwrap_or_default().to_string_lossy());
        let mut all: Vec<(String, Map<String, Value>)> = vec![];
        for mp in glob_suffix(&idir, ".meta.json") {
            if let Some(m) = read_meta(&mp) {
                if meta_str(&m, "source_root").is_empty() {
                    continue;
                }
                all.push((meta_slug(&m, &fname(&mp)), m));
            }
        }
        let mut best: Option<(String, Map<String, Value>)> = None;
        for (slug, m) in &all {
            let raw = meta_str(m, "source_root");
            let sr = normalize_workspace(&raw);
            if !sr.is_empty() && (norm_cwd == sr || norm_cwd.starts_with(&format!("{sr}/"))) {
                let better = match &best {
                    None => true,
                    Some((_, bm)) => raw.chars().count() > meta_str(bm, "source_root").chars().count(),
                };
                if better {
                    best = Some((slug.clone(), m.clone()));
                }
            }
        }
        if best.is_some() {
            return Ok(best);
        }
        if all.len() == 1 {
            return Ok(all.into_iter().next());
        }
        return Ok(None);
    }
    let low = repo.to_lowercase();
    let exact = idir.join(format!("{repo}.meta.json"));
    let mut candidates: Vec<PathBuf> = if exact.is_file() { vec![exact] } else { vec![] };
    if candidates.is_empty() {
        let mut casefold = vec![];
        for p in glob_suffix(&idir, ".meta.json") {
            let slug = fname(&p).trim_end_matches(".meta.json").to_string();
            if slug.to_lowercase() == low {
                casefold.push(p);
            } else if slug.to_lowercase().starts_with(&format!("{low}-")) {
                candidates.push(p);
            }
        }
        if !casefold.is_empty() {
            candidates = casefold;
        }
    }
    let mut valid = vec![];
    for mp in candidates {
        if let Some(m) = read_meta(&mp) {
            if !meta_str(&m, "source_root").is_empty() {
                valid.push((meta_slug(&m, &fname(&mp)), m));
            }
        }
    }
    if valid.len() > 1 {
        let mut names: Vec<String> = valid.iter().map(|(s, _)| s.clone()).collect();
        names.sort();
        let more = if names.len() > 20 { " (more omitted)" } else { "" };
        names.truncate(20);
        return Err(format!(
            "Ambiguous repository `{repo}`; use an exact repository ID: {}{more}",
            names.join(", ")
        ));
    }
    Ok(valid.into_iter().next())
}

/// Slug of the indexed repo whose source root contains `path`; empty when none.
pub fn repo_slug_for_path(path: &str) -> String {
    let idir = index_dir();
    let target = normalize_workspace(path);
    if target.is_empty() || !idir.is_dir() {
        return String::new();
    }
    let mut best = (String::new(), 0usize);
    for mp in glob_suffix(&idir, ".meta.json") {
        let Some(m) = read_meta(&mp) else { continue };
        let sr = normalize_workspace(&meta_str(&m, "source_root"));
        let n = sr.chars().count();
        if !sr.is_empty() && (target == sr || target.starts_with(&format!("{sr}/"))) && n > best.1 {
            best = (meta_slug(&m, &fname(&mp)), n);
        }
    }
    best.0
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn slug_shape() {
        let s = repo_slug(Path::new("/tmp/My Repo!"));
        assert!(s.starts_with("My-Repo-"), "{s}");
        assert_eq!(s.len(), "My-Repo-".len() + 8);
    }

    #[test]
    fn percent_decoding() {
        assert_eq!(percent_decode("a%20b%2"), "a b%2");
    }
}
