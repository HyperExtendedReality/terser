//! Python-compatibility helpers for the graph handlers: line splitting, path
//! arithmetic, `str()`/`int()` coercion of JSON args, identifier regexes.
use crate::registry::Args;
use regex::Regex;
use serde_json::Value;
use std::sync::OnceLock;

pub fn fallback<T>(why: &str) -> Result<T, String> {
    Err(format!("FALLBACK: {why}"))
}

pub const GENERIC_STEMS: [&str; 5] = ["__init__", "index", "mod", "main", "lib"];

pub fn is_generic_stem(s: &str) -> bool {
    GENERIC_STEMS.contains(&s)
}

/// Mirrors `index_live.SOURCE_EXTENSIONS`.
pub const CODE_EXTS: &[&str] = &[
    ".py", ".js", ".jsx", ".ts", ".tsx", ".mjs", ".cjs", ".go", ".rs", ".java", ".kt", ".kts", ".cs", ".cpp", ".cc",
    ".cxx", ".c", ".h", ".hpp", ".rb", ".php", ".swift", ".scala", ".lua", ".dart", ".zig", ".gd", ".sql", ".ex",
    ".exs", ".erl", ".hrl", ".hs", ".ml", ".mli", ".fs", ".fsx", ".clj", ".cljs", ".cljc", ".lisp", ".el", ".scm",
    ".r", ".jl", ".nim", ".cr", ".sol", ".proto", ".graphql", ".gql", ".tf", ".hcl", ".sh", ".bash", ".zsh", ".ps1",
    ".psm1", ".pl", ".pm", ".groovy", ".gradle", ".hx", ".d", ".pas", ".pp", ".f90", ".f95", ".vue", ".svelte", ".mm",
    ".elm", ".vb", ".cmake", ".m", ".cu", ".cuh", ".hlsl", ".glsl", ".wgsl", ".v", ".sv", ".vhd", ".vhdl", ".odin",
    ".mojo",
];

pub fn lang_family(ext_lower: &str) -> String {
    let fam = match ext_lower {
        ".py" => "py",
        ".js" | ".jsx" | ".ts" | ".tsx" | ".mjs" | ".cjs" => "js",
        ".c" | ".h" | ".cpp" | ".cc" | ".cxx" | ".hpp" => "c",
        ".kt" | ".kts" => "kt",
        other => return other.to_string(),
    };
    fam.to_string()
}

pub fn ident_re() -> &'static Regex {
    static RE: OnceLock<Regex> = OnceLock::new();
    RE.get_or_init(|| Regex::new(r"[A-Za-z_$][\w$]*").unwrap())
}

pub fn call_re() -> &'static Regex {
    static RE: OnceLock<Regex> = OnceLock::new();
    RE.get_or_init(|| Regex::new(r"([A-Za-z_$][\w$]*)\s*\(").unwrap())
}

/// `Foo.bar` -> `bar`, `a::b` -> `b`, `Vec<T>` -> `Vec`.
pub fn simple_name(name: &str) -> String {
    let base = name.split('<').next().unwrap_or("");
    ident_re().find_iter(base).last().map(|m| m.as_str().to_string()).unwrap_or_default()
}

pub fn is_word(c: char) -> bool {
    c.is_alphanumeric() || c == '_'
}

/// Whole-word containment equivalent to `(?<![\w$])name(?![\w$])`.
pub fn word_match(line: &str, name: &str) -> bool {
    if name.is_empty() {
        return false;
    }
    line.match_indices(name).any(|(i, m)| {
        let before = line[..i].chars().next_back();
        let after = line[i + m.len()..].chars().next();
        !before.is_some_and(|c| is_word(c) || c == '$') && !after.is_some_and(|c| is_word(c) || c == '$')
    })
}

pub fn is_test_path(rel: &str) -> bool {
    let low = rel.to_lowercase();
    let parts: Vec<&str> = low.split('/').collect();
    let name = parts.last().copied().unwrap_or("");
    let dirs = &parts[..parts.len().saturating_sub(1)];
    let st = stem(name);
    dirs.iter().any(|p| matches!(*p, "test" | "tests" | "__tests__" | "spec"))
        || name.starts_with("test_")
        || st.ends_with("_test")
        || st.ends_with("_spec")
        || name.contains(".test.")
        || name.contains(".spec.")
}

/// `str.splitlines()` over text whose `\r` was already normalised away.
pub fn py_splitlines(text: &str) -> Vec<&str> {
    let mut out = Vec::new();
    let mut start = 0;
    let mut it = text.char_indices().peekable();
    while let Some((i, c)) = it.next() {
        if matches!(c, '\n' | '\r' | '\x0b' | '\x0c' | '\x1c' | '\x1d' | '\x1e' | '\u{85}' | '\u{2028}' | '\u{2029}') {
            out.push(&text[start..i]);
            let mut end = i + c.len_utf8();
            if c == '\r' {
                if let Some(&(j, '\n')) = it.peek() {
                    it.next();
                    end = j + 1;
                }
            }
            start = end;
        }
    }
    if start < text.len() {
        out.push(&text[start..]);
    }
    out
}

/// `Path.read_text(encoding="utf-8", errors="replace")`: universal newlines.
pub fn read_text(path: &std::path::Path) -> Option<String> {
    let bytes = std::fs::read(path).ok()?;
    let s = String::from_utf8_lossy(&bytes);
    if s.contains('\r') {
        Some(s.replace("\r\n", "\n").replace('\r', "\n"))
    } else {
        Some(s.into_owned())
    }
}

// ---- posix-style path helpers (index paths always use `/`) ----

pub fn name(p: &str) -> &str {
    p.trim_end_matches('/').rsplit('/').next().unwrap_or("")
}

pub fn suffix(p: &str) -> &str {
    let n = name(p);
    match n.rfind('.') {
        Some(i) if i > 0 && i + 1 < n.len() => &n[i..],
        _ => "",
    }
}

pub fn stem(p: &str) -> &str {
    let n = name(p);
    &n[..n.len() - suffix(p).len()]
}

/// `str(Path(p).parent)`.
pub fn parent(p: &str) -> String {
    let t = p.trim_end_matches('/');
    match t.rfind('/') {
        Some(0) => "/".to_string(),
        Some(i) => t[..i].to_string(),
        None => ".".to_string(),
    }
}

/// `Path(p).parent.name`.
pub fn parent_name(p: &str) -> String {
    let par = parent(p);
    if par == "." || par == "/" {
        String::new()
    } else {
        name(&par).to_string()
    }
}

/// Stem, or the directory name for `__init__`/`index`-style files.
pub fn file_key(rel: &str) -> String {
    let st = stem(rel);
    let pn = parent_name(rel);
    if is_generic_stem(st) && !pn.is_empty() {
        pn
    } else {
        st.to_string()
    }
}

// ---- Python truthiness / str() / int() over JSON args ----

pub fn truthy(v: &Value) -> bool {
    match v {
        Value::Null => false,
        Value::Bool(b) => *b,
        Value::Number(n) => n.as_f64().map(|f| f != 0.0).unwrap_or(true),
        Value::String(s) => !s.is_empty(),
        Value::Array(a) => !a.is_empty(),
        Value::Object(o) => !o.is_empty(),
    }
}

fn py_str(v: &Value) -> Result<String, String> {
    match v {
        Value::String(s) => Ok(s.clone()),
        Value::Bool(true) => Ok("True".into()),
        Value::Number(n) if n.is_i64() || n.is_u64() => Ok(n.to_string()),
        _ => fallback("non-string argument"),
    }
}

/// `str(args.get(k1) or args.get(k2) or ... or "")`, unstripped.
pub fn arg_str(args: &Args, keys: &[&str]) -> Result<String, String> {
    for k in keys {
        if let Some(v) = args.get(*k) {
            if truthy(v) {
                return py_str(v);
            }
        }
    }
    Ok(String::new())
}

pub enum PyInt {
    Val(i64),
    /// Python would raise ValueError/TypeError.
    Invalid,
}

/// `int(args.get(key) or default)`.
pub fn arg_int(args: &Args, key: &str, default: i64) -> Result<PyInt, String> {
    let v = match args.get(key) {
        Some(v) if truthy(v) => v,
        _ => return Ok(PyInt::Val(default)),
    };
    match v {
        Value::Bool(_) => Ok(PyInt::Val(1)),
        Value::Number(n) => {
            if let Some(i) = n.as_i64() {
                Ok(PyInt::Val(i))
            } else if n.is_u64() {
                Ok(PyInt::Val(i64::MAX))
            } else {
                match n.as_f64() {
                    Some(f) if f.is_finite() => Ok(PyInt::Val(f.trunc().clamp(i64::MIN as f64, i64::MAX as f64) as i64)),
                    _ => fallback("odd number"),
                }
            }
        }
        Value::String(s) => {
            let t = s.trim();
            if let Ok(i) = t.parse::<i64>() {
                return Ok(PyInt::Val(i));
            }
            let digits = t.strip_prefix(['+', '-']).unwrap_or(t);
            if !digits.is_empty() && digits.bytes().all(|b| b.is_ascii_digit()) {
                return Ok(PyInt::Val(if t.starts_with('-') { i64::MIN } else { i64::MAX }));
            }
            if !t.is_ascii() || t.contains('_') {
                return fallback("exotic int string");
            }
            Ok(PyInt::Invalid)
        }
        _ => Ok(PyInt::Invalid),
    }
}
