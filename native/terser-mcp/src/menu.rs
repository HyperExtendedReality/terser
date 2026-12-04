//! Port of `_ACTIONS_MENU` access, `menu`/`route`/`order` planning from
//! `runtime/index_mcp.py::_handle_tool_call`, `_coerce_arg`, `_coerce_order_args`,
//! `mcp_deferred.ranked_names` and `difflib.get_close_matches`.
use crate::menu_data::MENU;
use crate::pyjson::py_str;
use crate::registry::Args;
use serde_json::{json, Map, Value};
use std::collections::{BTreeMap, BTreeSet, HashMap};

// ---------------------------------------------------------------------------
// Python-ish helpers
// ---------------------------------------------------------------------------

/// Python truthiness of a JSON-derived value.
pub fn truthy(v: &Value) -> bool {
    match v {
        Value::Null => false,
        Value::Bool(b) => *b,
        Value::Number(n) => n.as_f64().map(|f| f != 0.0).unwrap_or(true),
        Value::String(s) => !s.is_empty(),
        Value::Array(a) => !a.is_empty(),
        Value::Object(o) => !o.is_empty(),
    }
}

/// `str(x or "")` for an optional argument.
pub fn str_or_empty(v: Option<&Value>) -> String {
    match v {
        Some(x) if truthy(x) => py_str(x),
        _ => String::new(),
    }
}

/// Python `type(v) is int` (bool excluded, floats excluded).
pub fn is_py_int(v: &Value) -> bool {
    match v {
        Value::Number(n) => {
            let s = n.to_string();
            !s.contains(['.', 'e', 'E'])
        }
        _ => false,
    }
}

fn int_from_str(s: &str) -> Option<Value> {
    let t = s.trim();
    let (neg, digits) = match t.strip_prefix('-') {
        Some(d) => (true, d),
        None => (false, t),
    };
    if digits.is_empty() || !digits.bytes().all(|b| b.is_ascii_digit()) {
        return None;
    }
    let d = digits.trim_start_matches('0');
    let d = if d.is_empty() { "0" } else { d };
    let text = if neg && d != "0" { format!("-{d}") } else { d.to_string() };
    serde_json::from_str::<Value>(&text).ok()
}

/// `_coerce_arg`: undo common model slips (stringified objects/arrays, numeric strings...).
pub fn coerce_arg(value: &Value, kind: &str) -> Value {
    match (kind, value) {
        ("object", Value::String(s)) if s.trim().starts_with('{') => match serde_json::from_str::<Value>(s) {
            Ok(v @ Value::Object(_)) => v,
            _ => value.clone(),
        },
        ("integer", Value::Number(n)) => {
            if let Some(f) = n.to_string().parse::<f64>().ok().filter(|_| !is_py_int(value)) {
                if f.is_finite() && f.fract() == 0.0 {
                    if let Some(v) = int_from_str(&format!("{f:.0}")) {
                        return v;
                    }
                }
            }
            value.clone()
        }
        ("integer", Value::String(s)) => int_from_str(s).unwrap_or_else(|| value.clone()),
        ("boolean", Value::String(s)) => {
            let l = s.trim().to_lowercase();
            if l == "true" || l == "false" {
                Value::Bool(l == "true")
            } else {
                value.clone()
            }
        }
        ("array", Value::String(s)) => {
            let text = s.trim();
            if text.starts_with('[') {
                match serde_json::from_str::<Value>(text) {
                    Ok(v @ Value::Array(_)) => v,
                    _ => value.clone(),
                }
            } else {
                Value::Array(
                    text.split(',')
                        .map(|p| p.trim())
                        .filter(|p| !p.is_empty())
                        .map(|p| Value::String(p.to_string()))
                        .collect(),
                )
            }
        }
        _ => value.clone(),
    }
}

/// `_coerce_order_args`.
pub fn coerce_order_args(args: &Args) -> Args {
    let mut out = args.clone();
    for key in ["limit", "token_budget", "start_line", "end_line", "depth", "offset"] {
        if let Some(v) = out.get(key) {
            let c = coerce_arg(v, "integer");
            out.insert(key.to_string(), c);
        }
    }
    for key in ["symbol_ids", "argv"] {
        if let Some(v) = out.get(key) {
            let c = coerce_arg(v, "array");
            out.insert(key.to_string(), c);
        }
    }
    out
}

// ---------------------------------------------------------------------------
// Menu data
// ---------------------------------------------------------------------------

pub fn menu_entry(action: &str) -> Option<(&'static str, &'static str)> {
    MENU.iter().find(|(k, _, _)| *k == action).map(|(_, a, d)| (*a, *d))
}

fn entry_value(args: &str, desc: &str) -> Value {
    json!({"args": args, "desc": desc})
}

pub fn full_menu() -> Map<String, Value> {
    MENU.iter().map(|(k, a, d)| (k.to_string(), entry_value(a, d))).collect()
}

// ---------------------------------------------------------------------------
// mcp_deferred.ranked_names (descriptions only; no catalog)
// ---------------------------------------------------------------------------

fn synonyms(t: &str) -> &'static [&'static str] {
    match t {
        "get" => &["read", "fetch", "show", "load", "retrieve"],
        "read" => &["get", "fetch", "open", "view"],
        "fetch" => &["get", "read", "retrieve", "pull"],
        "delete" => &["remove", "rm", "destroy", "drop", "purge"],
        "remove" => &["delete", "rm", "drop"],
        "list" => &["find", "search", "query", "browse", "ls"],
        "find" => &["search", "list", "query", "lookup"],
        "search" => &["find", "query", "list", "lookup", "grep"],
        "edit" => &["update", "patch", "modify", "write", "set"],
        "update" => &["edit", "patch", "modify", "set"],
        "create" => &["add", "new", "make", "insert", "post"],
        "add" => &["create", "new", "insert", "append"],
        "issue" => &["ticket", "bug"],
        "ticket" => &["issue", "bug"],
        "repository" => &["repo"],
        "repo" => &["repository"],
        "permission" => &["authorization", "access"],
        _ => &[],
    }
}

/// `_words`: casefolded alphanumeric runs after splitting camelCase.
fn words(text: &str) -> BTreeSet<String> {
    let chars: Vec<char> = text.chars().collect();
    let mut spaced = String::with_capacity(text.len() + 8);
    for (i, &c) in chars.iter().enumerate() {
        spaced.push(c);
        if let Some(&n) = chars.get(i + 1) {
            if (c.is_ascii_lowercase() || c.is_ascii_digit()) && n.is_ascii_uppercase() {
                spaced.push(' ');
            }
        }
    }
    let folded = spaced.to_lowercase();
    let mut out = BTreeSet::new();
    let mut cur = String::new();
    for c in folded.chars() {
        if c.is_alphanumeric() {
            cur.push(c);
        } else if !cur.is_empty() {
            out.insert(std::mem::take(&mut cur));
        }
    }
    if !cur.is_empty() {
        out.insert(cur);
    }
    out
}

fn prefix_chars(s: &str, n: usize) -> String {
    s.chars().take(n).collect()
}

pub fn ranked_names(descriptions: &[(String, String)], query: &str) -> Vec<String> {
    let terms = words(&prefix_chars(query, 4096));
    if terms.is_empty() {
        return if query.is_empty() {
            let mut v: Vec<String> = descriptions.iter().map(|(k, _)| k.clone()).collect();
            v.sort();
            v
        } else {
            Vec::new()
        };
    }
    let mut syn_terms: BTreeSet<String> = BTreeSet::new();
    for t in &terms {
        for s in synonyms(t) {
            syn_terms.insert((*s).to_string());
        }
    }
    syn_terms.retain(|t| !terms.contains(t));
    let n_docs = descriptions.len().max(1) as f64;
    let mut df: HashMap<String, usize> = HashMap::new();
    let mut fields: Vec<(BTreeSet<String>, BTreeSet<String>)> = Vec::new();
    for (name, desc) in descriptions {
        let nw = words(&prefix_chars(name, 1024));
        let dw = words(&prefix_chars(desc, 8192));
        for tok in nw.union(&dw) {
            *df.entry(tok.clone()).or_insert(0) += 1;
        }
        fields.push((nw, dw));
    }
    let idf = |tok: &str| -> f64 {
        let d = *df.get(tok).unwrap_or(&0) as f64;
        (1.0 + (n_docs - d + 0.5) / (d + 0.5)).ln()
    };
    let phrase = query.trim().to_lowercase();
    let mut matches: Vec<(f64, &str)> = Vec::new();
    for ((name, desc), (nw, dw)) in descriptions.iter().zip(fields.iter()) {
        let mut score = 0.0f64;
        for t in &terms {
            let w = idf(t);
            if nw.contains(t) {
                score += 4.0 * w;
            }
            if dw.contains(t) {
                score += 1.2 * w;
            }
        }
        for t in &syn_terms {
            let w = idf(t) * 0.45;
            if nw.contains(t) {
                score += 2.5 * w;
            } else if dw.contains(t) {
                score += 1.0 * w;
            }
        }
        if phrase.chars().count() >= 3 {
            if name.to_lowercase().contains(&phrase) {
                score += 3.0;
            } else if prefix_chars(desc, 8192).to_lowercase().contains(&phrase) {
                score += 1.0;
            }
        }
        if score > 0.0 {
            matches.push((score, name));
        }
    }
    matches.sort_by(|a, b| b.0.partial_cmp(&a.0).unwrap_or(std::cmp::Ordering::Equal).then_with(|| a.1.cmp(b.1)));
    matches.into_iter().map(|(_, n)| n.to_string()).collect()
}

// ---------------------------------------------------------------------------
// difflib.get_close_matches
// ---------------------------------------------------------------------------

fn matching_total(a: &[char], b: &[char]) -> usize {
    // b2j with autojunk (popular elements dropped once len(b) >= 200)
    let mut b2j: HashMap<char, Vec<usize>> = HashMap::new();
    for (i, &c) in b.iter().enumerate() {
        b2j.entry(c).or_default().push(i);
    }
    let n = b.len();
    let mut popular: BTreeSet<char> = BTreeSet::new();
    if n >= 200 {
        let ntest = n / 100 + 1;
        for (c, idxs) in &b2j {
            if idxs.len() > ntest {
                popular.insert(*c);
            }
        }
        for c in &popular {
            b2j.remove(c);
        }
    }
    let find_longest = |alo: usize, ahi: usize, blo: usize, bhi: usize| -> (usize, usize, usize) {
        let (mut besti, mut bestj, mut bestsize) = (alo, blo, 0usize);
        let mut j2len: HashMap<usize, usize> = HashMap::new();
        for i in alo..ahi {
            let mut newj2len: HashMap<usize, usize> = HashMap::new();
            if let Some(js) = b2j.get(&a[i]) {
                for &j in js {
                    if j < blo {
                        continue;
                    }
                    if j >= bhi {
                        break;
                    }
                    let k = j2len.get(&j.wrapping_sub(1)).copied().unwrap_or(0) + 1;
                    newj2len.insert(j, k);
                    if k > bestsize {
                        besti = i + 1 - k;
                        bestj = j + 1 - k;
                        bestsize = k;
                    }
                }
            }
            j2len = newj2len;
        }
        // Popular elements are not junk: extend the match over them.
        while besti > alo && bestj > blo && a[besti - 1] == b[bestj - 1] {
            besti -= 1;
            bestj -= 1;
            bestsize += 1;
        }
        while besti + bestsize < ahi && bestj + bestsize < bhi && a[besti + bestsize] == b[bestj + bestsize] {
            bestsize += 1;
        }
        (besti, bestj, bestsize)
    };
    let mut total = 0usize;
    let mut queue = vec![(0usize, a.len(), 0usize, b.len())];
    while let Some((alo, ahi, blo, bhi)) = queue.pop() {
        let (i, j, k) = find_longest(alo, ahi, blo, bhi);
        if k > 0 {
            total += k;
            if alo < i && blo < j {
                queue.push((alo, i, blo, j));
            }
            if i + k < ahi && j + k < bhi {
                queue.push((i + k, ahi, j + k, bhi));
            }
        }
    }
    total
}

fn ratio(a: &[char], b: &[char]) -> f64 {
    let len = a.len() + b.len();
    if len == 0 {
        return 1.0;
    }
    2.0 * matching_total(a, b) as f64 / len as f64
}

pub fn get_close_matches(word: &str, possibilities: &[&str], n: usize, cutoff: f64) -> Vec<String> {
    let w: Vec<char> = word.chars().collect();
    let mut result: Vec<(f64, &str)> = Vec::new();
    for x in possibilities {
        let xc: Vec<char> = x.chars().collect();
        let r = ratio(&xc, &w);
        if r >= cutoff {
            result.push((r, x));
        }
    }
    result.sort_by(|a, b| b.0.partial_cmp(&a.0).unwrap_or(std::cmp::Ordering::Equal).then_with(|| b.1.cmp(a.1)));
    result.into_iter().take(n).map(|(_, s)| s.to_string()).collect()
}

// ---------------------------------------------------------------------------
// menu / route / order planning
// ---------------------------------------------------------------------------

/// Outcome of the front half of `_handle_tool_call`.
pub enum Plan {
    /// Fully answered without any action dispatch: (action label, payload).
    Ready(String, Value),
    /// Needs `dispatch_action(action, args)`.
    Dispatch(String, Args),
}

/// `menu` tool payload.
pub fn menu_payload(arguments: &Args) -> Value {
    let q = str_or_empty(arguments.get("query")).trim().to_lowercase();
    if let Some((a, d)) = menu_entry(&q) {
        return json!({"actions": {q.clone(): entry_value(a, d)}});
    }
    if q.is_empty() && !arguments.contains_key("offset") {
        return json!({"actions": Value::Object(full_menu())});
    }
    let descs: Vec<(String, String)> = MENU.iter().map(|(k, _, d)| (k.to_string(), d.to_string())).collect();
    let names = ranked_names(&descs, &q);
    let offset = match arguments.get("offset").map(|v| coerce_arg(v, "integer")) {
        Some(ref v) if is_py_int(v) => v.to_string().parse::<i64>().unwrap_or(0).max(0) as usize,
        _ => 0,
    };
    let end = (offset + 8).min(names.len());
    let page: &[String] = if offset >= names.len() { &[] } else { &names[offset..end] };
    let mut actions = Map::new();
    for k in page {
        if let Some((a, d)) = menu_entry(k) {
            actions.insert(k.clone(), entry_value(a, d));
        }
    }
    let more = names.len().saturating_sub(offset).saturating_sub(page.len());
    json!({"actions": Value::Object(actions), "more": more})
}

fn any_in(task: &str, keys: &[&str]) -> bool {
    keys.iter().any(|k| task.contains(k))
}

/// The keyword router from `_handle_tool_call("route")`.
pub fn route_action(task: &str) -> &'static str {
    if let Some((k, _, _)) = MENU.iter().find(|(k, _, _)| *k == task) {
        return k;
    }
    let t = task;
    if t.contains("context manifest") {
        "get_context_manifest"
    } else if t.contains("hybrid search") || t.contains("search context") {
        "search_context"
    } else if t.contains("continue source") || t.contains("recut context") {
        "recut_context"
    } else if t.contains("fetch context") || t.contains("conditional source") {
        "fetch_context"
    } else if any_in(t, &["purge", "clear archive", "delete archive"]) {
        "purge_sandbox"
    } else if any_in(t, &["script", "codemod", "code mode", "parse every", "for each file"]) {
        "run_script"
    } else if any_in(t, &["mixed search", "batch search", "search batch"]) {
        "code_search_batch"
    } else if any_in(t, &["exact slice", "line slice", "outline and slice", "batch outline"]) {
        "code_outline"
    } else if any_in(t, &["check profile", "parallel checks", "concurrent checks"]) {
        "run_checks"
    } else if any_in(t, &["batch edit", "edit several", "edit many", "multiple edits", "replace across", "bulk replace"]) {
        "code_edit"
    } else if any_in(t, &["files that contain", "but not", "files containing", "multi-pattern"]) {
        "code_search"
    } else if any_in(t, &["json value", "toml value", "config value", "dependencies of", "read key", "query json"]) {
        "code_query"
    } else if any_in(t, &["fetch url", "web page", "docs page", "fetch and index", "http://", "https://"]) {
        "fetch_and_index"
    } else if any_in(t, &["hotspot", "churn", "most changed"]) {
        "get_hotspots"
    } else if any_in(t, &["history of", "who changed", "when did", "blame"]) {
        "get_symbol_history"
    } else if any_in(t, &["cross-repo references", "cross-repository references", "references across repos"]) {
        "find_cross_repo_references"
    } else if t.contains("typed dependency") || t.contains("code graph") {
        "get_code_graph"
    } else if t.contains("test impact") || t.contains("impacted tests") {
        "get_test_impact"
    } else if any_in(t, &["lcov", "cobertura", "symbol coverage", "coverage report"]) {
        "get_symbol_coverage"
    } else if t.contains("ast pattern") || t.contains("structural match") {
        "find_structural_matches"
    } else if t.contains("index status") || t.contains("index freshness") {
        "index_status"
    } else if any_in(t, &["untested", "no tests", "test coverage", "missing tests"]) {
        "get_untested_symbols"
    } else if any_in(t, &["implementations", "implements", "subclasses of", "implementers"]) {
        "find_implementations"
    } else if any_in(t, &["hierarchy", "inherit", "base class", "superclass"]) {
        "get_class_hierarchy"
    } else if any_in(t, &["duplicate", "similar code", "copy-paste", "clone"]) {
        "find_similar_symbols"
    } else if any_in(t, &["symbol diff", "how did", "changed since"]) {
        "get_symbol_diff"
    } else if any_in(t, &["pr risk", "risk of", "review risk", "risky change"]) {
        "get_pr_risk_profile"
    } else if any_in(t, &["layer", "architecture rule", "boundary violation"]) {
        "get_layer_violations"
    } else if t.contains("rename") && any_in(t, &["scip", "compiler", "preview"]) {
        "preview_rename"
    } else if any_in(t, &["framework routes", "api routes", "route declarations"]) {
        "get_framework_routes"
    } else if t.contains("overlay") && any_in(t, &["fork", "branch"]) {
        "overlay_fork"
    } else if any_in(t, &["workspace", "monorepo", "packages in"]) {
        "list_workspaces"
    } else if t.contains("scip") {
        "import_scip"
    } else if any_in(t, &["sandbox", "archive", "log output"]) {
        "search_sandbox"
    } else if any_in(t, &["execute", "run command", "filter output"]) {
        "execute_filtered"
    } else if t.contains("rename") {
        "check_rename_safe"
    } else if any_in(t, &["delete", "remove symbol"]) {
        "check_delete_safe"
    } else if any_in(t, &["safe to edit", "edit safe", "safe to change"]) {
        "check_edit_safe"
    } else if any_in(t, &["dead code", "unused", "unreferenced"]) {
        "find_dead_code"
    } else if any_in(t, &["cycle", "circular"]) {
        "get_dependency_cycles"
    } else if any_in(t, &["diff", "changed", "uncommitted"]) {
        "get_changed_symbols"
    } else if any_in(t, &["importer", "imports", "who imports"]) {
        "find_importers"
    } else if any_in(t, &["caller", "callee", "call hierarchy", "call graph"]) {
        "get_call_hierarchy"
    } else if any_in(t, &["usage", "used", "reference"]) {
        "find_references"
    } else if any_in(t, &["blast", "impact"]) {
        "get_blast_radius"
    } else if any_in(t, &["outline", "structure", "map"]) {
        "get_repo_outline"
    } else if any_in(t, &["index", "scan"]) {
        "index_folder"
    } else {
        "search_symbols"
    }
}

pub fn route_payload(arguments: &Args) -> Value {
    let task = str_or_empty(arguments.get("task")).to_lowercase();
    let rec = route_action(&task);
    let hint = menu_entry(rec).map(|(a, _)| a).unwrap_or("{}");
    json!({"recommended_action": rec, "args_hint": hint})
}

/// `_handle_tool_call`: `Err` carries a Python `ValueError` message.
pub fn plan_tool_call(name: &str, arguments: &Args) -> Result<Plan, String> {
    match name {
        "menu" => Ok(Plan::Ready("menu".into(), menu_payload(arguments))),
        "route" => Ok(Plan::Ready("route".into(), route_payload(arguments))),
        "order" => {
            let act = str_or_empty(arguments.get("action"));
            let raw_args = match arguments.get("args") {
                None => Value::Object(Map::new()),
                Some(v) => coerce_arg(v, "object"),
            };
            let raw_args = if raw_args.is_null() { Value::Object(Map::new()) } else { raw_args };
            let Value::Object(args) = raw_args else {
                return Err("order.args must be an object".into());
            };
            let args = coerce_order_args(&args);
            if act == "menu" {
                return plan_tool_call("menu", &args);
            }
            if menu_entry(&act).is_none() {
                let names: Vec<&str> = MENU.iter().map(|(k, _, _)| *k).collect();
                let close = get_close_matches(&act, &names, 3, 0.5);
                let hint = if close.is_empty() { String::new() } else { format!(" Did you mean: {}?", close.join(", ")) };
                return Ok(Plan::Ready(
                    act.clone(),
                    json!({"error": format!("Unknown action `{act}`.{hint} Call `menu` to list actions.")}),
                ));
            }
            for key in ["limit", "token_budget", "start_line", "end_line", "depth"] {
                if let Some(v) = args.get(key) {
                    if !is_py_int(v) {
                        return Err("limit, token_budget, start_line, end_line and depth must be integers".into());
                    }
                }
            }
            for key in ["symbol_ids", "argv"] {
                if let Some(v) = args.get(key) {
                    let ok = matches!(v, Value::Array(a) if a.iter().all(|i| i.is_string()));
                    if !ok {
                        return Err(format!("{key} must be an array of strings"));
                    }
                }
            }
            Ok(Plan::Dispatch(act, args))
        }
        other => Ok(Plan::Dispatch(other.to_string(), arguments.clone())),
    }
}

/// Used by tests and the parity tool: dict-order-preserving menu snapshot.
#[allow(dead_code)]
pub fn menu_order() -> BTreeMap<usize, &'static str> {
    MENU.iter().enumerate().map(|(i, (k, _, _))| (i, *k)).collect()
}

#[cfg(test)]
mod tests {
    use super::*;

    fn args(v: Value) -> Args {
        v.as_object().cloned().unwrap()
    }

    #[test]
    fn close_matches_like_difflib() {
        let names: Vec<&str> = MENU.iter().map(|(k, _, _)| *k).collect();
        assert_eq!(get_close_matches("serch_symbols", &names, 3, 0.5)[0], "search_symbols");
        assert!(get_close_matches("zzzzzzzzqq", &names, 3, 0.5).is_empty());
    }

    #[test]
    fn coerce_matches_python() {
        assert_eq!(coerce_arg(&json!("12"), "integer"), json!(12));
        assert_eq!(coerce_arg(&json!(5.0), "integer"), json!(5));
        assert_eq!(coerce_arg(&json!("TRUE"), "boolean"), json!(true));
        assert_eq!(coerce_arg(&json!("a, b,,c"), "array"), json!(["a", "b", "c"]));
        assert_eq!(coerce_arg(&json!("{\"a\":1}"), "object"), json!({"a": 1}));
        assert_eq!(coerce_arg(&json!("[1,2]"), "array"), json!([1, 2]));
    }

    #[test]
    fn route_keywords() {
        assert_eq!(route_action("who imports foo"), "find_importers");
        assert_eq!(route_action("find the thing"), "search_symbols");
        assert_eq!(route_action("search_text"), "search_text");
    }

    #[test]
    fn order_validation() {
        let p = plan_tool_call("order", &args(json!({"action": "search_symbols", "args": {"limit": "x"}})));
        assert!(matches!(p, Err(ref e) if e.contains("must be integers")));
        let p = plan_tool_call("order", &args(json!({"action": "nope_action"}))).ok().unwrap();
        match p {
            Plan::Ready(_, v) => assert!(v["error"].as_str().unwrap().starts_with("Unknown action `nope_action`.")),
            _ => panic!("expected ready"),
        }
        assert!(plan_tool_call("order", &args(json!({"action": "list_repos", "args": "[1]"}))).is_err());
    }

    #[test]
    fn menu_pages() {
        let p = menu_payload(&args(json!({"query": "search"})));
        assert!(p["actions"].as_object().unwrap().len() <= 8);
        assert!(p["more"].is_number());
        let one = menu_payload(&args(json!({"query": "List_Repos"})));
        assert_eq!(one["actions"].as_object().unwrap().len(), 1);
    }
}
