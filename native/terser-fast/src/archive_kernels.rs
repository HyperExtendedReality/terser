//! Archive kernels (WS5): private-region strip + redaction + content-addressed dedup digest
//! in one native pass. Python parity reference: `runtime/archive_native.py`.
//!
//! Dispatched through `terser-fast kernel archive_prepare` / `archive_digests`.

use crate::redaction;
use serde_json::{json, Value};
use sha2::{Digest, Sha256};

fn hex12(bytes: &[u8]) -> String {
    let mut h = Sha256::new();
    h.update(bytes);
    let d = h.finalize();
    let mut s = String::with_capacity(12);
    for b in d.iter().take(6) {
        s.push_str(&format!("{b:02x}"));
    }
    s
}

/// Strip private regions, redact, and compute the 12-hex content id of the persisted text.
pub fn archive_prepare(text: &str, command: bool) -> Value {
    let stripped = redaction::strip_private_regions(text);
    let had_private = stripped != text;
    let safe = redaction::redact_with_options(&stripped, command);
    let kinds = redaction::sensitive_kinds(text);
    json!({
        "safe_text": safe,
        "id": hex12(safe.as_bytes()),
        "had_private": had_private,
        "redacted": safe != stripped,
        "sensitive_kinds": kinds,
        "bytes": safe.len(),
    })
}

/// Content ids (12 hex of sha256) for many already-safe texts.
pub fn archive_digests(texts: &[String]) -> Vec<String> {
    texts.iter().map(|t| hex12(t.as_bytes())).collect()
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn prepare_strips_private_and_hashes_safe_text() {
        let v = archive_prepare("a <private>secret</private> b", false);
        assert_eq!(v["safe_text"], "a  b");
        assert_eq!(v["had_private"], true);
        assert_eq!(v["id"], archive_digests(&["a  b".to_string()])[0]);
    }

    #[test]
    fn multibyte_text_does_not_panic_keyword_scan() {
        let v = archive_prepare("h\u{e9}llo \u{1F600} x <priv", false);
        assert_eq!(v["had_private"], true);
        let _ = archive_prepare("\u{1F600}\u{1F600}\u{1F600}", true);
    }

    #[test]
    fn digest_matches_known_sha256_prefix() {
        // sha256("abc") = ba7816bf8f01...
        assert_eq!(archive_digests(&["abc".to_string()])[0], "ba7816bf8f01");
    }
}
