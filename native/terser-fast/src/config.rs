use serde_json::{json, Value};
use std::collections::HashMap;
use std::env;
use std::fs::{self, OpenOptions};
use std::io::Write;
use std::path::{Path, PathBuf};
use std::time::{SystemTime, UNIX_EPOCH};

#[derive(Debug, Clone)]
pub struct Config {
    pub enabled: bool,
    pub shadow: bool,
    pub read_cache: bool,
    pub delta_diff: bool,
    pub outline_first: bool,
    pub outline_min_bytes: u64,
    pub outline_min_lines: usize,
    pub outline_backoff_limit: i64,
    pub mcp_refetch_guard: bool,
    pub codex_form_repair: bool,
    pub codex_mcp_refetch_guard: bool,
    pub mcp_dedup_window_s: f64,
    pub loop_guard: bool,
    pub thrash_streak: i64,
    pub fail_streak: i64,
    pub nudge_cooldown_s: f64,
    pub bash_compress: bool,
    pub cmd_delta: bool,
    pub enhanced_compression: bool,
    pub archive_large_outputs: bool,
    pub archive_threshold_bytes: usize,
    pub sensitive_persistence_guard: bool,
    pub subagent_model_routing: bool,
    pub subagent_auto_spawn: bool,
    pub subagent_verify: bool,
    /// Claude low-cost routing tier, kept verbatim like Python (`str(cfg.get(..) or "haiku")`).
    pub subagent_cheap_model: String,
    pub subagent_cheap_effort: String,
    /// Python `bool(cfg.get("dedup_disabled"))`; makes shell archive-recovery detection true.
    pub dedup_disabled: bool,
    pub subagent_cheap_model_antigravity: String,
    pub subagent_cheap_effort_antigravity: String,
    pub auto_approve_readonly: bool,
    pub loop_guard_mode: String,
    pub form_repair: bool,
    pub index_grep_answer: bool,
    pub python_worker: bool,
    pub context_fill_nudges: bool,
    pub compact_recall: bool,
    pub fanout_checkpoint: bool,
    pub intent_hints: bool,
    pub session_summary: bool,
    pub index_auto_init: bool,
    pub memory: bool,
    pub memory_file_context: bool,
    pub media_advisory: bool,
    /// Smallest `media_advisory_bytes` threshold (image/pdf/office); a Read below it cannot advise.
    pub media_min_bytes: u64,
}

impl Default for Config {
    fn default() -> Self {
        Self {
            enabled: true,
            shadow: false,
            read_cache: true,
            delta_diff: true,
            outline_first: true,
            outline_min_bytes: 10240,
            outline_min_lines: 250,
            outline_backoff_limit: 2,
            mcp_refetch_guard: true,
            codex_form_repair: false,
            codex_mcp_refetch_guard: false,
            mcp_dedup_window_s: 120.0,
            loop_guard: true,
            thrash_streak: 3,
            fail_streak: 3,
            nudge_cooldown_s: 45.0,
            bash_compress: true,
            cmd_delta: true,
            enhanced_compression: true,
            archive_large_outputs: true,
            archive_threshold_bytes: 16384,
            sensitive_persistence_guard: false,
            subagent_model_routing: false,
            subagent_auto_spawn: true,
            subagent_verify: true,
            subagent_cheap_model: "haiku".to_string(),
            subagent_cheap_effort: "low".to_string(),
            dedup_disabled: false,
            subagent_cheap_model_antigravity: "gemini-4-hydrogen".to_string(),
            subagent_cheap_effort_antigravity: "high".to_string(),
            auto_approve_readonly: false,
            loop_guard_mode: "hybrid".to_string(),
            form_repair: true,
            index_grep_answer: true,
            python_worker: true,
            context_fill_nudges: true,
            compact_recall: true,
            fanout_checkpoint: true,
            intent_hints: true,
            session_summary: true,
            index_auto_init: true,
            memory: true,
            memory_file_context: true,
            media_advisory: true,
            media_min_bytes: 250_000,
        }
    }
}

pub fn now_secs() -> f64 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|d| d.as_secs_f64())
        .unwrap_or(0.0)
}

fn home_dir() -> PathBuf {
    if let Ok(h) = env::var("USERPROFILE") {
        if !h.trim().is_empty() {
            return PathBuf::from(h);
        }
    }
    if let Ok(h) = env::var("HOME") {
        if !h.trim().is_empty() {
            return PathBuf::from(h);
        }
    }
    PathBuf::from(".")
}

pub fn state_home() -> PathBuf {
    if let Ok(raw) = env::var("TERSER_HOME") {
        let trimmed = raw.trim();
        if !trimmed.is_empty() {
            if let Some(rest) = trimmed.strip_prefix("~/") {
                return home_dir().join(rest);
            }
            return PathBuf::from(trimmed);
        }
    }
    home_dir().join(".terser")
}

/// Python truthiness of a JSON value.
pub fn py_truthy(v: &Value) -> bool {
    match v {
        Value::Null => false,
        Value::Bool(b) => *b,
        Value::Number(n) => n.as_f64().is_some_and(|f| f != 0.0),
        Value::String(s) => !s.is_empty(),
        Value::Array(a) => !a.is_empty(),
        Value::Object(o) => !o.is_empty(),
    }
}

/// `str(v or default)` for config values. A truthy non-string yields a marker that matches no
/// valid model or effort level, so callers conservatively treat it as an invalid setting.
fn py_str_or(v: &Value, default: &str) -> String {
    match v {
        Value::String(s) if !s.is_empty() => s.clone(),
        v if !py_truthy(v) => default.to_string(),
        _ => "\u{0}non-string".to_string(),
    }
}

fn is_truthy(val: &str) -> bool {
    matches!(
        val.trim().to_ascii_lowercase().as_str(),
        "1" | "true" | "yes" | "on"
    )
}

fn is_falsy(val: &str) -> bool {
    matches!(
        val.trim().to_ascii_lowercase().as_str(),
        "0" | "false" | "no" | "off"
    )
}

fn env_bool(key: &str) -> Option<bool> {
    let v = env::var(key).ok()?;
    if v.trim().is_empty() {
        return None;
    }
    if is_falsy(&v) {
        Some(false)
    } else if is_truthy(&v) {
        Some(true)
    } else {
        None
    }
}

pub fn load_config() -> Config {
    let mut cfg = Config::default();
    let cfg_file = state_home().join("config.json");
    if let Ok(text) = fs::read_to_string(&cfg_file) {
        if let Ok(Value::Object(map)) = serde_json::from_str::<Value>(&text) {
            if let Some(b) = map.get("enabled").and_then(|v| v.as_bool()) {
                cfg.enabled = b;
            }
            if let Some(b) = map.get("shadow").and_then(|v| v.as_bool()) {
                cfg.shadow = b;
            }
            if let Some(b) = map.get("read_cache").and_then(|v| v.as_bool()) {
                cfg.read_cache = b;
            }
            if let Some(b) = map.get("delta_diff").and_then(|v| v.as_bool()) {
                cfg.delta_diff = b;
            }
            if let Some(b) = map.get("outline_first").and_then(|v| v.as_bool()) {
                cfg.outline_first = b;
            }
            if let Some(n) = map.get("outline_min_bytes").and_then(|v| v.as_u64()) {
                cfg.outline_min_bytes = n;
            }
            if let Some(n) = map.get("outline_min_lines").and_then(|v| v.as_u64()) {
                cfg.outline_min_lines = n as usize;
            }
            if let Some(n) = map.get("outline_backoff_limit").and_then(|v| v.as_i64()) {
                cfg.outline_backoff_limit = n;
            }
            if let Some(b) = map.get("mcp_refetch_guard").and_then(|v| v.as_bool()) {
                cfg.mcp_refetch_guard = b;
            }
            if let Some(b) = map.get("codex_form_repair").and_then(|v| v.as_bool()) {
                cfg.codex_form_repair = b;
            }
            if let Some(b) = map.get("codex_mcp_refetch_guard").and_then(|v| v.as_bool()) {
                cfg.codex_mcp_refetch_guard = b;
            }
            if let Some(n) = map.get("mcp_dedup_window_s").and_then(|v| v.as_f64()) {
                cfg.mcp_dedup_window_s = n;
            }
            if let Some(b) = map.get("loop_guard").and_then(|v| v.as_bool()) {
                cfg.loop_guard = b;
            }
            if let Some(n) = map.get("thrash_streak").and_then(|v| v.as_i64()) {
                cfg.thrash_streak = n;
            }
            if let Some(b) = map.get("subagent_model_routing").and_then(|v| v.as_bool()) {
                cfg.subagent_model_routing = b;
            }
            if let Some(v) = map.get("subagent_cheap_model") {
                cfg.subagent_cheap_model = py_str_or(v, "haiku");
            }
            if let Some(v) = map.get("subagent_cheap_effort") {
                cfg.subagent_cheap_effort = py_str_or(v, "");
            }
            if let Some(v) = map.get("dedup_disabled") {
                cfg.dedup_disabled = py_truthy(v);
            }
            if let Some(b) = map.get("subagent_auto_spawn").and_then(|v| v.as_bool()) {
                cfg.subagent_auto_spawn = b;
            }
            if let Some(b) = map.get("subagent_verify").and_then(|v| v.as_bool()) {
                cfg.subagent_verify = b;
            }
            if let Some(s) = map
                .get("subagent_cheap_model_antigravity")
                .and_then(|v| v.as_str())
            {
                if !s.trim().is_empty() {
                    cfg.subagent_cheap_model_antigravity = s.trim().to_string();
                }
            }
            if let Some(s) = map
                .get("subagent_cheap_effort_antigravity")
                .and_then(|v| v.as_str())
            {
                cfg.subagent_cheap_effort_antigravity = s.trim().to_ascii_lowercase();
            }
            if let Some(b) = map.get("auto_approve_readonly").and_then(|v| v.as_bool()) {
                cfg.auto_approve_readonly = b;
            }
            if let Some(s) = map.get("loop_guard_mode").and_then(|v| v.as_str()) {
                if !s.trim().is_empty() {
                    cfg.loop_guard_mode = s.trim().to_ascii_lowercase();
                }
            }
            if let Some(b) = map.get("form_repair").and_then(|v| v.as_bool()) {
                cfg.form_repair = b;
            }
            if let Some(b) = map.get("index_grep_answer").and_then(|v| v.as_bool()) {
                cfg.index_grep_answer = b;
            }
            if let Some(b) = map.get("python_worker").and_then(|v| v.as_bool()) {
                cfg.python_worker = b;
            }
            if let Some(b) = map.get("context_fill_nudges").and_then(|v| v.as_bool()) {
                cfg.context_fill_nudges = b;
            }
            if let Some(b) = map.get("compact_recall").and_then(|v| v.as_bool()) {
                cfg.compact_recall = b;
            }
            if let Some(b) = map.get("fanout_checkpoint").and_then(|v| v.as_bool()) {
                cfg.fanout_checkpoint = b;
            }
            if let Some(b) = map.get("intent_hints").and_then(|v| v.as_bool()) {
                cfg.intent_hints = b;
            }
            if let Some(b) = map.get("session_summary").and_then(|v| v.as_bool()) {
                cfg.session_summary = b;
            }
            if let Some(b) = map.get("index_auto_init").and_then(|v| v.as_bool()) {
                cfg.index_auto_init = b;
            }
            if let Some(b) = map.get("memory").and_then(|v| v.as_bool()) {
                cfg.memory = b;
            }
            if let Some(b) = map.get("memory_file_context").and_then(|v| v.as_bool()) {
                cfg.memory_file_context = b;
            }
            if let Some(b) = map.get("media_advisory").and_then(|v| v.as_bool()) {
                cfg.media_advisory = b;
            }
            if let Some(Value::Object(limits)) = map.get("media_advisory_bytes") {
                // Mirrors hook_media: defaults overridden per kind; the smallest bounds any advisory.
                let mut kinds = [("image", 1_000_000u64), ("pdf", 500_000), ("office", 250_000)];
                for (kind, val) in kinds.iter_mut() {
                    if let Some(n) = limits.get(*kind).and_then(|v| v.as_u64()) {
                        *val = n;
                    }
                }
                cfg.media_min_bytes = kinds.iter().map(|(_, v)| *v).min().unwrap_or(0);
            }
            if let Some(n) = map.get("fail_streak").and_then(|v| v.as_i64()) {
                cfg.fail_streak = n;
            }
            if let Some(n) = map.get("nudge_cooldown_s").and_then(|v| v.as_f64()) {
                cfg.nudge_cooldown_s = n;
            }
            if let Some(b) = map.get("bash_compress").and_then(|v| v.as_bool()) {
                cfg.bash_compress = b;
            }
            if let Some(b) = map.get("cmd_delta").and_then(|v| v.as_bool()) {
                cfg.cmd_delta = b;
            }
            if let Some(b) = map.get("enhanced_compression").and_then(|v| v.as_bool()) {
                cfg.enhanced_compression = b;
            }
            if let Some(b) = map.get("archive_large_outputs").and_then(|v| v.as_bool()) {
                cfg.archive_large_outputs = b;
            }
            if let Some(n) = map.get("archive_threshold_bytes").and_then(|v| v.as_u64()) {
                cfg.archive_threshold_bytes = n as usize;
            }
            if let Some(value) = map.get("sensitive_persistence_guard") {
                // Python `bool(cfg.get(...))`: accept explicit booleans and truthy values.
                cfg.sensitive_persistence_guard = py_truthy(value);
            }
        }
    }

    if env::var("TERSER_DISABLE")
        .map(|v| is_truthy(&v))
        .unwrap_or(false)
        || env::var("TE_SIDECALL")
            .map(|v| is_truthy(&v))
            .unwrap_or(false)
    {
        cfg.enabled = false;
    }
    if env::var("TERSER_SHADOW")
        .map(|v| is_truthy(&v))
        .unwrap_or(false)
    {
        cfg.shadow = true;
    }
    if let Some(b) = env_bool("TERSER_READ_CACHE") {
        cfg.read_cache = b;
    }
    if let Some(b) = env_bool("TERSER_AUTO_APPROVE_READONLY") {
        cfg.auto_approve_readonly = b;
    }
    if let Some(b) = env_bool("TERSER_SUBAGENT_AUTO_SPAWN") {
        cfg.subagent_auto_spawn = b;
    }
    if let Some(b) = env_bool("TERSER_SUBAGENT_VERIFY") {
        cfg.subagent_verify = b;
    }
    if let Ok(v) = env::var("TERSER_SUBAGENT_CHEAP_MODEL_ANTIGRAVITY") {
        if !v.trim().is_empty() {
            cfg.subagent_cheap_model_antigravity = v.trim().to_string();
        }
    }
    if let Ok(v) = env::var("TERSER_SUBAGENT_CHEAP_EFFORT_ANTIGRAVITY") {
        cfg.subagent_cheap_effort_antigravity = v.trim().to_ascii_lowercase();
    }
    if let Ok(v) = env::var("TERSER_LOOP_GUARD_MODE") {
        if !v.trim().is_empty() {
            cfg.loop_guard_mode = v.trim().to_ascii_lowercase();
        }
    }
    if let Some(b) = env_bool("TERSER_OUTLINE_FIRST") {
        cfg.outline_first = b;
    }
    if let Some(b) = env_bool("TERSER_MCP_REFETCH_GUARD") {
        cfg.mcp_refetch_guard = b;
    }
    if let Some(b) = env_bool("TERSER_LOOP_GUARD") {
        cfg.loop_guard = b;
    }
    if let Some(b) = env_bool("TERSER_BASH_COMPRESS") {
        cfg.bash_compress = b;
    }
    if let Some(b) = env_bool("TERSER_FORM_REPAIR") {
        cfg.form_repair = b;
    }
    if let Some(b) = env_bool("TERSER_GREP_ANSWER") {
        cfg.index_grep_answer = b;
    }
    if let Some(b) = env_bool("TERSER_SUBAGENT_ROUTING") {
        cfg.subagent_model_routing = b;
    }
    if let Some(b) = env_bool("TERSER_PYTHON_WORKER") {
        cfg.python_worker = b;
    }
    if let Some(b) = env_bool("TERSER_MEMORY") {
        cfg.memory = b;
    }
    if let Some(b) = env_bool("TERSER_INTENT_HINTS") {
        cfg.intent_hints = b;
    }
    if let Some(b) = env_bool("TERSER_SESSION_SUMMARY") {
        cfg.session_summary = b;
    }
    if let Some(b) = env_bool("TERSER_SENSITIVE_PERSISTENCE_GUARD") {
        cfg.sensitive_persistence_guard = b;
    }
    cfg
}

fn atomic_write_bytes(path: &Path, bytes: &[u8]) {
    if let Some(parent) = path.parent() {
        if fs::create_dir_all(parent).is_err() {
            return;
        }
        let pid = std::process::id();
        let ts = (now_secs() * 1_000_000.0) as u64;
        let tmp = parent.join(format!(".terser.{pid}.{ts}.tmp"));
        if fs::write(&tmp, bytes).is_ok() {
            if fs::rename(&tmp, path).is_err() {
                let _ = fs::remove_file(path);
                if fs::rename(&tmp, path).is_err() {
                    let _ = fs::remove_file(&tmp);
                }
            }
        } else {
            let _ = fs::remove_file(&tmp);
        }
    }
}

pub fn atomic_write_json(path: &Path, data: &Value) {
    if let Ok(bytes) = serde_json::to_vec(data) {
        atomic_write_bytes(path, &bytes);
    }
}

pub fn atomic_write_map(path: &Path, data: &serde_json::Map<String, Value>) {
    if let Ok(bytes) = serde_json::to_vec(data) {
        atomic_write_bytes(path, &bytes);
    }
}

const SAVINGS_MAX_BYTES: u64 = 5 * 1024 * 1024;
const SAVINGS_KEEP_LINES: usize = 10_000;

fn maybe_rotate_savings(log: &Path) {
    let Ok(meta) = fs::metadata(log) else { return };
    if meta.len() <= SAVINGS_MAX_BYTES {
        return;
    }
    let Ok(text) = fs::read_to_string(log) else {
        return;
    };
    let lines: Vec<&str> = text.lines().collect();
    if lines.len() <= SAVINGS_KEEP_LINES {
        return;
    }
    let mut tail = lines[lines.len() - SAVINGS_KEEP_LINES..].join("\n");
    tail.push('\n');
    if let Some(parent) = log.parent() {
        let pid = std::process::id();
        let ts = (now_secs() * 1_000_000.0) as u64;
        let tmp = parent.join(format!(".sav.{pid}.{ts}.tmp"));
        if fs::write(&tmp, tail.as_bytes()).is_ok() {
            if fs::rename(&tmp, log).is_err() {
                let _ = fs::remove_file(log);
                if fs::rename(&tmp, log).is_err() {
                    let _ = fs::remove_file(&tmp);
                }
            }
        } else {
            let _ = fs::remove_file(&tmp);
        }
    }
}

/// Append a funnel tier event (`served` / `retry`) to `~/.terser/funnel.jsonl` (Python parity).
/// Tiers Python's `compute_tier_backoff` switched off for `host` because most of their short
/// answers were retried. The file is written by Python; data older than a day is ignored.
pub fn tier_backed_off(tier: &str, host: &str) -> bool {
    const MAX_AGE_S: f64 = 86400.0;
    let Ok(text) = fs::read_to_string(state_home().join("funnel-backoff.json")) else {
        return false;
    };
    let Ok(Value::Object(root)) = serde_json::from_str::<Value>(&text) else {
        return false;
    };
    let fresh = root
        .get("at")
        .and_then(Value::as_f64)
        .map(|at| {
            let age = now_secs() - at;
            (0.0..MAX_AGE_S).contains(&age)
        })
        .unwrap_or(false);
    fresh
        && root
            .get("disabled")
            .and_then(|d| d.get(host))
            .and_then(Value::as_array)
            .is_some_and(|tiers| tiers.iter().any(|t| t.as_str() == Some(tier)))
}

pub fn record_funnel_event(tier: &str, event: &str, host: &str) {
    let log = state_home().join("funnel.jsonl");
    if let Some(parent) = log.parent() {
        let _ = fs::create_dir_all(parent);
    }
    if fs::metadata(&log)
        .map(|m| m.len() > 4 * 1024 * 1024)
        .unwrap_or(false)
    {
        let _ = fs::rename(&log, log.with_extension("jsonl.1"));
    }
    let ts = (now_secs() * 10.0).round() / 10.0;
    let tier: String = tier.chars().take(32).collect();
    let event: String = event.chars().take(16).collect();
    let mut entry = json!({"ts": ts, "host": host, "tier": tier, "ev": event});
    add_telemetry_session(&mut entry, host);
    if let Ok(line) = serde_json::to_string(&entry) {
        if let Ok(mut fh) = OpenOptions::new().create(true).append(true).open(&log) {
            let _ = writeln!(fh, "{line}");
        }
    }
}

thread_local! {
    static SAVINGS_SESSION: std::cell::RefCell<String> = const { std::cell::RefCell::new(String::new()) };
}

pub fn set_savings_session(session: String) {
    SAVINGS_SESSION.with(|sid| *sid.borrow_mut() = session);
}

fn add_telemetry_session(entry: &mut Value, host: &str) {
    let host_keys: &[&str] = match host {
        "antigravity" => &["ANTIGRAVITY_CONVERSATION_ID"],
        "claude" => &["CLAUDE_SESSION_ID", "CLAUDE_CODE_SESSION_ID"],
        "codex" => &["CODEX_THREAD_ID"],
        _ => &[],
    };
    let current = SAVINGS_SESSION.with(|sid| sid.borrow().clone());
    let env_ids = std::iter::once(&"TERSER_SESSION_ID")
        .chain(host_keys)
        .filter_map(|key| env::var(key).ok());
    if let Some(sid) = std::iter::once(current)
        .chain(env_ids)
        .find(|sid| !sid.trim().is_empty())
    {
        entry["session_id"] = json!(sid.trim().chars().take(96).collect::<String>());
    }
}

pub fn record_savings(
    category: &str,
    raw_chars: usize,
    served_chars: usize,
    host: &str,
    detail: &str,
) {
    let saved_chars = raw_chars.saturating_sub(served_chars);
    if saved_chars == 0 {
        return;
    }
    let log = state_home().join("savings.jsonl");
    if let Some(parent) = log.parent() {
        let _ = fs::create_dir_all(parent);
    }
    maybe_rotate_savings(&log);
    // Strip private regions and redact before clipping; strict mode drops flagged detail.
    let trunc_detail: String =
        if crate::redaction::blocks_sensitive_persistence(detail, load_config().sensitive_persistence_guard) {
            String::new()
        } else {
            crate::redaction::redact_with_options(detail, true).chars().take(100).collect()
        };
    let ts = (now_secs() * 10.0).round() / 10.0;
    let mut entry = json!({
        "ts": ts,
        "host": host,
        "cat": category,
        "raw_tok": (raw_chars / 4).max(1),
        "served_tok": served_chars / 4,
        "saved_tok": (saved_chars / 4).max(1),
        "detail": trunc_detail,
    });
    add_telemetry_session(&mut entry, host);
    if let Ok(line) = serde_json::to_string(&entry) {
        if let Ok(mut fh) = OpenOptions::new().create(true).append(true).open(&log) {
            let _ = writeln!(fh, "{line}");
        }
    }
}

pub fn valid_sid(sid: &str) -> bool {
    !sid.is_empty()
        && sid.len() <= 96
        && sid
            .bytes()
            .all(|b| b.is_ascii_alphanumeric() || matches!(b, b'_' | b'.' | b'-'))
}

pub fn safe_sid_filename(sid: &str) -> String {
    sid.chars()
        .take(80)
        .map(|c| {
            if c.is_ascii_alphanumeric() || matches!(c, '_' | '.' | '-') {
                c
            } else {
                '_'
            }
        })
        .collect()
}

pub fn canonical_json(val: &Value) -> String {
    match val {
        Value::Object(map) => {
            let mut keys: Vec<&String> = map.keys().collect();
            keys.sort();
            let mut out = String::from("{");
            for (i, k) in keys.iter().enumerate() {
                if i > 0 {
                    out.push(',');
                }
                out.push_str(&serde_json::to_string(k).unwrap_or_default());
                out.push(':');
                out.push_str(&canonical_json(&map[*k]));
            }
            out.push('}');
            out
        }
        Value::Array(arr) => {
            let mut out = String::from("[");
            for (i, item) in arr.iter().enumerate() {
                if i > 0 {
                    out.push(',');
                }
                out.push_str(&canonical_json(item));
            }
            out.push(']');
            out
        }
        _ => serde_json::to_string(val).unwrap_or_else(|_| "null".to_string()),
    }
}

#[allow(dead_code)]
pub fn _unused(_m: &HashMap<String, String>) {}
