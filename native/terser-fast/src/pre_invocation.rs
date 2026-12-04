//! Native Antigravity `PreInvocation` fast path & `intent_hint`.
//!
//! Eliminates Python startup on ~85-95% of Antigravity turns while delegating
//! cleanly whenever first-turn brief, background index refresh, subagent reply
//! verification, live protobuf context fill, or SQLite symbol anchoring is needed.

use crate::config::{now_secs, Config};
use crate::gates;
use crate::loop_guard;
use crate::subagent_routing;
use serde_json::{json, Map, Value};
use sha2::{Digest, Sha256};
use std::path::Path;

const HEREDOC_RECOVERY: &str = "[Terser] Shell rejected a heredoc or here-string. Use the host's file-edit tool for literal content, or Terser `order` with `run_script` and pass the full script as `code`.";
const INTENT_MAX_CHARS: usize = 300;
const INTENT_WINDOW: usize = 60;

fn sha256_hex(s: &str) -> String {
    let mut h = Sha256::new();
    h.update(s.as_bytes());
    let d = h.finalize();
    let mut out = String::with_capacity(64);
    for b in d {
        out.push_str(&format!("{b:02x}"));
    }
    out
}

fn ag_system_step(text: &str) -> Value {
    json!({ "systemMessage": { "systemMessage": text } })
}

fn flag_truthy(flags: &Map<String, Value>, key: &str) -> bool {
    match flags.get(key) {
        None | Some(Value::Null) | Some(Value::Bool(false)) => false,
        Some(Value::String(s)) => !s.is_empty(),
        Some(Value::Number(n)) => n.as_f64() != Some(0.0),
        Some(Value::Array(a)) => !a.is_empty(),
        Some(_) => true,
    }
}

/// A transcript or conversation database may supply a context sample. Only skip
/// the Python decoder when every candidate is definitely absent; errors and
/// unusual paths remain on the conservative delegated path.
fn context_sources_definitely_absent(sid: &str, payload: &Map<String, Value>) -> bool {
    if ["transcriptPath", "transcript_path"].iter().any(|key| {
        payload.get(*key).is_some_and(|v| !v.is_null() && v.as_str().map_or(true, |s| !s.is_empty()))
    }) || sid.is_empty() || sid.contains(['/', '\\']) {
        return false;
    }
    let base = match std::env::var("TOKEN_OPTIMIZER_ANTIGRAVITY_HOME") {
        Ok(value) if !value.trim().is_empty() => {
            if value.trim().starts_with('~') { return false; }
            std::path::PathBuf::from(value.trim())
        }
        _ => {
            let home = if cfg!(windows) { std::env::var_os("USERPROFILE") } else { std::env::var_os("HOME") };
            let Some(home) = home else { return false; };
            std::path::PathBuf::from(home).join(".gemini")
        }
    };
    context_databases_absent(&base, sid)
}

fn context_databases_absent(base: &Path, sid: &str) -> bool {
    ["antigravity", "antigravity-cli", "antigravity-ide"].iter().all(|surface| {
        let path = base.join(surface).join("conversations").join(format!("{sid}.db"));
        matches!(std::fs::metadata(path), Err(e) if e.kind() == std::io::ErrorKind::NotFound)
    })
}

fn context_notice_pending(flags: &Map<String, Value>) -> bool {
    !(flag_truthy(flags, "fill_85") && flag_truthy(flags, "fill_70"))
}

fn requires_vendor_turn_guard(cfg: &Config) -> bool {
    cfg.loop_guard && !cfg.shadow && !crate::post_native::native_loop_mode(&cfg.loop_guard_mode)
}

/// Mirror the cheap rejection cases in spawn_auto_index without starting Python.
/// Unknown filesystem errors remain delegated rather than assuming no checkout.
fn auto_index_definitely_skipped(workspace: &str) -> bool {
    if workspace.is_empty() || workspace.contains('\0') { return true; }
    let root = match std::fs::canonicalize(workspace) {
        Ok(path) => path,
        Err(e) if e.kind() == std::io::ErrorKind::NotFound => return true,
        Err(_) => return false,
    };
    match std::fs::metadata(&root) {
        Ok(meta) if !meta.is_dir() => return true,
        Err(_) => return false,
        _ => {}
    }
    for candidate in root.ancestors().take(9) {
        match std::fs::metadata(candidate.join(".git")) {
            Ok(_) => return false,
            Err(e) if e.kind() == std::io::ErrorKind::NotFound => {},
            Err(_) => return false,
        }
    }
    true
}

// Python's int(payload.get("invocationNum") or 0), with the same fallback
// for malformed values. Saturation is sufficient for the <=1 and >=4 tests.
fn invocation_number(payload: &Map<String, Value>) -> Option<i64> {
    match payload.get("invocationNum") {
        Some(Value::Number(n)) => n.as_i64().or_else(|| n.as_f64().map(|n| n as i64)),
        Some(Value::String(s)) if s.is_empty() => Some(0),
        // Python accepts additional integer-string spellings; delegate any
        // parse failure rather than incorrectly treating a huge value as zero.
        Some(Value::String(s)) => s.trim().parse().ok(),
        Some(Value::Bool(b)) => Some(i64::from(*b)),
        _ => Some(0),
    }
}

fn cli_command(host: &str, plugin_root: &Path) -> String {
    let scripts = plugin_root.join("scripts");
    if host == "claude" || !cfg!(windows) {
        let p = scripts.join("terse").to_string_lossy().replace('\\', "/");
        format!("\"{p}\" --host {host}")
    } else {
        let p = scripts.join("terse.cmd").to_string_lossy().into_owned();
        format!("& \"{p}\" --host {host}")
    }
}

fn shell_tool(host: &str) -> &'static str {
    if host == "claude" {
        "the Bash tool"
    } else {
        "the shell tool"
    }
}

// Python's intent expressions use Unicode-aware word boundaries. The caller
// delegates non-ASCII input; these spans then exactly represent ASCII \w words.
fn words(text: &str) -> Vec<(&str, usize, usize)> {
    let mut out = Vec::new();
    let mut start = None;
    for (i, b) in text.bytes().enumerate() {
        if b.is_ascii_alphanumeric() || b == b'_' {
            start.get_or_insert(i);
        } else if let Some(s) = start.take() {
            out.push((&text[s..i], s, i));
        }
    }
    if let Some(s) = start { out.push((&text[s..], s, text.len())); }
    out
}

fn adjacent_words(text: &str, left_end: usize, right_start: usize) -> bool {
    let gap = &text[left_end..right_start];
    !gap.is_empty() && gap.bytes().all(|b| b.is_ascii_whitespace())
}

/// Mirrors `runtime/autopilot.py::intent_hint`.
pub fn intent_hint(prompt: &str, host: &str, plugin_root: &Path) -> Option<String> {
    let text = prompt.trim();
    if text.is_empty() || text.chars().count() > INTENT_MAX_CHARS || text.starts_with('/') {
        return None;
    }
    let low = text.to_ascii_lowercase();
    for marker in [
        "<task-notification>",
        "<system-reminder>",
        "[system notification",
        "<side-sessions-event>",
        "<ci-monitor-event>",
        "<command-name>",
        "<command-message>",
        "<command-args>",
        "<local-command-stdout>",
        "<bash-input>",
        "<bash-stdout>",
    ] {
        if low.contains(marker) {
            return None;
        }
    }
    let tokens = words(&low);
    for (i, &(word, _, end)) in tokens.iter().enumerate() {
        let next = tokens.get(i + 1).copied();
        let single_prefix = matches!(word, "full" | "whole" | "complete" | "entire");
        let is_archived = next.is_some_and(|(w, start, _)| adjacent_words(&low, end, start)
            && ((single_prefix && matches!(w, "output" | "log" | "result" | "results"))
                || (matches!(word, "omitted" | "truncated" | "elided") && matches!(w, "lines" | "output"))));
        let rest = tokens.get(i..i + 4).is_some_and(|t| t.len() == 4
            && t[0].0 == "rest" && t[1].0 == "of" && t[2].0 == "the"
            && matches!(t[3].0, "output" | "log" | "result" | "results")
            && t.windows(2).all(|p| adjacent_words(&low, p[0].2, p[1].1)));
        if is_archived || rest {
            return Some(
                "[Terser] Archived full outputs are retrievable without re-running: `order(action=\"search_sandbox\", args={\"archive_id\": \"--last\", \"query\": \"<terms>\"})` or `order(action=\"expand_sandbox\", args={\"archive_id\": \"--last\", \"start_line\": 1, \"end_line\": 100})`."
                    .to_string(),
            );
        }
    }

    let names: Vec<_> = tokens.iter().filter(|t| t.0 == "terser").collect();
    if names.is_empty() { return None; }

    // Skip dev-work prompts asking to edit/fix/implement code
    for &(word, _, _) in &tokens {
        if matches!(
            word,
            "bug" | "bugs" | "test" | "tests" | "function" | "module" | "commit" | "source" | "code"
        ) || [
            "implement",
            "refactor",
            "improv",
            "rewrit",
            "modify",
            "feature",
        ]
        .iter()
        .any(|p| word.starts_with(p))
        || word.strip_prefix("fix").is_some_and(|s| matches!(s, "" | "es" | "ed" | "ing"))
        || ["add", "edit"].iter().any(|p| word.strip_prefix(p).is_some_and(|s| matches!(s, "" | "s" | "ed" | "ing"))) {
            return None;
        }
    }

    let cli = cli_command(host, plugin_root);
    let st = shell_tool(host);
    let checks: &[(&[&str], &str)] = &[
        (
            &["broken", "working", "failing", "error", "errors", "doctor", "health", "diagnos", "installed"],
            "doctor",
        ),
        (&["dashboard", "chart", "graph", "analytics"], "dashboard"),
        (&["audit", "waste", "wasting", "bloat"], "audit"),
        (
            &["disable", "enable", "turn on", "turn off", "toggle", "configure", "config", "setting", "settings"],
            "config",
        ),
        (&["save", "saved", "saving", "savings", "status", "stats", "token", "tokens", "active", "doing"], "status"),
    ];
    for (keywords, intent) in checks {
        for &(word, start, end) in &tokens {
            let matched = keywords.iter().any(|kw| word == *kw || (*kw == "diagnos" && word.starts_with(kw)))
                || (*intent == "config" && word == "turn" && tokens.iter().any(|&(w, s, _)| s >= end && matches!(w, "on" | "off") && adjacent_words(&low, end, s)));
            if matched {
                if names.iter().any(|name| start.abs_diff(name.1) <= INTENT_WINDOW || end.abs_diff(name.2) <= INTENT_WINDOW) {
                    if *intent == "config" {
                        return Some(format!(
                            "[Terser] Settings: `{cli} config show`; change with `{cli} config set <key>=<value>` (e.g. bash_compress, outline_first, read_cache, loop_guard, index_auto_init, shadow). Run via {st}."
                        ));
                    }
                    return Some(format!(
                        "[Terser] Run `{cli} {intent}` via {st} and summarize the result."
                    ));
                }
            }
        }
    }
    None
}

fn has_identifier_candidate(prompt: &str) -> bool {
    if prompt.contains('`') || prompt.contains('_') {
        return true;
    }
    let bytes = prompt.as_bytes();
    bytes
        .windows(2)
        .any(|w| w[0].is_ascii_lowercase() && w[1].is_ascii_uppercase())
}

pub enum PreInvOutcome {
    Done(Option<Value>),
    Delegate,
}

pub fn handle_antigravity(
    sid: &str,
    ws: &str,
    payload: &Map<String, Value>,
    cfg: &Config,
    plugin_root: &Path,
) -> PreInvOutcome {
    if sid.is_empty() {
        return PreInvOutcome::Delegate;
    }
    let mut flags = gates::read_session_flags(sid);
    let Some(inv_num) = invocation_number(payload) else { return PreInvOutcome::Delegate; };
    // The Python handler only tries to build the fallback brief on the first
    // invocation. A missing brief on later turns does not require delegation.
    if inv_num <= 1 && !flag_truthy(&flags, "brief_sent") {
        return PreInvOutcome::Delegate;
    }
    let now = now_secs();
    let mut index_check_due = false;
    if cfg.index_auto_init && !cfg.shadow {
        let last_chk = flags
            .get("index_refresh_checked")
            .and_then(Value::as_f64)
            .unwrap_or(0.0);
        if now - last_chk >= 60.0 {
            if !auto_index_definitely_skipped(ws) {
                return PreInvOutcome::Delegate;
            }
            index_check_due = true;
        }
    }
    if cfg.subagent_verify && !cfg.shadow && flag_truthy(&flags, "pending_subagent_checks") {
        return PreInvOutcome::Delegate;
    }
    // Hybrid mode also forwards turn events to the vendor guard. Skipping this
    // work loses its state and notices unless it is explicitly disabled.
    if requires_vendor_turn_guard(cfg) {
        return PreInvOutcome::Delegate;
    }
    if cfg.context_fill_nudges && inv_num >= 4
        && context_notice_pending(&flags)
        && !context_sources_definitely_absent(sid, payload)
    {
        return PreInvOutcome::Delegate;
    }

    // Python's regex word boundaries and case folding are Unicode-aware. Leave
    // those prompts to Python before changing session flags or emitting hints.
    if !cfg.shadow && cfg.intent_hints && payload.get("lastUserInput")
        .and_then(Value::as_str).is_some_and(|s| !s.is_ascii()) {
        return PreInvOutcome::Delegate;
    }

    let user_prompt = payload
        .get("lastUserInput")
        .and_then(Value::as_str)
        .unwrap_or("");
    let user_stripped = user_prompt.trim();
    let user_fp = if user_stripped.is_empty() {
        String::new()
    } else {
        sha256_hex(user_prompt)
    };

    if !cfg.shadow
        && !user_fp.is_empty()
        && has_identifier_candidate(user_prompt)
        && flags.get("index_prompt").and_then(Value::as_str) != Some(user_fp.as_str())
        && gates::workspace_index_summary(ws).is_some()
    {
        return PreInvOutcome::Delegate;
    }

    let mut steps: Vec<Value> = Vec::new();
    let mut dirty = false;

    if index_check_due {
        flags.insert("index_refresh_checked".into(), json!(now));
        dirty = true;
    }

    if !flag_truthy(&flags, "started_at") {
        flags.insert("started_at".into(), json!(now));
        dirty = true;
    }

    if let Some(nudge) = loop_guard::pop_pending_nudge(sid, cfg) {
        steps.push(ag_system_step(&nudge));
    }

    if !cfg.shadow && flag_truthy(&flags, "heredoc_recovery") {
        flags.insert("heredoc_recovery".into(), Value::Bool(false));
        dirty = true;
        steps.push(ag_system_step(HEREDOC_RECOVERY));
    }

    if !cfg.shadow {
        if let Some(pending_ws) = flags
            .get("auto_index_pending")
            .and_then(Value::as_str)
            .filter(|s| !s.is_empty())
            .map(str::to_string)
        {
            if let Some((repo, _)) = gates::workspace_index_summary(&pending_ws) {
                flags.insert("auto_index_pending".into(), Value::Bool(false));
                dirty = true;
                steps.push(ag_system_step(&format!(
                    "[Terser] Code index `{repo}` is now ready. Start repo work with `order(assemble_task_context)` or `search_symbols` using this repo ID."
                )));
            }
        }

        let phase: String = if user_prompt.trim_start().starts_with("[plan review]") {
            if flags.get("orchestrator_phase").and_then(Value::as_str) != Some("plan") {
                flags.insert("orchestrator_phase".into(), Value::String("plan".into()));
                dirty = true;
            }
            "plan".to_string()
        } else if !user_fp.is_empty()
            && flags.get("last_user_prompt_fp").and_then(Value::as_str) != Some(user_fp.as_str())
        {
            flags.insert("last_user_prompt_fp".into(), Value::String(user_fp.clone()));
            flags.insert("orchestrator_phase".into(), Value::String("plan".into()));
            dirty = true;
            "plan".to_string()
        } else {
            flags
                .get("orchestrator_phase")
                .and_then(Value::as_str)
                .unwrap_or("")
                .to_string()
        };

        if cfg.subagent_auto_spawn
            && !user_fp.is_empty()
            && flags.get("auto_spawn_prompt").and_then(Value::as_str) != Some(user_fp.as_str())
            && subagent_routing::should_suggest_spawn(user_prompt, &phase)
        {
            flags.insert("auto_spawn_prompt".into(), Value::String(user_fp.clone()));
            dirty = true;
            steps.push(ag_system_step(subagent_routing::AUTO_SPAWN_HINT_AG));
        }

        if cfg.intent_hints
            && !user_fp.is_empty()
            && flags.get("intent_prompt_fp").and_then(Value::as_str) != Some(user_fp.as_str())
        {
            flags.insert("intent_prompt_fp".into(), Value::String(user_fp.clone()));
            dirty = true;
            if let Some(hint) = intent_hint(user_prompt, "antigravity", plugin_root) {
                steps.push(ag_system_step(&hint));
            }
        }
    }

    if dirty {
        gates::write_session_flags(sid, &flags);
    }
    if steps.is_empty() {
        PreInvOutcome::Done(None)
    } else {
        PreInvOutcome::Done(Some(json!({ "injectSteps": steps })))
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::path::PathBuf;

    #[test]
    fn intent_hint_detects_status_doctor_and_archive() {
        let root = PathBuf::from("C:\\Dev\\Plugins\\terser");
        let h1 = intent_hint("how much has terser saved?", "antigravity", &root).unwrap();
        assert!(h1.contains("status"));
        let h2 = intent_hint("show me the full output", "antigravity", &root).unwrap();
        assert!(h2.contains("search_sandbox"));
        assert!(intent_hint("fix a bug in terser module", "antigravity", &root).is_none());
    }

    #[test]
    fn intent_hint_respects_word_boundaries_and_later_matches() {
        let root = PathBuf::from("/plugin");
        assert!(intent_hint("terser_status", "antigravity", &root).is_none());
        assert!(intent_hint("terser workforce", "antigravity", &root).is_none());
        assert!(intent_hint("terser added status", "antigravity", &root).is_none());
        assert!(intent_hint("terser address status", "antigravity", &root).unwrap().contains("status"));
        assert!(intent_hint("prefix full outputting suffix", "antigravity", &root).is_none());
        assert!(intent_hint("rest  of\n the log", "antigravity", &root).unwrap().contains("search_sandbox"));
        let prompt = format!("terser {} terser status", "x".repeat(70));
        assert!(intent_hint(&prompt, "antigravity", &root).unwrap().contains("status"));
    }

    #[test]
    fn context_database_presence_is_checked_for_all_surfaces() {
        let dir = std::env::temp_dir().join(format!("terser-ag-context-{}", std::process::id()));
        let _ = std::fs::remove_dir_all(&dir);
        assert!(context_databases_absent(&dir, "session"));
        let target = dir.join("antigravity-ide").join("conversations");
        std::fs::create_dir_all(&target).unwrap();
        std::fs::write(target.join("session.db"), b"").unwrap();
        assert!(!context_databases_absent(&dir, "session"));
        std::fs::remove_dir_all(&dir).unwrap();
    }

    #[test]
    fn high_notice_alone_does_not_hide_pending_medium_notice() {
        let mut flags = Map::new();
        assert!(context_notice_pending(&flags));
        flags.insert("fill_85".into(), Value::Bool(true));
        assert!(context_notice_pending(&flags));
        flags.insert("fill_70".into(), Value::Bool(true));
        assert!(!context_notice_pending(&flags));
    }

    #[test]
    fn invocation_number_matches_python_supported_inputs() {
        for (value, expected) in [
            (json!(4), 4), (json!(" 4 "), 4), (json!(1.9), 1),
            (json!(true), 1), (json!(false), 0),
            (Value::Null, 0),
        ] {
            let mut payload = Map::new();
            payload.insert("invocationNum".into(), value);
            assert_eq!(invocation_number(&payload), Some(expected));
        }
        let mut unknown = Map::new();
        unknown.insert("invocationNum".into(), json!("99999999999999999999999999"));
        assert_eq!(invocation_number(&unknown), None);
    }

    #[test]
    fn auto_index_skips_only_missing_or_non_git_workspaces() {
        let dir = std::env::temp_dir().join(format!("terser-ag-nogit-{}", std::process::id()));
        let _ = std::fs::remove_dir_all(&dir);
        std::fs::create_dir_all(dir.join("project")).unwrap();
        // A temporary path can itself live beneath a checkout; in that case the
        // conservative gate correctly leaves the decision to Python.
        let before = auto_index_definitely_skipped(dir.join("project").to_str().unwrap());
        std::fs::write(dir.join(".git"), b"gitdir: somewhere").unwrap();
        assert!(!auto_index_definitely_skipped(dir.join("project").to_str().unwrap()));
        std::fs::remove_file(dir.join(".git")).unwrap();
        assert_eq!(auto_index_definitely_skipped(dir.join("project").to_str().unwrap()), before);
        assert!(auto_index_definitely_skipped(dir.join("missing").to_str().unwrap()));
        std::fs::remove_dir_all(&dir).unwrap();
    }

    #[test]
    fn vendor_turn_guard_is_preserved_when_active() {
        let mut cfg = Config { loop_guard_mode: "economizer".into(), loop_guard: true, shadow: false, ..Config::default() };
        assert!(requires_vendor_turn_guard(&cfg));
        cfg.shadow = true;
        assert!(!requires_vendor_turn_guard(&cfg));
        cfg.shadow = false;
        cfg.loop_guard = false;
        assert!(!requires_vendor_turn_guard(&cfg));
        cfg.loop_guard = true;
        cfg.loop_guard_mode = "terser".into();
        assert!(!requires_vendor_turn_guard(&cfg));
    }
}
