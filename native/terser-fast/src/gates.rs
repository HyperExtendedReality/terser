//! Exact "nothing to do" gates that let terser-fast answer hook events without starting
//! Python. Every gate either proves the Python handler would emit nothing (and change no
//! state), or returns `false` so the caller delegates as before. They never produce output
//! of their own, so the agent sees byte-identical results either way.

use crate::config::{now_secs, safe_sid_filename, state_home, valid_sid, Config};
use serde_json::{Map, Value};
use std::env;
use std::fs;
use std::path::{Path, PathBuf};
use std::time::UNIX_EPOCH;

/// Mirrors `runtime/loop_guard.py::FORM_REPAIR_GATE_FILE` / `FORM_REPAIR_GATE_TTL_S`.
const FORM_REPAIR_GATE_FILE: &str = "form-repair-gate.json";
const FORM_REPAIR_GATE_TTL_S: f64 = 600.0;
/// Mirrors `runtime/unified_hook.py::_ROLLUP_LEASE_SECONDS`.
pub const ROLLUP_LEASE_SECONDS: f64 = 30.0;

/// Mirrors `unified_hook._workspace`.
pub fn workspace(payload: &Map<String, Value>) -> String {
    if let Some(Value::Array(items)) = payload.get("workspacePaths") {
        for item in items {
            if let Some(s) = item.as_str() {
                if !s.trim().is_empty() {
                    return s.trim().to_string();
                }
            }
        }
    }
    if let Some(s) = payload.get("cwd").and_then(Value::as_str) {
        if !s.trim().is_empty() {
            return s.trim().to_string();
        }
    }
    if let Ok(dir) = env::var("CLAUDE_PROJECT_DIR") {
        if !dir.is_empty() {
            return dir;
        }
    }
    env::current_dir()
        .map(|p| p.to_string_lossy().into_owned())
        .unwrap_or_default()
}

/// True when a `.contextignore` exists for this workspace or globally. Reads then go to
/// Python, which owns the gitignore-style matching (`runtime/user_filters.py`).
pub fn contextignore_present(ws: &str) -> bool {
    (!ws.is_empty() && Path::new(ws).join(".contextignore").is_file())
        || state_home().join(".contextignore").is_file()
}

/// True when a `command-filters.toml` exists (user or project level). Shell output then
/// goes to Python, which applies the user's filters and exclusions.
pub fn command_filters_present(ws: &str) -> bool {
    (!ws.is_empty()
        && Path::new(ws)
            .join(".terser")
            .join("command-filters.toml")
            .is_file())
        || state_home().join("command-filters.toml").is_file()
}

/// `[mtime_ns, size]`, matching Python's `os.stat` (`st_mtime_ns`, `st_size`).
fn stat_sig(path: &str) -> Option<(u128, u64)> {
    let meta = fs::metadata(path).ok()?;
    let mtime = meta
        .modified()
        .ok()?
        .duration_since(UNIX_EPOCH)
        .ok()?
        .as_nanos();
    Some((mtime, meta.len()))
}

fn sig_matches(recorded: Option<&Value>, path: &str) -> bool {
    let actual = if path.is_empty() {
        None
    } else {
        stat_sig(path)
    };
    match (recorded, actual) {
        (None | Some(Value::Null), None) => true,
        (Some(Value::Array(pair)), Some((mtime, size))) if pair.len() == 2 => {
            pair[0].as_u64().map(u128::from) == Some(mtime) && pair[1].as_u64() == Some(size)
        }
        _ => false,
    }
}

fn env_str(key: &str) -> String {
    env::var(key).unwrap_or_default()
}

/// The fresh, signature-valid form-repair gate entry for `(host, ws)`, if any. An entry is
/// only trusted while every input that decided it (facts file, `.git/config`, TokenEconomizer
/// env, TTL) is unchanged, so its decision equals running `loop_guard.apply_form_repair`.
fn form_repair_gate_entry(host: &str, ws: &str, cfg: &Config) -> Option<Map<String, Value>> {
    if !cfg.form_repair || cfg.shadow || ws.is_empty() {
        return None;
    }
    let text = fs::read_to_string(state_home().join(FORM_REPAIR_GATE_FILE)).ok()?;
    let Value::Object(mut gate) = serde_json::from_str::<Value>(&text).ok()? else {
        return None;
    };
    let Some(Value::Object(entry)) = gate.remove(&format!("{host}|{ws}")) else {
        return None;
    };
    let s = |k: &str| entry.get(k).and_then(Value::as_str).unwrap_or("").to_string();
    let fresh = entry
        .get("at")
        .and_then(Value::as_f64)
        .map(|at| (now_secs() - at) < FORM_REPAIR_GATE_TTL_S && at <= now_secs() + 5.0)
        .unwrap_or(false);
    let valid = fresh
        && s("te_home") == env_str("TOKENECONOMIZER_HOME")
        && s("te_repo") == env_str("TOKENECONOMIZER_REPO")
        && s("ceilings") == env_str("GIT_CEILING_DIRECTORIES")
        && s("home") == env_str("HOME")
        && !s("git_config").is_empty()
        && sig_matches(entry.get("facts_sig"), &s("facts"))
        && sig_matches(entry.get("git_sig"), &s("git_config"));
    valid.then_some(entry)
}

/// True when `loop_guard.apply_form_repair` provably repairs nothing for `(host, ws)`.
pub fn form_repair_is_noop(host: &str, ws: &str, cfg: &Config) -> bool {
    if !cfg.form_repair || cfg.shadow || ws.is_empty() {
        return true;
    }
    form_repair_gate_entry(host, ws, cfg)
        .is_some_and(|e| e.get("has").and_then(Value::as_bool) == Some(false))
}

/// The ordered `(bad, good)` rewrites Python's `apply_form_repair` derived from the confirmed
/// EnvFacts, when the gate entry that recorded them is still provably current. `None` means
/// "cannot prove it": the caller must delegate.
pub fn form_repair_candidates(host: &str, ws: &str, cfg: &Config) -> Option<Vec<(String, String)>> {
    let entry = form_repair_gate_entry(host, ws, cfg)?;
    if entry.get("has").and_then(Value::as_bool) != Some(true) {
        return None;
    }
    let repairs = entry.get("repairs")?.as_array()?;
    let mut out = Vec::with_capacity(repairs.len());
    for pair in repairs {
        let pair = pair.as_array()?;
        if pair.len() != 2 {
            return None;
        }
        out.push((pair[0].as_str()?.to_string(), pair[1].as_str()?.to_string()));
    }
    (!out.is_empty()).then_some(out)
}

/// Python `str.isspace` for ASCII (includes the 0x1c-0x1f separators Rust does not).
pub fn py_ascii_space(c: char) -> bool {
    matches!(c, ' ' | '\t' | '\n' | '\r' | '\x0b' | '\x0c' | '\x1c'..='\x1f')
}

/// Mirrors `loop_guard._PLAIN_EXE_RE` (`^[A-Za-z0-9_.+\-]+$`) for already-stripped forms.
pub fn is_plain_executable(form: &str) -> bool {
    !form.is_empty()
        && form
            .chars()
            .all(|c| c.is_ascii_alphanumeric() || matches!(c, '_' | '.' | '+' | '-'))
}

/// Apply `loop_guard.apply_form_repair`'s leading-prefix rewrite for an ASCII command.
/// Returns `(repaired, bad, good)` for the first matching candidate. Callers must have
/// verified the command is ASCII and single-line.
pub fn apply_form_repairs(
    command: &str,
    candidates: &[(String, String)],
) -> Option<(String, String, String)> {
    let stripped = command.trim_start_matches(py_ascii_space);
    let lead = &command[..command.len() - stripped.len()];
    for (bad, good) in candidates {
        if bad.is_empty() {
            continue;
        }
        let matches = stripped == bad
            || (stripped.starts_with(bad.as_str())
                && stripped[bad.len()..].chars().next().is_some_and(py_ascii_space));
        if matches {
            return Some((
                format!("{lead}{good}{}", &stripped[bad.len()..]),
                bad.clone(),
                good.clone(),
            ));
        }
    }
    None
}

/// True when Python's `_is_archive_recovery` could classify this shell call as recovery
/// (it then skips FormRepair). Deliberately a superset: false positives only delegate.
pub fn shell_may_be_archive_recovery(tool_input: &Map<String, Value>, cmd: &str, cfg: &Config) -> bool {
    if cfg.dedup_disabled || env::var("TERSER_NO_DEDUP").is_ok_and(|v| !v.trim().is_empty()) {
        return true;
    }
    if ["no_dedup", "fresh", "bypass_dedup", "CommandLine"]
        .iter()
        .any(|k| tool_input.contains_key(*k))
    {
        return true;
    }
    let low = cmd.to_lowercase();
    [
        "terse", "cli.py", "runtime.cli", "expand", "query", "search-archives", "--no-dedup",
        "--fresh", "sandbox",
    ]
    .iter()
    .any(|needle| low.contains(needle))
}

fn lease_held(name: &str) -> bool {
    fs::metadata(state_home().join(format!("{name}.lease")))
        .and_then(|m| m.modified())
        .ok()
        .and_then(|t| t.duration_since(UNIX_EPOCH).ok())
        .map(|d| now_secs() - d.as_secs_f64() < ROLLUP_LEASE_SECONDS)
        .unwrap_or(false)
}

/// Mirrors the episode key in `unified_hook._trigger_background_fold`. `None` when the inputs
/// are outside the range where the Rust normalization is known to equal Python's; the caller
/// then treats the lease as not held (delegates), which is always the safe direction.
fn episode_lease_name(host: &str, ws: &str, sid: &str) -> Option<String> {
    let odd_ws = !ws.is_ascii()
        || ws.contains('%')
        || ws.trim().starts_with("file://")
        || {
            let b = ws.trim().as_bytes();
            b.len() >= 3 && b[0] == b'/' && b[1].is_ascii_alphabetic() && b[2] == b':'
        };
    if odd_ws || !sid.is_ascii() || !host.is_ascii() {
        return None;
    }
    let q = |t: &str| serde_json::to_string(t).ok();
    let text = format!("[{}, {}, {}]", q(host)?, q(&normalize_ws(ws))?, q(sid)?);
    use sha2::{Digest, Sha256};
    let digest = Sha256::digest(text.as_bytes());
    let hex: String = digest.iter().map(|b| format!("{b:02x}")).collect();
    Some(format!("episode-{}", &hex[..24]))
}

/// Claude Agent/Task PreToolUse fan-out checkpoint: true when
/// `unified_hook._trigger_background_fold(... "pre-fanout")` provably spawns nothing and
/// writes nothing (feature off, or both leases still held). A due checkpoint is never
/// decided here: spawning needs the sensitive-payload check and job spool, so it delegates.
pub fn fanout_checkpoint_is_noop(host: &str, ws: &str, sid: &str, payload: &Map<String, Value>, cfg: &Config) -> bool {
    if !cfg.fanout_checkpoint || cfg.shadow {
        return true;
    }
    match payload.get("hook_event_name") {
        None | Some(Value::Null) => {}
        Some(Value::String(ev)) => {
            if matches!(ev.to_lowercase().as_str(), "sessionstart" | "sessionend" | "stop") {
                return false;
            }
        }
        Some(_) => return false,
    }
    if !lease_held(&format!("rollup-{host}")) {
        return false;
    }
    // Rollup lease held: Python falls to the per-episode path.
    if !cfg.memory || ws.is_empty() || sid.is_empty() {
        return true;
    }
    episode_lease_name(host, ws, sid).is_some_and(|name| lease_held(&name))
}

/// Claude Grep: true when Python's `try_answer_large_grep` returns before consulting the
/// index because of the call's shape (scope options, unknown keys, count mode).
pub fn claude_grep_shape_is_noop(tool_input: &Map<String, Value>) -> bool {
    const SCOPE: &[&str] = &[
        "glob", "type", "-i", "-A", "-B", "-C", "context", "multiline", "head_limit", "offset",
    ];
    // Python: `value not in (None, "", False)`; 0 == False there.
    let unset = |v: &Value| match v {
        Value::Null => true,
        Value::Bool(b) => !*b,
        Value::String(s) => s.is_empty(),
        Value::Number(n) => n.as_f64() == Some(0.0),
        _ => false,
    };
    if SCOPE.iter().any(|k| tool_input.get(*k).is_some_and(|v| !unset(v))) {
        return true;
    }
    if tool_input
        .keys()
        .any(|k| k != "pattern" && k != "path" && k != "output_mode" && !SCOPE.contains(&k.as_str()))
    {
        return true;
    }
    matches!(tool_input.get("output_mode"), Some(Value::String(m)) if m == "count")
}

/// Claude Bash PreToolUse: true when `loop_guard.apply_form_repair` provably repairs nothing.
pub fn bash_pre_is_noop(
    host: &str,
    payload: &Map<String, Value>,
    tool_input: &Map<String, Value>,
    cfg: &Config,
) -> bool {
    if host != "claude" {
        return false;
    }
    let key = if tool_input.contains_key("command") {
        "command"
    } else {
        "cmd"
    };
    let cmd = match tool_input.get(key) {
        Some(Value::String(s)) => s,
        _ => return true, // Python only acts on a non-empty string command
    };
    if cmd.trim().is_empty() {
        return true;
    }
    let ws = workspace(payload);
    form_repair_is_noop(host, &ws, cfg)
}

pub fn code_index_dir() -> PathBuf {
    let raw = env_str("TERSER_INDEX_PATH");
    let raw = raw.trim();
    if raw.is_empty() {
        return state_home().join("code-index");
    }
    if let Some(rest) = raw.strip_prefix("~/").or_else(|| raw.strip_prefix("~\\")) {
        let home = env::var("USERPROFILE")
            .or_else(|_| env::var("HOME"))
            .unwrap_or_default();
        return Path::new(&home).join(rest);
    }
    PathBuf::from(raw)
}

/// Claude/Antigravity Grep PreToolUse: true when `index_bridge.try_answer_large_grep` would
/// return None before touching the index (bad pattern, feature off, or no code index on disk).
pub fn grep_pre_is_noop(host: &str, tool_input: &Map<String, Value>, cfg: &Config) -> bool {
    if host == "codex" || !cfg.index_grep_answer || cfg.shadow {
        return true;
    }
    let raw_pat = tool_input
        .get("pattern")
        .or_else(|| tool_input.get("Query"))
        .or_else(|| tool_input.get("query"));
    let pattern = match raw_pat {
        Some(Value::String(s)) => s.clone(), // Python does not strip the pattern
        Some(Value::Null) | None => String::new(),
        Some(_) => return false, // Python str()-coerces odd types; let it decide
    };
    if pattern.chars().count() < 3 || pattern.chars().any(|c| "*?[](){}^$\\|.+".contains(c)) {
        return true;
    }
    let dir = code_index_dir();
    let Ok(rd) = fs::read_dir(&dir) else {
        return true; // `idx_dir.is_dir()` is False
    };
    // Python only consults *.json metadata files; none means no indexed repo can match.
    !rd.flatten()
        .any(|e| e.file_name().to_string_lossy().ends_with(".json"))
}

/// Mirrors `unified_hook._session_flag_path`.
pub fn session_flag_path(sid: &str) -> PathBuf {
    let safe: String = sid
        .chars()
        .map(|c| {
            if c.is_alphanumeric() || c == '-' || c == '_' {
                c
            } else {
                '_'
            }
        })
        .take(80)
        .collect();
    state_home()
        .join("session-flags")
        .join(format!("{safe}.json"))
}

pub fn read_session_flags(sid: &str) -> Map<String, Value> {
    if sid.is_empty() {
        return Map::new();
    }
    match fs::read_to_string(session_flag_path(sid)).map(|t| serde_json::from_str::<Value>(&t)) {
        Ok(Ok(Value::Object(m))) => m,
        _ => Map::new(),
    }
}

pub fn write_session_flags(sid: &str, flags: &Map<String, Value>) {
    if sid.is_empty() {
        return;
    }
    crate::config::atomic_write_json(&session_flag_path(sid), &Value::Object(flags.clone()));
}

fn session_flags(sid: &str) -> Map<String, Value> {
    read_session_flags(sid)
}

pub fn normalize_ws(ws: &str) -> String {
    let trimmed = ws.trim();
    if trimmed.is_empty() {
        return String::new();
    }
    let resolved = fs::canonicalize(trimmed)
        .map(|p| {
            let s = p.to_string_lossy().into_owned();
            s.strip_prefix(r"\\?\").unwrap_or(&s).to_string()
        })
        .unwrap_or_else(|_| trimmed.to_string());
    let norm = resolved.replace('\\', "/").trim_end_matches('/').to_string();
    if cfg!(windows) {
        norm.to_ascii_lowercase()
    } else {
        norm
    }
}

/// Fast `<1ms` lookup of `~/.terser/code-index/*.meta.json` matching `index_bridge.workspace_index_summary`.
pub fn workspace_index_summary(ws: &str) -> Option<(String, String)> {
    let target = normalize_ws(ws);
    if target.is_empty() {
        return None;
    }
    let dir = code_index_dir();
    let rd = fs::read_dir(&dir).ok()?;
    let mut best: Option<(String, String)> = None;
    for entry in rd.flatten() {
        let name = entry.file_name().to_string_lossy().into_owned();
        if !name.ends_with(".meta.json") {
            continue;
        }
        let slug = &name[..name.len() - 10];
        if !dir.join(format!("{slug}.db")).is_file() {
            continue;
        }
        let Ok(raw) = fs::read_to_string(entry.path()) else {
            continue;
        };
        let Ok(Value::Object(map)) = serde_json::from_str::<Value>(&raw) else {
            continue;
        };
        let sr = normalize_ws(map.get("source_root").and_then(Value::as_str).unwrap_or(""));
        if sr.is_empty() {
            continue;
        }
        if target == sr || target.starts_with(&format!("{sr}/")) {
            let repo = map
                .get("repo")
                .and_then(Value::as_str)
                .filter(|s| !s.is_empty())
                .unwrap_or(slug)
                .to_string();
            if target == sr {
                return Some((repo, sr));
            }
            if best.as_ref().is_none_or(|(_, bsr)| sr.len() > bsr.len()) {
                best = Some((repo, sr));
            }
        }
    }
    best
}

fn flag_set(flags: &Map<String, Value>, key: &str) -> bool {
    match flags.get(key) {
        None | Some(Value::Null) | Some(Value::Bool(false)) => false,
        Some(Value::String(s)) => !s.is_empty(),
        Some(Value::Number(n)) => n.as_f64() != Some(0.0),
        Some(_) => true,
    }
}

/// Last `max_bytes` of a file as lines (first partial line dropped), like `autopilot._tail_lines`.
fn tail_lines(path: &Path, max_bytes: u64) -> Vec<String> {
    use std::io::{Read, Seek, SeekFrom};
    let Ok(mut fh) = fs::File::open(path) else {
        return Vec::new();
    };
    let size = fh.metadata().map(|m| m.len()).unwrap_or(0);
    let start = size.saturating_sub(max_bytes);
    if fh.seek(SeekFrom::Start(start)).is_err() {
        return Vec::new();
    }
    let mut buf = Vec::new();
    if fh.read_to_end(&mut buf).is_err() {
        return Vec::new();
    }
    let text = String::from_utf8_lossy(&buf);
    let mut lines: Vec<String> = text.lines().map(str::to_owned).collect();
    if start > 0 && !lines.is_empty() {
        lines.remove(0);
    }
    lines
}

fn as_u64(v: Option<&Value>) -> u64 {
    v.and_then(Value::as_u64).unwrap_or(0)
}

/// Mirrors `autopilot.context_fill`: latest context fill fraction from a transcript tail.
pub fn context_fill(transcript_path: &str) -> Option<f64> {
    if transcript_path.is_empty() {
        return None;
    }
    for line in tail_lines(Path::new(transcript_path), 256 * 1024)
        .iter()
        .rev()
    {
        if !line.contains("\"usage\"") && !line.contains("\"token_count\"") {
            continue;
        }
        let Ok(Value::Object(rec)) = serde_json::from_str::<Value>(line) else {
            continue;
        };
        if let Some(Value::Object(p)) = rec.get("payload") {
            if p.get("type").and_then(Value::as_str) == Some("token_count") {
                let Some(Value::Object(info)) = p.get("info") else {
                    continue;
                };
                let window = as_u64(info.get("model_context_window"));
                let used = info
                    .get("last_token_usage")
                    .map(|u| as_u64(u.get("input_tokens")))
                    .unwrap_or(0);
                if window > 0 && used > 0 {
                    return Some((used as f64 / window as f64).min(1.0));
                }
                continue;
            }
        }
        let Some(Value::Object(msg)) = rec.get("message") else {
            continue;
        };
        if rec
            .get("isSidechain")
            .is_some_and(|v| v.as_bool() == Some(true))
        {
            continue;
        }
        let Some(Value::Object(usage)) = msg.get("usage") else {
            continue;
        };
        let used: u64 = [
            "input_tokens",
            "cache_read_input_tokens",
            "cache_creation_input_tokens",
        ]
        .iter()
        .map(|k| as_u64(usage.get(*k)))
        .sum();
        if used > 0 {
            let model = msg
                .get("model")
                .and_then(Value::as_str)
                .unwrap_or("")
                .to_ascii_lowercase();
            let window = if model.contains("[1m]") {
                1_000_000.0
            } else {
                200_000.0
            };
            return Some((used as f64 / window).min(1.0));
        }
    }
    None
}

/// Conservative superset of `autopilot.intent_hint` triggers (false positives only cost a
/// Python delegation; the Python side makes the exact decision).
fn prompt_may_have_intent(prompt: &str) -> bool {
    let p = prompt.to_ascii_lowercase();
    if p.trim_start().starts_with('/') {
        return false;
    }
    p.contains('`')
        || p.contains("terse")
        || p.contains("omitted")
        || p.contains("truncated")
        || p.contains("elided")
        || (["full ", "whole ", "entire ", "complete ", "rest of the "]
            .iter()
            .any(|w| p.contains(w))
            && ["output", "log", "result"].iter().any(|w| p.contains(w)))
}

/// True when `unified_hook._autopilot_prompt_context` provably adds nothing.
fn autopilot_prompt_is_noop(sid: &str, payload: &Map<String, Value>, cfg: &Config) -> bool {
    if cfg.shadow {
        return true;
    }
    let flags = session_flags(sid);
    if flag_set(&flags, "index_recall_pending") {
        return false;
    }
    if !sid.is_empty()
        && cfg.index_auto_init
        && flag_set(&flags, "started_at")
        && std::env::var("TERSER_AUTO_INDEX").as_deref() != Ok("0")
    {
        let checked = flags
            .get("index_refresh_checked")
            .and_then(Value::as_f64)
            .unwrap_or(0.0);
        if now_secs() - checked >= 60.0 {
            return false;
        }
    }
    if matches!(flags.get("auto_index_pending"), Some(Value::String(s)) if !s.is_empty()) {
        return false;
    }
    // Post-compaction recall: Python restores matching logged events for a few prompts.
    if cfg.compact_recall && flag_set(&flags, "recall_pending") {
        return false;
    }
    if cfg.intent_hints {
        let prompt = payload.get("prompt").and_then(Value::as_str).unwrap_or("");
        if prompt_may_have_intent(prompt) {
            return false;
        }
    }
    if cfg.context_fill_nudges && !sid.is_empty() && !flag_set(&flags, "fill_85") {
        let tp = payload
            .get("transcript_path")
            .and_then(Value::as_str)
            .unwrap_or("");
        if let Some(fill) = context_fill(tp) {
            if fill >= 0.85 || (fill >= 0.70 && !flag_set(&flags, "fill_70")) {
                return false;
            }
        }
    }
    true
}

/// Claude/Codex UserPromptSubmit: true when neither a loop-guard nudge nor any autopilot
/// context (index-ready, intent hint, context fill) would be emitted.
pub fn prompt_submit_is_noop(sid: &str, payload: &Map<String, Value>, cfg: &Config) -> bool {
    loop_nudge_is_noop(sid, cfg) && autopilot_prompt_is_noop(sid, payload, cfg)
}

/// Mirrors `autopilot.session_saved_tokens` + `next_milestone` for the Stop summary.
pub fn stop_summary_is_noop(sid: &str, payload: &Map<String, Value>, cfg: &Config) -> bool {
    if !cfg.session_summary
        || cfg.shadow
        || payload
            .get("stop_hook_active")
            .is_some_and(|v| v.as_bool() == Some(true))
    {
        return true;
    }
    let flags = session_flags(sid);
    let Some(started) = flags.get("started_at").and_then(Value::as_f64) else {
        return true;
    };
    let last = flags
        .get("summary_shown")
        .and_then(Value::as_u64)
        .unwrap_or(0);
    let savings_path = state_home().join("savings.jsonl");
    // O(1) fast-path: if savings.jsonl hasn't been modified since this session started, 0 tokens saved.
    if let Ok(meta) = fs::metadata(&savings_path) {
        let mtime = meta
            .modified()
            .ok()
            .and_then(|t| t.duration_since(UNIX_EPOCH).ok())
            .map(|d| d.as_secs_f64())
            .unwrap_or(0.0);
        if mtime + 1.0 < started {
            return true;
        }
    } else {
        return true;
    }
    let mut saved: u64 = 0;
    let child_prefix = format!("{sid}--");
    // Read progressively (64 KB first, expanding to 1 MB only if the session spans >64 KB of logs).
    for window in [64 * 1024_u64, 6 * 1024 * 1024_u64] {
        saved = 0;
        let lines = tail_lines(&savings_path, window);
        for line in lines.iter().rev() {
            let Ok(Value::Object(rec)) = serde_json::from_str::<Value>(line) else {
                continue;
            };
            if rec
                .get("session_id")
                .and_then(Value::as_str)
                .is_some_and(|recorded| recorded == sid || recorded.starts_with(&child_prefix))
            {
                saved += as_u64(rec.get("saved_tok"));
            }
        }
        if saved >= 5000 && (last == 0 || saved >= 2 * last) {
            break;
        }
        if fs::metadata(&savings_path).map(|m| m.len()).unwrap_or(0) <= window {
            break;
        }
    }
    saved < 5000 || (last > 0 && saved < 2 * last)
}

fn loop_nudge_is_noop(sid: &str, cfg: &Config) -> bool {
    if !cfg.loop_guard || cfg.shadow || !valid_sid(sid) {
        return true;
    }
    let path = state_home()
        .join("loop-state")
        .join(format!("{}.json", safe_sid_filename(sid)));
    let Ok(text) = fs::read_to_string(&path) else {
        return true; // `_load` returns {} for a missing or unreadable file
    };
    match serde_json::from_str::<Value>(&text) {
        Ok(Value::Object(state)) => !matches!(
            state.get("pending_nudge"),
            Some(Value::String(n)) if !n.trim().is_empty()
        ),
        Ok(_) => true,
        Err(_) => !text.contains("pending_nudge"),
    }
}

/// True while the Stop/SessionEnd rollup lease is still held (Python would do nothing).
pub fn rollup_lease_held(host: &str) -> bool {
    let lease = state_home().join(format!("rollup-{host}.lease"));
    fs::metadata(lease)
        .and_then(|m| m.modified())
        .ok()
        .and_then(|t| t.duration_since(UNIX_EPOCH).ok())
        .map(|d| now_secs() - d.as_secs_f64() < ROLLUP_LEASE_SECONDS)
        .unwrap_or(false)
}

/// Mirrors `unified_hook._is_archive_file`: a file under Terser's own archive/recovery
/// directories is an explicit recovery read and bypasses dedup and outlining.
pub fn is_archive_file(fp: &str) -> bool {
    if fp.is_empty() {
        return false;
    }
    fn norm(p: &Path) -> String {
        let resolved = fs::canonicalize(p).unwrap_or_else(|_| p.to_path_buf());
        let text = resolved.to_string_lossy().to_string();
        let text = text.strip_prefix(r"\\?\").unwrap_or(&text).to_string();
        if cfg!(windows) {
            text.to_lowercase().replace('/', "\\")
        } else {
            text
        }
    }
    let root = norm(&state_home());
    let target = norm(Path::new(fp));
    let sep = std::path::MAIN_SEPARATOR;
    let Some(rest) = target.strip_prefix(&format!("{root}{sep}")) else {
        return false;
    };
    // Python inspects every component of `target[len(root):]`, including the file name.
    rest.split(sep)
        .any(|part| matches!(part, "archive" | "archives" | "sandbox" | "raw-archives" | "line-recovery"))
}

/// True when the Python Read handler could attach an advisory (`hook_media` or
/// `hook_filectx`) so the native path must not answer. Conservative: any doubt returns true.
/// Both only run for Claude outside shadow mode.
pub fn read_advisory_possible(fp: &str, cfg: &Config) -> bool {
    if cfg.shadow {
        return false;
    }
    if cfg.memory && cfg.memory_file_context && memory_store_present() {
        return true;
    }
    if !cfg.media_advisory {
        return false;
    }
    let ext = Path::new(fp)
        .extension()
        .map(|e| format!(".{}", e.to_string_lossy().to_lowercase()))
        .unwrap_or_default();
    const MEDIA_EXT: &[&str] = &[
        ".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp", ".tiff", ".pdf", ".docx", ".xlsx",
        ".pptx", ".doc", ".xls", ".ppt",
    ];
    if !MEDIA_EXT.contains(&ext.as_str()) {
        return false;
    }
    // An unreadable file cannot advise (Python's stat raises and returns None).
    fs::metadata(fp).map(|m| m.len() >= cfg.media_min_bytes).unwrap_or(false)
}

/// Any workspace memory database exists (`state/memory/*.sqlite3`). With none, `file_context`
/// returns None without side effects.
pub(crate) fn memory_store_present() -> bool {
    let Ok(entries) = fs::read_dir(state_home().join("memory")) else {
        return false;
    };
    entries.flatten().any(|e| e.file_name().to_string_lossy().ends_with(".sqlite3"))
}

/// Mirrors `unified_hook._is_archive_recovery` for `mcp__` tools: explicit archive expansion.
pub fn is_archive_recovery_mcp(tool: &str, args: &Map<String, Value>) -> bool {
    let name = tool.to_lowercase();
    if name.contains("terser") && (name.contains("expand_sandbox") || name.contains("search_sandbox")) {
        return true;
    }
    let action = args.get("action").map(|v| match v {
        Value::String(s) => s.clone(),
        other => other.to_string(),
    });
    matches!(action.map(|a| a.to_lowercase()).as_deref(), Some("expand_sandbox") | Some("search_sandbox")) && name.contains("terser")
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn explicit_recovery_commands_match_python_corpus() {
        // Same corpus as tests/test_recovery_bypass.py: every form must bypass dedup/rewrite.
        let cfg = Config::default();
        let ti = Map::new();
        for cmd in [
            "terse expand abc --raw",
            "cd /tmp && terse expand abc 1 50",
            "bash -c \"terse expand abc --raw\"",
            "python runtime/cli.py expand abc",
            "python -m runtime.cli expand abc --raw",
            "cd /tmp && terse search-archives needle",
            "\"C:\\Program Files\\terse.exe\" expand abc",
            "terse.ps1 expand abc 1 10",
            "terse query abc needle",
        ] {
            assert!(shell_may_be_archive_recovery(&ti, cmd, &cfg), "{cmd}");
        }
        let mut with_flag = Map::new();
        with_flag.insert("no_dedup".into(), Value::Bool(true));
        assert!(shell_may_be_archive_recovery(&with_flag, "ls -la", &cfg));
    }

    #[test]
    fn grep_gate_rejects_regex_and_short_patterns() {
        let cfg = Config::default();
        let mut ti = Map::new();
        ti.insert("pattern".into(), Value::String("ab".into()));
        assert!(grep_pre_is_noop("claude", &ti, &cfg));
        ti.insert("pattern".into(), Value::String("foo.*bar".into()));
        assert!(grep_pre_is_noop("claude", &ti, &cfg));
    }

    #[test]
    fn bash_gate_skips_empty_and_disabled() {
        let mut cfg = Config::default();
        let payload = Map::new();
        let mut ti = Map::new();
        ti.insert("command".into(), Value::String("   ".into()));
        assert!(bash_pre_is_noop("claude", &payload, &ti, &cfg));
        ti.insert("command".into(), Value::String("pytest".into()));
        cfg.form_repair = false;
        assert!(bash_pre_is_noop("claude", &payload, &ti, &cfg));
        assert!(!bash_pre_is_noop("codex", &payload, &ti, &cfg));
    }

    #[test]
    fn sig_matching_handles_missing_files() {
        assert!(sig_matches(None, "/definitely/not/here.json"));
        assert!(sig_matches(Some(&Value::Null), "/definitely/not/here.json"));
        assert!(!sig_matches(
            Some(&serde_json::json!([1, 2])),
            "/definitely/not/here.json"
        ));
    }

    #[test]
    fn intent_gate_is_superset_of_python_triggers() {
        assert!(prompt_may_have_intent("how much has terser saved?"));
        assert!(prompt_may_have_intent("show me the full output of that"));
        assert!(prompt_may_have_intent("what were the omitted lines"));
        assert!(!prompt_may_have_intent("/terser:status"));
        assert!(!prompt_may_have_intent("fix the login bug"));
    }

    #[test]
    fn context_fill_reads_claude_and_codex_transcripts() {
        let dir = env::temp_dir().join(format!("terser-gate-{}", std::process::id()));
        fs::create_dir_all(&dir).unwrap();
        let claude = dir.join("claude.jsonl");
        fs::write(
            &claude,
            concat!(
                "{\"type\":\"user\",\"message\":{\"content\":\"hi\"}}\n",
                "{\"type\":\"assistant\",\"message\":{\"model\":\"claude-x\",\"usage\":",
                "{\"input_tokens\":10,\"cache_read_input_tokens\":149990}}}\n",
            ),
        )
        .unwrap();
        let fill = context_fill(claude.to_str().unwrap()).unwrap();
        assert!((fill - 0.75).abs() < 1e-9);

        let codex = dir.join("codex.jsonl");
        fs::write(
            &codex,
            "{\"type\":\"event_msg\",\"payload\":{\"type\":\"token_count\",\"info\":{\"last_token_usage\":{\"input_tokens\":900},\"model_context_window\":1000}}}\n",
        )
        .unwrap();
        let fill = context_fill(codex.to_str().unwrap()).unwrap();
        assert!((fill - 0.9).abs() < 1e-9);
        assert!(context_fill(dir.join("missing.jsonl").to_str().unwrap()).is_none());
        let _ = fs::remove_dir_all(&dir);
    }
}
