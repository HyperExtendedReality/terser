//! Source file discovery and indexable-file reading (`_list_source_files_raw`,
//! `_read_indexable_file`) plus the probes that decide when to defer to Python.
use super::paths::state_home;
use std::collections::HashSet;
use std::io::Read;
use std::path::Path;
use std::process::{Command, Stdio};
use std::sync::OnceLock;

pub const MAX_FILE_BYTES: usize = 512 * 1024;

/// `index_live.SOURCE_EXTENSIONS`.
pub const SOURCE_EXTENSIONS: &[&str] = &[
    ".bash", ".c", ".cc", ".cjs", ".clj", ".cljc", ".cljs", ".cmake", ".cpp", ".cr", ".cs", ".cu", ".cuh", ".cxx",
    ".d", ".dart", ".el", ".elm", ".erl", ".ex", ".exs", ".f90", ".f95", ".fs", ".fsx", ".gd", ".glsl", ".go",
    ".gql", ".gradle", ".graphql", ".groovy", ".h", ".hcl", ".hlsl", ".hpp", ".hrl", ".hs", ".hx", ".java", ".jl",
    ".js", ".jsx", ".kt", ".kts", ".lisp", ".lua", ".m", ".mjs", ".ml", ".mli", ".mm", ".mojo", ".nim", ".odin",
    ".pas", ".php", ".pl", ".pm", ".pp", ".proto", ".ps1", ".psm1", ".py", ".r", ".rb", ".rs", ".scala", ".scm",
    ".sh", ".sol", ".sql", ".sv", ".svelte", ".swift", ".tf", ".ts", ".tsx", ".v", ".vb", ".vhd", ".vhdl", ".vue",
    ".wgsl", ".zig", ".zsh",
];

const SKIP_DIRS: &[&str] = &[
    ".git", ".hg", ".svn", "node_modules", ".venv", "venv", "env", "__pycache__", "dist", "build", "target", ".next",
    ".nuxt", ".pytest_cache", ".mypy_cache", ".ruff_cache", "vendor",
];

pub enum ReadErr {
    Io,
    Invalid,
}

pub fn read_indexable(path: &Path) -> Result<Vec<u8>, ReadErr> {
    let f = std::fs::File::open(path).map_err(|_| ReadErr::Io)?;
    read_indexable_handle(f)
}

pub fn read_indexable_handle(f: std::fs::File) -> Result<Vec<u8>, ReadErr> {
    let mut raw = Vec::new();
    f.take(MAX_FILE_BYTES as u64 + 1).read_to_end(&mut raw).map_err(|_| ReadErr::Io)?;
    if raw.len() > MAX_FILE_BYTES || raw[..raw.len().min(2048)].contains(&0) {
        return Err(ReadErr::Invalid);
    }
    Ok(raw)
}

fn skip_rel(rel: &str) -> bool {
    rel.split('/').any(|p| SKIP_DIRS.contains(&p) || p.starts_with('.'))
}

fn suffix_lower(rel: &str) -> String {
    super::extract::ext_of(rel)
}

#[cfg(windows)]
fn no_window(cmd: &mut Command) {
    use std::os::windows::process::CommandExt;
    cmd.creation_flags(0x0800_0000);
}
#[cfg(not(windows))]
fn no_window(_cmd: &mut Command) {}

fn git_ls_files(root: &Path) -> Option<Vec<String>> {
    let mut cmd = Command::new("git");
    cmd.arg("-C")
        .arg(root)
        .args(["ls-files", "-z", "--cached", "--others", "--exclude-standard"])
        .stdin(Stdio::null())
        .stdout(Stdio::piped())
        .stderr(Stdio::null());
    no_window(&mut cmd);
    let mut child = cmd.spawn().ok()?;
    let mut out = Vec::new();
    child.stdout.take()?.read_to_end(&mut out).ok()?;
    let status = child.wait().ok()?;
    if !status.success() {
        return None;
    }
    Some(String::from_utf8_lossy(&out).split('\0').map(|s| s.to_string()).collect())
}

fn walk(root: &Path, dir: &Path, out: &mut Vec<String>) {
    let Ok(rd) = std::fs::read_dir(dir) else { return };
    let mut dirs = vec![];
    let mut files = vec![];
    for e in rd.flatten() {
        let name = e.file_name().to_string_lossy().to_string();
        let ft = match e.file_type() {
            Ok(t) => t,
            Err(_) => continue,
        };
        if ft.is_dir() {
            if !SKIP_DIRS.contains(&name.as_str()) && !name.starts_with('.') {
                dirs.push(name);
            }
        } else if ft.is_file() || (ft.is_symlink() && !e.path().is_dir()) {
            files.push(name);
        }
    }
    dirs.sort();
    files.sort();
    for f in files {
        let p = dir.join(&f);
        let ext = suffix_lower(&f);
        if SOURCE_EXTENSIONS.contains(&ext.as_str()) {
            if let Ok(r) = p.strip_prefix(root) {
                out.push(r.to_string_lossy().replace('\\', "/"));
            }
        }
    }
    for d in dirs {
        walk(root, &dir.join(d), out);
    }
}

/// Indexable files under `root`, sorted. `depth` > 0 is the nested-repo recursion.
pub fn list_source_files(root: &Path, depth: u32) -> Vec<String> {
    let allowed: HashSet<&str> = SOURCE_EXTENSIONS.iter().copied().collect();
    if let Some(items) = git_ls_files(root) {
        let mut out: HashSet<String> = HashSet::new();
        for item in items {
            let rel = item.trim_end_matches('/').to_string();
            if rel.is_empty() || skip_rel(&format!("{rel}/x")) {
                continue;
            }
            let Ok(md) = std::fs::metadata(root.join(&rel)) else { continue };
            if md.is_dir() {
                let leaf = rel.rsplit('/').next().unwrap_or("");
                if depth < 4 && !leaf.starts_with('.') {
                    for sub in list_source_files(&root.join(&rel), depth + 1) {
                        out.insert(format!("{rel}/{sub}"));
                    }
                }
                continue;
            }
            let ext = suffix_lower(&rel);
            if allowed.contains(ext.as_str()) && md.is_file() {
                out.insert(rel);
            }
        }
        let mut v: Vec<String> = out.into_iter().collect();
        v.sort();
        return v;
    }
    let mut v = vec![];
    walk(root, root, &mut v);
    v.sort();
    v
}

/// Features the native path cannot reproduce exactly: project `[index]` rules and
/// `.contextignore` filters. The caller falls back to Python when this returns a reason.
pub fn unsupported_filters(root: &Path) -> Option<&'static str> {
    if root.join(".terser").join("config.toml").is_file() {
        return Some(".terser/config.toml index rules");
    }
    if root.join(".contextignore").is_file() || state_home().join(".contextignore").is_file() {
        return Some(".contextignore filters");
    }
    None
}

pub fn contextignore_present(root: &Path) -> bool {
    root.join(".contextignore").is_file() || state_home().join(".contextignore").is_file()
}

/// Whether the Python engine would parse with tree-sitter (affects symbol spans).
pub fn tree_sitter_available() -> bool {
    static T: OnceLock<bool> = OnceLock::new();
    *T.get_or_init(|| {
        if let Ok(v) = std::env::var("TERSER_NATIVE_TS_AVAILABLE") {
            return matches!(v.trim(), "1" | "true" | "yes");
        }
        if !super::paths::env_trim("TERSER_DISABLE_TREE_SITTER").is_empty() {
            return false;
        }
        let exe = std::env::var("TERSER_PYTHON").unwrap_or_else(|_| "python".to_string());
        let mut cmd = Command::new(exe);
        cmd.args(["-E", "-s", "-c", "import tree_sitter_language_pack"])
            .stdin(Stdio::null())
            .stdout(Stdio::null())
            .stderr(Stdio::null());
        no_window(&mut cmd);
        // Unknown means "assume available": never produce silently different spans.
        cmd.status().map(|s| s.success()).unwrap_or(true)
    })
}
