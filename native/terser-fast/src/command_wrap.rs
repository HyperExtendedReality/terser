//! Native Antigravity `PreToolUse(run_command)` command wrapper.
//!
//! Mirrors `runtime/unified_hook.py::_wrap_command_for_compression` for commands
//! handled by `terser-exec` (console-subsystem binary on Windows, avoiding GUI
//! subsystem detachment in PowerShell).

use crate::config::Config;
use crate::shell_safety;
use std::env;
use std::path::{Path, PathBuf};

const STATEFUL_OR_INTERACTIVE: &[&str] = &[
    "export", "unset", "source", ".", "alias", "set", "shopt", "ulimit", "eval", "exec", "history",
    "vim", "vi", "nano", "less", "more", "top", "htop", "ssh",
];

#[derive(Debug, PartialEq, Eq)]
pub enum WrapOutcome {
    /// Command is safely rewritten to run through `terser-exec`.
    Rewritten { command: String, readonly_ok: bool },
    /// Command is provably not wrappable -> silent passthrough (no Python needed).
    Passthrough,
    /// Command needs Python compressor (e.g. non-native command) -> delegate.
    Delegate,
}

fn ps_quote(token: &str) -> String {
    format!("'{}'", token.replace('\'', "''"))
}

fn posix_quote(token: &str) -> String {
    if !token.is_empty()
        && token
            .bytes()
            .all(|b| b.is_ascii_alphanumeric() || b"@%_+=:,./-".contains(&b))
    {
        return token.to_string();
    }
    format!("'{}'", token.replace('\'', "'\"'\"'"))
}

/// Split a simple PowerShell command line into argv (bare words, `'...'`, `"..."` with doubled-quote escapes).
pub fn split_powershell_command(command: &str) -> Option<Vec<String>> {
    let bytes = command.as_bytes();
    let n = bytes.len();
    let mut pos = 0;
    let mut argv = Vec::new();
    let mut current = String::new();
    let mut in_token = false;

    while pos < n {
        let b = bytes[pos];
        if b.is_ascii_whitespace() {
            if in_token {
                argv.push(std::mem::take(&mut current));
                in_token = false;
            }
            pos += 1;
            continue;
        }
        in_token = true;
        if b == b'\'' || b == b'"' {
            let q = b;
            pos += 1;
            let mut closed = false;
            while pos < n {
                if bytes[pos] == q {
                    if pos + 1 < n && bytes[pos + 1] == q {
                        current.push(q as char);
                        pos += 2;
                    } else {
                        pos += 1;
                        closed = true;
                        break;
                    }
                } else {
                    let ch = command[pos..].chars().next()?;
                    current.push(ch);
                    pos += ch.len_utf8();
                }
            }
            if !closed {
                return None;
            }
        } else {
            let ch = command[pos..].chars().next()?;
            current.push(ch);
            pos += ch.len_utf8();
        }
    }
    if in_token {
        argv.push(current);
    }
    if argv.is_empty() {
        None
    } else {
        Some(argv)
    }
}

/// Split top-level `&&` chains outside quotes (2-4 segments).
pub fn split_safe_and_chain(command: &str) -> Option<Vec<String>> {
    if !command.contains("&&") {
        return None;
    }
    let mut parts = Vec::new();
    let mut buf = String::new();
    let mut quote: Option<char> = None;
    let chars: Vec<char> = command.chars().collect();
    let mut i = 0;
    while i < chars.len() {
        let ch = chars[i];
        if let Some(q) = quote {
            buf.push(ch);
            if ch == q {
                quote = None;
            }
            i += 1;
        } else if ch == '\'' || ch == '"' {
            quote = Some(ch);
            buf.push(ch);
            i += 1;
        } else if ch == '&' && i + 1 < chars.len() && chars[i + 1] == '&' {
            let seg = buf.trim().to_string();
            if seg.is_empty() {
                return None;
            }
            parts.push(seg);
            buf.clear();
            i += 2;
        } else {
            buf.push(ch);
            i += 1;
        }
    }
    if quote.is_some() {
        return None;
    }
    let tail = buf.trim().to_string();
    if tail.is_empty() {
        return None;
    }
    parts.push(tail);
    if (2..=4).contains(&parts.len()) {
        Some(parts)
    } else {
        None
    }
}

/// Hoist leading `cd DIR && <rest>` outside compressed group.
pub fn hoist_leading_cd(command: &str) -> Option<(String, String)> {
    let trimmed = command.trim_start();
    let after_cd = trimmed.strip_prefix("cd")?;
    if !after_cd.starts_with(char::is_whitespace) {
        return None;
    }
    let rest = after_cd.trim_start();
    if rest.is_empty() {
        return None;
    }
    let (dir_token, remainder) = if rest.starts_with('"') || rest.starts_with('\'') {
        let q = rest.chars().next()?;
        let end = rest[1..].find(q)? + 1;
        (&rest[..=end], &rest[end + 1..])
    } else {
        let end = rest.find(char::is_whitespace)?;
        (&rest[..end], &rest[end..])
    };
    let rem = remainder.trim_start();
    let after_and = rem.strip_prefix("&&")?.trim();
    if after_and.is_empty() {
        return None;
    }
    Some((format!("cd {dir_token}"), after_and.to_string()))
}

fn is_stateful_or_interactive(command: &str) -> bool {
    let s = command.trim_start();
    STATEFUL_OR_INTERACTIVE.iter().any(|&cmd| {
        s == cmd
            || s.starts_with(cmd)
                && s.as_bytes()
                    .get(cmd.len())
                    .is_some_and(|b| *b == b' ' || *b == b'\t')
    })
}

pub fn prefer_native_exec(tokens: &[String]) -> bool {
    let Some(first) = tokens.first() else {
        return false;
    };
    let stem = Path::new(first)
        .file_stem()
        .and_then(|s| s.to_str())
        .unwrap_or("")
        .to_ascii_lowercase();
    let sub = tokens
        .get(1)
        .map(|s| s.to_ascii_lowercase())
        .unwrap_or_default();
    if matches!(
        stem.as_str(),
        "cargo"
            | "go"
            | "npm"
            | "pnpm"
            | "yarn"
            | "pip"
            | "uv"
            | "tsc"
            | "pytest"
            | "jest"
            | "vitest"
            | "docker"
            | "gradle"
            | "gradlew"
            | "dotnet"
            | "ruff"
            | "eslint"
            | "mypy"
            | "pyright"
            | "flake8"
    ) {
        return true;
    }
    if stem == "git" && matches!(sub.as_str(), "diff" | "status" | "log") {
        return true;
    }
    if matches!(stem.as_str(), "python" | "python3") && tokens.len() >= 3 && sub == "-m" {
        let m = tokens[2].to_ascii_lowercase();
        return matches!(m.as_str(), "unittest" | "pytest" | "mypy" | "ruff");
    }
    false
}

fn which_exists(prog: &str) -> bool {
    if prog.is_empty() {
        return false;
    }
    let p = Path::new(prog);
    if p.components().count() > 1 {
        return p.is_file();
    }
    let Some(path_var) = env::var_os("PATH") else {
        return false;
    };
    #[cfg(windows)]
    {
        let exts: Vec<String> = env::var("PATHEXT")
            .unwrap_or_else(|_| ".COM;.EXE;.BAT;.CMD".to_string())
            .split(';')
            .filter(|s| !s.is_empty())
            .map(|s| s.to_ascii_lowercase())
            .collect();
        let has_ext = p.extension().is_some();
        for dir in env::split_paths(&path_var) {
            if has_ext {
                if dir.join(prog).is_file() {
                    return true;
                }
            } else {
                if dir.join(prog).is_file() {
                    return true;
                }
                for ext in &exts {
                    if dir.join(format!("{prog}{ext}")).is_file() {
                        return true;
                    }
                }
            }
        }
        false
    }
    #[cfg(not(windows))]
    {
        for dir in env::split_paths(&path_var) {
            if dir.join(prog).is_file() {
                return true;
            }
        }
        false
    }
}

pub fn resolve_exec_bin() -> Option<PathBuf> {
    let exe = env::current_exe().ok()?;
    let bin_dir = exe.parent()?;
    #[cfg(windows)]
    let exec_name = "terser-exec.exe";
    #[cfg(not(windows))]
    let exec_name = "terser-exec";
    let exec_cand = bin_dir.join(exec_name);
    if exec_cand.is_file() {
        return Some(exec_cand);
    }
    if exe.is_file() {
        return Some(exe);
    }
    None
}

fn wrap_inner(command: &str, cfg: &Config, safe_sid: &str, exec_bin: &Path) -> WrapOutcome {
    if !cfg.bash_compress || cfg.shadow || command.contains('\n') || command.contains('\r') {
        return WrapOutcome::Passthrough;
    }
    if is_stateful_or_interactive(command) {
        return WrapOutcome::Passthrough;
    }
    if let Some((cd_part, rest_part)) = hoist_leading_cd(command) {
        return match wrap_inner(&rest_part, cfg, safe_sid, exec_bin) {
            WrapOutcome::Rewritten {
                command: w,
                readonly_ok,
            } => WrapOutcome::Rewritten {
                command: format!("{cd_part} && {w}"),
                readonly_ok,
            },
            other => other,
        };
    }
    if let Some(chain) = split_safe_and_chain(command) {
        let mut wrapped_parts = Vec::with_capacity(chain.len());
        let mut all_readonly = true;
        for seg in chain {
            match wrap_inner(&seg, cfg, safe_sid, exec_bin) {
                WrapOutcome::Rewritten {
                    command: w,
                    readonly_ok,
                } => {
                    wrapped_parts.push(w);
                    all_readonly &= readonly_ok;
                }
                WrapOutcome::Delegate => return WrapOutcome::Delegate,
                WrapOutcome::Passthrough => return WrapOutcome::Passthrough,
            }
        }
        return WrapOutcome::Rewritten {
            command: wrapped_parts.join(" && "),
            readonly_ok: all_readonly,
        };
    }

    if shell_safety::has_dangerous_chars(command) {
        return WrapOutcome::Passthrough;
    }

    let Some(tokens) = split_powershell_command(command) else {
        return WrapOutcome::Passthrough;
    };
    if tokens[0].contains('=') {
        return WrapOutcome::Passthrough;
    }
    if !which_exists(&tokens[0]) {
        return WrapOutcome::Passthrough;
    }
    let check_str = tokens
        .iter()
        .map(|t| posix_quote(t))
        .collect::<Vec<_>>()
        .join(" ");
    if shell_safety::has_dangerous_chars(&check_str) || !shell_safety::is_whitelisted(&check_str) {
        return WrapOutcome::Passthrough;
    }
    if !prefer_native_exec(&tokens) {
        return WrapOutcome::Delegate;
    }

    let exec_str = exec_bin.to_string_lossy();
    let rewritten = if cfg!(windows) {
        let sid_arg = if safe_sid.is_empty() {
            String::new()
        } else {
            format!(" --sid {}", ps_quote(safe_sid))
        };
        let quoted_toks = tokens
            .iter()
            .map(|t| ps_quote(t))
            .collect::<Vec<_>>()
            .join(" ");
        format!(
            "& {} exec --host antigravity{sid_arg} -- {quoted_toks}",
            ps_quote(&exec_str)
        )
    } else {
        let sid_arg = if safe_sid.is_empty() {
            String::new()
        } else {
            format!(" --sid {}", posix_quote(safe_sid))
        };
        let quoted_toks = tokens
            .iter()
            .map(|t| posix_quote(t))
            .collect::<Vec<_>>()
            .join(" ");
        format!(
            "{} exec --host antigravity{sid_arg} -- {quoted_toks}",
            posix_quote(&exec_str)
        )
    };

    let readonly_ok = cfg.auto_approve_readonly && shell_safety::is_auto_approvable(&check_str);
    WrapOutcome::Rewritten {
        command: rewritten,
        readonly_ok,
    }
}

pub fn try_wrap_antigravity(command: &str, cfg: &Config, sid: &str) -> WrapOutcome {
    let Some(exec_bin) = resolve_exec_bin() else {
        return WrapOutcome::Delegate;
    };
    let safe_sid: String = sid
        .chars()
        .filter(|c| c.is_ascii_alphanumeric() || matches!(c, '-' | '_' | '.'))
        .take(96)
        .collect();
    wrap_inner(command, cfg, &safe_sid, &exec_bin)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn splits_powershell_and_hoists_cd() {
        let toks = split_powershell_command("git log --oneline -n 5").unwrap();
        assert_eq!(toks, vec!["git", "log", "--oneline", "-n", "5"]);
        let (cd, rest) = hoist_leading_cd("cd 'C:\\Dev\\foo' && cargo test").unwrap();
        assert_eq!(cd, "cd 'C:\\Dev\\foo'");
        assert_eq!(rest, "cargo test");
    }

    #[test]
    fn wraps_native_exec_and_skips_stateful() {
        let cfg = Config::default();
        let bin = PathBuf::from(if cfg!(windows) {
            "C:\\bin\\terser-exec.exe"
        } else {
            "/usr/local/bin/terser-exec"
        });
        assert_eq!(
            wrap_inner("export FOO=1", &cfg, "s1", &bin),
            WrapOutcome::Passthrough
        );
        assert_eq!(
            wrap_inner("echo hi", &cfg, "s1", &bin),
            WrapOutcome::Passthrough
        );
        if which_exists("git") {
            let out = wrap_inner("git status -sb", &cfg, "s1", &bin);
            match out {
                WrapOutcome::Rewritten { command, .. } => {
                    assert!(command.contains("terser-exec"));
                    assert!(command.contains("--host antigravity"));
                    assert!(command.contains("--sid"));
                }
                other => panic!("expected Rewritten, got {other:?}"),
            }
        }
    }
}
