//! Rust front door for the Terser index MCP server.
//!
//! * no args / `--schema-compat=minimal`: serve MCP over stdio.
//! * `index-dirty|index-file|index-folder|auto-index ...`: CLI subcommands of
//!   `runtime/index_mcp.py`, passed through to the Python engine.
//! * `--format <action> [--revision] [--fmt <mode>]`: read a payload JSON from
//!   stdin and print `format_mcp_response` text (used by the parity tests).
mod engine;
mod format;
mod handlers;
mod menu;
mod menu_data;
mod pyjson;
mod registry;
mod server;

use std::io::Read;

fn format_cli(args: &[String]) -> i32 {
    let action = args.get(1).cloned().unwrap_or_default();
    let revision = args.iter().any(|a| a == "--revision");
    let fmt = args.iter().position(|a| a == "--fmt").and_then(|i| args.get(i + 1)).cloned().unwrap_or_else(|| "auto".into());
    let mut input = String::new();
    if std::io::stdin().read_to_string(&mut input).is_err() {
        return 2;
    }
    let Ok(payload) = serde_json::from_str::<serde_json::Value>(&input) else { return 2 };
    match format::format_mcp_response(&action, &payload, revision, &fmt) {
        Some(text) => {
            use std::io::Write;
            let _ = std::io::stdout().write_all(text.as_bytes());
            0
        }
        None => 3, // needs the Python formatter
    }
}

fn main() {
    let args: Vec<String> = std::env::args().skip(1).collect();
    let code = match args.first().map(String::as_str) {
        Some("index-dirty" | "index-file" | "index-folder" | "auto-index") => engine::run_passthrough(&args),
        Some("--format") => format_cli(&args),
        _ => server::run(&args),
    };
    std::process::exit(code);
}
