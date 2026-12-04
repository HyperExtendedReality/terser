//! Port of `runtime/entropy_prune.py::entropy_prune` (the no-tree-sitter branch of
//! `salience_truncate`, which is what the Python engine runs without grammars).
use super::extract::py_splitlines;
use regex::Regex;
use std::sync::OnceLock;

fn keystone_re() -> &'static Regex {
    static R: OnceLock<Regex> = OnceLock::new();
    R.get_or_init(|| {
        Regex::new(concat!(
            r"(?:",
            r"^\s*(?:async\s+)?(?:def|class|fn|pub\s+fn|func|function|export\s+(?:async\s+)?function|interface|struct|enum|trait|impl)\b",
            r"|^\s*@",
            r"|^\s*(?:if|elif|else|for|while|switch|match|case|try|except|catch|finally|with|defer|loop)\b",
            r"|^\s*(?:return|raise|throw|yield|break|continue)\b",
            r"|\b(?:must|never|unless|require|assert|invariant|panic!)\b",
            r"|(?:==|!=|<=|>=|&&|\|\||->|=>)",
            r")"
        ))
        .unwrap()
    })
}

fn token_re() -> &'static Regex {
    static R: OnceLock<Regex> = OnceLock::new();
    R.get_or_init(|| Regex::new(r"[A-Za-z_][A-Za-z0-9_]*|\d+|[^\s\w]").unwrap())
}

pub fn is_keystone_line(line: &str) -> bool {
    keystone_re().is_match(line)
}

pub fn shannon_line_score(line: &str) -> f64 {
    let stripped = line.trim();
    if stripped.is_empty() {
        return 0.0;
    }
    let toks: Vec<&str> = token_re().find_iter(stripped).map(|m| m.as_str()).collect();
    if toks.is_empty() {
        return 0.0;
    }
    let n = toks.len();
    let len = stripped.chars().count() as f64;
    if n == 1 {
        return (len + 2.0).log2() * 0.25;
    }
    // Counter iterates in first-seen order.
    let mut order: Vec<&str> = vec![];
    let mut counts: std::collections::HashMap<&str, usize> = Default::default();
    for t in &toks {
        let c = counts.entry(t).or_insert(0);
        if *c == 0 {
            order.push(t);
        }
        *c += 1;
    }
    let nf = n as f64;
    let mut sum = 0.0f64;
    for t in &order {
        let p = counts[t] as f64 / nf;
        sum += p * p.log2();
    }
    let ent = -sum;
    let max_ent = nf.log2();
    let norm = ent / max_ent.max(1e-9);
    norm * (len + 2.0).log2()
}

fn collapse(lines: &[&str], keep: &[bool]) -> String {
    let mut out: Vec<String> = vec![];
    let mut elided = 0;
    for (ln, k) in lines.iter().zip(keep) {
        if *k {
            if elided > 0 {
                out.push(format!("# … {elided} low-signal line(s) elided …"));
                elided = 0;
            }
            out.push((*ln).to_string());
        } else {
            elided += 1;
        }
    }
    if elided > 0 {
        out.push(format!("# … {elided} low-signal line(s) elided …"));
    }
    out.join("\n")
}

pub fn entropy_prune(source: &str, max_lines: usize) -> String {
    if source.is_empty() || max_lines == 0 {
        return source.to_string();
    }
    let lines = py_splitlines(source);
    if lines.len() <= max_lines {
        return source.to_string();
    }
    let mut keep: Vec<bool> = lines.iter().map(|l| is_keystone_line(l)).collect();
    let mut kept = keep.iter().filter(|k| **k).count();
    if !keep[0] {
        keep[0] = true;
        kept += 1;
    }
    if lines.len() > 1 && !keep[lines.len() - 1] {
        let last = lines.len() - 1;
        keep[last] = true;
        kept += 1;
    }
    let remaining = max_lines.saturating_sub(kept);
    if remaining > 0 {
        let mut cand: Vec<(f64, usize)> = (0..lines.len())
            .filter(|i| !keep[*i] && !lines[*i].trim().is_empty())
            .map(|i| (shannon_line_score(lines[i]), i))
            .collect();
        cand.sort_by(|a, b| b.0.partial_cmp(&a.0).unwrap_or(std::cmp::Ordering::Equal).then(a.1.cmp(&b.1)));
        for (_, idx) in cand.into_iter().take(remaining) {
            keep[idx] = true;
        }
    }
    collapse(&lines, &keep)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn short_sources_are_untouched() {
        assert_eq!(entropy_prune("a\nb", 5), "a\nb");
    }

    #[test]
    fn keystones_survive_and_rest_is_elided() {
        let src = (0..60).map(|i| if i == 30 { "return x".to_string() } else { format!("v{i} = {i}") }).collect::<Vec<_>>().join("\n");
        let out = entropy_prune(&src, 10);
        assert!(out.contains("return x"));
        assert!(out.contains("low-signal line(s) elided"));
        assert!(out.lines().count() < 25);
    }
}
