//! Fast native repository walker, SHA-256 hasher, and multi-language symbol/import extractor.
//!
//! Invoked via `terser-exec scan-index <root> [--max-files N]` and consumed by
//! `runtime/index_mcp.py` for 10x-25x faster non-Python repo indexing.

use serde_json::{json, Value};
use sha2::{Digest, Sha256};
use std::collections::BTreeSet;
use std::fs;
use std::io::{self, BufWriter, Write};
use std::path::Path;
use std::time::UNIX_EPOCH;

const MAX_FILE_BYTES: u64 = 512 * 1024;

const SKIP_DIRS: &[&str] = &[
    ".git",
    ".hg",
    ".svn",
    "node_modules",
    ".venv",
    "venv",
    "env",
    "__pycache__",
    "dist",
    "build",
    "target",
    ".next",
    ".nuxt",
    ".pytest_cache",
    ".mypy_cache",
    ".ruff_cache",
    "vendor",
];

fn is_brace_ext(ext: &str) -> bool {
    matches!(
        ext,
        ".js"
            | ".jsx"
            | ".ts"
            | ".tsx"
            | ".mjs"
            | ".cjs"
            | ".go"
            | ".rs"
            | ".java"
            | ".kt"
            | ".kts"
            | ".cs"
            | ".cpp"
            | ".cc"
            | ".cxx"
            | ".c"
            | ".h"
            | ".hpp"
            | ".php"
            | ".swift"
            | ".scala"
            | ".dart"
            | ".zig"
            | ".sol"
            | ".proto"
            | ".graphql"
            | ".gql"
            | ".tf"
            | ".hcl"
            | ".groovy"
            | ".gradle"
            | ".hx"
            | ".d"
            | ".r"
            | ".pl"
            | ".pm"
            | ".sh"
            | ".bash"
            | ".zsh"
            | ".ps1"
            | ".psm1"
            | ".vue"
            | ".svelte"
            | ".mm"
            | ".cu"
            | ".cuh"
            | ".hlsl"
            | ".glsl"
            | ".wgsl"
            | ".odin"
            | ".m"
    )
}

fn is_indent_ext(ext: &str) -> bool {
    matches!(ext, ".gd" | ".nim" | ".fs" | ".fsx" | ".elm" | ".hs" | ".mojo")
}

fn is_supported_ext(ext: &str) -> bool {
    ext == ".py" || is_brace_ext(ext) || is_indent_ext(ext) || matches!(ext, ".rb" | ".lua" | ".jl" | ".cr" | ".ex" | ".exs")
}

fn sha256_bytes(bytes: &[u8]) -> String {
    let mut h = Sha256::new();
    h.update(bytes);
    let d = h.finalize();
    let mut out = String::with_capacity(64);
    for b in d {
        out.push_str(&format!("{b:02x}"));
    }
    out
}

fn find_block_end_line(lines: &[&str], start_idx: usize, ext: &str) -> usize {
    let total = lines.len();
    let limit = total.min(start_idx + 400);

    if is_brace_ext(ext) {
        let mut depth: i32 = 0;
        let mut seen_open = false;
        let mut in_block_comment = false;
        for (i, ln) in lines[start_idx..limit].iter().enumerate() {
            let line_idx = start_idx + i;
            let b = ln.as_bytes();
            let n = b.len();
            let mut j = 0;
            let mut quote: Option<u8> = None;
            while j < n {
                let ch = b[j];
                let nxt = if j + 1 < n { b[j + 1] } else { 0 };
                if in_block_comment {
                    if ch == b'*' && nxt == b'/' {
                        in_block_comment = false;
                        j += 2;
                    } else {
                        j += 1;
                    }
                    continue;
                }
                if let Some(q) = quote {
                    if ch == b'\\' {
                        j += 2;
                        continue;
                    }
                    if ch == q {
                        quote = None;
                    }
                    j += 1;
                    continue;
                }
                if ch == b'/' && nxt == b'/' {
                    break;
                }
                if ch == b'/' && nxt == b'*' {
                    in_block_comment = true;
                    j += 2;
                    continue;
                }
                if matches!(ch, b'\'' | b'"' | b'`') {
                    quote = Some(ch);
                    j += 1;
                    continue;
                }
                if ch == b'{' {
                    depth += 1;
                    seen_open = true;
                } else if ch == b'}' {
                    if seen_open {
                        depth -= 1;
                        if depth <= 0 {
                            return line_idx + 1;
                        }
                    }
                } else if ch == b';' && !seen_open {
                    return line_idx + 1;
                }
                j += 1;
            }
        }
        return total.min(start_idx + 40);
    }

    if is_indent_ext(ext) {
        let base_indent = lines[start_idx]
            .bytes()
            .take_while(|&b| b == b' ' || b == b'\t')
            .count();
        let mut end_i = start_idx;
        for (offset, ln) in lines[start_idx + 1..limit].iter().enumerate() {
            let s = ln.trim();
            if s.is_empty() || s.starts_with('#') {
                continue;
            }
            let ind = ln.bytes().take_while(|&b| b == b' ' || b == b'\t').count();
            if ind <= base_indent {
                break;
            }
            end_i = start_idx + 1 + offset;
        }
        return end_i + 1;
    }

    total.min(start_idx + 25)
}

fn match_generic_symbol(line: &str) -> Option<(&str, &str)> {
    let mut rest = line.trim_start();
    if rest.is_empty() {
        return None;
    }
    loop {
        if let Some(after) = rest.strip_prefix("pub(") {
            let close = after.find(')')?;
            rest = after[close + 1..].trim_start();
            continue;
        }
        let mut matched_mod = false;
        for kw in [
            "export",
            "default",
            "public",
            "private",
            "protected",
            "static",
            "async",
            "pub",
            "override",
            "virtual",
            "unsafe",
        ] {
            if let Some(after) = rest.strip_prefix(kw) {
                if after.starts_with(char::is_whitespace) {
                    rest = after.trim_start();
                    matched_mod = true;
                    break;
                }
            }
        }
        if !matched_mod {
            break;
        }
    }

    for kind in [
        "class",
        "interface",
        "struct",
        "enum",
        "trait",
        "impl",
        "function",
        "fn",
        "func",
        "def",
        "type",
        "module",
    ] {
        if let Some(after) = rest.strip_prefix(kind) {
            if after.starts_with(char::is_whitespace) {
                let name_start = after.trim_start();
                let first = name_start.as_bytes().first().copied()?;
                if !(first.is_ascii_alphabetic() || first == b'_') {
                    return None;
                }
                let name_len = name_start
                    .bytes()
                    .take_while(|&b| {
                        b.is_ascii_alphanumeric() || matches!(b, b'_' | b'$' | b'.' | b'<' | b'>')
                    })
                    .count();
                if name_len > 0 {
                    return Some((kind, &name_start[..name_len]));
                }
            }
        }
    }
    None
}

pub fn extract_generic_symbols(rel_path: &str, text: &str, ext: &str) -> Vec<Value> {
    let lines: Vec<&str> = text.lines().collect();
    let mut syms = Vec::new();
    for (idx, line) in lines.iter().enumerate() {
        let Some((kind, name)) = match_generic_symbol(line) else {
            continue;
        };
        let start = idx + 1;
        let end_line = find_block_end_line(&lines, idx, ext);
        let sig: String = line.trim().chars().take(160).collect();
        syms.push(json!({
            "id": format!("{rel_path}::{name}@{start}"),
            "name": name,
            "qualified_name": name,
            "kind": kind,
            "file": rel_path,
            "start_line": start,
            "end_line": end_line,
            "signature": sig,
            "doc": "",
        }));
    }
    syms
}

pub fn extract_imports(text: &str) -> Vec<String> {
    let mut tokens = BTreeSet::new();
    for line in text.lines() {
        let t = line.trim_start();
        let raw = if let Some(rest) = t.strip_prefix("use ") {
            Some(rest.trim_end_matches(';'))
        } else if let Some(rest) = t.strip_prefix("using ") {
            Some(rest.trim_end_matches(';'))
        } else if let Some(rest) = t.strip_prefix("import ") {
            Some(rest.trim_end_matches(';'))
        } else if let Some(rest) = t.strip_prefix("from ") {
            Some(rest)
        } else {
            None
        };
        if let Some(segment) = raw {
            for tok in segment.split(|c: char| {
                !c.is_ascii_alphanumeric() && c != '_' && c != '-'
            }) {
                if tok.len() >= 2 && !matches!(tok, "as" | "from" | "import" | "export" | "default") {
                    tokens.insert(tok.to_string());
                }
            }
        }
    }
    tokens.into_iter().collect()
}

fn walk_dir(
    root: &Path,
    dir: &Path,
    max_files: usize,
    count: &mut usize,
    out: &mut BufWriter<io::StdoutLock<'_>>,
) {
    if *count >= max_files {
        return;
    }
    let Ok(rd) = fs::read_dir(dir) else {
        return;
    };
    let mut entries: Vec<_> = rd.flatten().collect();
    entries.sort_by_key(|e| e.file_name());
    for entry in entries {
        if *count >= max_files {
            break;
        }
        let path = entry.path();
        let Ok(ft) = entry.file_type() else {
            continue;
        };
        let name = entry.file_name().to_string_lossy().into_owned();
        if ft.is_dir() {
            if SKIP_DIRS.contains(&name.as_str()) {
                continue;
            }
            walk_dir(root, &path, max_files, count, out);
        } else if ft.is_file() {
            let ext = path
                .extension()
                .and_then(|e| e.to_str())
                .map(|e| format!(".{}", e.to_ascii_lowercase()))
                .unwrap_or_default();
            if !is_supported_ext(&ext) {
                continue;
            }
            let Ok(meta) = entry.metadata() else {
                continue;
            };
            if meta.len() > MAX_FILE_BYTES {
                continue;
            }
            let Ok(bytes) = fs::read(&path) else {
                continue;
            };
            let Ok(rel) = path.strip_prefix(root) else {
                continue;
            };
            let rel_str = rel.to_string_lossy().replace('\\', "/");
            let mtime_ns = meta
                .modified()
                .ok()
                .and_then(|t| t.duration_since(UNIX_EPOCH).ok())
                .map(|d| d.as_nanos() as u64)
                .unwrap_or(0);
            let sha = sha256_bytes(&bytes);
            let rec = if ext == ".py" {
                json!({
                    "file": rel_str,
                    "mtime_ns": mtime_ns,
                    "size": meta.len(),
                    "sha256": sha,
                    "py": true,
                })
            } else {
                let text = String::from_utf8_lossy(&bytes);
                let syms = extract_generic_symbols(&rel_str, &text, &ext);
                let imports = extract_imports(&text);
                json!({
                    "file": rel_str,
                    "mtime_ns": mtime_ns,
                    "size": meta.len(),
                    "sha256": sha,
                    "symbols": syms,
                    "imports": imports,
                })
            };
            let _ = writeln!(out, "{rec}");
            *count += 1;
        }
    }
}

pub fn run_scan_index(args: &[String]) -> i32 {
    let mut root_arg: Option<&str> = None;
    let mut max_files: usize = 5000;
    let mut i = 0;
    while i < args.len() {
        if args[i] == "--max-files" && i + 1 < args.len() {
            if let Ok(n) = args[i + 1].parse::<usize>() {
                max_files = n.max(1);
            }
            i += 2;
        } else if root_arg.is_none() {
            root_arg = Some(args[i].as_str());
            i += 1;
        } else {
            i += 1;
        }
    }
    let Some(root_str) = root_arg else {
        return 2;
    };
    let root = Path::new(root_str);
    if !root.is_dir() {
        return 1;
    }
    let stdout = io::stdout();
    let mut out = BufWriter::new(stdout.lock());
    let mut count = 0;
    walk_dir(root, root, max_files, &mut count, &mut out);
    let _ = out.flush();
    0
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn extracts_rust_and_ts_symbols_with_brace_ends() {
        let rs = "use std::fs;\n\npub struct Foo {\n    x: i32,\n}\n\npub fn bar(a: i32) -> i32 {\n    a + 1\n}\n";
        let syms = extract_generic_symbols("src/foo.rs", rs, ".rs");
        assert_eq!(syms.len(), 2);
        assert_eq!(syms[0]["name"], "Foo");
        assert_eq!(syms[0]["start_line"], 3);
        assert_eq!(syms[0]["end_line"], 5);
        assert_eq!(syms[1]["name"], "bar");
        assert_eq!(syms[1]["start_line"], 7);
        assert_eq!(syms[1]["end_line"], 9);
        let imps = extract_imports(rs);
        assert!(imps.contains(&"std".to_string()));
        assert!(imps.contains(&"fs".to_string()));
    }
}
