//! Redacted, rotating JSONL error logger & worker dispatch telemetry (Python parity).

use crate::config::{atomic_write_json, now_secs, state_home};
use crate::redaction::redact;
use serde_json::{json, Map, Value};
use std::fs::{self, OpenOptions};
use std::io::Write;

const MAX_LOG_BYTES: u64 = 1024 * 1024;

/// Append a redacted, 1 MiB-rotating JSONL record to `~/.terser/errors.jsonl`.
pub fn log_error(component: &str, event: &str, host: &str, exc_type: &str, message: &str) {
    let home = state_home();
    if fs::create_dir_all(&home).is_err() {
        return;
    }
    let log = home.join("errors.jsonl");
    if let Ok(meta) = fs::metadata(&log) {
        if meta.len() >= MAX_LOG_BYTES {
            let _ = fs::rename(&log, home.join("errors.jsonl.1"));
        }
    }
    let clean_msg: String = redact(message).chars().take(500).collect();
    let entry = json!({
        "ts": (now_secs() * 1000.0).round() / 1000.0,
        "component": component,
        "event": event,
        "host": host,
        "session_id": "",
        "exc_type": exc_type,
        "message": clean_msg,
    });
    if let Ok(mut fh) = OpenOptions::new().create(true).append(true).open(&log) {
        let _ = writeln!(fh, "{entry}");
    }
}

/// Increment a dispatch counter (`native`, `worker_hit`, `worker_fallback`, `worker_lost`)
/// in `~/.terser/worker-stats.json` for `terse status` observability.
pub fn record_dispatch_stat(bucket: &str) {
    let home = state_home();
    let path = home.join("worker-stats.json");
    let mut map: Map<String, Value> = fs::read_to_string(&path)
        .ok()
        .and_then(|s| serde_json::from_str::<Value>(&s).ok())
        .and_then(|v| v.as_object().cloned())
        .unwrap_or_default();
    let cur = map.get(bucket).and_then(Value::as_u64).unwrap_or(0);
    map.insert(bucket.to_string(), Value::from(cur.saturating_add(1)));
    map.insert("updated_at".to_string(), Value::from(now_secs()));
    let _ = atomic_write_json(&path, &Value::Object(map));
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn log_error_redacts_secrets() {
        let dir = std::env::temp_dir().join(format!("terser-errlog-{}", std::process::id()));
        let _ = fs::remove_dir_all(&dir);
        std::env::set_var("TERSER_HOME", &dir);
        log_error(
            "terser_fast",
            "PreToolUse",
            "antigravity",
            "WorkerLost",
            "failed with token=ghp_1234567890abcdefghij12345",
        );
        let content = fs::read_to_string(dir.join("errors.jsonl")).unwrap();
        assert!(content.contains("\"component\":\"terser_fast\""));
        assert!(content.contains("[REDACTED]"));
        assert!(!content.contains("ghp_1234567890"));
        let _ = fs::remove_dir_all(&dir);
    }
}
