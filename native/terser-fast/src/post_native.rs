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

/// Whether the hybrid path's TokenEconomizer call provably does nothing for this event, so that
/// running only Terser's native guard yields identical output and state. Everything else in
/// hybrid mode (TurnGuard folds, session documents, repo pinning, hookqueue replays, nudges)
/// stays in Python: it needs repo identity, config merging and the 500-line `TurnGuard`.
///
/// Two inert shapes exist, both of which Python resolves before any write:
/// * the session id fails `loop_guard._SID_RE` (`record_economizer_turn_event` returns early);
/// * a Claude/Codex sub-agent event (`agent_id` truthy) of a session TE already pinned:
///   `LiveController.post_tool` answers `{}` first thing. Python still takes the session lock
///   (touching its file), prunes idle locks at most daily, and drains the session queue, so
///   this applies only when the prune marker is fresh and the queue empty; the lock file is
///   created/touched exactly as Python does.
pub(crate) fn economizer_inert(host: &str, payload: &Map<String, Value>, sid: &str) -> bool {
    if !crate::config::valid_sid(sid) {
        // Python stringifies a non-string id (`str(123)` is a valid sid) where Rust sees none.
        return !["session_id", "sessionId", "conversationId", "conversation_id"]
            .iter()
            .any(|k| payload.get(*k).is_some_and(|v| !v.is_null() && !v.is_string()));
    }
    if !matches!(host, "claude" | "codex") || !truthy(payload.get("agent_id")) {
        return false;
    }
    let Some(te_sid) = payload.get("session_id").and_then(Value::as_str).filter(|s| !s.is_empty()) else {
        return false;
    };
    let Some(root) = te_root() else { return false };
    let pin_name = sanitize(te_sid) + ".json";
    let Ok(text) = std::fs::read_to_string(root.join("sessions").join(host).join(&pin_name)) else { return false };
    let pinned = serde_json::from_str::<Value>(&text).ok().is_some_and(|doc| {
        ["key", "root"].iter().all(|k| doc.get(*k).is_some_and(|v| truthy(Some(v))))
    });
    if !pinned {
        return false;
    }
    let base = root.join("locks").join(host);
    let fresh = std::fs::metadata(base.join(".pruned"))
        .and_then(|m| m.modified())
        .ok()
        .and_then(|t| t.elapsed().ok())
        .is_some_and(|age| age.as_secs_f64() < 86400.0);
    if !fresh {
        return false;
    }
    let name = sanitize(te_sid);
    let name = if name.is_empty() { "unknown".to_string() } else { name };
    let queue = base.join(format!("{name}.queue"));
    match std::fs::read_dir(&queue) {
        Ok(entries) => {
            if entries.flatten().any(|e| e.file_name().to_string_lossy().ends_with(".json")) {
                return false;
            }
        }
        Err(e) if e.kind() == std::io::ErrorKind::NotFound => {}
        Err(_) => return false,
    }
    // Python: open(".<name>.lock", "a+") then utime when the lock was taken.
    std::fs::OpenOptions::new()
        .write(true)
        .create(true)
        .truncate(false)
        .open(base.join(format!(".{name}.lock")))
        .and_then(|f| f.set_modified(std::time::SystemTime::now()))
        .is_ok()
}

fn truthy(v: Option<&Value>) -> bool {
    match v {
        None | Some(Value::Null) | Some(Value::Bool(false)) => false,
        Some(Value::String(s)) => !s.is_empty(),
        Some(Value::Number(n)) => n.as_f64().is_some_and(|f| f != 0.0),
        Some(Value::Array(a)) => !a.is_empty(),
        Some(Value::Object(o)) => !o.is_empty(),
        Some(Value::Bool(true)) => true,
    }
}

/// `re.sub(r"[^A-Za-z0-9._-]", "_", s)[:200]`
fn sanitize(s: &str) -> String {
    s.chars()
        .map(|c| if c.is_ascii_alphanumeric() || matches!(c, '.' | '_' | '-') { c } else { '_' })
        .take(200)
        .collect()
}

/// TokenEconomizer's `paths.state_root`, for an absolute root only (Python would `abspath`).
fn te_root() -> Option<std::path::PathBuf> {
    let configured = std::env::var("TOKENECONOMIZER_HOME").ok().filter(|v| !v.is_empty());
    let path = match configured {
        Some(v) => std::path::PathBuf::from(v),
        None => {
            let home = if cfg!(windows) { std::env::var("USERPROFILE") } else { std::env::var("HOME") };
            std::path::PathBuf::from(home.ok().filter(|h| !h.is_empty())?).join(".tokeneconomizer")
        }
    };
    (path.is_absolute() && !path.components().any(|c| matches!(c, std::path::Component::ParentDir | std::path::Component::CurDir))).then_some(path)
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
    fn economizer_inert_only_for_unusable_ids_and_unpinned_free_shapes() {
        let input = |v: Value| v.as_object().unwrap().clone();
        assert!(economizer_inert("claude", &input(json!({})), ""));
        assert!(economizer_inert("claude", &input(json!({"session_id": ""})), ""));
        assert!(!economizer_inert("claude", &input(json!({"session_id": 123})), ""));
        assert!(!economizer_inert("claude", &input(json!({"session_id": "ok"})), "ok"));
        // A sub-agent event without a TE pin on disk still needs Python's settle().
        assert!(!economizer_inert("claude", &input(json!({"session_id": "ok", "agent_id": "a"})), "ok--a"));
        assert!(!truthy(Some(&json!(0))) && !truthy(Some(&json!(""))) && truthy(Some(&json!([1]))));
        assert_eq!(sanitize("a b/é"), "a_b__");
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
