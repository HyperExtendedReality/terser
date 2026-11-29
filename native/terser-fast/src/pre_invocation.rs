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

/// Mirrors `runtime/autopilot.py::intent_hint`.
pub fn intent_hint(prompt: &str, host: &str, plugin_root: &Path) -> Option<String> {
    let text = prompt.trim();
    if text.is_empty() || text.len() > INTENT_MAX_CHARS || text.starts_with('/') {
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
    for phrase in [
        "full output",
        "whole output",
        "complete output",
        "rest of the output",
        "entire output",
        "full log",
        "whole log",
        "complete log",
        "entire log",
        "full result",
        "full results",
        "omitted lines",
        "truncated output",
        "elided output",
    ] {
        if low.contains(phrase) {
            return Some(
                "[Terser] Archived full outputs are retrievable without re-running: `order(action=\"search_sandbox\", args={\"archive_id\": \"--last\", \"query\": \"<terms>\"})` or `order(action=\"expand_sandbox\", args={\"archive_id\": \"--last\", \"start_line\": 1, \"end_line\": 100})`."
                    .to_string(),
            );
        }
    }

    let terser_pos = low.find("terser")?;
    // Ensure word boundary around "terser"
    let before_ok = terser_pos == 0 || !low.as_bytes()[terser_pos - 1].is_ascii_alphanumeric();
    let after_idx = terser_pos + 6;
    let after_ok = after_idx >= low.len() || !low.as_bytes()[after_idx].is_ascii_alphanumeric();
    if !before_ok || !after_ok {
        return None;
    }

    // Skip dev-work prompts asking to edit/fix/implement code
    for word in low.split(|c: char| !c.is_ascii_alphanumeric()) {
        if matches!(
            word,
            "bug" | "bugs" | "test" | "tests" | "function" | "module" | "commit" | "source" | "code"
        ) || [
            "implement",
            "refactor",
            "improv",
            "fix",
            "add",
            "rewrit",
            "edit",
            "modify",
            "feature",
        ]
        .iter()
        .any(|p| word.starts_with(p))
        {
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
        for kw in *keywords {
            if let Some(pos) = low.find(kw) {
                if pos.abs_diff(terser_pos) <= INTENT_WINDOW {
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
    if !flag_truthy(&flags, "brief_sent") {
        return PreInvOutcome::Delegate;
    }
    let now = now_secs();
    if cfg.index_auto_init && !cfg.shadow {
        let last_chk = flags
            .get("index_refresh_checked")
            .and_then(Value::as_f64)
            .unwrap_or(0.0);
        if now - last_chk >= 60.0 {
            return PreInvOutcome::Delegate;
        }
    }
    if cfg.subagent_verify && !cfg.shadow && flag_truthy(&flags, "pending_subagent_checks") {
        return PreInvOutcome::Delegate;
    }
    if cfg.loop_guard_mode == "economizer" {
        return PreInvOutcome::Delegate;
    }
    let inv_num = payload
        .get("invocationNum")
        .and_then(Value::as_i64)
        .unwrap_or(0);
    if cfg.context_fill_nudges && inv_num >= 4 && !flag_truthy(&flags, "fill_85") {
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
}
