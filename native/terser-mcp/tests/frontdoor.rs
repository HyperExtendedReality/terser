//! End-to-end tests of the stdio front door (the real binary).
use std::io::Write;
use std::path::PathBuf;
use std::process::{Command, Stdio};

fn run(lines: &[&str], envs: &[(&str, String)]) -> Vec<serde_json::Value> {
    let mut cmd = Command::new(env!("CARGO_BIN_EXE_terser-mcp"));
    cmd.stdin(Stdio::piped()).stdout(Stdio::piped()).stderr(Stdio::null());
    for (k, v) in envs {
        cmd.env(k, v);
    }
    let mut child = cmd.spawn().expect("spawn terser-mcp");
    {
        let mut stdin = child.stdin.take().unwrap();
        for l in lines {
            writeln!(stdin, "{l}").unwrap();
        }
    }
    let out = child.wait_with_output().unwrap();
    String::from_utf8_lossy(&out.stdout)
        .lines()
        .filter(|l| !l.trim().is_empty())
        .map(|l| serde_json::from_str(l).expect("valid json line"))
        .collect()
}

fn tmp(name: &str) -> PathBuf {
    let p = std::env::temp_dir().join(format!("terser-mcp-{}-{name}", std::process::id()));
    let _ = std::fs::remove_file(&p);
    p
}

#[test]
fn handshake_menu_route_never_spawn_python() {
    let trace = tmp("trace");
    let envs = [
        ("TERSER_MCP_TRACE_SPAWN", trace.display().to_string()),
        ("TERSER_PYTHON", "definitely-not-a-python".to_string()),
    ];
    let replies = run(
        &[
            r#"{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2025-03-26"}}"#,
            r#"{"jsonrpc":"2.0","method":"notifications/initialized"}"#,
            r#"{"jsonrpc":"2.0","id":2,"method":"tools/list"}"#,
            r#"{"jsonrpc":"2.0","id":3,"method":"ping"}"#,
            r#"{"jsonrpc":"2.0","id":4,"method":"resources/list"}"#,
            r#"{"jsonrpc":"2.0","id":5,"method":"tools/call","params":{"name":"menu","arguments":{"query":"search"}}}"#,
            r#"{"jsonrpc":"2.0","id":6,"method":"tools/call","params":{"name":"route","arguments":{"task":"dead code"}}}"#,
            r#"{"jsonrpc":"2.0","id":7,"method":"tools/call","params":{"name":"order","arguments":{"action":"serch_symbols"}}}"#,
        ],
        &envs,
    );
    assert_eq!(replies.len(), 7, "{replies:?}");
    assert_eq!(replies[0]["result"]["protocolVersion"], "2025-03-26");
    assert_eq!(replies[1]["result"]["tools"].as_array().unwrap().len(), 6);
    assert!(replies[6]["result"]["isError"].as_bool().unwrap());
    assert!(!trace.exists(), "python engine must not start for handshake/menu/route/unknown-action");
}

#[test]
fn non_native_action_forwards_to_python_engine() {
    let engine = PathBuf::from(env!("CARGO_MANIFEST_DIR")).join("../../runtime/index_mcp.py");
    if !engine.is_file() || Command::new("python").arg("--version").output().is_err() {
        eprintln!("skipping: python engine unavailable");
        return;
    }
    let trace = tmp("fwd-trace");
    let envs = [
        ("TERSER_MCP_TRACE_SPAWN", trace.display().to_string()),
        ("TERSER_ENGINE", engine.canonicalize().unwrap().display().to_string()),
    ];
    let replies = run(
        &[
            r#"{"jsonrpc":"2.0","id":1,"method":"initialize","params":{}}"#,
            r#"{"jsonrpc":"2.0","id":"abc","method":"tools/call","params":{"name":"order","arguments":{"action":"search_sandbox","args":{"archive_id":"no-such-archive","query":"x"}}}}"#,
        ],
        &envs,
    );
    assert_eq!(replies.len(), 2, "{replies:?}");
    assert_eq!(replies[1]["id"], "abc");
    assert!(replies[1]["result"]["content"][0]["text"].is_string(), "{:?}", replies[1]);
}
