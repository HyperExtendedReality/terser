//! Native subagent & swarm complexity routing and auto-spawn detection.
//!
//! Mirrors `runtime/subagent_verify.py` and `runtime/task_router.py`.

use crate::config::{now_secs, state_home, Config};
use crate::gates;
use serde_json::{json, Value};
use std::fs::{self, OpenOptions};
use std::io::Write;

pub const MARKER: &str = "[Terser Verify]";
pub const CONTRACT: &str = "[Terser Verify] You run on a low-cost model; the parent agent double-checks your answer. Cite `path:line` for every factual claim and keep identifiers in backticks exactly as in the source. If you can't confirm something, say so; don't guess. If the task needs design judgment, edits, or reasoning over many files, reply with `ESCALATE: <reason>` on the first line and stop.";
pub const AUTO_SPAWN_HINT_AG: &str = "[Terser Auto-Subagent] Broad or multi-area lookup detected. Delegate independent read-only exploration slices in parallel using built-in `invoke_subagent` (`TypeName=\"research\"`); to keep standard quota usage without `--agent`, rely on rules (`AGENTS.md` / `GEMINI.md`) or skills rather than custom plugin agents. Require concise `path:line` summaries.";

const BACKOFF_DAYS: f64 = 7.0;
const BACKOFF_MIN_RUNS: usize = 8;
const BACKOFF_FAIL_RATIO: f64 = 0.35;

pub fn is_low_complexity_task(prompt: &str) -> bool {
    let text = prompt.trim();
    let low = text.to_ascii_lowercase();
    let mut score: i32 = 40;
    if text.len() > 500 {
        score += 15;
    } else if text.len() < 80 {
        score -= 10;
    }

    const HIGH_35: &[&str] = &[
        "architect",
        "redesign",
        "migrate",
        "refactor across",
        "multi-file",
        "multifile",
        "distributed",
        "concurren",
        "race condition",
        "deadlock",
        "memory leak",
        "security audit",
        "cryptograph",
        "zero-day",
        "zeroday",
        "kernel",
        "compiler",
        "optimizer",
    ];
    const HIGH_25: &[&str] = &[
        "root cause",
        "intermittent",
        "flaky",
        "heisenbug",
        "performance regression",
        "profiling",
        "benchmark",
        "algorithm",
    ];
    const HIGH_20: &[&str] = &[
        "design a",
        "from scratch",
        "end-to-end",
        "endtoend",
        "system design",
        "state machine",
    ];
    const LOW_25: &[&str] = &[
        "typo",
        "rename",
        "format",
        "lint",
        "comment",
        "docstring",
        "bump version",
        "add import",
        "fix warning",
        "changelog",
        "readme",
        "gitignore",
        "boilerplate",
        "simple test",
        "unit test for",
    ];
    const LOW_15: &[&str] = &[
        "explain",
        "summarize",
        "what does",
        "where is",
        "find where",
        "list all",
        "show me",
    ];

    if HIGH_35.iter().any(|k| low.contains(k)) {
        score += 35;
    }
    if HIGH_25.iter().any(|k| low.contains(k)) {
        score += 25;
    }
    if HIGH_20.iter().any(|k| low.contains(k)) {
        score += 20;
    }
    if LOW_25.iter().any(|k| low.contains(k)) {
        score -= 25;
    }
    if LOW_15.iter().any(|k| low.contains(k)) {
        score -= 15;
    }
    score.clamp(0, 100) < 30
}

fn contains_word_prefix(low: &str, prefixes: &[&str]) -> bool {
    for word in low.split(|c: char| !c.is_ascii_alphanumeric() && c != '_') {
        if word.is_empty() {
            continue;
        }
        if prefixes.iter().any(|p| word.starts_with(p)) {
            return true;
        }
    }
    false
}

fn has_write_intent(low: &str) -> bool {
    const PREFIXES: &[&str] = &[
        "implement",
        "fix",
        "edit",
        "writ",
        "rewrit",
        "chang",
        "refactor",
        "add",
        "creat",
        "updat",
        "modif",
        "delet",
        "remov",
        "rename",
        "commit",
        "install",
        "migrat",
        "deploy",
        "patch",
        "generate",
        "build",
    ];
    contains_word_prefix(low, PREFIXES)
}

fn has_high_risk(low: &str) -> bool {
    const PREFIXES: &[&str] = &[
        "secur",
        "auth",
        "password",
        "secret",
        "token",
        "crypt",
        "payment",
        "billing",
        "permission",
        "privacy",
        "vulnerab",
        "exploit",
        "concurren",
        "race",
        "deadlock",
        "thread",
        "migration",
        "production",
        "prod",
    ];
    contains_word_prefix(low, PREFIXES)
}

fn is_backed_off() -> bool {
    let path = state_home().join("routing.jsonl");
    let Ok(text) = fs::read_to_string(path) else {
        return false;
    };
    let cutoff = now_secs() - BACKOFF_DAYS * 86400.0;
    let lines: Vec<&str> = text.lines().collect();
    let start = lines.len().saturating_sub(2000);
    let mut checked = 0usize;
    let mut failed = 0usize;
    for line in &lines[start..] {
        let Ok(Value::Object(rec)) = serde_json::from_str::<Value>(line) else {
            continue;
        };
        let ts = rec.get("ts").and_then(Value::as_f64).unwrap_or(0.0);
        if ts < cutoff {
            continue;
        }
        if rec.get("event").and_then(Value::as_str) == Some("verified") {
            checked += 1;
            if rec.get("ok").and_then(Value::as_bool) != Some(true) {
                failed += 1;
            }
        }
    }
    checked >= BACKOFF_MIN_RUNS && (failed as f64 / checked as f64) > BACKOFF_FAIL_RATIO
}

pub fn should_route(prompt: &str, sub_type: &str, requested_model: &str) -> bool {
    let text = prompt.trim();
    let st = sub_type.trim().to_ascii_lowercase();
    if text.is_empty() || text.contains(MARKER) {
        return false;
    }
    let req = requested_model.trim().to_ascii_lowercase();
    if !matches!(req.as_str(), "" | "inherit") {
        return false;
    }
    if !matches!(st.as_str(), "explore" | "research" | "general-purpose" | "") {
        return false;
    }
    let low = text.to_ascii_lowercase();
    if !matches!(st.as_str(), "explore" | "research") && has_write_intent(&low) {
        return false;
    }
    if has_high_risk(&low) || text.len() > 1200 {
        return false;
    }
    if !is_low_complexity_task(text) {
        return false;
    }
    !is_backed_off()
}

pub fn should_suggest_spawn(prompt: &str, orchestrator_phase: &str) -> bool {
    if orchestrator_phase.trim().eq_ignore_ascii_case("execute") {
        return false;
    }
    let text = prompt.trim();
    if text.len() < 24 || text.starts_with('/') {
        return false;
    }
    let low = text.to_ascii_lowercase();
    if low.starts_with("[plan review]")
        || low.contains("<task-notification>")
        || low.contains("<system-reminder>")
        || low.contains("[system notification")
    {
        return false;
    }
    const BROAD_PHRASES: &[&str] = &[
        "across the codebase",
        "across codebase",
        "across the repo",
        "across repo",
        "across the repository",
        "across the project",
        "across the workspace",
        "across modules",
        "across files",
        "throughout the codebase",
        "throughout the repo",
        "entire repo",
        "entire repository",
        "entire codebase",
        "entire project",
        "whole repo",
        "whole codebase",
        "all files",
        "all modules",
        "all callers",
        "all usages",
        "all references",
        "all endpoints",
        "all handlers",
        "all tests",
        "every place",
        "every caller",
        "every reference",
        "every usage",
        "every file",
        "every module",
        "every occurrence",
        "map out",
        "architecture overview",
        "multi-file",
        "multifile",
        "in parallel",
    ];
    if BROAD_PHRASES.iter().any(|p| low.contains(p)) {
        return true;
    }
    contains_word_prefix(&low, &["audit", "survey", "inventory"])
}

pub fn effort_note(effort: &str) -> Option<&'static str> {
    match effort.trim().to_ascii_lowercase().as_str() {
        "low" => Some("Effort=low: do a fast, single-pass targeted lookup and return concise cited facts."),
        "medium" => Some("Effort=medium: cross-check definitions and callers across relevant files before answering."),
        "high" => Some("Effort=high: verify edge cases and indirect references thoroughly before answering."),
        "xhigh" | "max" => Some("Effort=max: perform exhaustive verification across all relevant paths."),
        _ => None,
    }
}

pub fn routed_prompt(prompt: &str, effort: &str) -> String {
    let mut out = format!("{}\n\n{CONTRACT}", prompt.trim_end());
    if let Some(note) = effort_note(effort) {
        out.push_str("\n\n");
        out.push_str(note);
    }
    out
}

pub fn ag_invoke_subagent_model(configured_id: &str) -> &'static str {
    let low = configured_id.trim().to_ascii_lowercase();
    if low.contains("lite") {
        "flash_lite"
    } else if low.contains("pro") || low.contains("opus") {
        "pro"
    } else {
        "flash"
    }
}

pub fn ag_swarm_model(configured_id: &str, effort: &str) -> String {
    let id = configured_id.trim();
    let eff = effort.trim().to_ascii_lowercase();
    if eff.is_empty() || id.to_ascii_lowercase().ends_with(&format!("-{eff}")) {
        id.to_string()
    } else {
        format!("{id}-{eff}")
    }
}

pub fn record_routed(sub_type: &str, model: &str) {
    let path = state_home().join("routing.jsonl");
    if let Some(parent) = path.parent() {
        let _ = fs::create_dir_all(parent);
    }
    if let Ok(mut fh) = OpenOptions::new().create(true).append(true).open(&path) {
        let ts = (now_secs() * 10.0).round() / 10.0;
        let line = json!({"ts": ts, "event": "routed", "type": sub_type, "model": model});
        let _ = writeln!(fh, "{line}");
    }
}

pub fn queue_ag_subagent_check(sid: &str, model: &str, ws: &str) {
    if sid.is_empty() {
        return;
    }
    let mut flags = gates::read_session_flags(sid);
    let mut items = flags
        .get("pending_subagent_checks")
        .and_then(Value::as_array)
        .cloned()
        .unwrap_or_default();
    let ts = (now_secs() * 10.0).round() / 10.0;
    items.push(json!({"model": model, "cwd": ws, "ts": ts}));
    if items.len() > 8 {
        items = items.split_off(items.len() - 8);
    }
    flags.insert("pending_subagent_checks".into(), Value::Array(items));
    gates::write_session_flags(sid, &flags);
}

pub fn resolve_ag_routing_target(cfg: &Config) -> (String, String) {
    let model = if cfg.subagent_cheap_model_antigravity.is_empty() {
        "gemini-4-hydrogen".to_string()
    } else {
        cfg.subagent_cheap_model_antigravity.clone()
    };
    let effort = cfg.subagent_cheap_effort_antigravity.clone();
    (model, effort)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn routes_simple_lookup_and_blocks_risky_or_write() {
        assert!(should_route("find where foo is defined", "research", ""));
        assert!(!should_route("find where auth tokens are verified", "research", ""));
        assert!(!should_route("implement a new parser", "general-purpose", ""));
        assert!(!should_route("find where foo is defined", "research", "pro"));
    }

    #[test]
    fn suggests_spawn_only_outside_execute_phase() {
        assert!(should_suggest_spawn(
            "Audit all handlers across the codebase for error handling",
            "plan"
        ));
        assert!(!should_suggest_spawn(
            "Audit all handlers across the codebase for error handling",
            "execute"
        ));
        assert!(!should_suggest_spawn("fix typo in readme", "plan"));
    }
}
