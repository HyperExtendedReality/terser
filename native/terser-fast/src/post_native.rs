//! Narrow native classifications for successful post-tool events.
//!
//! These predicates only determine whether Python's WebFetch processing is
//! required; the caller must still run the normal loop-guard bookkeeping.
use serde_json::Value;
use serde_json::Map;

/// Only these Codex Read shapes have identical Python/Rust loop signatures.
/// The caller checks success and must delegate hybrid/economizer mode, which
/// has additional Python-managed state.
pub(crate) fn codex_read_loop_safe(tool: &str, input: &Map<String, Value>, mode: &str, loop_enabled: bool) -> bool {
    if tool != "Read" || (loop_enabled && !native_loop_mode(mode)) {
        return false;
    }
    if input.keys().any(|key| !matches!(key.as_str(), "file_path" | "offset" | "limit")) {
        return false;
    }
    let Some(path) = input.get("file_path").and_then(Value::as_str) else { return false };
    if path.trim().is_empty() || !path.is_ascii() {
        return false;
    }
    for key in ["offset", "limit"] {
        if let Some(value) = input.get(key) {
            // With no StartLine/EndLine alias, Python's `or` returns the
            // offset/limit operand itself, including zero.
            if value.as_u64().is_none() {
                return false;
            }
        }
    }
    true
}

/// TokenEconomizer's config loader forces `enabled = false` for this variable
/// even if its configuration file says otherwise; `run()` returns before any
/// turn handler or queue work. Economizer-only mode still needs Python because
/// it intentionally skips Terser's native guard.
pub(crate) fn native_loop_mode(mode: &str) -> bool {
    mode == "terser" || (mode == "hybrid" && std::env::var("TE_DISABLE").ok().is_some_and(|v|
        matches!(v.trim().to_ascii_lowercase().as_str(), "1" | "true" | "yes" | "on")))
}

/// Python's WebFetch compactor inspects a string response, or the first string
/// among result/content/text/output in an object. Other fields are metadata and
/// do not make the page eligible for compaction. Python measures characters,
/// not UTF-8 bytes. Failure events and shadow mode are handled by the caller.
pub(crate) fn web_fetch_needs_python(response: Option<&Value>, enhanced: bool) -> bool {
    if !enhanced {
        return false;
    }
    let raw = match response {
        Some(Value::String(s)) if !s.is_empty() => Some(s.as_str()),
        Some(Value::Object(obj)) => ["result", "content", "text", "output"]
            .iter()
            .find_map(|key| obj.get(*key).and_then(Value::as_str)),
        _ => None,
    };
    raw.is_some_and(|text| text.chars().count() > 800)
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    #[test]
    fn matches_python_content_selection_and_character_limit() {
        assert!(!web_fetch_needs_python(Some(&json!("a".repeat(801))), false));
        assert!(!web_fetch_needs_python(Some(&json!("é".repeat(800))), true));
        assert!(web_fetch_needs_python(Some(&json!("é".repeat(801))), true));
        assert!(!web_fetch_needs_python(Some(&json!({"metadata": "a".repeat(1000)})), true));
        assert!(!web_fetch_needs_python(Some(&json!({"result": "", "content": "a".repeat(1000)})), true));
        assert!(web_fetch_needs_python(Some(&json!({"result": null, "content": "a".repeat(801)})), true));
        assert!(!web_fetch_needs_python(None, true));
    }

    #[test]
    fn codex_read_requires_matching_signature_and_no_economizer() {
        let input = |v: Value| v.as_object().unwrap().clone();
        assert!(codex_read_loop_safe("Read", &input(json!({"file_path": "src/test.rs", "offset": 1, "limit": 20})), "terser", true));
        assert!(codex_read_loop_safe("Read", &input(json!({"file_path": "src/test.rs"})), "hybrid", false));
        assert!(!codex_read_loop_safe("Read", &input(json!({"file_path": "src/test.rs"})), "hybrid", true));
        assert!(codex_read_loop_safe("Read", &input(json!({"file_path": "src/test.rs", "offset": 0, "limit": 0})), "terser", true));
        assert!(!codex_read_loop_safe("Read", &input(json!({"file_path": "é"})), "terser", true));
        assert!(!codex_read_loop_safe("Read", &input(json!({"file_path": "x", "other": 1})), "terser", true));
    }
}
