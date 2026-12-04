use std::io::Write;
use std::path::Path;
use std::process::{Command, Stdio};
use std::time::{SystemTime, UNIX_EPOCH};

fn invoke(executable: &Path, args: &[&str], payload: &str, home: &Path) -> serde_json::Value {
    let mut child = Command::new(executable)
        .args(args)
        .env("TERSER_HOME", home)
        .env("TERSER_PYTHON_WORKER", "0")
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .stderr(Stdio::piped())
        .spawn()
        .expect("start hook");
    child.stdin.take().unwrap().write_all(payload.as_bytes()).unwrap();
    let out = child.wait_with_output().unwrap();
    assert!(out.status.success(), "{}", String::from_utf8_lossy(&out.stderr));
    if out.stdout.iter().all(u8::is_ascii_whitespace) {
        serde_json::json!({})
    } else {
        serde_json::from_slice(&out.stdout).expect("valid hook output")
    }
}

#[test]
fn codex_read_contextignore_matches_python() {
    let python = if cfg!(windows) { "python" } else { "python3" };
    if Command::new(python).arg("--version").output().is_err() {
        eprintln!("Python unavailable; skipping hook parity test");
        return;
    }
    let root = Path::new(env!("CARGO_MANIFEST_DIR")).parent().unwrap().parent().unwrap();
    let script = root.join("runtime/unified_hook.py");
    let temp = std::env::temp_dir().join(format!("terser-codex-read-{}-{}", std::process::id(), SystemTime::now().duration_since(UNIX_EPOCH).unwrap().as_nanos()));
    let home = temp.join("state");
    let workspace = temp.join("repo");
    std::fs::create_dir_all(&workspace).unwrap();
    std::fs::create_dir_all(&home).unwrap();
    std::fs::write(workspace.join(".contextignore"), "*.secret\n").unwrap();
    let native = Path::new(env!("CARGO_BIN_EXE_terser-fast"));
    let script_str = script.to_str().unwrap();
    for name in ["blocked.secret", "allowed.txt"] {
        let payload = serde_json::json!({"session_id":"parity", "cwd":workspace, "tool_name":"Read", "tool_input":{"file_path":workspace.join(name)}}).to_string();
        let expected = invoke(Path::new(python), &[script_str, "--host", "codex", "--event", "PreToolUse"], &payload, &home);
        let actual = invoke(native, &["--python", python, "--script", script_str, "--host", "codex", "--event", "PreToolUse"], &payload, &home);
        assert_eq!(actual, expected, "{name}");
        if name == "blocked.secret" {
            assert_eq!(actual.pointer("/hookSpecificOutput/permissionDecision").and_then(|v| v.as_str()), Some("deny"));
        }
    }
    let _ = std::fs::remove_dir_all(temp);
}
