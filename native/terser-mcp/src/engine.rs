//! Lazy child-process bridge to the Python Terser engine.
//!
//! The front door answers the MCP handshake itself. The Python engine is
//! started only when a request actually needs it (a tool call with no native
//! handler), then kept alive. Requests are forwarded with a fresh internal id
//! so the client's ids and the engine's ids never collide; the caller restores
//! the client id on the reply.

use std::io::{BufRead, BufReader, Write};
use std::path::{Path, PathBuf};
use std::process::{Child, ChildStdin, ChildStdout, Command, Stdio};

pub struct Engine {
    child: Child,
    stdin: Option<ChildStdin>,
    reader: BufReader<ChildStdout>,
    next_id: i64,
}

/// JSON-RPC code used when the engine is unusable.
pub const ERR_ENGINE: i32 = -32603;

fn search_upward(start: &Path, marker: &str) -> Option<PathBuf> {
    let mut dir = start.to_path_buf();
    for _ in 0..6 {
        let candidate = dir.join(marker);
        if candidate.is_file() {
            return Some(candidate);
        }
        if !dir.pop() {
            break;
        }
    }
    None
}

/// Locate `runtime/index_mcp.py` via `TERSER_ENGINE`, the cwd, or next to the exe.
pub fn find_engine_script() -> Option<PathBuf> {
    if let Ok(explicit) = std::env::var("TERSER_ENGINE") {
        let p = PathBuf::from(&explicit);
        if p.is_file() {
            return Some(p);
        }
    }
    if let Ok(cwd) = std::env::current_dir() {
        if let Some(p) = search_upward(&cwd, "runtime/index_mcp.py") {
            return Some(p);
        }
    }
    let exe = std::env::current_exe().ok()?;
    search_upward(exe.parent()?, "runtime/index_mcp.py").or_else(|| search_upward(exe.parent()?, "index_mcp.py"))
}

/// Plugin root (the directory holding `runtime/` and `assets/`).
pub fn plugin_root() -> Option<PathBuf> {
    find_engine_script()?.parent()?.parent().map(|p| p.to_path_buf())
}

#[cfg(windows)]
use std::os::windows::process::CommandExt;

#[cfg(windows)]
const CREATE_NO_WINDOW: u32 = 0x0800_0000;

pub fn python_command() -> Command {
    let exe = std::env::var("TERSER_PYTHON").unwrap_or_else(|_| "python".to_string());
    let mut cmd = Command::new(exe);
    // The engine must never relaunch the native front door.
    cmd.env("TERSER_MCP_NATIVE", "0");
    cmd.args(["-E", "-s", "-X", "utf8"]);
    // Keep the engine invisible when hosts spawn us from a GUI process.
    #[cfg(windows)]
    cmd.creation_flags(CREATE_NO_WINDOW);
    cmd
}

/// Test hook: append a line to `$TERSER_MCP_TRACE_SPAWN` whenever Python is started.
fn trace_spawn(script: &Path) {
    if let Ok(path) = std::env::var("TERSER_MCP_TRACE_SPAWN") {
        if let Ok(mut f) = std::fs::OpenOptions::new().create(true).append(true).open(path) {
            let _ = writeln!(f, "spawn {}", script.display());
        }
    }
}

impl Engine {
    /// Start the engine, complete its MCP handshake (replaying the client's
    /// own `initialize` params), and keep its pipes.
    pub fn spawn(script: &Path, client_params: &serde_json::Value, extra_args: &[String]) -> Result<Engine, String> {
        trace_spawn(script);
        // The engine inherits our cwd: repo resolution defaults to the host's workspace.
        let mut cmd = python_command();
        cmd.arg(script)
            .args(extra_args)
            .stdin(Stdio::piped())
            .stdout(Stdio::piped())
            .stderr(Stdio::inherit());
        let mut child = cmd.spawn().map_err(|e| format!("failed to start python engine: {e}"))?;
        let stdin = child.stdin.take().ok_or_else(|| "engine stdin unavailable".to_string())?;
        let stdout = child.stdout.take().ok_or_else(|| "engine stdout unavailable".to_string())?;
        let mut engine = Engine { child, stdin: Some(stdin), reader: BufReader::new(stdout), next_id: 1 };
        let mut init = if client_params.is_object() { client_params.clone() } else { serde_json::json!({}) };
        if init.get("clientInfo").is_none() {
            init["clientInfo"] = serde_json::json!({"name": "terser-mcp-frontdoor", "version": env!("CARGO_PKG_VERSION")});
        }
        let reply = engine.forward("initialize", &init)?;
        if reply.get("error").is_some() {
            return Err(format!("engine initialize failed: {reply}"));
        }
        engine.notify("notifications/initialized", &serde_json::json!({}))?;
        Ok(engine)
    }

    fn write_line(&mut self, value: &serde_json::Value) -> Result<(), String> {
        let mut line = serde_json::to_string(value).map_err(|e| format!("serialize error: {e}"))?;
        line.push('\n');
        let stdin = self.stdin.as_mut().ok_or_else(|| "engine stdin closed".to_string())?;
        stdin
            .write_all(line.as_bytes())
            .and_then(|_| stdin.flush())
            .map_err(|e| format!("engine pipe write failed: {e}"))
    }

    /// Send a request and return the engine's full reply message (with the
    /// engine's internal id; the caller restores the client's id).
    pub fn forward(&mut self, method: &str, params: &serde_json::Value) -> Result<serde_json::Value, String> {
        let internal = self.next_id;
        self.next_id += 1;
        self.write_line(&serde_json::json!({"jsonrpc": "2.0", "id": internal, "method": method, "params": params}))?;
        loop {
            let mut line = String::new();
            let n = self.reader.read_line(&mut line).map_err(|e| format!("engine pipe read failed: {e}"))?;
            if n == 0 {
                return Err("engine closed its output".to_string());
            }
            let Ok(msg) = serde_json::from_str::<serde_json::Value>(line.trim()) else {
                // Non-JSON noise on the engine's stdout is dropped, not fatal.
                continue;
            };
            if msg.get("id").and_then(|v| v.as_i64()) == Some(internal) {
                return Ok(msg);
            }
        }
    }

    fn notify(&mut self, method: &str, params: &serde_json::Value) -> Result<(), String> {
        self.write_line(&serde_json::json!({"jsonrpc": "2.0", "method": method, "params": params}))
    }

    pub fn is_alive(&mut self) -> bool {
        matches!(self.child.try_wait(), Ok(None))
    }
}

impl Drop for Engine {
    fn drop(&mut self) {
        // Closing stdin ends the engine's serve loop.
        drop(self.stdin.take());
        let _ = self.child.wait();
    }
}

/// Run `index_mcp.py <args...>` with inherited stdio (CLI subcommands such as
/// `index-file`, `index-dirty`, `auto-index`, `index-folder`) and return its exit code.
pub fn run_passthrough(args: &[String]) -> i32 {
    let Some(script) = find_engine_script() else {
        eprintln!("terser-mcp: runtime/index_mcp.py not found (set TERSER_ENGINE)");
        return 1;
    };
    trace_spawn(&script);
    let mut cmd = python_command();
    cmd.arg(&script).args(args);
    match cmd.status() {
        Ok(s) => s.code().unwrap_or(1),
        Err(e) => {
            eprintln!("terser-mcp: failed to start python engine: {e}");
            1
        }
    }
}
