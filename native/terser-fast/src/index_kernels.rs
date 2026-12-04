//! Index-ranking kernels: batched field tokenisation and bounded fuzzy expansion.
//!
//! Exact ports of `runtime/index_core_ranking.py` (`tokens_of`/`_field_tf` and
//! `fuzzy_expand`/`edit_distance`); the Python reference lives in
//! `runtime/native_kernels.py` and parity is asserted by `tests/test_native_index_kernels.py`.

use serde_json::{json, Value};
use std::collections::{HashMap, HashSet};

/// `re.findall(r"[A-Za-z0-9]+", text)` as byte ranges (ASCII only, so byte indexing is safe).
fn ascii_words(text: &str) -> Vec<&str> {
    let b = text.as_bytes();
    let mut out = Vec::new();
    let mut i = 0;
    while i < b.len() {
        if b[i].is_ascii_alphanumeric() {
            let s = i;
            while i < b.len() && b[i].is_ascii_alphanumeric() {
                i += 1;
            }
            out.push(&text[s..i]);
        } else {
            i += 1;
        }
    }
    out
}

/// Parts of one ASCII-alphanumeric word, lowercase: acronym / Camel / lower / digit runs
/// (the same segmentation as the class-based Python `split_identifier`).
fn split_word(word: &str) -> Vec<String> {
    let b = word.as_bytes();
    let n = b.len();
    let mut out = Vec::new();
    let mut i = 0;
    while i < n {
        let c = b[i];
        let end;
        if c.is_ascii_digit() {
            let mut j = i;
            while j < n && b[j].is_ascii_digit() {
                j += 1;
            }
            end = j;
        } else if c.is_ascii_uppercase() {
            let mut e = i;
            while e < n && b[e].is_ascii_uppercase() {
                e += 1;
            }
            if e - i >= 2 && e < n && b[e].is_ascii_lowercase() {
                end = e - 1; // acronym, last capital starts the next Camel word
            } else if e - i == 1 && e < n && b[e].is_ascii_lowercase() {
                let mut j = e;
                while j < n && b[j].is_ascii_lowercase() {
                    j += 1;
                }
                end = j;
            } else {
                end = e;
            }
        } else {
            let mut j = i;
            while j < n && b[j].is_ascii_lowercase() {
                j += 1;
            }
            end = j;
        }
        out.push(word[i..end].to_ascii_lowercase());
        i = end;
    }
    out
}

fn tokens_of(text: &str) -> Vec<String> {
    let mut out = Vec::new();
    for w in ascii_words(text) {
        let parts = split_word(w);
        let multi = parts.len() > 1;
        out.extend(parts);
        if multi {
            out.push(w.to_ascii_lowercase());
        }
    }
    out
}

/// `rows`: list of rows, each a list of field strings aligned with `weights`.
/// Returns one `[[[token, tf], ...], length]` per row (tokens sorted).
pub fn tokenize_rows(rows: &[Vec<String>], weights: &[f64]) -> Value {
    let threads = std::thread::available_parallelism().map(|n| n.get()).unwrap_or(1).min(8);
    if rows.len() < 256 || threads < 2 {
        return Value::Array(rows.iter().map(|r| tokenize_row(r, weights)).collect());
    }
    let step = rows.len().div_ceil(threads);
    let parts: Vec<Vec<Value>> = std::thread::scope(|s| {
        let hs: Vec<_> = rows
            .chunks(step)
            .map(|chunk| s.spawn(move || chunk.iter().map(|r| tokenize_row(r, weights)).collect::<Vec<_>>()))
            .collect();
        hs.into_iter().map(|h| h.join().unwrap_or_default()).collect()
    });
    Value::Array(parts.into_iter().flatten().collect())
}

fn tokenize_row(fields: &[String], weights: &[f64]) -> Value {
    {
        {
            let mut tf: HashMap<String, f64> = HashMap::new();
            let mut length = 0.0_f64;
            for (field, w) in fields.iter().zip(weights.iter()) {
                let toks = tokens_of(field);
                for t in toks.iter() {
                    match tf.get_mut(t.as_str()) {
                        Some(v) => *v += *w,
                        None => {
                            tf.insert(t.clone(), 0.0 + *w);
                        }
                    }
                }
                length += *w * toks.len() as f64;
            }
            let mut entries: Vec<(String, f64)> = tf.into_iter().collect();
            entries.sort_unstable_by(|a, b| a.0.cmp(&b.0));
            let pairs: Vec<Value> = entries
                .into_iter()
                .map(|(k, v)| Value::Array(vec![Value::String(k), json!(v)]))
                .collect();
            Value::Array(vec![Value::Array(pairs), json!(length)])
        }
    }
}

/// Damerau-Levenshtein (optimal string alignment) with the reference's early-out.
pub fn edit_distance(a: &[char], b: &[char], limit: usize) -> usize {
    if a == b {
        return 0;
    }
    if a.len().abs_diff(b.len()) > limit {
        return limit + 1;
    }
    let mut prev2: Option<Vec<usize>> = None;
    let mut prev: Vec<usize> = (0..=b.len()).collect();
    for i in 1..=a.len() {
        let mut cur = vec![0usize; b.len() + 1];
        cur[0] = i;
        for j in 1..=b.len() {
            let cost = usize::from(a[i - 1] != b[j - 1]);
            cur[j] = (prev[j] + 1).min(cur[j - 1] + 1).min(prev[j - 1] + cost);
            if let Some(p2) = &prev2 {
                if i > 1 && j > 1 && a[i - 1] == b[j - 2] && a[i - 2] == b[j - 1] {
                    cur[j] = cur[j].min(p2[j - 2] + 1);
                }
            }
        }
        if *cur.iter().min().unwrap_or(&0) > limit {
            return limit + 1;
        }
        prev2 = Some(prev);
        prev = cur;
    }
    prev[b.len()]
}

fn max_typos(len: usize) -> usize {
    if len < 4 {
        0
    } else if len < 8 {
        1
    } else {
        2
    }
}

/// For each token missing from `vocab` (len >= 4), up to five nearest vocabulary tokens.
pub fn fuzzy_expand(tokens: &[String], vocab: &[String]) -> Vec<(String, Vec<String>)> {
    let set: HashSet<&str> = vocab.iter().map(String::as_str).collect();
    let mut uniq: Vec<&str> = set.iter().copied().collect();
    uniq.sort_unstable();
    let chars: Vec<Vec<char>> = uniq.iter().map(|s| s.chars().collect()).collect();
    let threads = std::thread::available_parallelism().map(|n| n.get()).unwrap_or(1).min(8);
    let mut out: Vec<(String, Vec<String>)> = Vec::new();
    for tok in tokens {
        let tc: Vec<char> = tok.chars().collect();
        if set.contains(tok.as_str()) || tc.len() < 4 {
            continue;
        }
        let lim = max_typos(tc.len());
        let scan = |lo: usize, hi: usize| -> Vec<usize> {
            (lo..hi).filter(|&i| edit_distance(&tc, &chars[i], lim) <= lim).collect()
        };
        let hits: Vec<usize> = if uniq.len() < 4096 || threads < 2 {
            scan(0, uniq.len())
        } else {
            let step = uniq.len().div_ceil(threads);
            std::thread::scope(|s| {
                let hs: Vec<_> = (0..threads)
                    .map(|t| {
                        let (lo, hi) = (t * step, ((t + 1) * step).min(uniq.len()));
                        let scan = &scan;
                        s.spawn(move || if lo < hi { scan(lo, hi) } else { Vec::new() })
                    })
                    .collect();
                hs.into_iter().flat_map(|h| h.join().unwrap_or_default()).collect()
            })
        };
        if hits.is_empty() {
            continue;
        }
        // `uniq` is byte-sorted == code-point sorted, matching Python's `sorted`.
        let near: Vec<String> = hits.into_iter().take(5).map(|i| uniq[i].to_string()).collect();
        if let Some(slot) = out.iter_mut().find(|(k, _)| k == tok) {
            slot.1 = near;
        } else {
            out.push((tok.clone(), near));
        }
    }
    out
}

pub fn dispatch_fuzzy(tokens: &[String], vocab: &[String]) -> Value {
    Value::Array(
        fuzzy_expand(tokens, vocab).into_iter().map(|(k, v)| json!([k, v])).collect(),
    )
}

#[cfg(test)]
mod tests {
    use super::*;

    fn s(v: &[&str]) -> Vec<String> {
        v.iter().map(|x| x.to_string()).collect()
    }

    #[test]
    fn splits_like_reference() {
        assert_eq!(tokens_of("parseHTTPResponse2 snake_case"), s(&["parse", "http", "response", "2", "parsehttpresponse2", "snake", "case"]));
        assert_eq!(tokens_of("ABc"), s(&["a", "bc", "abc"]));
        assert_eq!(tokens_of("na\u{ef}ve"), s(&["na", "ve"]));
    }

    #[test]
    fn fuzzy_basic() {
        let r = fuzzy_expand(&s(&["respnse", "abc"]), &s(&["response", "zzzz", "respons"]));
        assert_eq!(r, vec![("respnse".to_string(), s(&["response"]))]);
    }

    #[test]
    fn osa_transposition() {
        let a: Vec<char> = "ab".chars().collect();
        let b: Vec<char> = "ba".chars().collect();
        assert_eq!(edit_distance(&a, &b, 2), 1);
    }
}

