//! Native equivalent of the bounded, non-causal nudge follow-through ledger.
use crate::config::{atomic_write_json, now_secs, safe_sid_filename, state_home};
use serde_json::{json, Value};
use std::{fs, path::Path};

fn load(path: &Path) -> Value {
    fs::read(path).ok().and_then(|b| serde_json::from_slice(&b).ok())
        .filter(Value::is_object).unwrap_or_else(|| json!({}))
}

fn add(kind: &str, outcome: &str) {
    let path = state_home().join("nudge-followthrough.json");
    let mut data = load(&path);
    let Some(obj) = data.as_object_mut() else { return };
    let kinds = obj.entry("kinds").or_insert_with(|| json!({}));
    let Some(kinds) = kinds.as_object_mut() else { return };
    let slot = kinds.entry(kind).or_insert_with(|| json!({"logged":0,"repeated":0,"changed":0}));
    let Some(slot) = slot.as_object_mut() else { return };
    let count = slot.get(outcome).and_then(Value::as_i64).unwrap_or(0);
    slot.insert(outcome.into(), json!(count.saturating_add(1)));
    atomic_write_json(&path, &data);
}

fn path(sid: &str) -> std::path::PathBuf {
    state_home().join("nudges").join(format!("{}.json", safe_sid_filename(sid)))
}

pub(crate) fn observe(sid: &str, sig: Option<&str>) {
    let Some(sig) = sig.filter(|s| !s.is_empty()) else { return };
    if sid.is_empty() { return; }
    let path = path(sid);
    let mut data = load(&path);
    let Some(obj) = data.as_object_mut() else { return };
    obj.insert("last_sig".into(), json!(sig));
    let Some(open) = obj.remove("open").unwrap_or_else(|| json!([])).as_array().cloned() else { return };
    let mut still = Vec::new();
    for mut n in open {
        let Some(entry) = n.as_object_mut() else { return };
        let left = entry.get("left").and_then(Value::as_i64).unwrap_or(0).saturating_sub(1);
        let repeated = entry.get("repeated").and_then(Value::as_i64).unwrap_or(0)
            .saturating_add(i64::from(entry.get("sig").and_then(Value::as_str) == Some(sig)));
        entry.insert("left".into(), json!(left));
        entry.insert("repeated".into(), json!(repeated));
        if left <= 0 {
            let kind = entry.get("kind").and_then(Value::as_str).unwrap_or("None");
            add(kind, if repeated != 0 { "repeated" } else { "changed" });
        } else { still.push(n); }
    }
    obj.insert("open".into(), Value::Array(still));
    atomic_write_json(&path, &data);
}

pub(crate) fn log_nudge(sid: &str, text: &str, sig: Option<&str>) {
    if sid.is_empty() { return; }
    let low = text.to_lowercase();
    let kind = if low.contains("changing errors") { "burn" } else if low.contains("in a row") {
        "fail_streak"
    } else if low.contains("identically") { "same_streak" } else if low.contains("heredoc") {
        "heredoc"
    } else if low.contains("context >=") { "fill" } else { "other" };
    let path = path(sid);
    let mut data = load(&path);
    let Some(obj) = data.as_object_mut() else { return };
    let signature = sig.map(|s| json!(s)).or_else(|| obj.get("last_sig").cloned()).unwrap_or(Value::Null);
    let open = obj.entry("open").or_insert_with(|| json!([]));
    let Some(open) = open.as_array_mut() else { return };
    open.push(json!({"kind":kind,"sig":signature,"left":3,"repeated":0,"ts":(now_secs()*10.0).round()/10.0}));
    if open.len() > 8 { open.drain(..open.len()-8); }
    atomic_write_json(&path, &data);
    add(kind, "logged");
}
