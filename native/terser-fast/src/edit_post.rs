//! Native Claude `Edit` / `Write` / `MultiEdit` PostToolUse (successful calls only).
//!
//! Mirrors `runtime.unified_hook.handle_post_tool_use` step 1: seed or invalidate the read cache,
//! bump the lost-bet edit counter. The remaining Python-owned effects (SQLite session event with
//! redaction/spooling, AST reindex queue) are returned as a [`Job`] for a detached helper so they
//! cost no hook latency. A file the native reader cannot treat exactly like Python (invalid UTF-8)
//! makes the whole call fall back to Python *before* anything is mutated.

use crate::config::{atomic_write_json, py_truthy, state_home};
use crate::gates;
use crate::read_funnel::{self, EditSpec};
use serde_json::{json, Map, Value};
use std::fs;
use std::path::{Path, PathBuf};

const LOSTBET_MAX_ENTRIES: usize = 128;

pub struct Job {
    pub sid: String,
    pub ws: String,
    pub paths: Vec<String>,
}

impl Job {
    pub fn to_json(&self, host: &str) -> String {
        json!({"sid": self.sid, "ws": self.ws, "paths": self.paths, "host": host}).to_string()
    }
}

fn resolve(ws: &str, fp: &str) -> String {
    if !ws.is_empty() && !Path::new(fp).is_absolute() {
        PathBuf::from(ws).join(fp).to_string_lossy().into_owned()
    } else {
        fp.to_string()
    }
}

fn str_field<'a>(input: &'a Map<String, Value>, key: &str) -> Option<&'a str> {
    input.get(key).and_then(Value::as_str)
}

/// Edits the way Python builds them for `seed_after_edit`.
fn edits_for(tool: &str, input: &Map<String, Value>) -> Vec<EditSpec> {
    let pair = |o: &Map<String, Value>| -> Option<EditSpec> {
        Some((
            str_field(o, "old_string")?.to_string(),
            str_field(o, "new_string")?.to_string(),
            py_truthy(o.get("replace_all").unwrap_or(&Value::Null)),
        ))
    };
    match tool {
        "Edit" => pair(input).into_iter().collect(),
        "MultiEdit" => {
            let raw: &[Value] = input
                .get("edits")
                .and_then(Value::as_array)
                .map(Vec::as_slice)
                .unwrap_or(&[]);
            let multi: Vec<EditSpec> = raw
                .iter()
                .filter_map(|e| e.as_object().and_then(|o| pair(o)))
                .collect();
            if multi.len() == raw.len() {
                multi
            } else {
                Vec::new()
            }
        }
        _ => Vec::new(),
    }
}

/// `hook_lostbet.note_edit`: an edit makes a re-run progress, not a lost bet.
fn note_lostbet_edit(sid: &str) {
    if sid.is_empty() {
        return;
    }
    let name: String = sid
        .chars()
        .map(|c| if c.is_ascii_alphanumeric() || matches!(c, '_' | '.' | '-') { c } else { '_' })
        .take(80)
        .collect();
    let path = state_home().join("lostbet").join(format!("{name}.json"));
    let mut data = fs::read_to_string(&path)
        .ok()
        .and_then(|t| serde_json::from_str::<Value>(&t).ok())
        .and_then(|v| match v {
            Value::Object(m) => Some(m),
            _ => None,
        })
        .unwrap_or_default();
    data.entry("cmds").or_insert_with(|| Value::Object(Map::new()));
    let seq = data
        .get("edit_seq")
        .map(|v| match v {
            Value::Number(n) => n.as_i64().or_else(|| n.as_f64().map(|f| f as i64)).unwrap_or(0),
            Value::Bool(b) => i64::from(*b),
            Value::String(s) => s.trim().parse::<i64>().unwrap_or(0),
            _ => 0,
        })
        .unwrap_or(0);
    data.insert("edit_seq".into(), json!(seq + 1));
    if let Some(Value::Object(cmds)) = data.get_mut("cmds") {
        if cmds.len() > LOSTBET_MAX_ENTRIES {
            let mut items: Vec<(String, Value)> = std::mem::take(cmds).into_iter().collect();
            let ts = |v: &Value| v.get("ts").and_then(Value::as_f64).unwrap_or(0.0);
            items.sort_by(|a, b| ts(&b.1).partial_cmp(&ts(&a.1)).unwrap_or(std::cmp::Ordering::Equal));
            items.truncate(LOSTBET_MAX_ENTRIES);
            cmds.extend(items);
        }
    }
    atomic_write_json(&path, &Value::Object(data));
}

/// `Ok(None)`: not an edit tool this module owns. `Err(())`: Python must handle the call.
pub fn handle(
    host: &str,
    tool: &str,
    payload: &Map<String, Value>,
    input: &Map<String, Value>,
    sid: &str,
) -> Result<Option<Job>, ()> {
    if host != "claude" || !matches!(tool, "Edit" | "Write" | "MultiEdit") {
        return Ok(None);
    }
    let ws = gates::workspace(payload);
    let direct = input
        .get("file_path")
        .or_else(|| input.get("path"))
        .map(|v| match v {
            Value::String(s) => s.trim().to_string(),
            Value::Null => String::new(),
            other => other.to_string(),
        })
        .unwrap_or_default();
    let mut paths: Vec<String> = Vec::new();
    if !direct.is_empty() {
        paths.push(resolve(&ws, &direct));
    }
    // Pre-validate everything the seeds will read so a Python fallback sees untouched state.
    for p in &paths {
        read_funnel::read_for_seed(p)?;
    }
    let edits = edits_for(tool, input);
    for p in &paths {
        if tool == "Write" {
            read_funnel::seed_after_write(sid, p, str_field(input, "content"), host);
        } else {
            read_funnel::seed_after_edit(sid, p, &edits, host);
        }
    }
    if !paths.is_empty() {
        note_lostbet_edit(sid);
    }
    Ok(Some(Job { sid: sid.to_string(), ws, paths }))
}

#[cfg(test)]
mod tests {
    use super::*;

    fn obj(v: Value) -> Map<String, Value> {
        v.as_object().cloned().unwrap()
    }

    #[test]
    fn multiedit_with_a_malformed_edit_seeds_nothing() {
        let input = obj(json!({"edits": [
            {"old_string": "a", "new_string": "b"}, {"old_string": 1, "new_string": "c"}]}));
        assert!(edits_for("MultiEdit", &input).is_empty());
        let ok = obj(json!({"edits": [{"old_string": "a", "new_string": "b", "replace_all": true}]}));
        assert_eq!(edits_for("MultiEdit", &ok), vec![("a".into(), "b".into(), true)]);
    }

    #[test]
    fn edit_needs_both_strings() {
        assert!(edits_for("Edit", &obj(json!({"old_string": "a"}))).is_empty());
        assert_eq!(
            edits_for("Edit", &obj(json!({"old_string": "a", "new_string": "", "replace_all": 0}))),
            vec![("a".into(), "".into(), false)]
        );
    }

    #[test]
    fn relative_paths_join_the_workspace_and_absolute_ones_win() {
        let abs = std::env::temp_dir().join("x.txt").to_string_lossy().into_owned();
        assert_eq!(resolve("/w", &abs), abs);
        assert!(resolve("/w", "a.txt").ends_with("a.txt"));
        assert_eq!(resolve("", "a.txt"), "a.txt");
    }
}
