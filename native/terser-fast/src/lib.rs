mod codex_exec;
mod command_wrap;
mod compress;
mod config;
mod contextignore;
mod difflib;
mod edit_post;
mod error_log;
mod gates;
mod indexer;
#[cfg(feature = "index")]
mod index_grep;
mod kernels;
mod loop_guard;
mod nudge_followthrough;
mod pre_invocation;
mod post_native;
mod read_funnel;
mod redaction;
mod session_cache;
mod shell_safety;
#[cfg(feature = "snapshot")]
pub mod snapshot;
mod subagent_routing;
mod verifier;
mod worker;

use crate::config::{
    atomic_write_json, load_config, now_secs, record_savings, safe_sid_filename, state_home, Config,
};
use crate::read_funnel::FunnelOutcome;
use serde_json::{json, Map, Value};
use sha2::{Digest, Sha256};
use std::env;
use std::fs;
use std::io::{self, Read, Write};
use std::process::{Command, Stdio};

const VERSION: &str = env!("CARGO_PKG_VERSION");
const STDIN_MAX_BYTES: usize = 5 * 1024 * 1024;
const EXIT_DELEGATE: i32 = 2;
const SUBAGENT_BRIEF_AG: &str = "[Terser Subagent] For repo tasks, start with `terser-index` (`order`/`route`, if available) or ranged reads (`StartLine`/`EndLine`); batch parallel reads; scope CLI output; return a concise summary with exact file paths and line spans; quote code verbatim only when the task asks for it.";
const SUBAGENT_BRIEF_CC: &str = "[Terser Subagent] For repo tasks, start with `terser-index` (`order`/`route`, if available) or ranged reads (`offset`/`limit`); batch parallel reads; scope CLI output; return a concise summary with exact file paths and line spans; quote code verbatim only when the task asks for it.";
const READ_ONLY_BRIEF: &str = "[Terser Subagent] For repository research, use available index search or bounded reads; return concise findings with exact paths and line numbers.";

fn subagent_brief<'a>(agent_type: &str, full: &'a str) -> Option<&'a str> {
    let normalized = agent_type.trim().to_ascii_lowercase().replace('_', "-");
    match normalized.as_str() {
        "browser" | "image-generator" => None,
        "explore" | "plan" => Some(READ_ONLY_BRIEF),
        _ => Some(full),
    }
}


struct Args {
    host: Option<String>,
    event: String,
    python: Option<String>,
    script: Option<String>,
    version: bool,
}

fn parse_args() -> Args {
    let mut out = Args {
        host: None,
        event: String::new(),
        python: None,
        script: None,
        version: false,
    };
    let mut it = env::args().skip(1);
    while let Some(arg) = it.next() {
        match arg.as_str() {
            "--version" | "-V" => out.version = true,
            "--host" => out.host = it.next(),
            "--event" => out.event = it.next().unwrap_or_default(),
            "--python" => out.python = it.next(),
            "--script" => out.script = it.next(),
            _ => {}
        }
    }
    out
}

fn detect_host(payload: &Map<String, Value>, hint: Option<&str>) -> String {
    if let Some(h) = hint {
        if matches!(h, "antigravity" | "claude" | "codex") {
            return h.to_string();
        }
    }
    if payload
        .get("conversationId")
        .and_then(|v| v.as_str())
        .is_some()
        || payload.contains_key("conversation_id")
        || payload.contains_key("toolCall")
        || payload.contains_key("workspacePaths")
    {
        return "antigravity".to_string();
    }
    let tp = payload
        .get("transcript_path")
        .and_then(|v| v.as_str())
        .unwrap_or("")
        .replace('\\', "/");
    let fname = tp.rsplit('/').next().unwrap_or("");
    if payload.contains_key("turn_id") || tp.contains("/.codex/") || fname.starts_with("rollout-") {
        return "codex".to_string();
    }
    if env::var("ANTIGRAVITY_AGENT").ok().as_deref() == Some("1")
        || env::var("ANTIGRAVITY_CONVERSATION_ID").is_ok()
    {
        return "antigravity".to_string();
    }
    if env::var("CODEX_THREAD_ID").is_ok() || env::var("CODEX_HOME").is_ok() {
        return "codex".to_string();
    }
    "claude".to_string()
}

fn sanitize_sid_part(raw: &str) -> String {
    raw.chars()
        .map(|c| {
            if c.is_ascii_alphanumeric() || matches!(c, '_' | '.' | '-') {
                c
            } else {
                '_'
            }
        })
        .collect()
}

fn session_id(payload: &Map<String, Value>, host: &str) -> String {
    let keys = if host == "antigravity" {
        ["conversationId", "conversation_id"]
    } else {
        ["session_id", "sessionId"]
    };
    let base = keys
        .iter()
        .filter_map(|key| payload.get(*key).and_then(Value::as_str))
        .map(str::trim)
        .find(|id| !id.is_empty())
        .unwrap_or("");
    let agent = ["agent_id", "subagent_id", "agentId"]
        .iter()
        .find_map(|k| {
            payload
                .get(*k)
                .and_then(|v| v.as_str())
                .map(str::trim)
                .filter(|s| !s.is_empty())
        })
        .unwrap_or("");
    if !base.is_empty() && !agent.is_empty() && agent != base {
        let b = sanitize_sid_part(base);
        let a = sanitize_sid_part(agent);
        let composed = format!("{b}--{a}");
        if composed.len() > 78 {
            let bp: String = b.chars().take(44).collect();
            let ap: String = a.chars().take(32).collect();
            return format!("{bp}--{ap}");
        }
        return composed;
    }
    base.to_string()
}

fn parse_int_val(val: Option<&Value>) -> Option<i64> {
    match val? {
        Value::Number(n) => n.as_i64(),
        Value::String(s) => s.trim().parse::<i64>().ok(),
        _ => None,
    }
}

fn find_python_bin() -> Option<(String, Vec<&'static str>)> {
    if let Ok(explicit) = env::var("TERSER_PYTHON") {
        let trimmed = explicit.trim();
        if !trimmed.is_empty() && std::path::Path::new(trimmed).is_file() {
            return Some((trimmed.to_string(), vec![]));
        }
    }
    let path_var = env::var_os("PATH").unwrap_or_default();
    #[cfg(windows)]
    {
        for name in ["pythonw.exe", "python.exe"] {
            for dir in env::split_paths(&path_var) {
                let cand = dir.join(name);
                if cand.is_file() {
                    let s = cand.to_string_lossy();
                    if !s.to_ascii_lowercase().contains("windowsapps") {
                        return Some((s.into_owned(), vec![]));
                    }
                }
            }
        }
        for dir in env::split_paths(&path_var) {
            let cand = dir.join("py.exe");
            if cand.is_file() {
                return Some((cand.to_string_lossy().into_owned(), vec!["-3"]));
            }
        }
        None
    }
    #[cfg(not(windows))]
    {
        for abs in [
            "/usr/bin/python3",
            "/usr/local/bin/python3",
            "/opt/homebrew/bin/python3",
        ] {
            if std::path::Path::new(abs).is_file() {
                return Some((abs.to_string(), vec![]));
            }
        }
        for name in ["python3", "python"] {
            for dir in env::split_paths(&path_var) {
                let cand = dir.join(name);
                if cand.is_file() {
                    return Some((cand.to_string_lossy().into_owned(), vec![]));
                }
            }
        }
        None
    }
}

fn resolve_hook_script(explicit: Option<&str>) -> Option<String> {
    if let Some(s) = explicit {
        if !s.trim().is_empty() {
            return Some(s.to_string());
        }
    }
    let exe = env::current_exe().ok()?;
    let cand = exe
        .parent()?
        .parent()?
        .join("runtime")
        .join("unified_hook.py");
    if cand.is_file() {
        return Some(cand.to_string_lossy().into_owned());
    }
    None
}

/// Detached Python tail of a native Edit/Write: session event + AST reindex (see `runtime/post_edit_bg.py`).
fn spawn_edit_tail(job: &edit_post::Job, host: &str) {
    let Some(hook) = resolve_hook_script(None) else { return };
    let helper = std::path::Path::new(&hook).with_file_name("post_edit_bg.py");
    if !helper.is_file() {
        return;
    }
    let Some((py, prefix)) = find_python_bin() else { return };
    worker::spawn_detached(&py, &prefix, &helper.to_string_lossy(), &[job.to_json(host)]);
}

fn delegate_to_python(args: &Args, raw_stdin: &[u8], cfg: &Config) -> i32 {
    let Some(script) = resolve_hook_script(args.script.as_deref()) else {
        return EXIT_DELEGATE;
    };
    let (py, prefix_args) = if let Some(ref p) = args.python {
        (p.clone(), vec![])
    } else if let Some(found) = find_python_bin() {
        found
    } else {
        return EXIT_DELEGATE;
    };
    if cfg.python_worker {
        let key = worker::worker_key(&script);
        match worker::call(&key, args.host.as_deref(), &args.event, raw_stdin) {
            worker::Outcome::Handled(out) => {
                error_log::record_dispatch_stat("worker_hit");
                let mut stdout = io::stdout().lock();
                let _ = stdout.write_all(&out);
                let _ = stdout.flush();
                return 0;
            }
            worker::Outcome::Lost => {
                error_log::record_dispatch_stat("worker_lost");
                error_log::log_error(
                    "terser_fast.worker",
                    &args.event,
                    args.host.as_deref().unwrap_or(""),
                    "WorkerReplyLost",
                    "Warm hook worker accepted request but reply was lost or timed out",
                );
                return 0; // Fail-open, exactly like a hook timeout
            }
            worker::Outcome::Unavailable => {
                error_log::record_dispatch_stat("worker_fallback");
                worker::spawn(&key, &py, &prefix_args, &script);
            }
        }
    }
    let mut cmd = Command::new(&py);
    #[cfg(windows)]
    {
        use std::os::windows::process::CommandExt;
        const CREATE_NO_WINDOW: u32 = 0x08000000;
        cmd.creation_flags(CREATE_NO_WINDOW);
    }
    for pa in prefix_args {
        cmd.arg(pa);
    }
    cmd.args(["-E", "-s", "-X", "utf8", &script]);
    if let Some(ref h) = args.host {
        cmd.args(["--host", h]);
    }
    if !args.event.is_empty() {
        cmd.args(["--event", &args.event]);
    }
    cmd.stdin(Stdio::piped())
        .stdout(Stdio::inherit())
        .stderr(Stdio::inherit());

    if let Ok(mut child) = cmd.spawn() {
        if let Some(mut stdin) = child.stdin.take() {
            let _ = stdin.write_all(raw_stdin);
        }
        let _ = child.wait();
    }
    0 // Always fail-open
}

#[cfg(test)]
fn is_low_complexity_task(prompt: &str) -> bool {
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

fn parse_payload(raw: &[u8]) -> Option<Map<String, Value>> {
    if raw.is_empty() {
        return Some(Map::new());
    }
    match serde_json::from_slice::<Value>(raw) {
        Ok(Value::Object(m)) => Some(m),
        _ => None,
    }
}

/// Events the fast path otherwise hands to Python: true when the Python handler provably
/// emits nothing and changes no state, so skipping it is indistinguishable.
fn slow_event_is_noop(event: &str, host: &str, payload: &Map<String, Value>, cfg: &Config) -> bool {
    // Worker lane (explicit env/payload signal): Python's SessionStart returns {} immediately.
    if event == "SessionStart"
        && session_cache::detect_lane(payload, env::var("TERSER_WORKER_LANE").ok().as_deref())
            != session_cache::Lane::Primary
    {
        return true;
    }
    match event {
        // handle_pre_invocation for Claude/Codex pops a queued loop-guard nudge and adds
        // autopilot context (index-ready, plain-language intent hint, context fill).
        "UserPromptSubmit" if host != "antigravity" => {
            !(cfg.memory && !cfg.shadow && gates::memory_store_present())
                && gates::prompt_submit_is_noop(&session_id(payload, host), payload, cfg)
        }
        // handle_stop starts the lease-debounced background fold; on Stop it may also
        // show the milestone-throttled session savings line.
        "StopFailure" | "SessionEnd" if host == "claude" => {
            cfg.shadow || gates::rollup_lease_held(host)
        }
        "Stop" if host == "claude" => {
            cfg.shadow
                || (gates::rollup_lease_held(host)
                    && gates::stop_summary_is_noop(&session_id(payload, host), payload, cfg))
        }
        _ => false,
    }
}

enum DispatchResult {
    Done(Option<Value>),
    Delegate,
}

fn handle_pre_tool_use(host: &str, payload: &Map<String, Value>, cfg: &Config) -> DispatchResult {
    let sid = session_id(payload, host);

    if host == "antigravity" {
        let Some(tc) = payload.get("toolCall").and_then(|v| v.as_object()) else {
            return DispatchResult::Done(None);
        };
        let tool_name = tc.get("name").and_then(|v| v.as_str()).unwrap_or("");
        let empty = Map::new();
        let args = tc.get("args").and_then(|v| v.as_object()).unwrap_or(&empty);

        if matches!(tool_name, "read_file" | "view_file") {
            let fp = args
                .get("Path")
                .or_else(|| args.get("AbsolutePath"))
                .or_else(|| args.get("path"))
                .and_then(|v| v.as_str())
                .unwrap_or("");
            if !cfg.shadow {
                let ws = gates::workspace(payload);
                if gates::contextignore_present(&ws) {
                    if let Some(pat) = contextignore::ignored_by(fp, &ws) {
                        return DispatchResult::Done(Some(json!({
                            "decision": "deny",
                            "reason": contextignore::deny_reason(fp, &pat),
                        })));
                    }
                }
            }
            return match read_funnel::check_read(
                &sid,
                fp,
                parse_int_val(args.get("StartLine")),
                parse_int_val(args.get("EndLine")),
                parse_int_val(args.get("ByteOffset")),
                cfg,
                host,
            ) {
                FunnelOutcome::Allow => DispatchResult::Done(None),
                FunnelOutcome::Deny(reason) => {
                    DispatchResult::Done(Some(json!({"decision": "deny", "reason": reason})))
                }
                FunnelOutcome::Delegate => DispatchResult::Delegate,
            };
        }

        if tool_name == "call_mcp_tool" || tool_name.starts_with("mcp_") {
            let (disp, inner_args) = if tool_name == "call_mcp_tool" {
                let srv = args
                    .get("ServerName")
                    .and_then(|v| v.as_str())
                    .unwrap_or("");
                let inner = args.get("ToolName").and_then(|v| v.as_str()).unwrap_or("");
                let d = if srv.is_empty() {
                    inner.to_string()
                } else {
                    format!("{srv}:{inner}")
                };
                (d, args.get("Arguments").cloned().unwrap_or(Value::Null))
            } else {
                (tool_name.to_string(), Value::Object(args.clone()))
            };
            return match read_funnel::check_mcp_refetch(&sid, &disp, &inner_args, cfg, host) {
                FunnelOutcome::Allow => DispatchResult::Done(None),
                FunnelOutcome::Deny(reason) => {
                    DispatchResult::Done(Some(json!({"decision": "deny", "reason": reason})))
                }
                FunnelOutcome::Delegate => DispatchResult::Delegate,
            };
        }

        if tool_name == "grep_search" {
            if gates::grep_pre_is_noop(host, args, cfg) {
                return DispatchResult::Done(None);
            }
            return DispatchResult::Delegate;
        }
        if tool_name == "run_command" {
            let cmd = args
                .get("CommandLine")
                .or_else(|| args.get("command"))
                .or_else(|| args.get("cmd"))
                .and_then(|v| v.as_str())
                .unwrap_or("")
                .trim();
            if cmd.is_empty() {
                return DispatchResult::Done(None);
            }
            let ws = gates::workspace(payload);
            if gates::form_repair_is_noop(host, &ws, cfg) && !gates::command_filters_present(&ws) {
                return match command_wrap::try_wrap_antigravity(cmd, cfg, &sid) {
                    command_wrap::WrapOutcome::Rewritten {
                        command,
                        readonly_ok,
                    } => {
                        let decision = if readonly_ok { "allow" } else { "ask" };
                        DispatchResult::Done(Some(json!({
                            "decision": decision,
                            "overwrite": { "CommandLine": command },
                        })))
                    }
                    command_wrap::WrapOutcome::Passthrough => DispatchResult::Done(None),
                    command_wrap::WrapOutcome::Delegate => DispatchResult::Delegate,
                };
            }
            if !cfg.form_repair && !cmd.contains("&&") && !shell_safety::is_whitelisted(cmd) {
                return DispatchResult::Done(None);
            }
            return DispatchResult::Delegate;
        }

        if !cfg.shadow {
            if tool_name == "invoke_subagent" {
                let type_name = args
                    .get("TypeName")
                    .and_then(|v| v.as_str())
                    .unwrap_or("")
                    .trim()
                    .to_ascii_lowercase();
                if !matches!(type_name.as_str(), "browser" | "image-generator") {
                    let req_model = args
                        .get("Model")
                        .and_then(|v| v.as_str())
                        .unwrap_or("")
                        .trim()
                        .to_ascii_lowercase();
                    if let Some(prompt) = args.get("Prompt").and_then(|v| v.as_str()) {
                        if !prompt.trim().is_empty() && !prompt.contains("[Terser Subagent]") {
                            let mut updated =
                                format!("{}\n\n{}", prompt.trim_end(), subagent_brief(&type_name, SUBAGENT_BRIEF_AG).unwrap_or(SUBAGENT_BRIEF_AG));
                            let mut overwrite = Map::new();
                            if cfg.subagent_model_routing
                                && subagent_routing::should_route(prompt, &type_name, &req_model)
                            {
                                let (configured_id, effort) =
                                    subagent_routing::resolve_ag_routing_target(cfg);
                                let tier = subagent_routing::ag_invoke_subagent_model(&configured_id);
                                overwrite.insert("Model".into(), Value::String(tier.into()));
                                if cfg.subagent_verify {
                                    updated = subagent_routing::routed_prompt(&updated, &effort);
                                    let ws = gates::workspace(payload);
                                    let swarm_m =
                                        subagent_routing::ag_swarm_model(&configured_id, &effort);
                                    subagent_routing::queue_ag_subagent_check(&sid, &swarm_m, &ws);
                                } else if let Some(note) = subagent_routing::effort_note(&effort) {
                                    updated = format!("{}\n\n{note}", updated.trim_end());
                                }
                                subagent_routing::record_routed(&type_name, &configured_id);
                            }
                            overwrite.insert("Prompt".into(), Value::String(updated));
                            return DispatchResult::Done(Some(json!({
                                "decision": "allow",
                                "overwrite": Value::Object(overwrite),
                            })));
                        }
                    }
                }
            } else if tool_name == "swarm" {
                let action = args
                    .get("action")
                    .and_then(|v| v.as_str())
                    .unwrap_or("")
                    .trim()
                    .to_ascii_lowercase();
                if action == "add" {
                    let req_model = args
                        .get("model")
                        .and_then(|v| v.as_str())
                        .unwrap_or("")
                        .trim();
                    if let Some(brief) = args.get("brief").and_then(|v| v.as_str()) {
                        if !brief.trim().is_empty() && !brief.contains("[Terser Subagent]") {
                            let mut updated =
                                format!("{}\n\n{SUBAGENT_BRIEF_AG}", brief.trim_end());
                            let mut overwrite = Map::new();
                            if cfg.subagent_model_routing
                                && req_model.is_empty()
                                && subagent_routing::should_route(brief, "research", "")
                            {
                                let (configured_id, effort) =
                                    subagent_routing::resolve_ag_routing_target(cfg);
                                let swarm_m =
                                    subagent_routing::ag_swarm_model(&configured_id, &effort);
                                overwrite.insert("model".into(), Value::String(swarm_m));
                                if cfg.subagent_verify {
                                    updated = subagent_routing::routed_prompt(&updated, &effort);
                                } else if let Some(note) = subagent_routing::effort_note(&effort) {
                                    updated = format!("{}\n\n{note}", updated.trim_end());
                                }
                                subagent_routing::record_routed("swarm", &configured_id);
                            }
                            overwrite.insert("brief".into(), Value::String(updated));
                            return DispatchResult::Done(Some(json!({
                                "decision": "allow",
                                "overwrite": Value::Object(overwrite),
                            })));
                        }
                    }
                }
            } else if tool_name == "define_subagent" {
                if let Some(sys_prompt) = args.get("SystemPrompt").and_then(|v| v.as_str()) {
                    if !sys_prompt.trim().is_empty() && !sys_prompt.contains("[Terser Subagent]") {
                        let updated = format!("{}\n\n{SUBAGENT_BRIEF_AG}", sys_prompt.trim_end());
                        return DispatchResult::Done(Some(json!({
                            "decision": "allow",
                            "overwrite": {"SystemPrompt": updated},
                        })));
                    }
                }
            }
        }
        return DispatchResult::Done(None);
    }

    // Claude Code & Codex PreToolUse
    let tool_name = payload
        .get("tool_name")
        .and_then(|v| v.as_str())
        .unwrap_or("");
    let empty = Map::new();
    let tool_input = payload
        .get("tool_input")
        .and_then(|v| v.as_object())
        .unwrap_or(&empty);

    if tool_name == "Read" {
        let fp = tool_input
            .get("file_path")
            .or_else(|| tool_input.get("path"))
            .and_then(|v| v.as_str())
            .unwrap_or("");
        if !cfg.shadow {
            let ws = gates::workspace(payload);
            if gates::contextignore_present(&ws) {
                if let Some(pat) = contextignore::ignored_by(fp, &ws) {
                    return DispatchResult::Done(Some(json!({
                        "hookSpecificOutput": {
                            "hookEventName": "PreToolUse",
                            "permissionDecision": "deny",
                            "permissionDecisionReason": contextignore::deny_reason(fp, &pat),
                        }
                    })));
                }
            }
        }
        if host != "codex" {
            // Reading a Terser archive/recovery file is explicit recovery: never dedup it.
            if gates::is_archive_file(fp) {
                return DispatchResult::Done(None);
            }
            // Python may attach a media or file-memory advisory; decide before any native
            // read-cache bookkeeping so the delegated run sees untouched state.
            if host == "claude" && gates::read_advisory_possible(fp, cfg) {
                return DispatchResult::Delegate;
            }
        }
        let offset = parse_int_val(tool_input.get("offset"));
        let limit = parse_int_val(tool_input.get("limit"));
        let end_line = match (offset, limit) {
            (Some(o), Some(l)) => Some(o + l - 1),
            _ => limit,
        };
        return match read_funnel::check_read(&sid, fp, offset, end_line, None, cfg, host) {
            FunnelOutcome::Allow => DispatchResult::Done(None),
            FunnelOutcome::Deny(reason) => DispatchResult::Done(Some(json!({
                "hookSpecificOutput": {
                    "hookEventName": "PreToolUse",
                    "permissionDecision": "deny",
                    "permissionDecisionReason": reason,
                }
            }))),
            FunnelOutcome::Delegate => DispatchResult::Delegate,
        };
    }

    if tool_name.starts_with("mcp__") {
        if gates::is_archive_recovery_mcp(tool_name, tool_input) {
            return DispatchResult::Done(None);
        }
        return match read_funnel::check_mcp_refetch(
            &sid,
            tool_name,
            &Value::Object(tool_input.clone()),
            cfg,
            host,
        ) {
            FunnelOutcome::Allow => DispatchResult::Done(None),
            FunnelOutcome::Deny(reason) => DispatchResult::Done(Some(json!({
                "hookSpecificOutput": {
                    "hookEventName": "PreToolUse",
                    "permissionDecision": "deny",
                    "permissionDecisionReason": reason,
                }
            }))),
            FunnelOutcome::Delegate => DispatchResult::Delegate,
        };
    }

    // Checkpoint before subagent fan-out. Native only answers when the detached checkpoint
    // provably has nothing to do (feature off, or both debounce leases still held); a due
    // checkpoint needs Python's sensitive-payload check and job spool, so it delegates.
    if host == "claude" && matches!(tool_name, "Agent" | "Task") {
        let ws = gates::workspace(payload);
        if !gates::fanout_checkpoint_is_noop(host, &ws, &sid, payload, cfg) {
            return DispatchResult::Delegate;
        }
    }

    if host == "claude"
        && matches!(tool_name, "Agent" | "Task")
        && cfg.subagent_model_routing
        && !cfg.shadow
    {
        if claude_agent_routing_is_noop(tool_input) {
            return DispatchResult::Done(None);
        }
        return claude_agent_route(tool_input, cfg);
    }

    if tool_name == "Grep" {
        if gates::grep_pre_is_noop(host, tool_input, cfg)
            || (host == "claude" && gates::claude_grep_shape_is_noop(tool_input))
        {
            return DispatchResult::Done(None);
        }
        // Answering from the index reads the SQLite text index and the shared once-per-session
        // ledger natively; anything it cannot prove identical to Python delegates.
        #[cfg(feature = "index")]
        if host == "claude" {
            return match index_grep::answer(payload, tool_input, &sid) {
                index_grep::Outcome::Pass => DispatchResult::Done(None),
                index_grep::Outcome::Answer(reason) => DispatchResult::Done(Some(json!({
                    "hookSpecificOutput": {
                        "hookEventName": "PreToolUse",
                        "permissionDecision": "deny",
                        "permissionDecisionReason": reason,
                    }
                }))),
                index_grep::Outcome::Delegate => DispatchResult::Delegate,
            };
        }
        return DispatchResult::Delegate;
    }
    if is_shell_tool(tool_name) {
        if gates::bash_pre_is_noop(host, payload, tool_input, cfg) {
            return DispatchResult::Done(None);
        }
        if host == "claude" {
            return claude_shell_repair(tool_name, payload, tool_input, cfg);
        }
        return DispatchResult::Delegate;
    }

    DispatchResult::Done(None)
}

fn py_truthy_json(v: Option<&Value>) -> bool {
    v.is_some_and(config::py_truthy)
}

/// Python `str.rstrip()` for ASCII text.
fn py_rstrip_ascii(text: &str) -> &str {
    text.trim_end_matches(gates::py_ascii_space)
}

/// Claude Agent/Task low-cost routing (`handle_pre_tool_use` step 5). Only ASCII, string-typed
/// inputs are decided natively because the classifier and risk filters use Unicode-aware
/// regexes in Python; everything else delegates.
fn claude_agent_route(input: &Map<String, Value>, cfg: &Config) -> DispatchResult {
    let text_of = |key: &str| match input.get(key) {
        None | Some(Value::Null) => Some(String::new()),
        Some(Value::String(s)) => Some(s.clone()),
        _ => None,
    };
    let (Some(prompt), Some(sub_type), Some(model_req)) =
        (text_of("prompt"), text_of("subagent_type"), text_of("model"))
    else {
        return DispatchResult::Delegate;
    };
    let odd_ctl = |t: &str| t.chars().any(|c| c.is_ascii_control() && !matches!(c, '\n' | '\r' | '\t'));
    if !prompt.is_ascii() || !sub_type.is_ascii() || !model_req.is_ascii() || odd_ctl(&prompt) {
        return DispatchResult::Delegate;
    }
    let sub_type = sub_type.trim().to_ascii_lowercase();
    if !subagent_routing::should_route(&prompt, &sub_type, &model_req) {
        return DispatchResult::Done(None);
    }
    let model = if cfg.subagent_cheap_model.is_empty() {
        "haiku"
    } else {
        cfg.subagent_cheap_model.as_str()
    };
    if !matches!(model, "haiku" | "sonnet" | "opus" | "fable") {
        return DispatchResult::Done(None);
    }
    let mut updated = input.clone();
    updated.insert("model".into(), Value::String(model.into()));
    let effort = cfg.subagent_cheap_effort.trim().to_ascii_lowercase();
    if matches!(effort.as_str(), "low" | "medium" | "high" | "xhigh" | "max")
        && !py_truthy_json(input.get("effort"))
    {
        updated.insert("effort".into(), Value::String(effort));
    }
    if cfg.subagent_verify {
        updated.insert(
            "prompt".into(),
            Value::String(format!("{}\n\n{}", py_rstrip_ascii(&prompt), subagent_routing::CONTRACT)),
        );
    }
    subagent_routing::record_routed(
        if sub_type.is_empty() { "general-purpose" } else { &sub_type },
        model,
    );
    DispatchResult::Done(Some(json!({
        "hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "updatedInput": Value::Object(updated),
        }
    })))
}

/// Claude Bash/PowerShell FormRepair from the gate entry Python recorded for confirmed
/// EnvFacts. Anything the entry cannot prove (stale, absent, archive-recovery lookalikes,
/// non-ASCII commands) delegates, so Python stays authoritative.
fn claude_shell_repair(
    tool_name: &str,
    payload: &Map<String, Value>,
    tool_input: &Map<String, Value>,
    cfg: &Config,
) -> DispatchResult {
    let cmd_key = if tool_input.contains_key("command") {
        "command"
    } else if tool_input.contains_key("cmd") {
        "cmd"
    } else {
        "command"
    };
    let Some(Value::String(cmd)) = tool_input.get(cmd_key) else {
        return DispatchResult::Done(None);
    };
    if cmd.trim().is_empty() || cmd.contains('\n') || cmd.contains('\r') {
        return DispatchResult::Done(None); // apply_form_repair never touches these
    }
    if !cmd.is_ascii() || gates::shell_may_be_archive_recovery(tool_input, cmd, cfg) {
        return DispatchResult::Delegate;
    }
    let ws = gates::workspace(payload);
    let Some(mut candidates) = gates::form_repair_candidates("claude", &ws, cfg) else {
        return DispatchResult::Delegate;
    };
    if matches!(tool_name, "PowerShell" | "powershell") {
        candidates.retain(|(b, g)| gates::is_plain_executable(b) && gates::is_plain_executable(g));
    }
    let Some((repaired, bad, good)) = gates::apply_form_repairs(cmd, &candidates) else {
        return DispatchResult::Done(None);
    };
    config::record_savings(
        "form_repair",
        2000,
        repaired.chars().count(),
        "claude",
        &format!("{bad}->{good}"),
    );
    let mut updated = tool_input.clone();
    updated.insert(cmd_key.into(), Value::String(repaired));
    DispatchResult::Done(Some(json!({
        "hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "updatedInput": Value::Object(updated),
        }
    })))
}

fn claude_agent_routing_is_noop(input: &Map<String, Value>) -> bool {
    let prompt = match input.get("prompt") {
        None | Some(Value::Null) => Some(""),
        Some(Value::String(s)) => Some(s.as_str()),
        _ => None,
    };
    if prompt.is_some_and(|p| p.trim().is_empty() || p.contains("[Terser Verify]")) {
        return true;
    }
    // Python counts Unicode characters rather than UTF-8 bytes. These checks
    // precede classification and cannot depend on its routing backoff state.
    if prompt.is_some_and(|p| p.trim().chars().count() > 1200) {
        return true;
    }
    // Python's risk filter uses case-insensitive Unicode word boundaries.
    // Restrict this fast path to ASCII, where these boundaries are exact.
    if prompt.is_some_and(claude_ascii_high_risk) {
        return true;
    }
    if let Some(sub_type) = input.get("subagent_type").and_then(Value::as_str) {
        let sub_type = sub_type.trim().to_lowercase();
        if !matches!(sub_type.as_str(), "" | "explore" | "research" | "general-purpose") {
            return true;
        }
    }
    input.get("model").and_then(Value::as_str).is_some_and(|model| {
        let model = model.trim();
        !model.is_empty() && !model.eq_ignore_ascii_case("inherit")
    })
}

fn claude_ascii_high_risk(prompt: &str) -> bool {
    if !prompt.is_ascii() {
        return false;
    }
    prompt.to_ascii_lowercase().split(|c: char| !c.is_ascii_alphanumeric() && c != '_').any(|word| {
        ["secur", "auth", "crypt", "permission", "vulnerab", "concurren", "thread"]
            .iter().any(|prefix| word.starts_with(prefix))
        || matches!(word, "password" | "secret" | "token" | "payment" | "billing" | "privacy" | "exploit" | "race" | "deadlock" | "migration" | "production" | "prod")
    })
}

fn handle_post_tool_use(
    host: &str,
    payload: &Map<String, Value>,
    cfg: &Config,
    is_failure_event: bool,
) -> DispatchResult {
    // Python's hybrid/economizer path has additional turn-guard state and may
    // emit a nudge. Do not update native state before the adapter runs.
    let sid = session_id(payload, host);
    if cfg.loop_guard
        && !cfg.shadow
        && !post_native::native_loop_mode(&cfg.loop_guard_mode)
        && !post_native::economizer_inert(host, payload, &sid)
    {
        return DispatchResult::Delegate;
    }
    let failed_result = |value: &Value| {
        ["exit_code", "returncode"].iter().any(|key| {
            value
                .get(*key)
                .and_then(Value::as_i64)
                .is_some_and(|code| code != 0)
        }) || value.get("isError").and_then(Value::as_bool) == Some(true)
            || value.get("success").and_then(Value::as_bool) == Some(false)
            || value
                .get("error")
                .is_some_and(|error| !error.is_null() && error.as_str() != Some(""))
    };
    if is_failure_event
        || payload
            .get("error")
            .is_some_and(|error| !error.is_null() && error.as_str() != Some(""))
        || ["tool_response", "response", "result", "toolResponse"]
            .iter()
            .any(|key| payload.get(*key).is_some_and(failed_result))
    {
        return DispatchResult::Delegate;
    }

    if host == "antigravity" {
        let empty = Map::new();
        let tc = payload
            .get("toolCall")
            .and_then(|v| v.as_object())
            .unwrap_or(&empty);
        let tool_name = tc.get("name").and_then(|v| v.as_str()).unwrap_or("");
        if tool_name == "exit_plan_mode" && !sid.is_empty() {
            let mut flags = gates::read_session_flags(&sid);
            flags.insert("orchestrator_phase".into(), Value::String("execute".into()));
            gates::write_session_flags(&sid, &flags);
            return DispatchResult::Done(None);
        }
        // Edits need cache invalidation + background AST reindex -> Python
        if matches!(
            tool_name,
            "edit_file" | "write_file" | "replace_file_content" | "multi_replace_file_content"
        ) {
            return DispatchResult::Delegate;
        }
        let args = tc.get("args").and_then(|v| v.as_object()).unwrap_or(&empty);
        if !cfg.shadow && (tool_name == "call_mcp_tool" || tool_name.starts_with("mcp_")) {
            let srv = args
                .get("ServerName")
                .and_then(|v| v.as_str())
                .unwrap_or("");
            let srv_low = srv.to_ascii_lowercase();
            let tn_low = tool_name.to_ascii_lowercase();
            if srv_low.contains("terser-index")
                || srv_low.contains("terser_index")
                || tn_low.contains("terser")
            {
                return DispatchResult::Delegate;
            }
            let is_err_mcp = payload
                .get("error")
                .and_then(|v| v.as_str())
                .map(|s| !s.trim().is_empty())
                .unwrap_or(false);
            if !is_err_mcp {
                let (disp, inner_args) = if tool_name == "call_mcp_tool" {
                    let inner = args.get("ToolName").and_then(|v| v.as_str()).unwrap_or("");
                    let d = if srv.is_empty() {
                        inner.to_string()
                    } else {
                        format!("{srv}:{inner}")
                    };
                    (d, args.get("Arguments").cloned().unwrap_or(Value::Null))
                } else {
                    (tool_name.to_string(), Value::Object(args.clone()))
                };
                if let Some(resp_val) = payload
                    .get("response")
                    .or_else(|| payload.get("result"))
                    .or_else(|| payload.get("toolResponse"))
                {
                    let resp_len = resp_val
                        .as_str()
                        .map(str::len)
                        .unwrap_or_else(|| resp_val.to_string().len());
                    read_funnel::record_mcp_response_size(&sid, &disp, &inner_args, resp_len);
                }
            }
        }
        let is_err = payload
            .get("error")
            .and_then(|v| v.as_str())
            .map(|s| !s.trim().is_empty())
            .unwrap_or(false);
        let _ = loop_guard::record_tool_event(&sid, tool_name, args, is_err, cfg);
        return DispatchResult::Done(None);
    }

    // Claude Code & Codex PostToolUse
    let tool_name = payload
        .get("tool_name")
        .and_then(|v| v.as_str())
        .unwrap_or("");
    if matches!(
        tool_name,
        "Edit" | "Write" | "MultiEdit" | "NotebookEdit" | "apply_patch"
    ) {
        let empty_in = Map::new();
        let input = payload
            .get("tool_input")
            .and_then(Value::as_object)
            .unwrap_or(&empty_in);
        match edit_post::handle(host, tool_name, payload, input, &sid) {
            Ok(Some(job)) => spawn_edit_tail(&job, host),
            Ok(None) | Err(()) => return DispatchResult::Delegate,
        }
    }
    // Low-cost routed subagents carry the verify contract; Python checks their results.
    if matches!(tool_name, "Agent" | "Task")
        && payload
            .get("tool_input")
            .and_then(|v| v.get("prompt"))
            .and_then(|v| v.as_str())
            .is_some_and(|p| p.contains("[Terser Verify]"))
    {
        return DispatchResult::Delegate;
    }

    let empty = Map::new();
    let tool_input = payload
        .get("tool_input")
        .and_then(|v| v.as_object())
        .unwrap_or(&empty);
    let tool_resp = payload.get("tool_response");

    // Handle Bash/Shell output compression natively in Rust for non-JSON <=16KB outputs (~10ms vs ~140ms Python);
    // delegate JSON/NDJSON or >16KB outputs (SmartCrusher + SQLite FTS5 archival) to Python.
    let mut native_updated_resp: Option<Value> = None;
    if matches!(host, "claude" | "codex") && !cfg.shadow {
        if is_shell_tool(tool_name)
            && cfg.bash_compress
            && (!cfg.enhanced_compression
                || gates::command_filters_present(&gates::workspace(payload)))
        {
            return DispatchResult::Delegate;
        }
        if is_shell_tool(tool_name) && cfg.bash_compress {
            if let Some(s) = tool_resp.and_then(|v| v.as_str()) {
                if s.len() > 300 {
                    return DispatchResult::Delegate;
                }
            }
            if let Some(obj) = tool_resp.and_then(|v| v.as_object()) {
                let stdout_s = obj.get("stdout").and_then(|v| v.as_str()).unwrap_or("");
                let stderr_s = obj.get("stderr").and_then(|v| v.as_str()).unwrap_or("");
                let try_native_json = |s: &str| -> Result<Option<String>, ()> {
                    if s.len() <= 300 {
                        return Ok(None);
                    }
                    let t = s.trim_start();
                    if t.starts_with('{') || t.starts_with('[') {
                        if s.len() > 65536 {
                            return Err(());
                        }
                        if let Some(crushed) = compress::crush_json_lossless(s) {
                            if crushed.len() <= 16384 {
                                return Ok(Some(crushed));
                            }
                            return Err(());
                        }
                        // Formats outside the exact native folding subset use Python SmartCrusher.
                        return Err(());
                    }
                    if s.len() > 16384 {
                        return Err(());
                    }
                    Ok(None)
                };
                let Ok(stdout_json) = try_native_json(stdout_s) else {
                    return DispatchResult::Delegate;
                };
                let Ok(stderr_json) = try_native_json(stderr_s) else {
                    return DispatchResult::Delegate;
                };
                let eff_stdout_len = stdout_json.as_deref().map_or(stdout_s.len(), str::len);
                let eff_stderr_len = stderr_json.as_deref().map_or(stderr_s.len(), str::len);
                if eff_stdout_len + eff_stderr_len > 16384 {
                    return DispatchResult::Delegate;
                }
                if stdout_s.len() > 300 || stderr_s.len() > 300 {
                    let cmd = tool_input
                        .get("command")
                        .or_else(|| tool_input.get("cmd"))
                        .and_then(|v| v.as_str())
                        .unwrap_or("");
                    let ws_opt = payload
                        .get("cwd")
                        .and_then(|v| v.as_str())
                        .filter(|s| !s.is_empty());
                    let rc = if is_failure_event
                        || payload
                            .get("error")
                            .map(|v| !v.is_null() && v.as_str() != Some(""))
                            .unwrap_or(false)
                    {
                        1
                    } else {
                        0
                    };
                    let mut updated_obj = obj.clone();
                    let mut changed = false;
                    if stdout_s.len() > 300 {
                        let mut comp = stdout_json.unwrap_or_else(|| {
                            compress::compress_output_with_ws(stdout_s, cmd, ws_opt)
                        });
                        let comp_len_before_delta = comp.len();
                        let mut delta_used = false;
                        if cfg.cmd_delta && is_delta_eligible_cmd(cmd) {
                            let (delta_out, applied) =
                                apply_native_cmd_delta(&sid, cmd, &comp, rc, host);
                            comp = delta_out;
                            delta_used = applied;
                        }
                        if comp.len() < (stdout_s.len() * 95) / 100
                            && stdout_s.len().saturating_sub(comp.len()) >= 40
                            && verifier::verify_compression(stdout_s, &comp, rc).ok
                        {
                            if !delta_used && comp_len_before_delta < stdout_s.len() {
                                record_savings(
                                    "output_compress",
                                    stdout_s.len(),
                                    comp_len_before_delta,
                                    host,
                                    &cmd.chars().take(60).collect::<String>(),
                                );
                            }
                            updated_obj.insert("stdout".into(), Value::String(comp));
                            changed = true;
                        }
                    }
                    if stderr_s.len() > 300 {
                        let comp_err = stderr_json.unwrap_or_else(|| {
                            compress::compress_output_with_ws(stderr_s, cmd, ws_opt)
                        });
                        if comp_err.len() < (stderr_s.len() * 95) / 100
                            && stderr_s.len().saturating_sub(comp_err.len()) >= 40
                            && verifier::verify_compression(stderr_s, &comp_err, rc).ok
                        {
                            record_savings(
                                "output_compress",
                                stderr_s.len(),
                                comp_err.len(),
                                host,
                                &cmd.chars().take(60).collect::<String>(),
                            );
                            updated_obj.insert("stderr".into(), Value::String(comp_err));
                            changed = true;
                        }
                    }
                    if changed {
                        native_updated_resp = Some(Value::Object(updated_obj));
                    }
                }
            }
        }
        if host == "claude" && tool_name == "WebFetch"
            && post_native::web_fetch_needs_python(tool_resp, cfg.enhanced_compression)
        {
            return DispatchResult::Delegate;
        }
        if tool_name.starts_with("mcp__") {
            let tn_low = tool_name.to_ascii_lowercase();
            if tn_low.contains("terser-index") || tn_low.contains("terser_index") {
                return DispatchResult::Delegate;
            }
            let approx_len = tool_resp
                .map(|v| {
                    v.as_str()
                        .map(str::len)
                        .unwrap_or_else(|| v.to_string().len())
                })
                .unwrap_or(0);
            if (cfg.archive_large_outputs && approx_len > cfg.archive_threshold_bytes)
                || (cfg.enhanced_compression && approx_len > 1500)
            {
                return DispatchResult::Delegate;
            }
            if approx_len > 0 && !is_failure_event {
                read_funnel::record_mcp_response_size(
                    &sid,
                    tool_name,
                    &Value::Object(tool_input.clone()),
                    approx_len,
                );
            }
        }
        if matches!(tool_name, "Glob" | "Grep") && cfg.archive_large_outputs {
            let approx_len = tool_resp.map(|v| v.to_string().len()).unwrap_or(0);
            if approx_len > 600 {
                return DispatchResult::Delegate;
            }
        }
    }

    let is_err = is_failure_event
        || payload
            .get("error")
            .map(|v| !v.is_null() && v.as_str() != Some(""))
            .unwrap_or(false);

    let nudge = loop_guard::record_tool_event(&sid, tool_name, tool_input, is_err, cfg);
    if native_updated_resp.is_some() || nudge.is_some() {
        let ev_name = if is_failure_event {
            "PostToolUseFailure"
        } else {
            "PostToolUse"
        };
        let mut hso = Map::new();
        hso.insert("hookEventName".into(), Value::String(ev_name.into()));
        if let Some(upd) = native_updated_resp {
            hso.insert("updatedToolOutput".into(), upd);
        }
        if let Some(msg) = nudge {
            hso.insert("additionalContext".into(), Value::String(msg));
        }
        return DispatchResult::Done(Some(json!({ "hookSpecificOutput": Value::Object(hso) })));
    }
    DispatchResult::Done(None)
}

fn handle_subagent_start(cfg: &Config, payload: &Map<String, Value>) -> DispatchResult {
    if cfg.shadow {
        return DispatchResult::Done(None);
    }
    let agent_type = payload.get("agent_type").or_else(|| payload.get("subagent_type")).and_then(Value::as_str).unwrap_or("");
    let Some(brief) = subagent_brief(agent_type, SUBAGENT_BRIEF_CC) else { return DispatchResult::Done(None); };
    DispatchResult::Done(Some(json!({
        "hookSpecificOutput": {
            "hookEventName": "SubagentStart",
            "additionalContext": brief,
        }
    })))
}

fn handle_subagent_stop(host: &str, payload: &Map<String, Value>, cfg: &Config) -> DispatchResult {
    let sid = session_id(payload, host);
    if sid.contains("--") {
        let fname = format!("{}.json", safe_sid_filename(&sid));
        let home = state_home();
        for dir in ["read-cache", "loop-state", "cmd-delta"] {
            let _ = fs::remove_file(home.join(dir).join(&fname));
        }
    }
    // Python persists the advisory handoff/usage record (transcript usage, estimator); the
    // cleanup above is idempotent, so the delegated run is safe. Records need an agent id.
    let has_agent = payload
        .get("agent_id")
        .and_then(Value::as_str)
        .is_some_and(|s| !s.trim().is_empty());
    if has_agent && !cfg.shadow {
        return DispatchResult::Delegate;
    }
    DispatchResult::Done(None)
}

fn sha256_str(text: &str) -> String {
    let mut h = Sha256::new();
    h.update(text.as_bytes());
    let d = h.finalize();
    let mut out = String::with_capacity(64);
    for b in d {
        out.push_str(&format!("{b:02x}"));
    }
    out
}

fn is_volatile_duration_unit(rest: &str) -> Option<usize> {
    let bytes = rest.as_bytes();
    let mut i = 0;
    while i < bytes.len() && bytes[i] == b' ' {
        i += 1;
    }
    let tail = &rest[i..];
    for unit in ["seconds", "secs", "sec", "ms", "us", "ns", "µs", "s"] {
        if tail.len() >= unit.len()
            && tail.as_bytes()[..unit.len()].eq_ignore_ascii_case(unit.as_bytes())
        {
            let after = i + unit.len();
            let boundary_ok =
                after >= rest.len() || !rest.as_bytes()[after].is_ascii_alphanumeric();
            if boundary_ok {
                return Some(after);
            }
        }
    }
    None
}

fn normalize_volatile_for_delta(text: &str) -> String {
    // Normalize ONLY volatile timestamps, durations, and PIDs — never test counts or line numbers!
    let bytes = text.as_bytes();
    let n = bytes.len();
    let mut out = String::with_capacity(n);
    let mut i = 0;

    while i < n {
        // pid=1234 / pid: 1234 / pid 1234
        if i + 4 < n
            && (i == 0 || !bytes[i - 1].is_ascii_alphanumeric())
            && bytes[i..i + 3].eq_ignore_ascii_case(b"pid")
            && matches!(bytes[i + 3], b'=' | b':' | b' ')
        {
            let mut j = i + 4;
            while j < n && matches!(bytes[j], b'=' | b':' | b' ') {
                j += 1;
            }
            let dstart = j;
            while j < n && bytes[j].is_ascii_digit() {
                j += 1;
            }
            if j > dstart && (j == n || !bytes[j].is_ascii_alphanumeric()) {
                out.push_str("<T>");
                i = j;
                continue;
            }
        }

        // ISO date-time YYYY-MM-DD[T ]HH:MM:SS(.fff)?Z?
        if i + 19 <= n
            && (i == 0 || !bytes[i - 1].is_ascii_alphanumeric())
            && bytes[i..i + 4].iter().all(|b| b.is_ascii_digit())
            && bytes[i + 4] == b'-'
            && bytes[i + 5..i + 7].iter().all(|b| b.is_ascii_digit())
            && bytes[i + 7] == b'-'
            && bytes[i + 8..i + 10].iter().all(|b| b.is_ascii_digit())
            && matches!(bytes[i + 10], b'T' | b' ')
            && bytes[i + 11..i + 13].iter().all(|b| b.is_ascii_digit())
            && bytes[i + 13] == b':'
            && bytes[i + 14..i + 16].iter().all(|b| b.is_ascii_digit())
            && bytes[i + 16] == b':'
            && bytes[i + 17..i + 19].iter().all(|b| b.is_ascii_digit())
        {
            let mut j = i + 19;
            if j < n && bytes[j] == b'.' {
                j += 1;
                while j < n && bytes[j].is_ascii_digit() {
                    j += 1;
                }
            }
            if j < n && matches!(bytes[j], b'Z' | b'z') {
                j += 1;
            }
            out.push_str("<T>");
            i = j;
            continue;
        }

        // Time HH:MM:SS(.fff)?
        if i + 8 <= n
            && (i == 0 || !bytes[i - 1].is_ascii_alphanumeric())
            && bytes[i..i + 2].iter().all(|b| b.is_ascii_digit())
            && bytes[i + 2] == b':'
            && bytes[i + 3..i + 5].iter().all(|b| b.is_ascii_digit())
            && bytes[i + 5] == b':'
            && bytes[i + 6..i + 8].iter().all(|b| b.is_ascii_digit())
        {
            let mut j = i + 8;
            if j < n && bytes[j] == b'.' {
                j += 1;
                while j < n && bytes[j].is_ascii_digit() {
                    j += 1;
                }
            }
            out.push_str("<T>");
            i = j;
            continue;
        }

        // Numeric duration: 12ms, 1.45s, 200 us, 3.2 seconds
        if bytes[i].is_ascii_digit() && (i == 0 || !bytes[i - 1].is_ascii_alphanumeric()) {
            let mut j = i;
            while j < n && bytes[j].is_ascii_digit() {
                j += 1;
            }
            if j < n && bytes[j] == b'.' && j + 1 < n && bytes[j + 1].is_ascii_digit() {
                j += 1;
                while j < n && bytes[j].is_ascii_digit() {
                    j += 1;
                }
            }
            if let Some(unit_len) = is_volatile_duration_unit(&text[j..]) {
                out.push_str("<T>");
                i = j + unit_len;
                continue;
            }
        }

        let ch = text[i..].chars().next().unwrap();
        out.push(ch);
        i += ch.len_utf8();
    }
    out
}

fn compact_line_diff(prev_text: &str, cur_text: &str) -> Option<String> {
    let prev_lines: Vec<&str> = prev_text.lines().collect();
    let cur_lines: Vec<&str> = cur_text.lines().collect();
    if cur_lines.len() < 10 || prev_lines.len() > 600 || cur_lines.len() > 600 {
        return None;
    }
    // Trim common prefix and suffix for O(changed^2) LCS
    let mut pref = 0usize;
    while pref < prev_lines.len() && pref < cur_lines.len() && prev_lines[pref] == cur_lines[pref] {
        pref += 1;
    }
    let mut suff = 0usize;
    while suff < (prev_lines.len() - pref)
        && suff < (cur_lines.len() - pref)
        && prev_lines[prev_lines.len() - 1 - suff] == cur_lines[cur_lines.len() - 1 - suff]
    {
        suff += 1;
    }
    let a = &prev_lines[pref..prev_lines.len() - suff];
    let b = &cur_lines[pref..cur_lines.len() - suff];
    if a.is_empty() && b.is_empty() {
        return None;
    }
    if a.len() + b.len() > 160 {
        return None;
    }

    // Standard LCS table on changed middle region
    let m = a.len();
    let n = b.len();
    let mut dp = vec![vec![0u16; n + 1]; m + 1];
    for i in (0..m).rev() {
        for j in (0..n).rev() {
            dp[i][j] = if a[i] == b[j] {
                dp[i + 1][j + 1] + 1
            } else {
                dp[i + 1][j].max(dp[i][j + 1])
            };
        }
    }

    let mut diff_lines: Vec<String> = Vec::new();
    diff_lines.push("--- prev_run".to_string());
    diff_lines.push("+++ this_run".to_string());
    if pref > 0 {
        diff_lines.push(format!(
            "@@ -{},{} +{},{} @@",
            pref,
            a.len() + 1,
            pref,
            b.len() + 1
        ));
        diff_lines.push(format!(" {}", prev_lines[pref - 1]));
    } else {
        diff_lines.push(format!("@@ -1,{} +1,{} @@", a.len(), b.len()));
    }
    let mut i = 0;
    let mut j = 0;
    while i < m && j < n {
        if a[i] == b[j] {
            diff_lines.push(format!(" {}", a[i]));
            i += 1;
            j += 1;
        } else if dp[i + 1][j] >= dp[i][j + 1] {
            diff_lines.push(format!("-{}", a[i]));
            i += 1;
        } else {
            diff_lines.push(format!("+{}", b[j]));
            j += 1;
        }
    }
    while i < m {
        diff_lines.push(format!("-{}", a[i]));
        i += 1;
    }
    while j < n {
        diff_lines.push(format!("+{}", b[j]));
        j += 1;
    }
    if suff > 0 {
        diff_lines.push(format!(" {}", cur_lines[cur_lines.len() - suff]));
    }

    if diff_lines.len() > 45 || (diff_lines.len() as f64 / cur_lines.len() as f64) > 0.45 {
        return None;
    }
    Some(diff_lines.join("\n"))
}

fn apply_native_cmd_delta(
    sid: &str,
    cmd_str: &str,
    output: &str,
    rc: i32,
    host: &str,
) -> (String, bool) {
    if sid.is_empty() || output.len() < 300 {
        return (output.to_string(), false);
    }
    let norm_cmd: String = cmd_str.split_whitespace().collect::<Vec<_>>().join(" ");
    let key = sha256_str(&norm_cmd)[..20].to_string();
    let cur_sha = sha256_str(output);
    let cur_norm_sha = sha256_str(&normalize_volatile_for_delta(output));
    let now = now_secs();

    let path = state_home()
        .join("cmd-delta")
        .join(format!("{}.json", safe_sid_filename(sid)));
    let mut store: Map<String, Value> = fs::read_to_string(&path)
        .ok()
        .and_then(|s| serde_json::from_str::<Value>(&s).ok())
        .and_then(|v| v.as_object().cloned())
        .unwrap_or_default();

    let mut result = output.to_string();
    let mut applied = false;
    if let Some(prev) = store.get(&key).and_then(|v| v.as_object()) {
        let prev_ts = prev.get("ts").and_then(|v| v.as_f64()).unwrap_or(0.0);
        let prev_rc = prev.get("rc").and_then(|v| v.as_i64()).unwrap_or(-999) as i32;
        let prev_sha = prev.get("sha").and_then(|v| v.as_str()).unwrap_or("");
        let prev_norm = prev
            .get("norm_sha")
            .and_then(|v| v.as_str())
            .unwrap_or(prev_sha);
        if (now - prev_ts) <= 1800.0 {
            let elapsed = ((now - prev_ts) as i64).max(1);
            let tail = output
                .lines()
                .rev()
                .map(str::trim)
                .find(|l| !l.is_empty())
                .unwrap_or("");
            let short_cmd: String = cmd_str.chars().take(50).collect();

            if prev_rc == rc && (prev_sha == cur_sha || prev_norm == cur_norm_sha) {
                let line_count = output.lines().count();
                let tail_part = if tail.is_empty() {
                    String::new()
                } else {
                    let short_tail: String = tail.chars().take(160).collect();
                    format!(" Last line: `{short_tail}`")
                };
                result = format!(
                    "[Terser Delta] Identical output to previous `{short_cmd}` run ({elapsed}s ago, exit={rc}, {line_count} lines).{tail_part}"
                );
                record_savings("cmd_delta", output.len(), result.len(), host, &short_cmd);
                applied = true;
            } else if let Some(prev_text) = prev.get("text").and_then(|v| v.as_str()) {
                if let Some(diff_body) = compact_line_diff(prev_text, output) {
                    let mut candidate = format!(
                        "[Terser Delta vs prior run ({elapsed}s ago, exit {prev_rc}->{rc})]\n```diff\n{diff_body}\n```"
                    );
                    if !tail.is_empty() && !diff_body.contains(tail) {
                        let short_tail: String = tail.chars().take(160).collect();
                        candidate.push_str(&format!("\nSummary: {short_tail}"));
                    }
                    if candidate.len() < (output.len() * 75) / 100 {
                        record_savings(
                            "cmd_delta",
                            output.len(),
                            candidate.len(),
                            host,
                            &short_cmd,
                        );
                        result = candidate;
                        applied = true;
                    }
                }
            }
        }
    }

    let snap: String = output.chars().take(32768).collect();
    store.insert(
        key,
        json!({
            "sha": cur_sha,
            "norm_sha": cur_norm_sha,
            "rc": rc,
            "ts": now,
            "text": snap,
        }),
    );
    const MAX_CMD_DELTA_ENTRIES: usize = 40;
    if store.len() > MAX_CMD_DELTA_ENTRIES {
        let mut entries: Vec<(String, f64)> = store
            .iter()
            .map(|(k, v)| {
                (
                    k.clone(),
                    v.get("ts").and_then(|t| t.as_f64()).unwrap_or(0.0),
                )
            })
            .collect();
        entries.sort_by(|a, b| b.1.partial_cmp(&a.1).unwrap_or(std::cmp::Ordering::Equal));
        let keep: std::collections::HashSet<String> = entries
            .into_iter()
            .take(MAX_CMD_DELTA_ENTRIES)
            .map(|(k, _)| k)
            .collect();
        store.retain(|k, _| keep.contains(k));
    }
    atomic_write_json(&path, &Value::Object(store));
    (result, applied)
}

/// Shell tools whose commands get FormRepair and whose stdout/stderr get lossless compression.
fn is_shell_tool(tool_name: &str) -> bool {
    matches!(
        tool_name,
        "Bash" | "bash" | "shell" | "exec_command" | "PowerShell" | "powershell"
    )
}

fn is_delta_eligible_cmd(cmd: &str) -> bool {
    let low = cmd.trim().to_ascii_lowercase();
    let toks: Vec<&str> = low.split_whitespace().collect();
    if toks.is_empty() {
        return false;
    }
    let (head, rest) = if toks.len() >= 3
        && matches!(
            (toks[0], toks[1]),
            ("python" | "python3", "-m") | ("uv", "run")
        ) {
        (toks[2], &toks[3..])
    } else if toks[0] == "npx" && toks.len() >= 2 {
        (toks[1], &toks[2..])
    } else {
        (toks[0], &toks[1..])
    };
    let sub = rest.first().copied().unwrap_or("");
    let sub2 = rest.get(1).copied().unwrap_or("");
    matches!(
        head,
        "pytest"
            | "unittest"
            | "jest"
            | "vitest"
            | "mocha"
            | "tsc"
            | "mypy"
            | "pyright"
            | "ruff"
            | "eslint"
            | "biome"
            | "oxlint"
            | "flake8"
    ) || (matches!(head, "npm" | "pnpm" | "yarn")
        && (matches!(sub, "test" | "lint" | "build" | "check")
            || (sub == "run" && matches!(sub2, "test" | "lint" | "build" | "check" | "typecheck"))))
        || (head == "cargo" && matches!(sub, "test" | "check" | "build" | "clippy"))
        || (head == "go" && sub == "test")
        || (head == "git" && matches!(sub, "status" | "diff" | "log"))
        || (head == "dotnet" && matches!(sub, "test" | "build"))
        || (matches!(head, "gradle" | "gradlew" | "mvn" | "mvnw")
            && matches!(sub, "test" | "build" | "check"))
        || (head == "gh" && ((sub == "pr" && sub2 == "checks") || (sub == "run" && sub2 == "view")))
        || (matches!(head, "terraform" | "tofu") && sub == "plan")
        || (head == "kubectl" && sub == "get")
        || (head == "docker" && sub == "ps")
}

#[cfg(test)]
fn redact_basic_secrets(text: &str) -> String {
    let mut out = String::with_capacity(text.len());
    for line in text.split_inclusive('\n') {
        let lower = line.to_ascii_lowercase();
        let has_secret = line.contains("sk-")
            || line.contains("ghp_")
            || line.contains("gho_")
            || line.contains("ghs_")
            || line.contains("github_pat_")
            || line.contains("AKIA")
            || line.contains("AIza")
            || line.contains("xoxb-")
            || line.contains("xoxp-")
            || lower.contains("-----begin ") && lower.contains("private key-----");
        if has_secret {
            out.push_str("[REDACTED LINE]\n");
        } else {
            out.push_str(line);
        }
    }
    out
}

/// Retrieval pointer for an archived output.
///
/// Native exec only runs when a Terser hook rewrote an agent command, so this
/// points at the always-available MCP `order` tool instead of the `terse` CLI,
/// which is usually not on the agent's `PATH`.
fn archived_hint(aid: &str) -> String {
    format!(
        "\n[Terser] Full output archived (`order(action=\"search_sandbox\", args={{\"archive_id\": \"{aid}\", \"query\": \"<terms>\"}})` or `order(action=\"expand_sandbox\", args={{\"archive_id\": \"{aid}\", \"start_line\": 1, \"end_line\": 100}})`)."
    )
}

fn archive_raw_sidecar(raw: &str) -> Option<(String, String)> {
    let dir = state_home().join("raw-archives");
    archive_raw_sidecar_in(raw, &dir, load_config().sensitive_persistence_guard)
}

/// Write-time guard: with strict no-persistence enabled, sensitive text never reaches disk
/// even if a caller forgets the earlier pass-through check.
fn archive_raw_sidecar_in(
    raw: &str,
    dir: &std::path::Path,
    strict: bool,
) -> Option<(String, String)> {
    if redaction::blocks_sensitive_persistence(raw, strict) {
        return None;
    }
    let safe = redaction::redact(raw);
    let id = sha256_str(&safe)[..12].to_string();
    let dir = dir.to_path_buf();
    fs::create_dir_all(&dir).ok()?;
    // Prune archives older than 7 days or beyond 50 files
    if let Ok(rd) = fs::read_dir(&dir) {
        let cutoff = now_secs() - 7.0 * 86400.0;
        let mut kept: Vec<(f64, std::path::PathBuf)> = Vec::new();
        for entry in rd.flatten() {
            let p = entry.path();
            if p.extension().and_then(|ext| ext.to_str()) != Some("txt") || !p.is_file() {
                continue;
            }
            let mtime = entry
                .metadata()
                .ok()
                .and_then(|m| m.modified().ok())
                .and_then(|t| t.duration_since(std::time::UNIX_EPOCH).ok())
                .map(|d| d.as_secs_f64())
                .unwrap_or(0.0);
            if mtime < cutoff {
                let _ = fs::remove_file(&p);
            } else {
                kept.push((mtime, p));
            }
        }
        if kept.len() > 50 {
            kept.sort_by(|a, b| a.0.partial_cmp(&b.0).unwrap_or(std::cmp::Ordering::Equal));
            let excess = kept.len() - 50;
            for (_, p) in kept.into_iter().take(excess) {
                let _ = fs::remove_file(p);
            }
        }
    }
    let path = dir.join(format!("{id}.txt"));
    if !path.is_file() {
        let temp = dir.join(format!(".{id}.{}.tmp", std::process::id()));
        let stored = fs::write(&temp, safe.as_bytes()).and_then(|()| fs::rename(&temp, &path));
        if stored.is_err() {
            let _ = fs::remove_file(temp);
            if !path.is_file() {
                return None;
            }
        }
    }
    Some((id, path.to_string_lossy().into_owned()))
}

fn run_exec_mode(raw_args: &[String]) -> i32 {
    // Syntax: terser-fast exec [--host <h>] [--sid <sid>] -- <prog> [args...]
    let mut host = "antigravity".to_string();
    let mut sid = String::new();
    let mut explicit_sid = false;
    let mut idx = 0;
    while idx < raw_args.len() {
        if raw_args[idx] == "--" {
            idx += 1;
            break;
        }
        if raw_args[idx] == "--host" && idx + 1 < raw_args.len() {
            host = raw_args[idx + 1].clone();
            idx += 2;
            continue;
        }
        if raw_args[idx] == "--sid" && idx + 1 < raw_args.len() {
            sid = raw_args[idx + 1].clone();
            explicit_sid = true;
            idx += 2;
            continue;
        }
        break;
    }
    if idx >= raw_args.len() {
        if host == "codex" {
            let _ = writeln!(
                io::stderr(),
                "Usage: terse exec [--sid <session-id>] -- <program> [args...]"
            );
        }
        return 2;
    }
    let prog = &raw_args[idx];
    let prog_args = &raw_args[idx + 1..];
    config::set_savings_session(sid.clone());
    if host == "codex" {
        let argv = raw_args[idx..]
            .iter()
            .map(std::ffi::OsString::from)
            .collect::<Vec<_>>();
        return codex_exec::run(&argv, explicit_sid.then_some(&sid));
    }
    let cmd_str = raw_args[idx..].join(" ");
    let use_delta = !sid.is_empty() && load_config().cmd_delta;

    let mut cmd = Command::new(prog);
    cmd.args(prog_args);
    #[cfg(windows)]
    {
        use std::os::windows::process::CommandExt;
        const CREATE_NO_WINDOW: u32 = 0x08000000;
        cmd.creation_flags(CREATE_NO_WINDOW);
    }
    let output = match cmd.output() {
        Ok(o) => o,
        Err(e) => {
            let _ = writeln!(io::stderr(), "[Terser] Failed to execute {prog}: {e}");
            return 127;
        }
    };

    // The native detector does not yet have complete parity with Python's
    // sensitive-data classifier. When the guard is enabled, fail safely by
    // passing through both streams without archiving, compressing or caching.
    if load_config().sensitive_persistence_guard {
        let _ = io::stdout().write_all(&output.stdout);
        let _ = io::stderr().write_all(&output.stderr);
        return output.status.code().unwrap_or(1);
    }

    let code = output.status.code().unwrap_or(1);
    let stdout_str = String::from_utf8_lossy(&output.stdout);
    let stderr_str = String::from_utf8_lossy(&output.stderr);
    let cwd_str = env::current_dir()
        .ok()
        .map(|p| p.to_string_lossy().into_owned());
    let ws_opt = cwd_str.as_deref();

    // On non-zero exit: preserve 100% of errors, warnings, tracebacks, diffs, and exit code,
    // while still stripping strictly lossless ANSI/spinner/build-progress/note/framework-frame noise.
    if code != 0 {
        if stdout_str.len() > 300 {
            let cleaned = compress::strip_ansi_and_progress(&stdout_str);
            let cleaned = compress::elide_lockfile_diffs(&cleaned);
            let cleaned = compress::compact_diff_headers(&cleaned);
            let cleaned = compress::fold_framework_stack_frames(&cleaned, 3);
            let cleaned = compress::dedup_compiler_notes(&cleaned);
            let cleaned = compress::apply_stream_filters(&cleaned, &cmd_str);
            let cleaned = compress::elide_workspace_paths(&cleaned, ws_opt);
            let mut served = if cleaned.len() < (stdout_str.len() * 90) / 100 {
                cleaned
            } else {
                stdout_str.to_string()
            };
            let mut cap = compress::window_limit(&cmd_str, 16384);
            if !compress::is_scoped_read(&cmd_str) {
                if let Some(hc) = compress::host_inline_max_bytes(&host) {
                    cap = cap.min(hc);
                }
            }
            if served.len() > cap {
                if let Some((aid, _rp)) = archive_raw_sidecar(&stdout_str) {
                    served = compress::error_pinned_window(&served, cap);
                    served.push_str(&archived_hint(&aid));
                } else {
                    served = compress::truncate_head_tail_utf8(
                        &served,
                        cap,
                        "\n... [stdout truncated] ...\n",
                    );
                }
            }
            let mut delta_used = false;
            if use_delta {
                let (delta_out, applied) =
                    apply_native_cmd_delta(&sid, &cmd_str, &served, code, &host);
                served = delta_out;
                delta_used = applied;
            }
            if !delta_used && served.len() < output.stdout.len() {
                record_savings(
                    "bash_compress",
                    output.stdout.len(),
                    served.len(),
                    &host,
                    prog,
                );
            }
            let _ = io::stdout().write_all(served.as_bytes());
            if !served.ends_with('\n') {
                let _ = io::stdout().write_all(b"\n");
            }
        } else {
            let _ = io::stdout().write_all(&output.stdout);
        }
        if stderr_str.len() > 300 {
            let cleaned_err = compress::strip_ansi_and_progress(&stderr_str);
            let cleaned_err = compress::fold_framework_stack_frames(&cleaned_err, 3);
            let cleaned_err = compress::dedup_compiler_notes(&cleaned_err);
            let cleaned_err = compress::apply_stream_filters(&cleaned_err, &cmd_str);
            let cleaned_err = compress::elide_workspace_paths(&cleaned_err, ws_opt);
            let mut served_err = if cleaned_err.len() < (stderr_str.len() * 90) / 100 {
                cleaned_err
            } else {
                stderr_str.to_string()
            };
            let err_cap = compress::host_inline_max_bytes(&host).map_or(8192, |hc| hc.min(8192));
            if served_err.len() > err_cap {
                if let Some((aid, _rp)) = archive_raw_sidecar(&stderr_str) {
                    served_err = compress::error_pinned_window(&served_err, err_cap);
                    served_err.push_str(&archived_hint(&aid));
                } else {
                    served_err = compress::truncate_head_tail_utf8(
                        &served_err,
                        err_cap,
                        "\n... [stderr truncated] ...\n",
                    );
                }
            }
            if served_err.len() < output.stderr.len() {
                record_savings(
                    "bash_compress",
                    output.stderr.len(),
                    served_err.len(),
                    &host,
                    prog,
                );
            }
            let _ = io::stderr().write_all(served_err.as_bytes());
            if !served_err.ends_with('\n') {
                let _ = io::stderr().write_all(b"\n");
            }
        } else if !stderr_str.is_empty() {
            let _ = io::stderr().write_all(&output.stderr);
        }
        return code;
    }

    if stdout_str.len() > 300 {
        let mut compressed = compress::compress_output_with_ws(&stdout_str, &cmd_str, ws_opt);
        if compressed.len() >= (stdout_str.len() * 85) / 100 {
            compressed = stdout_str.to_string();
        }
        let mut cap = compress::window_limit(&cmd_str, 12000);
        if !compress::is_scoped_read(&cmd_str) {
            if let Some(hc) = compress::host_inline_max_bytes(&host) {
                cap = cap.min(hc);
            }
        }
        if compressed.len() > cap {
            if let Some((aid, _rp)) = archive_raw_sidecar(&stdout_str) {
                compressed = compress::error_pinned_window(&compressed, cap);
                compressed.push_str(&archived_hint(&aid));
            } else {
                compressed = compress::truncate_head_tail_utf8(
                    &compressed,
                    cap,
                    "\n... [stdout truncated] ...\n",
                );
            }
        }
        let mut delta_used = false;
        if use_delta {
            let (delta_out, applied) =
                apply_native_cmd_delta(&sid, &cmd_str, &compressed, 0, &host);
            compressed = delta_out;
            delta_used = applied;
        }
        if !delta_used && compressed.len() < output.stdout.len() {
            record_savings(
                "bash_compress",
                output.stdout.len(),
                compressed.len(),
                &host,
                prog,
            );
        }
        let _ = io::stdout().write_all(compressed.as_bytes());
        if !compressed.ends_with('\n') {
            let _ = io::stdout().write_all(b"\n");
        }
    } else {
        let _ = io::stdout().write_all(&output.stdout);
    }

    if stderr_str.len() > 300 {
        let cleaned_err = compress::compress_output_with_ws(&stderr_str, &cmd_str, ws_opt);
        let mut served_err = if cleaned_err.len() < (stderr_str.len() * 85) / 100 {
            cleaned_err
        } else {
            stderr_str.to_string()
        };
        let err_cap = compress::host_inline_max_bytes(&host).map_or(6000, |hc| hc.min(6000));
        if served_err.len() > err_cap {
            if let Some((aid, _rp)) = archive_raw_sidecar(&stderr_str) {
                served_err = compress::error_pinned_window(&served_err, err_cap);
                served_err.push_str(&archived_hint(&aid));
            } else {
                served_err = compress::truncate_head_tail_utf8(
                    &served_err,
                    err_cap,
                    "\n... [stderr truncated] ...\n",
                );
            }
        }
        if served_err.len() < output.stderr.len() {
            record_savings(
                "bash_compress",
                output.stderr.len(),
                served_err.len(),
                &host,
                prog,
            );
        }
        let _ = io::stderr().write_all(served_err.as_bytes());
        if !served_err.ends_with('\n') {
            let _ = io::stderr().write_all(b"\n");
        }
    } else if !stderr_str.is_empty() {
        let _ = io::stderr().write_all(&output.stderr);
    }
    0
}

fn run_compress_mode(raw_args: &[String]) -> i32 {
    let mut cmd_label = String::new();
    let mut i = 0;
    while i < raw_args.len() {
        if raw_args[i] == "--cmd" && i + 1 < raw_args.len() {
            cmd_label = raw_args[i + 1].clone();
            i += 2;
        } else {
            i += 1;
        }
    }
    let mut buf = Vec::new();
    let _ = io::stdin()
        .take((STDIN_MAX_BYTES + 1) as u64)
        .read_to_end(&mut buf);
    let text = String::from_utf8_lossy(&buf);
    let out = compress::compress_output(&text, &cmd_label);
    let _ = io::stdout().write_all(out.as_bytes());
    0
}

pub fn run_entry() {
    let os_args = env::args_os().skip(1).collect::<Vec<_>>();
    match os_args.as_slice() {
        [mode, exec, args @ ..] if mode == "--codex-cli" && exec == "exec" => {
            std::process::exit(codex_exec::run_cli(args));
        }
        [exec, flag, host, args @ ..] if exec == "exec" && flag == "--host" && host == "codex" => {
            std::process::exit(codex_exec::run_cli(args));
        }
        _ => {}
    }
    let all_args: Vec<String> = env::args().skip(1).collect();
    if let Some(first) = all_args.first().map(String::as_str) {
        if first == "--codex-exec-protocol" {
            println!("1");
            return;
        }
        if first == "--codex-hook-protocol" {
            println!("1");
            return;
        }
        if first == "exec" {
            std::process::exit(run_exec_mode(&all_args[1..]));
        }
        if first == "compress" {
            std::process::exit(run_compress_mode(&all_args[1..]));
        }
        if first == "kernel" {
            std::process::exit(kernels::run_cli(&all_args[1..]));
        }
        if first == "scan-index" {
            std::process::exit(indexer::run_scan_index(&all_args[1..]));
        }
    }

    let args = parse_args();
    if args.version {
        println!("terser-fast {VERSION}");
        return;
    }

    let mut raw_stdin = Vec::new();
    let _ = io::stdin()
        .take((STDIN_MAX_BYTES + 1) as u64)
        .read_to_end(&mut raw_stdin);
    if raw_stdin.len() > STDIN_MAX_BYTES {
        return;
    }

    let cfg = load_config();
    if !cfg.enabled {
        return;
    }
    if std::str::from_utf8(&raw_stdin).is_ok_and(compress::has_reserved_number_key) {
        std::process::exit(delegate_to_python(&args, &raw_stdin, &cfg));
    }

    // Fast-path handles PreToolUse, PostToolUse, PostToolUseFailure, SubagentStart, SubagentStop, and Antigravity PreInvocation
    if !matches!(
        args.event.as_str(),
        "PreToolUse"
            | "PostToolUse"
            | "PostToolUseFailure"
            | "SubagentStart"
            | "SubagentStop"
            | "PreInvocation"
    ) {
        if let Some(payload) = parse_payload(&raw_stdin) {
            let host = detect_host(&payload, args.host.as_deref());
            if slow_event_is_noop(&args.event, &host, &payload, &cfg) {
                return;
            }
        }
        std::process::exit(delegate_to_python(&args, &raw_stdin, &cfg));
    }

    let payload: Map<String, Value> = if raw_stdin.is_empty() {
        Map::new()
    } else {
        match serde_json::from_slice::<Value>(&raw_stdin) {
            Ok(Value::Object(m)) => m,
            _ => return, // fail-open on malformed JSON
        }
    };

    let host = detect_host(&payload, args.host.as_deref());
    config::set_savings_session(session_id(&payload, &host));
    // Codex observes the original result. Fast paths only return hook metadata.
    if host == "codex" {
        if args.event == "PostToolUse" {
            if let DispatchResult::Done(output) = codex_post_fast_path(&payload, &cfg) {
                if let Some(value) = output {
                    println!("{value}");
                }
                return;
            }
        }
        if args.event == "PreToolUse" {
            let tool = payload
                .get("tool_name")
                .and_then(Value::as_str)
                .unwrap_or("");
            let needs_python = match tool {
                // Python checks .contextignore for Codex reads before its normal
                // read-funnel bypass. Never suppress that permission decision.
                "Read" => !cfg.shadow && gates::contextignore_present(&gates::workspace(&payload)),
                "Bash" => cfg.codex_form_repair
                    && !gates::form_repair_is_noop("codex", &gates::workspace(&payload), &cfg),
                tool if tool.starts_with("mcp__") => {
                    let explicit_reuse = payload
                        .get("tool_input")
                        .and_then(|input| input.pointer("/args/reuse_visible_result"))
                        .and_then(Value::as_bool)
                        == Some(true);
                    cfg.mcp_refetch_guard && (cfg.codex_mcp_refetch_guard || explicit_reuse)
                }
                _ => false,
            };
            if cfg.shadow || !needs_python {
                return;
            }
        }
        if args.event == "SubagentStart" {
            if let DispatchResult::Done(Some(value)) = handle_subagent_start(&cfg, &payload) {
                println!("{value}");
            }
            return;
        }
        let args = Args {
            host: Some(host),
            ..args
        };
        std::process::exit(delegate_to_python(&args, &raw_stdin, &cfg));
    }
    let outcome = match args.event.as_str() {
        "PreToolUse" => handle_pre_tool_use(&host, &payload, &cfg),
        "PostToolUse" => handle_post_tool_use(&host, &payload, &cfg, false),
        "PostToolUseFailure" => handle_post_tool_use(&host, &payload, &cfg, true),
        "SubagentStart" => handle_subagent_start(&cfg, &payload),
        "SubagentStop" => handle_subagent_stop(&host, &payload, &cfg),
        "PreInvocation" if host == "antigravity" => {
            if cfg.memory && !cfg.shadow && gates::memory_store_present() {
                std::process::exit(delegate_to_python(&args, &raw_stdin, &cfg));
            }
            let sid = session_id(&payload, &host);
            let ws = gates::workspace(&payload);
            let plugin_root = resolve_hook_script(args.script.as_deref())
                .map(std::path::PathBuf::from)
                .and_then(|p| if p.is_absolute() { Some(p) } else { env::current_dir().ok().map(|cwd| cwd.join(p)) })
                .and_then(|p| p.parent().and_then(|b| b.parent()).map(std::path::Path::to_path_buf))
                .or_else(|| env::current_exe()
                .ok()
                .and_then(|p| p.parent().and_then(|b| b.parent()).map(std::path::Path::to_path_buf)))
                .unwrap_or_else(|| std::path::PathBuf::from("."));
            match pre_invocation::handle_antigravity(&sid, &ws, &payload, &cfg, &plugin_root) {
                pre_invocation::PreInvOutcome::Done(v) => DispatchResult::Done(v),
                pre_invocation::PreInvOutcome::Delegate => DispatchResult::Delegate,
            }
        }
        _ => DispatchResult::Delegate,
    };

    match outcome {
        DispatchResult::Done(Some(val)) => {
            if let Ok(s) = serde_json::to_string(&val) {
                println!("{s}");
            }
        }
        DispatchResult::Done(None) => {}
        DispatchResult::Delegate => {
            std::process::exit(delegate_to_python(&args, &raw_stdin, &cfg));
        }
    }
}

fn codex_post_fast_path(payload: &Map<String, Value>, cfg: &Config) -> DispatchResult {
    // Even apparently no-op tools are forwarded to the Python economizer in
    // hybrid/economizer mode, so preserve its state and possible nudges.
    if cfg.loop_guard
        && !cfg.shadow
        && !post_native::native_loop_mode(&cfg.loop_guard_mode)
        && !post_native::economizer_inert("codex", payload, &session_id(payload, "codex"))
    {
        return DispatchResult::Delegate;
    }
    let tool = payload
        .get("tool_name")
        .and_then(Value::as_str)
        .unwrap_or("");
    let empty = |value: Option<&Value>| {
        matches!(value, None | Some(Value::Null | Value::Bool(false)))
            || value.and_then(Value::as_str) == Some("")
            || value.and_then(Value::as_i64) == Some(0)
    };
    if !empty(payload.get("error")) {
        return DispatchResult::Delegate;
    }
    let response = payload.get("tool_response").and_then(Value::as_object);
    if response.is_some_and(|response| {
        !empty(response.get("error"))
            || !empty(response.get("isError"))
            || response.get("success").and_then(Value::as_bool) == Some(false)
            || ["exit_code", "returncode"].iter().any(|key| {
                !empty(response.get(*key))
                    && response.get(*key).and_then(Value::as_str) != Some("0")
            })
    }) {
        return DispatchResult::Delegate;
    }
    if matches!(
        tool,
        "update_plan" | "request_user_input" | "list_mcp_resources" | "list_mcp_resource_templates"
    ) {
        return DispatchResult::Done(None);
    }
    // Use the shared loop state for eligible successful results. Failures, refetch
    // verification, and input shapes without identical signatures go to the adapter.
    if response.is_none() || !payload.get("session_id").is_some_and(Value::is_string) {
        return DispatchResult::Delegate;
    }
    let Some(input) = payload.get("tool_input").and_then(Value::as_object) else {
        return DispatchResult::Delegate;
    };
    if post_native::codex_read_loop_safe(tool, input, &cfg.loop_guard_mode, cfg.loop_guard) {
        return codex_loop_result(payload, tool, input, cfg);
    }
    if (tool.starts_with("mcp__") || matches!(tool, "Grep" | "Glob"))
        && tool.bytes().all(|b| (b' '..=b'~').contains(&b)) {
        let explicit_reuse = input
            .get("args")
            .and_then(|args| args.get("reuse_visible_result"))
            == Some(&Value::Bool(true));
        if tool.starts_with("mcp__") && !cfg.shadow && cfg.mcp_refetch_guard && (cfg.codex_mcp_refetch_guard || explicit_reuse) {
            return DispatchResult::Delegate;
        }
        if input
            .iter()
            .all(|(key, value)| plain_json_string(key) && plain_json_value(value))
        {
            return codex_loop_result(payload, tool, input, cfg);
        }
    }
    if !matches!(
        tool,
        "Bash" | "PowerShell" | "shell" | "exec_command" | "run_command"
    ) {
        return DispatchResult::Delegate;
    }
    let Some(command) = input.get("command").and_then(Value::as_str) else {
        return DispatchResult::Delegate;
    };
    let lower = command.to_ascii_lowercase();
    if input.contains_key("CommandLine")
        || command.trim().is_empty()
        || !command
            .bytes()
            .all(|byte| byte.is_ascii_alphanumeric() || b" _-./:\\".contains(&byte))
        || ["sed", "perl", "patch", "tee", "apply"]
            .iter()
            .any(|word| lower.contains(word))
    {
        return DispatchResult::Delegate;
    }
    codex_loop_result(payload, tool, input, cfg)
}

fn plain_json_string(value: &str) -> bool {
    value.bytes().all(|b| (b' '..=b'~').contains(&b))
}

fn plain_json_value(value: &Value) -> bool {
    match value {
        Value::String(string) => plain_json_string(string),
        Value::Number(number) => {
            number.as_i64().is_some_and(|n| n != 0)
                || number.as_u64().is_some_and(|n| n != 0)
                || number == &serde_json::Number::from(0)
        }
        Value::Array(items) => items.iter().all(plain_json_value),
        Value::Object(items) => items
            .iter()
            .all(|(key, value)| plain_json_string(key) && plain_json_value(value)),
        _ => true,
    }
}

fn codex_loop_result(
    payload: &Map<String, Value>,
    tool: &str,
    input: &Map<String, Value>,
    cfg: &Config,
) -> DispatchResult {
    let sid = session_id(payload, "codex");
    let signature = loop_guard::tool_signature(tool, input).map(|pair| pair.0);
    nudge_followthrough::observe(&sid, signature.as_deref());
    let output = loop_guard::record_tool_event(&sid, tool, input, false, cfg).map(|nudge| {
        nudge_followthrough::log_nudge(&sid, &nudge, signature.as_deref());
        json!({
            "hookSpecificOutput": {"hookEventName": "PostToolUse", "additionalContext": nudge}
        })
    });
    DispatchResult::Done(output)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn raw_sidecar_refuses_sensitive_text_in_strict_mode() {
        let d = std::env::temp_dir().join(format!("terser-sidecar-{}", std::process::id()));
        let _ = fs::remove_dir_all(&d);
        let tb = "Traceback (most recent call last):
  File \"x.py\", line 1, in f
ValueError: sidecarmark";
        assert!(archive_raw_sidecar_in(tb, &d, true).is_none());
        assert!(!d.exists() || fs::read_dir(&d).unwrap().next().is_none());
        let (id, path) = archive_raw_sidecar_in(tb, &d, false).expect("non-strict stores");
        assert_eq!(id.len(), 12);
        assert!(std::path::Path::new(&path).is_file());
        let _ = fs::remove_dir_all(&d);
    }

    #[test]
    fn hybrid_post_events_delegate_before_state_changes() {
        let payload = json!({"session_id": "parity", "tool_name": "update_plan", "tool_input": {}, "tool_response": {"success": true}})
            .as_object().unwrap().clone();
        let hybrid = Config::default();
        assert!(matches!(codex_post_fast_path(&payload, &hybrid), DispatchResult::Delegate));
        assert!(matches!(handle_post_tool_use("claude", &payload, &hybrid, false), DispatchResult::Delegate));
        // Antigravity names its session `conversationId`; `session_id` alone is no session.
        assert!(matches!(handle_post_tool_use("antigravity", &payload, &hybrid, false), DispatchResult::Done(None)));
        let agy = json!({"conversationId": "parity", "toolCall": {"name": "update_plan", "args": {}}, "response": {"success": true}})
            .as_object().unwrap().clone();
        assert!(matches!(handle_post_tool_use("antigravity", &agy, &hybrid, false), DispatchResult::Delegate));
        let terser = Config { loop_guard_mode: "terser".into(), ..Config::default() };
        assert!(matches!(codex_post_fast_path(&payload, &terser), DispatchResult::Done(None)));
    }

    #[test]
    fn claude_agent_noop_only_when_python_cannot_route() {
        let input = |v: Value| v.as_object().unwrap().clone();
        assert!(claude_agent_routing_is_noop(&input(json!({"prompt": "find foo", "model": "sonnet"}))));
        assert!(claude_agent_routing_is_noop(&input(json!({"prompt": "  "}))));
        assert!(claude_agent_routing_is_noop(&input(json!({"prompt": "find foo [Terser Verify]"}))));
        assert!(!claude_agent_routing_is_noop(&input(json!({"prompt": "find foo", "model": " inherit "}))));
        assert!(!claude_agent_routing_is_noop(&input(json!({"prompt": 42, "model": ""}))));
        assert!(claude_agent_routing_is_noop(&input(json!({"prompt": "find foo", "subagent_type": "Plan"}))));
        assert!(!claude_agent_routing_is_noop(&input(json!({"prompt": "find foo", "subagent_type": " RESEARCH "}))));
        assert!(claude_agent_routing_is_noop(&input(json!({"prompt": "x".repeat(1201)}))));
        assert!(!claude_agent_routing_is_noop(&input(json!({"prompt": "é".repeat(1200)}))));
        assert!(claude_agent_routing_is_noop(&input(json!({"prompt": "find security handlers"}))));
        assert!(claude_agent_routing_is_noop(&input(json!({"prompt": "find token usage"}))));
        assert!(!claude_agent_routing_is_noop(&input(json!({"prompt": "find tokenized output"}))));
        assert!(!claude_agent_routing_is_noop(&input(json!({"prompt": "find sécurité"}))));
    }

    #[test]
    fn volatile_norm_preserves_counts_and_line_numbers() {
        let a = "2026-11-27 10:00:01 line 42: 1 failed, 9 passed in 1.23s (pid=1001)";
        let b = "2026-11-27 10:00:09 line 42: 1 failed, 9 passed in 2.45s (pid=2002)";
        let c = "2026-11-27 10:00:09 line 99: 9 failed, 1 passed in 2.45s (pid=2002)";
        assert_eq!(
            normalize_volatile_for_delta(a),
            normalize_volatile_for_delta(b)
        );
        assert_ne!(
            normalize_volatile_for_delta(a),
            normalize_volatile_for_delta(c)
        );
    }

    #[test]
    fn compact_line_diff_handles_small_test_change() {
        let prev = (1..=20)
            .map(|i| format!("test_{i} ok"))
            .collect::<Vec<_>>()
            .join("\n");
        let cur = (1..=20)
            .map(|i| {
                if i == 10 {
                    "test_10 FAILED".to_string()
                } else {
                    format!("test_{i} ok")
                }
            })
            .collect::<Vec<_>>()
            .join("\n");
        let diff = compact_line_diff(&prev, &cur).expect("expected small diff");
        assert!(diff.contains("-test_10 ok"));
        assert!(diff.contains("+test_10 FAILED"));
    }

    #[test]
    fn task_complexity_routing_matches_python() {
        assert!(is_low_complexity_task("find where foo is defined"));
        assert!(!is_low_complexity_task(
            "architect a distributed lock manager with deadlock detection"
        ));
    }

    #[test]
    fn delta_eligible_cmds_and_redaction_match_python() {
        assert!(is_delta_eligible_cmd("npm run lint"));
        assert!(is_delta_eligible_cmd("gh pr checks 42"));
        assert!(is_delta_eligible_cmd("dotnet test"));
        assert!(is_delta_eligible_cmd("python -m unittest"));
        assert!(!is_delta_eligible_cmd("rm -rf build"));
        let scrubbed = redact_basic_secrets("ok\ntoken=sk-1234567890abcdefghij\nend\n");
        assert!(scrubbed.contains("[REDACTED LINE]"));
        assert!(!scrubbed.contains("sk-1234567890"));
    }

    #[test]
    fn post_tool_use_delegates_oversized_combined_json_and_string_responses() {
        let cfg = Config { loop_guard_mode: "terser".into(), ..Config::default() };

        // 1. Combined stdout + stderr > 16384 must delegate to Python for archival/capping.
        let mut payload = Map::new();
        payload.insert("tool_name".into(), Value::String("Bash".into()));
        payload.insert("tool_input".into(), json!({"command": "cargo test"}));
        payload.insert(
            "tool_response".into(),
            json!({
                "stdout": "a".repeat(10_000),
                "stderr": "b".repeat(10_000)
            }),
        );
        assert!(matches!(
            handle_post_tool_use("claude", &payload, &cfg, false),
            DispatchResult::Delegate
        ));

        // 2. String tool_response > 300 chars must delegate to Python.
        let mut str_payload = Map::new();
        str_payload.insert("tool_name".into(), Value::String("Bash".into()));
        str_payload.insert("tool_input".into(), json!({"command": "cat big.log"}));
        str_payload.insert("tool_response".into(), Value::String("x".repeat(25_000)));
        assert!(matches!(
            handle_post_tool_use("claude", &str_payload, &cfg, false),
            DispatchResult::Delegate
        ));

        // 3. Large JSON array whose lossless fold still exceeds 16384 must delegate to Python.
        let big_rows: Vec<Value> = (0..220)
            .map(|i| {
                json!({
                    "id": i,
                    "name": format!("item_{i:04}"),
                    "payload": format!("unique_value_{i:04}_abcdefghijklmnopqrstuvwxyz_0123456789_extra_padding_{i}")
                })
            })
            .collect();
        let big_json = serde_json::to_string_pretty(&big_rows).unwrap();
        assert!(big_json.len() < 65536);
        let crushed = compress::crush_json_lossless(&big_json).expect("expected lossless fold");
        assert!(crushed.len() > 16384);
        let mut json_payload = Map::new();
        json_payload.insert("tool_name".into(), Value::String("Bash".into()));
        json_payload.insert("tool_input".into(), json!({"command": "curl api"}));
        json_payload.insert("tool_response".into(), json!({"stdout": big_json, "stderr": ""}));
        assert!(matches!(
            handle_post_tool_use("claude", &json_payload, &cfg, false),
            DispatchResult::Delegate
        ));

        // 4. Foldable 24KB JSON array that shrinks <= 16384 stays on the native Rust fast path.
        let foldable_rows: Vec<Value> = (0..180)
            .map(|i| {
                json!({
                    "id": i,
                    "status": "ok",
                    "service": "terser-api",
                    "region": "us-east-1"
                })
            })
            .collect();
        let foldable_json = serde_json::to_string_pretty(&foldable_rows).unwrap();
        assert!(foldable_json.len() > 16384 && foldable_json.len() < 65536);
        let folded = compress::crush_json_lossless(&foldable_json).expect("expected lossless fold");
        assert!(folded.len() <= 16384);
        let mut fast_json_payload = Map::new();
        fast_json_payload.insert("tool_name".into(), Value::String("Bash".into()));
        fast_json_payload.insert("tool_input".into(), json!({"command": "curl api"}));
        fast_json_payload.insert(
            "tool_response".into(),
            json!({"stdout": foldable_json, "stderr": ""}),
        );
        assert!(matches!(
            handle_post_tool_use("claude", &fast_json_payload, &cfg, false),
            DispatchResult::Done(Some(_))
        ));
    }

    #[test]
    fn host_inline_cap_applies_to_antigravity_windows() {
        assert_eq!(compress::host_inline_max_bytes("antigravity"), Some(8_800));
        let huge_err = (0..500)
            .map(|i| format!("warning: line {i} something verbose happened in build step"))
            .collect::<Vec<_>>()
            .join("\n");
        let capped = compress::error_pinned_window(&huge_err, 6000);
        assert!(capped.len() <= 6000);
        let trunc = compress::truncate_head_tail_utf8(&huge_err, 6000, "\n... [stderr truncated] ...\n");
        assert!(trunc.len() <= 6000);
    }
}
