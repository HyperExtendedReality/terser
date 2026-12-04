//! Bounded, invalidation-aware cache for stable SessionStart checks, plus worker-lane detection.
//!
//! Status: library with unit tests, deliberately NOT wired into SessionStart. SessionStart
//! stays in Python (the native entry delegates it) because parity cannot be guaranteed:
//! the brief is assembled from memory, repo facts, atlas and index state, and the handler
//! also clears read caches and writes per-session flags. The only "stable checks" in that path
//! (`autopilot.quick_health`, `workspace_index_summary`) are sub-millisecond stats that Python
//! computes itself, and `session_brief` documents that a persistent index cache could hide a
//! newly built index. Caching them natively could only add staleness without removing the
//! Python process, so no consumer exists. `is_worker_lane` likewise has no consumer: no
//! vault-hint feature exists in Terser to suppress. Do not describe either as active.
//!
//! Cache contract
//! - Only allow-listed, workspace-scoped, non-private namespaces are stored (`NAMESPACES`).
//!   Per-session state (session ids, flags, briefs), memory text, prompts and anything
//!   privacy- or freshness-sensitive must never be cached here.
//! - An entry is valid only while (a) its TTL has not elapsed, (b) the caller's
//!   configuration digest is unchanged, and (c) every dependency file still has the
//!   recorded mtime and size (a file appearing or vanishing also invalidates).
//! - Bounds: `MAX_ENTRIES` entries (oldest evicted), `MAX_VALUE_BYTES` per value; larger
//!   values are refused rather than truncated.
//! - Writes are atomic renames. Concurrent writers can lose an update (last rename wins);
//!   that only costs a recompute because a reader never trusts anything it cannot validate.

use crate::config::atomic_write_json;
use serde_json::{json, Map, Value};
use sha2::{Digest, Sha256};
use std::fs;
use std::path::{Path, PathBuf};
use std::time::UNIX_EPOCH;

pub const NAMESPACES: &[&str] = &["health", "index_summary", "env_facts"];
pub const MAX_ENTRIES: usize = 32;
pub const MAX_VALUE_BYTES: usize = 8 * 1024;
pub const DEFAULT_TTL_S: f64 = 600.0;
const FILE_NAME: &str = "session-start-cache.json";

fn cache_path(root: &Path) -> PathBuf {
    root.join(FILE_NAME)
}

fn entry_key(namespace: &str, scope: &str) -> String {
    let digest = Sha256::digest(scope.as_bytes());
    let hex: String = digest.iter().take(8).map(|b| format!("{b:02x}")).collect();
    format!("{namespace}:{hex}")
}

/// `[path, mtime_ns, size]`, or `[path, null, null]` when the file is absent.
fn dep_signature(path: &Path) -> Value {
    let p = path.to_string_lossy().to_string();
    match fs::metadata(path) {
        Ok(meta) => {
            let mtime = meta
                .modified()
                .ok()
                .and_then(|t| t.duration_since(UNIX_EPOCH).ok())
                .map(|d| d.as_nanos().to_string())
                .unwrap_or_default();
            json!([p, mtime, meta.len()])
        }
        Err(_) => json!([p, null, null]),
    }
}

fn read_entries(root: &Path) -> Map<String, Value> {
    fs::read_to_string(cache_path(root))
        .ok()
        .and_then(|t| serde_json::from_str::<Value>(&t).ok())
        .and_then(|v| v.get("entries").and_then(Value::as_object).cloned())
        .unwrap_or_default()
}

/// Return the cached value when it is still valid for this scope, config and dependencies.
pub fn get(
    root: &Path,
    namespace: &str,
    scope: &str,
    config_digest: &str,
    deps: &[PathBuf],
    ttl_s: f64,
    now: f64,
) -> Option<Value> {
    if !NAMESPACES.contains(&namespace) {
        return None;
    }
    let entries = read_entries(root);
    let entry = entries.get(&entry_key(namespace, scope))?.as_object()?;
    let ts = entry.get("ts")?.as_f64()?;
    if now < ts || now - ts > ttl_s {
        return None;
    }
    if entry.get("cfg")?.as_str()? != config_digest {
        return None;
    }
    let recorded = entry.get("deps")?.as_array()?;
    if recorded.len() != deps.len() {
        return None;
    }
    for (rec, dep) in recorded.iter().zip(deps) {
        if *rec != dep_signature(dep) {
            return None;
        }
    }
    entry.get("value").cloned()
}

/// Store a value. Returns false (and stores nothing) for a disallowed namespace or an
/// oversized value.
pub fn put(
    root: &Path,
    namespace: &str,
    scope: &str,
    config_digest: &str,
    deps: &[PathBuf],
    value: &Value,
    now: f64,
) -> bool {
    if !NAMESPACES.contains(&namespace) {
        return false;
    }
    let size = serde_json::to_vec(value).map(|b| b.len()).unwrap_or(usize::MAX);
    if size > MAX_VALUE_BYTES {
        return false;
    }
    let mut entries = read_entries(root);
    entries.insert(
        entry_key(namespace, scope),
        json!({
            "ts": now,
            "cfg": config_digest,
            "deps": deps.iter().map(|d| dep_signature(d)).collect::<Vec<_>>(),
            "value": value,
        }),
    );
    while entries.len() > MAX_ENTRIES {
        let oldest = entries
            .iter()
            .min_by(|a, b| {
                let ta = a.1.get("ts").and_then(Value::as_f64).unwrap_or(0.0);
                let tb = b.1.get("ts").and_then(Value::as_f64).unwrap_or(0.0);
                ta.partial_cmp(&tb).unwrap_or(std::cmp::Ordering::Equal)
            })
            .map(|(k, _)| k.clone());
        match oldest {
            Some(k) => {
                entries.remove(&k);
            }
            None => break,
        }
    }
    atomic_write_json(&cache_path(root), &json!({"v": 1, "entries": entries}));
    true
}

#[derive(Debug, PartialEq, Eq)]
pub enum Lane {
    /// A host-provided signal says this session is a delegated worker.
    Worker(&'static str),
    /// No worker signal. Includes hosts that provide none: unknown is treated as primary so
    /// normal session behavior is preserved.
    Primary,
}

fn truthy(v: &str) -> bool {
    matches!(v.trim().to_ascii_lowercase().as_str(), "1" | "true" | "yes" | "on")
}

/// Detect a worker lane from explicit signals only: the `TERSER_WORKER_LANE` override, or a
/// non-empty `agent_id` / `agent_type` string in the hook payload (Claude Code attaches these
/// when a hook fires inside a subagent). The payload fields are documented host behavior but
/// have not been verified against a live host in this repository.
pub fn detect_lane(payload: &Map<String, Value>, env_override: Option<&str>) -> Lane {
    if env_override.is_some_and(truthy) {
        return Lane::Worker("env:TERSER_WORKER_LANE");
    }
    for (key, label) in [("agent_id", "payload:agent_id"), ("agent_type", "payload:agent_type")] {
        if payload
            .get(key)
            .and_then(Value::as_str)
            .is_some_and(|s| !s.trim().is_empty())
        {
            return Lane::Worker(label);
        }
    }
    Lane::Primary
}

#[cfg(test)]
mod tests {
    use super::*;

    fn tmp(name: &str) -> PathBuf {
        let d = std::env::temp_dir().join(format!("terser-sc-{name}-{}", std::process::id()));
        let _ = fs::remove_dir_all(&d);
        fs::create_dir_all(&d).unwrap();
        d
    }

    #[test]
    fn hit_then_invalidated_by_dep_config_ttl_and_scope() {
        let root = tmp("inval");
        let dep = root.join("dep.txt");
        fs::write(&dep, "a").unwrap();
        let deps = vec![dep.clone()];
        assert!(put(&root, "health", "/ws", "cfg1", &deps, &json!({"ok": true}), 100.0));
        assert_eq!(get(&root, "health", "/ws", "cfg1", &deps, 600.0, 150.0), Some(json!({"ok": true})));
        // other workspace scope and other namespace never see it
        assert!(get(&root, "health", "/other", "cfg1", &deps, 600.0, 150.0).is_none());
        assert!(get(&root, "env_facts", "/ws", "cfg1", &deps, 600.0, 150.0).is_none());
        // config change, ttl expiry, clock skew
        assert!(get(&root, "health", "/ws", "cfg2", &deps, 600.0, 150.0).is_none());
        assert!(get(&root, "health", "/ws", "cfg1", &deps, 600.0, 701.0).is_none());
        assert!(get(&root, "health", "/ws", "cfg1", &deps, 600.0, 50.0).is_none());
        // dependency content change (size differs) invalidates
        fs::write(&dep, "abc").unwrap();
        assert!(get(&root, "health", "/ws", "cfg1", &deps, 600.0, 150.0).is_none());
        // dependency appearing invalidates an entry recorded while absent
        let missing = vec![root.join("later.txt")];
        assert!(put(&root, "health", "/ws", "cfg1", &missing, &json!(1), 100.0));
        assert!(get(&root, "health", "/ws", "cfg1", &missing, 600.0, 120.0).is_some());
        fs::write(&missing[0], "x").unwrap();
        assert!(get(&root, "health", "/ws", "cfg1", &missing, 600.0, 120.0).is_none());
        let _ = fs::remove_dir_all(&root);
    }

    #[test]
    fn refuses_unlisted_namespace_and_oversized_values() {
        let root = tmp("refuse");
        assert!(!put(&root, "session_brief", "/ws", "c", &[], &json!("x"), 1.0));
        let big = Value::String("x".repeat(MAX_VALUE_BYTES + 1));
        assert!(!put(&root, "health", "/ws", "c", &[], &big, 1.0));
        assert!(!cache_path(&root).exists());
        let _ = fs::remove_dir_all(&root);
    }

    #[test]
    fn evicts_oldest_beyond_bound() {
        let root = tmp("evict");
        for i in 0..(MAX_ENTRIES + 5) {
            assert!(put(&root, "env_facts", &format!("/ws{i}"), "c", &[], &json!(i), i as f64));
        }
        assert_eq!(read_entries(&root).len(), MAX_ENTRIES);
        assert!(get(&root, "env_facts", "/ws0", "c", &[], 1e9, 100.0).is_none());
        assert!(get(&root, "env_facts", &format!("/ws{}", MAX_ENTRIES + 4), "c", &[], 1e9, 100.0).is_some());
        let _ = fs::remove_dir_all(&root);
    }

    #[test]
    fn corrupt_file_is_a_miss_and_is_replaced() {
        let root = tmp("corrupt");
        fs::write(cache_path(&root), "{not json").unwrap();
        assert!(get(&root, "health", "/ws", "c", &[], 600.0, 1.0).is_none());
        assert!(put(&root, "health", "/ws", "c", &[], &json!(1), 1.0));
        assert!(get(&root, "health", "/ws", "c", &[], 600.0, 2.0).is_some());
        let _ = fs::remove_dir_all(&root);
    }

    #[test]
    fn concurrent_writers_leave_a_readable_bounded_file() {
        let root = tmp("conc");
        let handles: Vec<_> = (0..8)
            .map(|t| {
                let r = root.clone();
                std::thread::spawn(move || {
                    for i in 0..10 {
                        put(&r, "env_facts", &format!("/w{t}-{i}"), "c", &[], &json!(i), (t * 10 + i) as f64);
                    }
                })
            })
            .collect();
        for h in handles {
            h.join().unwrap();
        }
        let n = read_entries(&root).len();
        assert!(n >= 1 && n <= MAX_ENTRIES, "entries={n}");
        let _ = fs::remove_dir_all(&root);
    }

    #[test]
    fn worker_lane_uses_only_explicit_signals() {
        let mut p = Map::new();
        assert_eq!(detect_lane(&p, None), Lane::Primary);
        assert_eq!(detect_lane(&p, Some("0")), Lane::Primary);
        assert_eq!(detect_lane(&p, Some("1")), Lane::Worker("env:TERSER_WORKER_LANE"));
        p.insert("agent_id".into(), json!("  "));
        assert_eq!(detect_lane(&p, None), Lane::Primary);
        p.insert("agent_id".into(), json!("a1b2"));
        assert_eq!(detect_lane(&p, None), Lane::Worker("payload:agent_id"));
        let mut q = Map::new();
        q.insert("agent_type".into(), json!("Explore"));
        assert_eq!(detect_lane(&q, None), Lane::Worker("payload:agent_type"));
        // lookalike fields, e.g. a model or prompt mentioning "agent", are not signals
        let mut r = Map::new();
        r.insert("source".into(), json!("startup"));
        r.insert("prompt".into(), json!("agent_id=1"));
        assert_eq!(detect_lane(&r, None), Lane::Primary);
    }
}
