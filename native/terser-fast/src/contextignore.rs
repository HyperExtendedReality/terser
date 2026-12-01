//! Native `.contextignore` gitignore-style matcher matching `runtime/user_filters.py`.

use crate::config::state_home;
use std::fs;
use std::path::{Path, PathBuf};

const IGNORE_NAME: &str = ".contextignore";

fn ignore_files(workspace: &str) -> Vec<PathBuf> {
    let mut out = Vec::with_capacity(2);
    if !workspace.is_empty() {
        out.push(Path::new(workspace).join(IGNORE_NAME));
    }
    out.push(state_home().join(IGNORE_NAME));
    out
}

fn rel_for(path: &str, workspace: &str) -> String {
    let p = path.replace('\\', "/");
    if !workspace.is_empty() {
        let ws = workspace.replace('\\', "/");
        let ws_trimmed = ws.trim_end_matches('/');
        let prefix = format!("{ws_trimmed}/");
        #[cfg(windows)]
        {
            if p.len() >= prefix.len()
                && p.as_bytes()[..prefix.len()].eq_ignore_ascii_case(prefix.as_bytes())
            {
                return p[prefix.len()..].to_string();
            }
        }
        #[cfg(not(windows))]
        {
            if let Some(stripped) = p.strip_prefix(&prefix) {
                return stripped.to_string();
            }
        }
    }
    p.trim_start_matches('/').to_string()
}

/// Match a single glob pattern against `text` (supporting `*`, `**`, `**/`, `?`, `[...]`).
fn glob_match(pat: &str, text: &str) -> bool {
    #[cfg(windows)]
    let (p_owned, t_owned) = (pat.to_ascii_lowercase(), text.to_ascii_lowercase());
    #[cfg(windows)]
    let (p, t) = (p_owned.as_bytes(), t_owned.as_bytes());
    #[cfg(not(windows))]
    let (p, t) = (pat.as_bytes(), text.as_bytes());

    glob_match_bytes(p, t)
}

fn glob_match_bytes(p: &[u8], t: &[u8]) -> bool {
    let (mut pi, mut ti) = (0usize, 0usize);
    while pi < p.len() {
        if p[pi] == b'*' {
            if pi + 2 < p.len() && p[pi + 1] == b'*' && p[pi + 2] == b'/' {
                // `**/` matches zero or more directory segments
                let rest_p = &p[pi + 3..];
                if glob_match_bytes(rest_p, &t[ti..]) {
                    return true;
                }
                for k in ti..t.len() {
                    if t[k] == b'/' && glob_match_bytes(rest_p, &t[k + 1..]) {
                        return true;
                    }
                }
                return false;
            }
            if pi + 1 < p.len() && p[pi + 1] == b'*' {
                // `**` matches anything including `/`
                let rest_p = &p[pi + 2..];
                for k in ti..=t.len() {
                    if glob_match_bytes(rest_p, &t[k..]) {
                        return true;
                    }
                }
                return false;
            }
            // Single `*` matches anything except `/`
            let rest_p = &p[pi + 1..];
            for k in ti..=t.len() {
                if glob_match_bytes(rest_p, &t[k..]) {
                    return true;
                }
                if k < t.len() && t[k] == b'/' {
                    break;
                }
            }
            return false;
        }
        if ti >= t.len() {
            return false;
        }
        if p[pi] == b'?' {
            if t[ti] == b'/' {
                return false;
            }
            pi += 1;
            ti += 1;
            continue;
        }
        if p[pi] == b'[' {
            if let Some(end_rel) = p[pi + 1..].iter().position(|&b| b == b']') {
                let cls = &p[pi + 1..pi + 1 + end_rel];
                let negate = cls.first() == Some(&b'!') || cls.first() == Some(&b'^');
                let body = if negate { &cls[1..] } else { cls };
                let ch = t[ti];
                let mut matched = false;
                let mut ci = 0;
                while ci < body.len() {
                    if ci + 2 < body.len() && body[ci + 1] == b'-' {
                        if ch >= body[ci] && ch <= body[ci + 2] {
                            matched = true;
                        }
                        ci += 3;
                    } else {
                        if ch == body[ci] {
                            matched = true;
                        }
                        ci += 1;
                    }
                }
                if matched == negate {
                    return false;
                }
                pi = pi + 2 + end_rel;
                ti += 1;
                continue;
            }
        }
        if p[pi] != t[ti] {
            return false;
        }
        pi += 1;
        ti += 1;
    }
    ti == t.len()
}

fn rule_matches(pat: &str, anchored: bool, dir_only: bool, rel: &str) -> bool {
    // Build candidate full patterns matching Python's `prefix + body + suffix`
    let candidates: Vec<String> = match (anchored, dir_only) {
        (true, true) => vec![format!("{pat}/**")],
        (true, false) => vec![pat.to_string(), format!("{pat}/**")],
        (false, true) => vec![format!("{pat}/**"), format!("**/{pat}/**")],
        (false, false) => vec![
            pat.to_string(),
            format!("{pat}/**"),
            format!("**/{pat}"),
            format!("**/{pat}/**"),
        ],
    };
    candidates.iter().any(|c| glob_match(c, rel))
}

/// Return the `.contextignore` pattern that blocks `path`, or `None`.
pub fn ignored_by(path: &str, workspace: &str) -> Option<String> {
    if path.is_empty() {
        return None;
    }
    let rel = rel_for(path, workspace);
    let mut verdict: Option<String> = None;
    // Global rules first, then project rules, so a project `!pattern` can re-include.
    for file in ignore_files(workspace).into_iter().rev() {
        let Ok(text) = fs::read_to_string(&file) else {
            continue;
        };
        for raw in text.lines() {
            let line = raw.trim();
            if line.is_empty() || line.starts_with('#') {
                continue;
            }
            let (negate, rest) = match line.strip_prefix('!') {
                Some(r) => (true, r),
                None => (false, line),
            };
            let dir_only = rest.ends_with('/');
            let trimmed = rest.trim_end_matches('/');
            let anchored = trimmed.starts_with('/') || trimmed.contains('/');
            let pat = trimmed.trim_start_matches('/');
            if pat.is_empty() {
                continue;
            }
            if rule_matches(pat, anchored, dir_only, &rel) {
                verdict = if negate {
                    None
                } else {
                    Some(format!("{line} ({})", file.display()))
                };
            }
        }
    }
    verdict
}

pub fn deny_reason(path: &str, pattern: &str) -> String {
    format!(
        "[Terser] `{path}` matches .contextignore pattern `{pattern}`, so it is not read into context. If the user needs it, ask them to remove the pattern."
    )
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn matches_globs_and_negation() {
        assert!(rule_matches("*.lock", false, false, "Cargo.lock"));
        assert!(rule_matches("*.lock", false, false, "sub/yarn.lock"));
        assert!(rule_matches("dist", false, true, "dist/bundle.js"));
        assert!(!rule_matches("dist", false, true, "dist"));
        assert!(rule_matches("src/*.secret", true, false, "src/a.secret"));
        assert!(!rule_matches("src/*.secret", true, false, "other/src/a.secret"));
    }
}
