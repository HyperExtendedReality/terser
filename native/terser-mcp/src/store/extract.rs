//! Symbol/import extraction. Native ports of `_extract_generic_symbols`,
//! `_find_block_end_line`, `_extract_imports`; Python files go through `pyextract`.
//! Tree-sitter extraction stays in the Python engine (see `needs_tree_sitter`).
use regex::Regex;
use std::collections::{BTreeSet, HashMap};
use std::sync::OnceLock;

#[derive(Clone, Debug, PartialEq)]
pub struct Sym {
    pub id: String,
    pub name: String,
    pub qualified_name: String,
    pub kind: String,
    pub file: String,
    pub start_line: i64,
    pub end_line: i64,
    pub signature: String,
    pub doc: String,
}

impl Sym {
    pub fn to_json(&self) -> serde_json::Value {
        serde_json::json!({
            "id": self.id, "name": self.name, "qualified_name": self.qualified_name,
            "kind": self.kind, "file": self.file, "start_line": self.start_line,
            "end_line": self.end_line, "signature": self.signature, "doc": self.doc,
        })
    }
}

pub fn ext_of(rel: &str) -> String {
    let name = rel.rsplit('/').next().unwrap_or(rel);
    match name.rfind('.') {
        Some(i) if i > 0 && i + 1 <= name.len() => name[i..].to_lowercase(),
        _ => String::new(),
    }
}

/// Python `str.splitlines()`.
pub fn py_splitlines(s: &str) -> Vec<&str> {
    let mut out = vec![];
    let mut start = 0;
    let b = s.as_bytes();
    let mut it = s.char_indices().peekable();
    while let Some((i, c)) = it.next() {
        let brk = matches!(
            c,
            '\n' | '\r' | '\u{0b}' | '\u{0c}' | '\u{1c}' | '\u{1d}' | '\u{1e}' | '\u{85}' | '\u{2028}' | '\u{2029}'
        );
        if brk {
            out.push(&s[start..i]);
            let mut next = i + c.len_utf8();
            if c == '\r' && next < b.len() && b[next] == b'\n' {
                it.next();
                next += 1;
            }
            start = next;
        }
    }
    if start < s.len() {
        out.push(&s[start..]);
    }
    out
}

pub fn take_chars(s: &str, n: usize) -> String {
    s.chars().take(n).collect()
}

const BRACE_EXTS: &[&str] = &[
    ".js", ".jsx", ".ts", ".tsx", ".mjs", ".cjs", ".go", ".rs", ".java", ".kt", ".kts", ".cs", ".cpp", ".cc",
    ".cxx", ".c", ".h", ".hpp", ".php", ".swift", ".scala", ".dart", ".zig", ".sol", ".proto", ".graphql",
    ".gql", ".tf", ".hcl", ".groovy", ".gradle", ".hx", ".d", ".r", ".pl", ".pm", ".sh", ".bash", ".zsh",
    ".ps1", ".psm1", ".vue", ".svelte", ".mm", ".cu", ".cuh", ".hlsl", ".glsl", ".wgsl", ".odin", ".m",
];
const INDENT_EXTS: &[&str] = &[".gd", ".nim", ".fs", ".fsx", ".elm", ".hs", ".mojo"];
const END_KW_EXTS: &[&str] = &[".rb", ".lua", ".jl", ".cr"];
const DO_END_EXTS: &[&str] = &[".ex", ".exs"];

/// Extensions the Python engine parses with tree-sitter when `tree_sitter_language_pack` exists.
pub const TS_EXTS: &[&str] = &[
    ".js", ".jsx", ".mjs", ".cjs", ".ts", ".tsx", ".go", ".rs", ".java", ".kt", ".kts", ".cs", ".c", ".h",
    ".cpp", ".cc", ".cxx", ".hpp", ".rb", ".php", ".swift", ".scala", ".lua",
];

pub fn needs_tree_sitter(rel: &str) -> bool {
    TS_EXTS.contains(&ext_of(rel).as_str())
}

struct BlockRes {
    end_open: Regex,
    end_close: Regex,
    do_open: Regex,
}

fn block_res() -> &'static BlockRes {
    static R: OnceLock<BlockRes> = OnceLock::new();
    R.get_or_init(|| BlockRes {
        end_open: Regex::new(r"\b(?:def|class|module|function|if|unless|for|while|until|begin|case|do)\b").unwrap(),
        end_close: Regex::new(r"\bend\b").unwrap(),
        do_open: Regex::new(r"\bdo\b|\bfn\b").unwrap(),
    })
}

fn indent_width(s: &str) -> usize {
    s.chars().take_while(|c| *c == ' ' || *c == '\t').count()
}

/// Remove `(['"]).*?\1` spans (non-greedy, per quote kind) like the Python `re.sub`.
fn strip_quoted(line: &str) -> String {
    let c: Vec<char> = line.chars().collect();
    let mut out = String::new();
    let mut i = 0;
    while i < c.len() {
        if c[i] == '\'' || c[i] == '"' {
            if let Some(off) = c[i + 1..].iter().position(|x| *x == c[i]) {
                i = i + 1 + off + 1;
                continue;
            }
        }
        out.push(c[i]);
        i += 1;
    }
    out
}

fn cut_comment(line: &str) -> String {
    let h = line.find('#');
    let d = line.find("--");
    let cut = match (h, d) {
        (Some(a), Some(b)) => Some(a.min(b)),
        (a, b) => a.or(b),
    };
    match cut {
        Some(i) => line[..i].to_string(),
        None => line.to_string(),
    }
}

/// 1-based end line for non-Python symbols (`_find_block_end_line`).
pub fn find_block_end_line(lines: &[&str], start_idx: usize, ext: &str, max_scan: usize) -> i64 {
    let total = lines.len();
    let limit = total.min(start_idx + max_scan);
    if BRACE_EXTS.contains(&ext) {
        let mut depth: i64 = 0;
        let mut seen_open = false;
        let mut in_block_comment = false;
        for i in start_idx..limit {
            let ln: Vec<char> = lines[i].chars().collect();
            let n = ln.len();
            let mut j = 0;
            let mut quote: Option<char> = None;
            while j < n {
                let ch = ln[j];
                let nxt = if j + 1 < n { ln[j + 1] } else { '\0' };
                if in_block_comment {
                    if ch == '*' && nxt == '/' {
                        in_block_comment = false;
                        j += 2;
                        continue;
                    }
                    j += 1;
                    continue;
                }
                if let Some(q) = quote {
                    if ch == '\\' {
                        j += 2;
                        continue;
                    }
                    if ch == q {
                        quote = None;
                    }
                    j += 1;
                    continue;
                }
                if ch == '/' && nxt == '/' {
                    break;
                }
                if ch == '/' && nxt == '*' {
                    in_block_comment = true;
                    j += 2;
                    continue;
                }
                if ch == '\'' || ch == '"' || ch == '`' {
                    quote = Some(ch);
                    j += 1;
                    continue;
                }
                if ch == '{' {
                    depth += 1;
                    seen_open = true;
                } else if ch == '}' {
                    if seen_open {
                        depth -= 1;
                        if depth <= 0 {
                            return i as i64 + 1;
                        }
                    }
                } else if ch == ';' && !seen_open && i >= start_idx {
                    return i as i64 + 1;
                }
                j += 1;
            }
        }
        return total.min(start_idx + 40) as i64;
    }
    if INDENT_EXTS.contains(&ext) {
        let base = indent_width_py(lines[start_idx]);
        let mut end_i = start_idx;
        for i in start_idx + 1..limit {
            let s = lines[i].trim();
            if s.is_empty() || s.starts_with('#') {
                continue;
            }
            if indent_width_py(lines[i]) <= base {
                break;
            }
            end_i = i;
        }
        return end_i as i64 + 1;
    }
    if END_KW_EXTS.contains(&ext) || DO_END_EXTS.contains(&ext) {
        let r = block_res();
        let is_do = DO_END_EXTS.contains(&ext);
        let mut depth: i64 = 0;
        for i in start_idx..limit {
            let cleaned = cut_comment(&strip_quoted(lines[i]));
            let opens = if is_do {
                r.do_open
                    .find_iter(&cleaned)
                    .filter(|m| !(m.as_str() == "do" && cleaned[m.end()..].starts_with(':')))
                    .count()
            } else {
                r.end_open.find_iter(&cleaned).count()
            } as i64;
            if is_do && i == start_idx && opens == 0 {
                return i as i64 + 1;
            }
            depth += opens;
            depth -= r.end_close.find_iter(&cleaned).count() as i64;
            if i > start_idx && depth <= 0 {
                return i as i64 + 1;
            }
        }
        return total.min(start_idx + 40) as i64;
    }
    total.min(start_idx + 25) as i64
}

/// `len(line) - len(line.lstrip(" \t"))`
fn indent_width_py(s: &str) -> usize {
    indent_width(s)
}

struct Extra {
    ext: &'static str,
    rx: Regex,
    cu_guard: bool,
}

const CU_KEYWORDS: &[&str] = &["if", "for", "while", "switch", "return", "else", "do", "case"];

fn extras() -> &'static HashMap<&'static str, Vec<Extra>> {
    static E: OnceLock<HashMap<&'static str, Vec<Extra>>> = OnceLock::new();
    E.get_or_init(|| {
        let mut m: HashMap<&'static str, Vec<Extra>> = HashMap::new();
        let mut add = |exts: &'static str, ic: bool, pats: &[&str]| {
            for p in pats {
                let guard = p.contains("(?!(?:if|for|while|switch|return|else|do|case)");
                let src = if guard {
                    p.replace(r"(?!(?:if|for|while|switch|return|else|do|case)\b)", "")
                } else {
                    p.to_string()
                };
                let src = if ic { format!("(?i){src}") } else { src };
                let rx = Regex::new(&src).unwrap_or_else(|e| panic!("bad pattern {p}: {e}"));
                for ext in exts.split(' ') {
                    m.entry(ext).or_default().push(Extra { ext, rx: rx.clone(), cu_guard: guard });
                }
            }
        };
        add(".ex .exs", false, &[r"^\s*(?P<kind>defmodule|defprotocol|defimpl|defmacrop?|defp?|defstruct|defguardp?)\s+(?P<name>[A-Za-z_][\w.?!]*)"]);
        add(".erl .hrl", false, &[r"^(?P<name>[a-z]\w*)\s*\(.*\)\s*(?:when\s.*)?->", r"^-(?P<kind>record|type|spec)\s*\(\s*(?P<name>[a-z]\w*)"]);
        add(".hs", false, &[r"^(?P<kind>data|newtype|class|instance|type)\s+(?:\([^)]*\)\s*=>\s*)?(?P<name>[A-Z][\w']*)", r"^(?P<name>[a-z_][\w']*)\s*::"]);
        add(".ml .mli", false, &[r"^\s*(?P<kind>let(?: rec)?|and|module(?: type)?|type|val|class|exception)\s+(?P<name>[A-Za-z_][\w']*)"]);
        add(".fs .fsx", false, &[r"^\s*(?P<kind>let(?: rec| inline| private| mutable)*|member|type|module|exception)\s+(?:private\s+|internal\s+|this\.|_\.|__\.)?(?P<name>[A-Za-z_][\w']*)"]);
        add(".clj .cljs .cljc", false, &[r"^\s*\((?P<kind>defn-?|defmacro|defprotocol|defrecord|deftype|defmulti|defmethod|defonce|def|ns)\s+(?:\^\S+\s+)?(?P<name>[^\s()\[\]{}]+)"]);
        add(".lisp .el .scm", false, &[r"^\s*\((?P<kind>defun|defmacro|defvar|defparameter|defconst|defclass|defgeneric|defmethod|defstruct|define-syntax|define)\s+\(?(?P<name>[^\s()]+)"]);
        add(".r", false, &[r"^\s*(?P<name>[A-Za-z_.][\w.]*)\s*(?:<-|<<-|=)\s*(?P<kind>function)\b", r#"^\s*(?P<kind>setClass|setGeneric|R6Class)\s*\(\s*["'](?P<name>[\w.]+)"#]);
        add(".jl", false, &[r"^\s*(?:@\w+\s+)?(?P<kind>function|macro|struct|mutable struct|abstract type|primitive type|module|baremodule)\s+(?P<name>[A-Za-z_][\w!]*)", r"^\s*(?P<name>[A-Za-z_][\w!]*)\s*\([^)]*\)\s*=[^=]"]);
        add(".nim", false, &[r"^\s*(?P<kind>proc|func|method|iterator|template|macro|converter)\s+`?(?P<name>[A-Za-z_]\w*)", r"^\s*(?P<name>[A-Z]\w*)\*?\s*(?:\[[^\]]*\])?\s*=\s*(?:ref\s+|ptr\s+)?(?P<kind>object|enum|tuple|concept|distinct)"]);
        add(".cr", false, &[r"^\s*(?:private\s+|protected\s+|abstract\s+)*(?P<kind>def|class|struct|module|enum|macro|lib|annotation)\s+(?P<name>[A-Za-z_][\w.?!]*)"]);
        add(".sol", false, &[r"^\s*(?:abstract\s+)?(?P<kind>contract|library|interface|function|modifier|event|struct|enum|error)\s+(?P<name>[A-Za-z_]\w*)"]);
        add(".proto", false, &[r"^\s*(?P<kind>message|service|rpc|enum|extend)\s+(?P<name>[A-Za-z_][\w.]*)"]);
        add(".graphql .gql", false, &[r"^\s*(?:extend\s+)?(?P<kind>type|input|interface|enum|union|scalar|query|mutation|subscription|fragment|directive)\s+@?(?P<name>[A-Za-z_]\w*)"]);
        add(".tf .hcl", false, &[r#"^\s*(?P<kind>resource|data|module|variable|output|provider)\s+"(?P<name>[^"]+)"(?:\s+"(?P<sub>[^"]+)")?"#]);
        add(".sh .bash .zsh", false, &[r"^\s*(?P<kind>function)\s+(?P<name>[A-Za-z_][\w:.-]*)", r"^\s*(?P<name>[A-Za-z_][\w:.-]*)\s*\(\)\s*(?:\{|$)"]);
        add(".ps1 .psm1", true, &[r"^\s*(?P<kind>function|filter|class|enum|workflow|configuration)\s+(?P<name>[A-Za-z_][\w-]*)"]);
        add(".pl .pm", false, &[r"^\s*(?P<kind>sub|package)\s+(?P<name>[A-Za-z_][\w:]*)"]);
        add(".pas .pp", true, &[r"^\s*(?:class\s+)?(?P<kind>procedure|function|constructor|destructor|program|unit)\s+(?P<name>[A-Za-z_][\w.]*)", r"^\s*(?P<name>T[A-Za-z_]\w*)\s*=\s*(?P<kind>class|record|interface|object)\b"]);
        add(".f90 .f95", true, &[r"^\s*(?:pure\s+|elemental\s+|recursive\s+|impure\s+|module\s+)*(?:(?:integer|real|logical|character|complex|double precision|type\([^)]*\))\s+)?(?P<kind>subroutine|function|module|program|submodule)\s+(?P<name>[A-Za-z_]\w*)", r"^\s*(?P<kind>type)\s*(?:,[^:]*)?::\s*(?P<name>[A-Za-z_]\w*)"]);
        add(".mm .m", false, &[r"^\s*(?P<kind>@interface|@implementation|@protocol)\s+(?P<name>[A-Za-z_]\w*)", r"^[-+]\s*\([^)]*\)\s*(?P<name>[A-Za-z_]\w*)"]);
        add(".elm", false, &[r"^(?P<kind>type alias|type|port module|port|module)\s+(?P<name>[A-Za-z][\w.]*)", r"^(?P<name>[a-z]\w*)\s*:"]);
        add(".vb", true, &[r"^\s*(?:(?:Public|Private|Friend|Protected|Shared|Overrides|Overridable|MustOverride|NotOverridable|Async|Partial|ReadOnly|Static)\s+)*(?P<kind>Sub|Function|Class|Module|Structure|Interface|Enum|Property|Namespace)\s+(?P<name>[A-Za-z_]\w*)"]);
        add(".cmake", true, &[r"^\s*(?P<kind>function|macro)\s*\(\s*(?P<name>[\w-]+)"]);
        add(".cu .cuh .hlsl .glsl .wgsl", false, &[r"^\s*(?:(?:__global__|__device__|__host__|static|inline)\s+)*(?:[\w:<>]+\s+){1,3}\**(?!(?:if|for|while|switch|return|else|do|case)\b)(?P<name>[A-Za-z_]\w*)\s*\([^;]*$", r"^\s*(?P<kind>fn|struct)\s+(?P<name>[A-Za-z_]\w*)"]);
        add(".v .sv", false, &[r"^\s*(?P<kind>module|interface|package|class|function|task|program)\s+(?:automatic\s+|static\s+)?(?:[\w\[\]:]+\s+)?(?P<name>[A-Za-z_]\w*)\s*[(#;]"]);
        add(".vhd .vhdl", true, &[r"^\s*(?P<kind>entity|architecture|package|function|procedure|component)\s+(?:body\s+)?(?P<name>[A-Za-z_]\w*)"]);
        add(".odin", false, &[r"^\s*(?P<name>[A-Za-z_]\w*)\s*::\s*(?P<kind>proc|struct|enum|union)\b"]);
        add(".vue .svelte", false, &[r"^\s*(?:export\s+)?(?:default\s+)?(?:async\s+)?(?P<kind>function|class)\s+(?P<name>[A-Za-z_$][\w$]*)", r"^\s*(?:export\s+)?const\s+(?P<name>[A-Za-z_$][\w$]*)\s*=\s*(?:async\s*)?\([^)]*\)\s*=>"]);
        let _ = |e: &Extra| e.ext;
        m
    })
}

fn generic_re() -> &'static Regex {
    static R: OnceLock<Regex> = OnceLock::new();
    R.get_or_init(|| {
        Regex::new(concat!(
            r"^(?P<indent>[ \t]*)",
            r"(?:export\s+|default\s+|public\s+|private\s+|protected\s+|static\s+|async\s+|pub(?:\([^)]*\))?\s+|override\s+|virtual\s+|unsafe\s+)*",
            r"(?P<kind>class|interface|struct|enum|trait|impl|function|fn|func|def|type|module)\s+",
            r"(?P<name>[A-Za-z_][\w$.<>]*)"
        ))
        .unwrap()
    })
}

/// Regex/structural extractor (the non-tree-sitter branch of `_extract_generic_symbols`).
pub fn extract_generic(rel: &str, text: &str) -> Vec<Sym> {
    let lines = py_splitlines(text);
    let ext = ext_of(rel);
    let extra = extras().get(ext.as_str());
    let mut syms = vec![];
    for (i, line) in lines.iter().enumerate() {
        let idx = i + 1;
        let mut kind = String::new();
        let mut name = String::new();
        if let Some(list) = extra {
            for e in list {
                if let Some(c) = e.rx.captures(line) {
                    let mut n = c.name("name").map(|m| m.as_str().to_string()).unwrap_or_default();
                    if e.cu_guard && CU_KEYWORDS.contains(&n.as_str()) {
                        continue;
                    }
                    if let Some(sub) = c.name("sub") {
                        n = format!("{n}.{}", sub.as_str());
                    }
                    let k = c.name("kind").map(|m| m.as_str()).filter(|s| !s.is_empty()).unwrap_or("function");
                    kind = k.split_whitespace().last().unwrap_or("function").trim_start_matches('@').to_lowercase();
                    name = n;
                    break;
                }
            }
        }
        if name.is_empty() {
            let Some(c) = generic_re().captures(line) else { continue };
            kind = c["kind"].to_string();
            name = c["name"].to_string();
        }
        let end_line = find_block_end_line(&lines, idx - 1, &ext, 400);
        syms.push(Sym {
            id: format!("{rel}::{name}@{idx}"),
            name: name.clone(),
            qualified_name: name,
            kind,
            file: rel.to_string(),
            start_line: idx as i64,
            end_line,
            signature: take_chars(line.trim(), 160),
            doc: String::new(),
        });
    }
    syms
}

fn import_re() -> &'static Regex {
    static R: OnceLock<Regex> = OnceLock::new();
    R.get_or_init(|| {
        Regex::new(concat!(
            r#"(?m)^\s*(?:from\s+([\w.]+)\s+import\s+([\w,\s*]+)|import\s+([\w.,\s]+)|"#,
            r#"(?:import|export).*?from\s+['"]([^'"]+)['"]|require\(\s*['"]([^'"]+)['"]\s*\)|"#,
            r#"use\s+([\w:]+)|using\s+([\w.]+))"#
        ))
        .unwrap()
    })
}

fn split_tokens(g: &str, out: &mut BTreeSet<String>) {
    for tok in g.split(|c: char| matches!(c, '/' | '\\' | '.' | ':' | ',') || c.is_whitespace()) {
        if !tok.is_empty() && tok.chars().count() >= 2 && tok != "as" {
            out.insert(tok.to_string());
        }
    }
}

/// `_extract_imports` for non-Python files (and the Python syntax-error fallback).
pub fn extract_imports_regex(text: &str) -> BTreeSet<String> {
    let mut out = BTreeSet::new();
    for c in import_re().captures_iter(text) {
        for gi in 1..=7 {
            if let Some(g) = c.get(gi) {
                split_tokens(g.as_str(), &mut out);
            }
        }
    }
    out
}

/// `_extract_source`: symbols + import tokens for one file.
pub fn extract_source(rel: &str, text: &str) -> (Vec<Sym>, BTreeSet<String>) {
    if ext_of(rel) == ".py" && !text.starts_with('\u{feff}') {
        return super::pyextract::extract_python(rel, text);
    }
    (extract_generic(rel, text), extract_imports_regex(text))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn splitlines_like_python() {
        assert_eq!(py_splitlines("a\nb\r\nc\rd\n"), vec!["a", "b", "c", "d"]);
        assert_eq!(py_splitlines("a\n\nb"), vec!["a", "", "b"]);
        assert_eq!(py_splitlines(""), Vec::<&str>::new());
    }

    #[test]
    fn rust_symbols_and_block_end() {
        let src = "pub fn alpha(x: i32) -> i32 {\n    x + 1\n}\n\nstruct Beta {\n    a: i32,\n}\n";
        let s = extract_generic("src/lib.rs", src);
        assert_eq!(s.len(), 2);
        assert_eq!((s[0].name.as_str(), s[0].kind.as_str(), s[0].start_line, s[0].end_line), ("alpha", "fn", 1, 3));
        assert_eq!(s[1].id, "src/lib.rs::Beta@5");
        assert_eq!(s[1].end_line, 7);
    }

    #[test]
    fn ruby_end_blocks() {
        let src = "def foo\n  if x\n    1\n  end\nend\n";
        let s = extract_generic("a.rb", src);
        assert_eq!(s[0].end_line, 5);
    }

    #[test]
    fn extra_patterns_and_kind_normalisation() {
        let s = extract_generic("m.jl", "mutable struct Foo\n  a\nend\n");
        assert_eq!(s[0].kind, "struct");
        let s = extract_generic("m.hs", "data Foo = A\nbar :: Int\n");
        assert_eq!(s.iter().map(|x| x.name.as_str()).collect::<Vec<_>>(), vec!["Foo", "bar"]);
    }

    #[test]
    fn js_imports() {
        // Alternation order matters: `import x from '..'` is captured by the plain `import` branch.
        let t = extract_imports_regex("import x from './foo/bar'\nrequire('lodash')\nuse std::io;\nexport { a } from './mod'\n");
        assert!(t.contains("from") && t.contains("lodash") && t.contains("std") && t.contains("io") && t.contains("mod"));
        assert!(!t.contains("foo"));
    }
}
