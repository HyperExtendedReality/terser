//! Ranking helpers: ports of `detect_query_shape`, `wrr_fuse_channels`,
//! `calibrated_confidence`, `compute_verdict` and `_task_search_terms`.
use regex::Regex;
use serde_json::{json, Value};
use std::collections::HashMap;
use std::sync::OnceLock;

const WRR_K: f64 = 60.0;

fn weight(ch: &str) -> f64 {
    match ch {
        "identity" => 2.0,
        "lexical" => 1.0,
        "similarity" => 0.8,
        "structural" => 0.4,
        _ => 1.0,
    }
}

fn qual_re() -> &'static Regex {
    static R: OnceLock<Regex> = OnceLock::new();
    R.get_or_init(|| {
        Regex::new(r"\b([A-Za-z_][A-Za-z0-9_]*(?:::[A-Za-z_][A-Za-z0-9_]*|\.[A-Za-z_][A-Za-z0-9_]*)+)\b").unwrap()
    })
}
fn camel_re() -> &'static Regex {
    static R: OnceLock<Regex> = OnceLock::new();
    R.get_or_init(|| Regex::new(r"\b([a-z]+[A-Z][A-Za-z0-9]*|[A-Z][a-z0-9]+[A-Z][A-Za-z0-9]*)\b").unwrap())
}
fn snake_re() -> &'static Regex {
    static R: OnceLock<Regex> = OnceLock::new();
    R.get_or_init(|| Regex::new(r"\b([a-zA-Z0-9]+_[a-zA-Z0-9_]+)\b").unwrap())
}
fn ext_suffix_re() -> &'static Regex {
    static R: OnceLock<Regex> = OnceLock::new();
    R.get_or_init(|| Regex::new(r"(?i)\.(?:py|ts|tsx|js|jsx|rs|go|java|cpp|c|h|md|json|toml|yaml|yml)$").unwrap())
}

/// Up to 3 source-shaped tokens (qualified, camelCase, snake_case).
pub fn detect_query_shape(query: &str) -> Vec<String> {
    let mut toks: Vec<String> = vec![];
    let mut push = |t: String| {
        if !toks.contains(&t) {
            toks.push(t);
        }
    };
    for c in qual_re().captures_iter(query) {
        let t = c[1].to_string();
        if !ext_suffix_re().is_match(&t) {
            push(t);
        }
    }
    for c in camel_re().captures_iter(query) {
        push(c[1].to_string());
    }
    for c in snake_re().captures_iter(query) {
        push(c[1].to_string());
    }
    toks.truncate(3);
    toks
}

/// Weighted reciprocal-rank fusion; channels are processed in the given order.
pub fn wrr_fuse_channels(channels: &[(&str, Vec<String>)]) -> HashMap<String, f64> {
    let mut scores: HashMap<String, f64> = HashMap::new();
    for (ch, ids) in channels {
        let w = weight(ch);
        for (i, sid) in ids.iter().enumerate() {
            *scores.entry(sid.clone()).or_insert(0.0) += w / (WRR_K + (i + 1) as f64);
        }
    }
    scores
}

fn fused_score_ceiling(channels: &[&str]) -> f64 {
    channels.iter().map(|c| weight(c) / (WRR_K + 1.0)).sum()
}

fn round3(x: f64) -> f64 {
    format!("{x:.3}").parse().unwrap_or(x)
}

pub fn calibrated_confidence(top_scores: &[f64], identity_hit: bool, stale: bool) -> f64 {
    if top_scores.is_empty() || top_scores[0] <= 0.0 {
        return 0.0;
    }
    let top1 = top_scores[0];
    let top2 = top_scores.get(1).copied().unwrap_or(0.0);
    let gap = ((top1 - top2) / top1.max(1e-9)).max(0.0);
    let ceil = top1.max(fused_score_ceiling(&["identity", "lexical"]));
    let strength = 1.0 - (-3.0 * top1 / ceil).exp();
    let score = 0.50 * strength + 0.30 * gap + if identity_hit { 0.20 } else { 0.0 } - if stale { 0.15 } else { 0.0 };
    round3(score.clamp(0.0, 1.0))
}

pub fn compute_verdict(has_matches: bool, confidence: f64, truncated: bool, size_withheld: i64, stale: bool) -> Value {
    let v = if !has_matches {
        if truncated || size_withheld > 0 { "degraded" } else { "absent" }
    } else if truncated || size_withheld > 0 || stale {
        if confidence < 0.45 { "degraded" } else { "ok" }
    } else if confidence < 0.35 {
        "low_confidence"
    } else {
        "ok"
    };
    json!({"verdict": v, "confidence": confidence, "truncated": truncated, "size_withheld": size_withheld})
}

fn task_word_re() -> &'static Regex {
    static R: OnceLock<Regex> = OnceLock::new();
    R.get_or_init(|| Regex::new(r"[A-Za-z_][A-Za-z0-9_.]{1,79}").unwrap())
}
fn task_quoted_re() -> &'static Regex {
    static R: OnceLock<Regex> = OnceLock::new();
    R.get_or_init(|| Regex::new(r"`([A-Za-z_][A-Za-z0-9_.]{1,79})`").unwrap())
}

pub fn task_search_terms(task: &str) -> Vec<String> {
    const COMMON: &[&str] = &[
        "the", "and", "for", "this", "with", "from", "when", "how", "what", "where", "fix", "use", "code", "repo",
        "implement", "add", "look", "find", "test", "make", "into", "does", "is", "to", "in",
    ];
    let head: String = task.chars().take(12000).collect();
    let mut all: Vec<String> = task_quoted_re().captures_iter(&head).map(|c| c[1].to_string()).collect();
    all.extend(task_word_re().find_iter(&head).map(|m| m.as_str().to_string()));
    let mut out: Vec<String> = vec![];
    for w in all {
        if COMMON.contains(&w.to_lowercase().as_str()) {
            continue;
        }
        let t = w.trim_end_matches('.').to_lowercase();
        if !out.contains(&t) {
            out.push(t);
        }
    }
    out.truncate(12);
    out
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn shape_tokens() {
        assert_eq!(detect_query_shape("fix parseConfig in foo_bar and x.y.zed"), vec!["x.y.zed", "parseConfig", "foo_bar"]);
        assert!(detect_query_shape("plain words only").is_empty());
        assert!(detect_query_shape("see main.rs").is_empty());
        assert!(detect_query_shape("a.b.c").is_empty()); // `.c` looks like a file extension
    }

    #[test]
    fn fusion_and_confidence() {
        let f = wrr_fuse_channels(&[("identity", vec!["a".into()]), ("lexical", vec!["a".into(), "b".into()])]);
        assert!((f["a"] - (2.0 / 61.0 + 1.0 / 61.0)).abs() < 1e-12);
        assert!((f["b"] - 1.0 / 62.0).abs() < 1e-12);
        let c = calibrated_confidence(&[f["a"], f["b"]], true, false);
        assert!(c > 0.5 && c <= 1.0, "{c}");
        assert_eq!(calibrated_confidence(&[], false, false), 0.0);
    }

    #[test]
    fn verdicts() {
        assert_eq!(compute_verdict(false, 0.0, false, 0, false)["verdict"], "absent");
        assert_eq!(compute_verdict(false, 0.0, true, 0, false)["verdict"], "degraded");
        assert_eq!(compute_verdict(true, 0.2, false, 0, false)["verdict"], "low_confidence");
        assert_eq!(compute_verdict(true, 0.9, false, 0, false)["verdict"], "ok");
    }

    #[test]
    fn task_terms() {
        let t = task_search_terms("Fix the `parse_config` bug when loading Config.toml");
        assert_eq!(t[0], "parse_config");
        assert!(t.contains(&"config.toml".to_string()) && !t.contains(&"the".to_string()));
    }
}
