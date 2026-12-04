//! Batch token estimator kernel: byte-exact mirror of `runtime/token_estimator.py::classify` and
//! `estimate_detailed` for ASCII-dominant text.
//!
//! Parity policy: the Python reference uses Unicode-aware regexes (`\d`, `\s`, `\b`, `lstrip`). To
//! stay exact, this kernel only answers when the 20000-character sample is pure ASCII or is
//! dominated (> 25%) by non-ASCII (class `nonascii`, which needs no regex). Anything in between
//! yields `null` for that text and the Python bridge computes it.

use serde_json::{json, Value};

const SAMPLE_CHARS: usize = 20000;
const KEYWORDS: [&str; 10] =
    ["def", "class", "import", "from", "function", "const", "let", "var", "fn", "pub"];

fn is_py_space(b: u8) -> bool {
    matches!(b, b' ' | b'\t' | b'\n' | b'\r' | 0x0b | 0x0c | 0x1c | 0x1d | 0x1e | 0x1f)
}
fn is_re_space(b: u8) -> bool {
    matches!(b, b' ' | b'\t' | b'\n' | b'\r' | 0x0b | 0x0c)
}
fn is_word(b: u8) -> bool {
    b == b'_' || b.is_ascii_alphanumeric()
}

fn count_sub(s: &[u8], pat: &[u8]) -> usize {
    let (mut i, mut n) = (0, 0);
    while i + pat.len() <= s.len() {
        if &s[i..i + pat.len()] == pat {
            n += 1;
            i += pat.len();
        } else {
            i += 1;
        }
    }
    n
}

fn digits(s: &[u8], at: usize, n: usize) -> bool {
    at + n <= s.len() && s[at..at + n].iter().all(u8::is_ascii_digit)
}

fn log_alt(s: &[u8], q: usize) -> bool {
    let rest = &s[q..];
    if rest.is_empty() {
        return false;
    }
    if digits(s, q, 4) && s.get(q + 4) == Some(&b'-') && digits(s, q + 5, 2)
        && s.get(q + 7) == Some(&b'-') && digits(s, q + 8, 2)
    {
        return true;
    }
    if rest[0] == b'[' && digits(s, q + 1, 1) {
        return true;
    }
    if digits(s, q, 2) && s.get(q + 2) == Some(&b':') && digits(s, q + 3, 2)
        && s.get(q + 5) == Some(&b':') && digits(s, q + 6, 2)
    {
        return true;
    }
    for p in [&b"ERROR"[..], b"WARN", b"INFO", b"DEBUG"] {
        if rest.starts_with(p) {
            return true;
        }
    }
    let mut e = q;
    while e < s.len() && s[e].is_ascii_alphabetic() {
        e += 1;
    }
    e - q >= 6 && s.get(e) == Some(&b':') && &s[e - 5..e] == b"Error"
}

fn log_matches(s: &[u8]) -> usize {
    let (mut n, mut p) = (0usize, 0usize);
    while p <= s.len() {
        if p == 0 || s[p - 1] == b'\n' {
            let mut q = p;
            while q < s.len() && is_re_space(s[q]) {
                q += 1;
            }
            if log_alt(s, q) {
                n += 1;
                let mut e = q;
                while e < s.len() && s[e] != b'\n' {
                    e += 1;
                }
                p = e + 1;
                continue;
            }
        }
        p += 1;
    }
    n
}

fn kw_at(s: &[u8], q: usize) -> Option<usize> {
    let rest = &s[q..];
    let mut cands: Vec<&[u8]> = KEYWORDS.iter().map(|k| k.as_bytes()).collect();
    cands.push(b"#include");
    for k in cands {
        if rest.starts_with(k) && s.get(q + k.len()).map_or(true, |b| !is_word(*b)) {
            return Some(q + k.len());
        }
    }
    None
}

fn code_matches(s: &[u8]) -> usize {
    let (mut n, mut i) = (0usize, 0usize);
    while i < s.len() {
        if b"{};=<>()[]".contains(&s[i]) {
            n += 1;
            i += 1;
            continue;
        }
        if i == 0 || s[i - 1] == b'\n' {
            let mut q = i;
            while q < s.len() && is_re_space(s[q]) {
                q += 1;
            }
            if let Some(end) = kw_at(s, q) {
                n += 1;
                i = end;
                continue;
            }
        }
        i += 1;
    }
    n
}

/// `Some(class)` when answerable with exact parity, `None` to delegate to Python.
pub fn classify(text: &str) -> Option<&'static str> {
    if text.is_empty() {
        return Some("prose");
    }
    let end = text.char_indices().nth(SAMPLE_CHARS).map_or(text.len(), |(i, _)| i);
    let sample = &text[..end];
    let n = sample.chars().count();
    let non = sample.chars().filter(|c| (*c as u32) > 127).count();
    if non as f64 / n as f64 > 0.25 {
        return Some("nonascii");
    }
    if non > 0 {
        return None;
    }
    let s = sample.as_bytes();
    let start = s.iter().position(|b| !is_py_space(*b)).unwrap_or(s.len());
    let first = s.get(start);
    if (first.is_none() || matches!(first, Some(b'{') | Some(b'['))) && count_sub(s, b"\":") >= 3 {
        return Some("json");
    }
    let lines = s.iter().filter(|b| **b == b'\n').count() + 1;
    if log_matches(s) as f64 / lines as f64 > 0.3 {
        return Some("log");
    }
    if code_matches(s) as f64 / n as f64 > 0.03 {
        return Some("code");
    }
    Some("prose")
}

/// Mirror of `estimate_detailed`. `table` is the persisted calibration table (or null).
pub fn estimate_detailed(text: &str, model: &str, table: &Value) -> Option<Value> {
    if text.is_empty() {
        return Some(json!({"tokens": 0, "basis": "empty", "class": null}));
    }
    let cls = classify(text)?;
    let entry = table.get("models").and_then(|m| m.get(model)).and_then(|m| m.get(cls));
    if let Some(e) = entry {
        let usable = e.get("usable").map_or(false, |u| match u {
            Value::Bool(b) => *b,
            Value::Null => false,
            Value::Number(n) => n.as_f64().map_or(false, |f| f != 0.0),
            Value::String(s) => !s.is_empty(),
            _ => true,
        });
        let cpt = e.get("cpt").and_then(Value::as_f64).filter(|c| *c != 0.0);
        if let (true, Some(cpt)) = (usable, cpt) {
            let chars = text.chars().count() as f64;
            let t = (chars / cpt).round_ties_even().max(1.0) as i64;
            return Some(json!({"tokens": t, "basis": "calibrated", "class": cls,
                               "n_samples": e.get("n_samples").cloned().unwrap_or(Value::Null)}));
        }
    }
    let chars = text.chars().count() as i64;
    Some(json!({"tokens": ((chars + 3) / 4).max(1), "basis": "fallback_chars4", "class": cls}))
}

pub fn estimate_batch(texts: &[String], model: &str, table: &Value) -> Value {
    Value::Array(
        texts.iter().map(|t| estimate_detailed(t, model, table).unwrap_or(Value::Null)).collect(),
    )
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn classes() {
        assert_eq!(classify(""), Some("prose"));
        assert_eq!(classify("hello world, plain words only"), Some("prose"));
        assert_eq!(classify("{\"a\": 1, \"b\": 2, \"c\": 3}"), Some("json"));
        assert_eq!(classify("def f(x):\n    return x\n"), Some("code"));
        assert_eq!(classify("2024-01-02 INFO a\nERROR b\nWARN c"), Some("log"));
        assert_eq!(classify("日本語のテキストです"), Some("nonascii"));
        assert_eq!(classify("a long ascii sentence with one é"), None);
    }

    #[test]
    fn estimates() {
        let t = json!({"models": {"m": {"prose": {"usable": true, "cpt": 2.5, "n_samples": 40}}}});
        let r = estimate_detailed("hello world!", "m", &t).unwrap();
        assert_eq!(r["basis"], "calibrated");
        assert_eq!(r["tokens"], 5);
        let r = estimate_detailed("hello world!", "other", &t).unwrap();
        assert_eq!(r["tokens"], 3);
        assert_eq!(estimate_detailed("", "m", &t).unwrap()["basis"], "empty");
    }
}
