//! Port of `format_mcp_response` / `format_graph_response` / `wire_format`
//! from `runtime/index_mcp.py` (text output must be byte-identical).
//!
//! `format_mcp_response` returns `None` for branches that still live in Python
//! modules (repo_atlas DSL, code_mode, index_analysis, web_fetch); the server
//! then falls back to the Python engine for the whole call.
use crate::menu::truthy;
use crate::pyjson::{self, py_str};
use serde_json::{Map, Value};

type Obj = Map<String, Value>;

const ATLAS_ACTIONS: &[&str] = &["repo_atlas", "module_surface", "hot_neighbors", "record_project_fact"];
const CODE_MODE_ACTIONS: &[&str] =
    &["run_script", "code_search", "code_edit", "code_query", "slice_file", "code_search_batch", "code_outline", "run_checks"];
const ANALYSIS_ACTIONS: &[&str] = &[
    "get_hotspots", "get_symbol_history", "get_untested_symbols", "get_class_hierarchy",
    "find_implementations", "find_similar_symbols", "get_symbol_diff", "get_pr_risk_profile",
    "get_layer_violations", "list_workspaces", "import_scip", "preview_rename", "get_framework_routes",
    "find_cross_repo_contracts", "get_code_graph", "get_test_impact", "get_symbol_coverage",
    "find_structural_matches", "find_cross_repo_references", "winnow_symbols",
];

/// `p.get(key, default)` rendered with Python `str()` semantics.
fn g(o: &Obj, key: &str, default: &str) -> String {
    match o.get(key) {
        Some(v) => py_str(v),
        None => default.to_string(),
    }
}

fn get_tr(o: &Obj, key: &str) -> bool {
    o.get(key).map(truthy).unwrap_or(false)
}

fn as_obj(v: &Value) -> Option<&Obj> {
    v.as_object()
}

fn list<'a>(o: &'a Obj, key: &str) -> Option<&'a Vec<Value>> {
    o.get(key).and_then(|v| v.as_array())
}

fn slice<'a>(o: &'a Obj, key: &str) -> &'a [Value] {
    list(o, key).map(|v| v.as_slice()).unwrap_or(&[])
}

fn int_of(v: Option<&Value>, default: i64) -> i64 {
    match v {
        Some(Value::Number(n)) => n.to_string().parse::<f64>().map(|f| f as i64).unwrap_or(default),
        Some(Value::Bool(b)) => *b as i64,
        _ => default,
    }
}

fn float_of(v: Option<&Value>) -> f64 {
    match v {
        Some(Value::Number(n)) => n.to_string().parse::<f64>().unwrap_or(0.0),
        Some(Value::Bool(b)) => *b as i64 as f64,
        Some(Value::String(s)) => s.trim().parse::<f64>().unwrap_or(0.0),
        _ => 0.0,
    }
}

// ---------------------------------------------------------------------------
// wire_format
// ---------------------------------------------------------------------------

fn find_list_key(p: &Obj) -> Option<&str> {
    for (k, v) in p {
        if let Value::Array(a) = v {
            if a.len() >= 2 && a.iter().all(|x| x.is_object()) {
                return Some(k);
            }
        }
    }
    None
}

fn clen(s: &str) -> usize {
    s.chars().count()
}

fn char_rfind(s: &str, pat: &str) -> Option<usize> {
    s.rfind(pat).map(|b| s[..b].chars().count())
}

fn char_prefix(s: &str, n: usize) -> String {
    s.chars().take(n).collect()
}

type Legend = Vec<(String, String)>;

fn intern_prefixes(rows: &[&Obj], cols: &[String]) -> (Legend, Legend) {
    let mut path_counts: Vec<(String, usize)> = Vec::new();
    let mut fqn_counts: Vec<(String, usize)> = Vec::new();
    fn bump(v: &mut Vec<(String, usize)>, k: String) {
        if let Some(e) = v.iter_mut().find(|(p, _)| *p == k) {
            e.1 += 1;
        } else {
            v.push((k, 1));
        }
    }
    for row in rows {
        for col in cols {
            let Some(Value::String(val)) = row.get(col) else { continue };
            if val.contains('/') || val.contains('\\') {
                let norm = val.replace('\\', "/");
                if let Some(idx) = char_rfind(&norm, "/") {
                    if idx > 2 {
                        bump(&mut path_counts, char_prefix(&norm, idx + 1));
                    }
                }
            } else if (val.contains("::") || val.contains('.')) && !val.contains(' ') {
                let sep = if val.contains("::") { "::" } else { "." };
                if let Some(idx) = char_rfind(val, sep) {
                    if idx > 2 {
                        bump(&mut fqn_counts, char_prefix(val, idx + clen(sep)));
                    }
                }
            }
        }
    }
    let build = |mut counts: Vec<(String, usize)>, sigil: char| -> Legend {
        counts.sort_by(|a, b| {
            let ka = -((a.1 * clen(&a.0)) as i64);
            let kb = -((b.1 * clen(&b.0)) as i64);
            ka.cmp(&kb).then_with(|| a.0.cmp(&b.0))
        });
        let mut legend = Vec::new();
        for (i, (pfx, cnt)) in counts.iter().enumerate() {
            let tag = format!("{sigil}{i}");
            let net = *cnt as i64 * (clen(pfx) as i64 - clen(&tag) as i64) - (clen(&tag) as i64 + 1 + clen(pfx) as i64 + 1);
            if *cnt >= 2 && net >= 4 {
                legend.push((pfx.clone(), tag));
            }
        }
        legend
    };
    (build(path_counts, '@'), build(fqn_counts, '$'))
}

fn escape_cell(val: Option<&Value>, path_legend: &Legend, fqn_legend: &Legend) -> String {
    let val = match val {
        None | Some(Value::Null) => return String::new(),
        Some(v) => v,
    };
    match val {
        Value::Bool(b) => return if *b { "true".into() } else { "false".into() },
        Value::Number(n) => return n.to_string(),
        Value::Array(_) | Value::Object(_) => return pyjson::dumps(val, pyjson::COMPACT_UTF8),
        _ => {}
    }
    let mut s = py_str(val);
    if s.starts_with('@') {
        s = format!("@{s}");
    } else if s.starts_with('$') {
        s = format!("${s}");
    }
    let norm = s.replace('\\', "/");
    for (pfx, tag) in path_legend {
        if norm.starts_with(pfx.as_str()) {
            return format!("{tag}{}", &norm[pfx.len()..]);
        }
    }
    for (pfx, tag) in fqn_legend {
        if s.starts_with(pfx.as_str()) {
            return format!("{tag}{}", &s[pfx.len()..]);
        }
    }
    s
}

/// Python `csv.writer(lineterminator="\n")` row with QUOTE_MINIMAL.
fn csv_row(cells: &[String], out: &mut String) {
    if cells.len() == 1 && cells[0].is_empty() {
        out.push_str("\"\"\n");
        return;
    }
    for (i, c) in cells.iter().enumerate() {
        if i > 0 {
            out.push(',');
        }
        if c.contains([',', '"', '\n', '\r']) {
            out.push('"');
            out.push_str(&c.replace('"', "\"\""));
            out.push('"');
        } else {
            out.push_str(c);
        }
    }
    out.push('\n');
}

fn raw_json(v: &Value) -> String {
    pyjson::dumps(v, pyjson::COMPACT_UTF8)
}

/// `encode_munch` (payload is a JSON object or array).
pub fn encode_munch(payload: &Value, min_savings_ratio: f64, force: bool) -> String {
    let raw = raw_json(payload);
    let (rows, scalars, list_key): (Vec<&Obj>, Vec<(&String, &Value)>, String) = match payload {
        Value::Array(a) => (a.iter().filter_map(as_obj).collect(), Vec::new(), "rows".to_string()),
        Value::Object(o) => match find_list_key(o) {
            Some(k) => (
                o[k].as_array().unwrap().iter().filter_map(as_obj).collect(),
                o.iter().filter(|(kk, _)| kk.as_str() != k).collect(),
                k.to_string(),
            ),
            None => (Vec::new(), o.iter().collect(), String::new()),
        },
        _ => return raw,
    };
    if rows.is_empty() {
        return raw;
    }
    let mut cols: Vec<String> = Vec::new();
    for r in &rows {
        for k in r.keys() {
            if !cols.contains(k) {
                cols.push(k.clone());
            }
        }
    }
    if cols.is_empty() {
        return raw;
    }
    let (path_legend, fqn_legend) = intern_prefixes(&rows, &cols);
    let mut lines: Vec<String> = vec!["#MUNCH/1".into()];
    for legend in [&path_legend, &fqn_legend] {
        let mut sorted: Vec<&(String, String)> = legend.iter().collect();
        sorted.sort_by(|a, b| a.1.cmp(&b.1));
        for (pfx, tag) in sorted {
            lines.push(format!("{tag}={pfx}"));
        }
    }
    let mut parts: Vec<String> = Vec::new();
    if !list_key.is_empty() {
        parts.push(format!("_list={list_key}"));
    }
    for (k, v) in scalars {
        let scalar = matches!(v, Value::String(_) | Value::Number(_) | Value::Bool(_) | Value::Null);
        let enc = if scalar { pyjson::dumps(v, pyjson::SPACED_UTF8) } else { pyjson::dumps(v, pyjson::COMPACT_UTF8) };
        parts.push(format!("{k}={enc}"));
    }
    if !parts.is_empty() {
        lines.push(parts.join(" "));
    }
    let mut buf = String::new();
    csv_row(&cols, &mut buf);
    for r in &rows {
        let cells: Vec<String> = cols.iter().map(|c| escape_cell(r.get(c), &path_legend, &fqn_legend)).collect();
        csv_row(&cells, &mut buf);
    }
    lines.push(buf.trim_end_matches('\n').to_string());
    let encoded = lines.join("\n");
    if !force {
        let savings = (clen(&raw) as f64 - clen(&encoded) as f64) / (clen(&raw).max(1) as f64);
        if savings < min_savings_ratio {
            return raw;
        }
    }
    encoded
}

fn gcx1_escape(v: Option<&Value>) -> String {
    let s = match v {
        None | Some(Value::Null) => return String::new(),
        Some(x @ (Value::Array(_) | Value::Object(_))) => pyjson::dumps(x, pyjson::COMPACT_UTF8),
        Some(x) => py_str(x),
    };
    s.replace('\\', "\\\\").replace('\t', "\\t").replace('\n', "\\n").replace('\r', "\\r")
}

fn encode_gcx1(tool: &str, rows: &[&Obj], meta: &[(&String, &Value)]) -> String {
    let mut cols: Vec<String> = Vec::new();
    for r in rows {
        for k in r.keys() {
            if !cols.contains(k) {
                cols.push(k.clone());
            }
        }
    }
    let meta_parts: Vec<String> =
        meta.iter().filter(|(_, v)| !v.is_null()).map(|(k, v)| format!("{k}={}", gcx1_escape(Some(v)))).collect();
    let mut header = format!("GCX1 tool={} fields={}", if tool.is_empty() { "result" } else { tool }, cols.join(","));
    if !meta_parts.is_empty() {
        header.push(' ');
        header.push_str(&meta_parts.join(" "));
    }
    let mut lines = vec![header];
    for r in rows {
        lines.push(cols.iter().map(|c| gcx1_escape(r.get(c))).collect::<Vec<_>>().join("\t"));
    }
    lines.join("\n")
}

/// `wire_format.encode_wire`.
pub fn encode_wire(action: &str, payload: &Value, fmt: &str) -> String {
    let mode = norm_mode(fmt);
    let raw = raw_json(payload);
    match mode.as_str() {
        "json" => raw,
        "munch" => encode_munch(payload, 0.0, true),
        "gcx1" => match payload {
            Value::Array(a) => {
                let rows: Vec<&Obj> = a.iter().filter_map(as_obj).collect();
                if rows.is_empty() { raw } else { encode_gcx1(action, &rows, &[]) }
            }
            Value::Object(o) => match find_list_key(o) {
                Some(lk) => {
                    let meta: Vec<(&String, &Value)> = o
                        .iter()
                        .filter(|(k, v)| k.as_str() != lk && matches!(v, Value::String(_) | Value::Number(_) | Value::Bool(_)))
                        .collect();
                    let rows: Vec<&Obj> = o[lk].as_array().unwrap().iter().filter_map(as_obj).collect();
                    encode_gcx1(action, &rows, &meta)
                }
                None => raw,
            },
            _ => raw,
        },
        _ => encode_munch(payload, 0.15, false),
    }
}

fn norm_mode(fmt: &str) -> String {
    let t = fmt.trim().to_lowercase();
    if t.is_empty() { "auto".to_string() } else { t }
}

// ---------------------------------------------------------------------------
// output_compressor.compact_file_list
// ---------------------------------------------------------------------------

pub fn compact_file_list(paths: &[String]) -> String {
    let clean: Vec<&str> = paths.iter().map(|p| p.trim()).filter(|p| !p.is_empty()).collect();
    if clean.len() < 4 {
        return clean.join("\n");
    }
    let flat = clean.join("\n");
    let mut groups: Vec<(String, Vec<String>)> = Vec::new();
    for raw in &clean {
        let norm = raw.replace('\\', "/");
        let (parent, name) = match norm.rsplit_once('/') {
            Some((p, n)) => (p.to_string(), n.to_string()),
            None => (String::new(), norm.clone()),
        };
        match groups.iter_mut().find(|(p, _)| *p == parent) {
            Some(g) => g.1.push(name),
            None => groups.push((parent, vec![name])),
        }
    }
    let mut lines: Vec<String> = Vec::new();
    for (parent, names) in &groups {
        if !parent.is_empty() && names.len() >= 2 {
            lines.push(format!("{parent}/: {}", names.join(", ")));
        } else if !parent.is_empty() {
            lines.push(format!("{parent}/{}", names[0]));
        } else {
            lines.extend(names.iter().cloned());
        }
    }
    let grouped = lines.join("\n");
    let (lg, lf) = (clen(&grouped), clen(&flat));
    if (lg as i64) < (lf as f64 * 0.95) as i64 && lf - lg >= 20 { grouped } else { flat }
}

// ---------------------------------------------------------------------------
// format_graph_response
// ---------------------------------------------------------------------------

fn fmt_lines(lines: &[Value], cap: usize) -> String {
    let shown: Vec<String> = lines.iter().take(cap).map(py_str).collect();
    let mut s = shown.join(",");
    if lines.len() > cap {
        s.push_str(&format!(",+{}", lines.len() - cap));
    }
    s
}

fn fmt_tree(nodes: &[Value], indent: usize, out: &mut Vec<String>) {
    for n in nodes {
        let Some(n) = as_obj(n) else { continue };
        out.push(format!("{}{} L{}", "  ".repeat(indent), g(n, "id", "None"), g(n, "line", "None")));
        if let Some(Value::Array(ch)) = n.get("children") {
            fmt_tree(ch, indent + 1, out);
        }
    }
}

fn join_strs(v: &[Value], n: usize) -> String {
    v.iter().take(n).map(py_str).collect::<Vec<_>>().join(", ")
}

pub fn format_graph_response(action: &str, p: &Obj) -> Option<String> {
    let repo = g(p, "repo", "");
    match action {
        "find_references" if list(p, "references").is_some() => {
            let refs = slice(p, "references");
            let total: usize = refs.iter().map(|r| r.get("lines").and_then(|l| l.as_array()).map_or(0, |l| l.len())).sum();
            let mut defs = join_strs(slice(p, "definitions"), 5);
            if defs.is_empty() {
                defs = "none indexed".into();
            }
            let mut lines = vec![format!(
                "repo={repo} symbol={} ({total} refs in {} files; def: {defs}):",
                g(p, "symbol", "None"),
                refs.len()
            )];
            if get_tr(p, "scip_symbol") {
                lines.push(format!("  SCIP: {}", g(p, "scip_symbol", "")));
            }
            for r in refs.iter().take(60) {
                let ls = r.get("lines").and_then(|l| l.as_array()).cloned().unwrap_or_default();
                lines.push(format!("  {}: {}", r.get("file").map(py_str).unwrap_or_default(), fmt_lines(&ls, 20)));
            }
            if refs.len() > 60 {
                lines.push(format!("  ... +{} files", refs.len() - 60));
            }
            Some(lines.join("\n"))
        }
        "find_importers" if list(p, "importers").is_some() => {
            let imp = slice(p, "importers");
            let mut tgt = join_strs(slice(p, "targets"), 5);
            if tgt.is_empty() {
                tgt = "no indexed file".into();
            }
            let mut lines = vec![format!("repo={repo} module={} -> {tgt} ({} importers):", g(p, "module", "None"), imp.len())];
            for i in imp.iter().take(80) {
                let file = i.get("file").map(py_str).unwrap_or_default();
                let m = i.get("match").map(py_str).unwrap_or_default();
                lines.push(if m == "exact" { format!("  {file}") } else { format!("  {file} [{m}]") });
            }
            Some(lines.join("\n"))
        }
        "get_call_hierarchy" if p.contains_key("callers") => {
            let callers = p["callers"].as_array().cloned().unwrap_or_default();
            let callees = slice(p, "callees");
            let mut lines = vec![format!(
                "repo={repo} symbol={} depth={}{}",
                g(p, "symbol", "None"),
                g(p, "depth", "None"),
                if get_tr(p, "truncated") { " (truncated)" } else { "" }
            )];
            if get_tr(p, "also") {
                lines.push(format!("also named: {}", join_strs(slice(p, "also"), 5)));
            }
            lines.push(if !callers.is_empty() { format!("callers ({}):", callers.len()) } else { "callers: none".into() });
            fmt_tree(&callers, 1, &mut lines);
            lines.push(if !callees.is_empty() { format!("callees ({}):", callees.len()) } else { "callees: none".into() });
            fmt_tree(callees, 1, &mut lines);
            Some(lines.join("\n"))
        }
        "check_edit_safe" | "check_delete_safe" | "check_rename_safe" if p.contains_key("verdict") => {
            let mut target = g(p, "symbol", "");
            if get_tr(p, "new_name") {
                target.push_str(&format!(" -> {}", g(p, "new_name", "")));
            }
            let kind = &action[6..action.len() - 5];
            let mut lines = vec![format!("{}: {kind} {target} — {}", g(p, "verdict", ""), g(p, "reason", ""))];
            for a in slice(p, "affected_files") {
                let Some(a) = as_obj(a) else { continue };
                let mut tags = Vec::new();
                if get_tr(a, "defines") {
                    tags.push("def");
                }
                if get_tr(a, "importer") {
                    tags.push("imp");
                }
                lines.push(format!(
                    "  {} ({} refs){}",
                    g(a, "file", ""),
                    g(a, "refs", "None"),
                    if tags.is_empty() { String::new() } else { format!(" [{}]", tags.join(",")) }
                ));
            }
            Some(lines.join("\n"))
        }
        "get_changed_symbols" if list(p, "files").is_some() => {
            let files = slice(p, "files");
            let n_syms: usize = files.iter().map(|f| f.get("symbols").and_then(|s| s.as_array()).map_or(0, |s| s.len())).sum();
            let mut lines = vec![format!("repo={repo} diff={} ({} files, {n_syms} symbols):", g(p, "ref", "None"), files.len())];
            for f in files {
                let Some(f) = as_obj(f) else { continue };
                let status = g(f, "status", "");
                lines.push(format!("{}{}:", g(f, "file", ""), if status == "modified" { String::new() } else { format!(" [{status}]") }));
                for s in slice(f, "symbols") {
                    let Some(s) = as_obj(s) else { continue };
                    let extra = if int_of(s.get("hunks"), 1) > 1 { format!(" ({} hunks)", g(s, "hunks", "")) } else { String::new() };
                    lines.push(format!("  {} L{}-{}{extra}", g(s, "id", ""), g(s, "start_line", ""), g(s, "end_line", "")));
                }
                for ml in slice(f, "module_level") {
                    let pair = ml.as_array().cloned().unwrap_or_default();
                    let lo = pair.first().map(py_str).unwrap_or_default();
                    let hi = pair.get(1).map(py_str).unwrap_or_default();
                    lines.push(format!("  module-level L{lo}{}", if hi != lo { format!("-{hi}") } else { String::new() }));
                }
            }
            Some(lines.join("\n"))
        }
        "find_dead_code" if list(p, "candidates").is_some() => {
            let c = slice(p, "candidates");
            let total_s = p.get("total").map(py_str).unwrap_or_else(|| c.len().to_string());
            let mut lines = vec![format!("repo={repo} ({total_s} unreferenced symbols; name-based, dynamic use not seen):")];
            for d in c.iter().filter_map(as_obj) {
                lines.push(format!("  {} L{}-{} {}", g(d, "id", ""), g(d, "start_line", ""), g(d, "end_line", ""), g(d, "kind", "")));
            }
            let total0 = int_of(p.get("total"), 0);
            if total0 > c.len() as i64 {
                lines.push(format!("  ... +{} more (raise `limit`)", total0 - c.len() as i64));
            }
            Some(lines.join("\n"))
        }
        "get_dependency_cycles" if list(p, "cycles").is_some() => {
            let cyc = slice(p, "cycles");
            let edges = g(p, "edges", "0");
            if cyc.is_empty() {
                return Some(format!("repo={repo} no import cycles ({edges} resolved edges)."));
            }
            let mut lines = vec![format!("repo={repo} {} import cycle(s) ({edges} resolved edges):", cyc.len())];
            for c in cyc.iter().filter_map(as_obj) {
                let path: Vec<String> = slice(c, "cycle").iter().map(py_str).collect();
                lines.push(format!("  [{} files] {}", g(c, "files", ""), path.join(" -> ")));
            }
            Some(lines.join("\n"))
        }
        "purge_sandbox" if p.contains_key("deleted") => {
            let ids = join_strs(slice(p, "ids"), 10);
            Some(format!(
                "Purged {} archive(s), {} raw sidecar(s){}",
                g(p, "deleted", ""),
                g(p, "raw_deleted", "0"),
                if ids.is_empty() { ".".to_string() } else { format!(": {ids}") }
            ))
        }
        _ => None,
    }
}

// ---------------------------------------------------------------------------
// HUD summary
// ---------------------------------------------------------------------------

fn hud_t(n: Option<&Value>) -> String {
    let v = if n.is_some_and(truthy) { float_of(n).trunc() as i64 } else { 0 };
    let f = v as f64;
    if f >= 1e6 {
        format!("{:.1}M", f / 1e6)
    } else if f >= 1e3 {
        format!("{:.1}k", f / 1e3)
    } else {
        v.to_string()
    }
}

fn hud_u(n: Option<&Value>) -> String {
    let v = float_of(n);
    if v >= 100.0 {
        format!("${v:.0}")
    } else if v >= 1.0 {
        format!("${v:.2}")
    } else {
        format!("${v:.3}")
    }
}

pub fn hud_summary_text(data: &Obj) -> String {
    let obj_or_empty = |k: &str| -> Obj {
        match data.get(k) {
            Some(v) if truthy(v) => v.as_object().cloned().unwrap_or_default(),
            _ => Obj::new(),
        }
    };
    let s = obj_or_empty("session");
    let lt = obj_or_empty("lifetime");
    let version = data.get("version").map(py_str).unwrap_or_else(|| crate::menu_data::SERVER_VERSION.to_string());
    let mut parts = vec![format!("Terser HUD (v{version}):")];
    if get_tr(&s, "session_id") {
        let cost = match s.get("saved_usd") {
            Some(v) if !v.is_null() => format!(" ({} est.)", hud_u(Some(v))),
            _ => String::new(),
        };
        parts.push(format!("saved {}{cost} this session", hud_t(s.get("saved_tok"))));
    }
    if matches!(s.get("cost_usd"), Some(v) if !v.is_null()) {
        parts.push(format!("est. cost {}", hud_u(s.get("cost_usd"))));
    }
    if matches!(s.get("ctx_fill"), Some(v) if !v.is_null()) {
        parts.push(format!("ctx {}%", (float_of(s.get("ctx_fill")) * 100.0).round_ties_even() as i64));
    }
    if let Some(Value::Object(gr)) = s.get("grade") {
        parts.push(format!("grade {}", g(gr, "letter", "-")));
    }
    parts.push(format!("{} saved in retained records", hud_t(lt.get("saved_tok"))));
    parts.join(" · ")
}

// ---------------------------------------------------------------------------
// _compact_source_batch
// ---------------------------------------------------------------------------

pub fn compact_source_batch(symbols: &[Value]) -> Vec<String> {
    type Key = (String, String);
    let mut files: Vec<(Key, std::collections::BTreeMap<i64, String>)> = Vec::new();
    let mut mapping: Vec<String> = Vec::new();
    for symbol in symbols {
        let Some(sym) = as_obj(symbol) else { return Vec::new() };
        if get_tr(sym, "error") {
            mapping.push(format!("Error: {}", g(sym, "error", "")));
            continue;
        }
        let rev = match sym.get("_revision") {
            Some(v) if truthy(v) => py_str(v),
            _ => return Vec::new(),
        };
        let Some(Value::String(source)) = sym.get("source") else { return Vec::new() };
        let (Some(file), Some(start), Some(end)) = (sym.get("file"), sym.get("start_line"), sym.get("end_line")) else {
            return Vec::new();
        };
        let (file, start, end) = (py_str(file), int_of(Some(start), 0), int_of(Some(end), 0));
        let key = (file.clone(), rev);
        let idx = match files.iter().position(|(k, _)| *k == key) {
            Some(i) => i,
            None => {
                files.push((key, Default::default()));
                files.len() - 1
            }
        };
        let src: Vec<&str> = source.split('\n').collect();
        if src.len() as i64 != end - start + 1 {
            return Vec::new();
        }
        for (off, line) in src.iter().enumerate() {
            let number = start + off as i64;
            let prefix = format!("{number}: ");
            let Some(body) = line.strip_prefix(prefix.as_str()) else { return Vec::new() };
            let slot = files[idx].1.entry(number).or_insert_with(|| body.to_string());
            if slot != body {
                return Vec::new();
            }
        }
        mapping.push(format!("{} ({file} L{start}-{end})", g(sym, "id", "None")));
    }
    let distinct: std::collections::BTreeSet<&String> = files.iter().map(|((f, _), _)| f).collect();
    if files.is_empty() || distinct.len() != files.len() {
        return Vec::new();
    }
    let mut blocks = vec!["Symbols (file and inclusive line range):".to_string()];
    blocks.extend(mapping);
    for ((file, _), lines) in &files {
        let (mut start, mut end) = (0i64, 0i64);
        let mut body: Vec<&str> = Vec::new();
        for (number, line) in lines {
            if *number != end + 1 || body.is_empty() {
                if !body.is_empty() {
                    blocks.push(format!("--- {file} L{start}-{end} ---\n{}", body.join("\n")));
                }
                start = *number;
                body = Vec::new();
            }
            end = *number;
            body.push(line);
        }
        if !body.is_empty() {
            blocks.push(format!("--- {file} L{start}-{end} ---\n{}", body.join("\n")));
        }
    }
    blocks
}

// ---------------------------------------------------------------------------
// format_mcp_response
// ---------------------------------------------------------------------------

fn sym_line(s: &Obj) -> String {
    let doc = if get_tr(s, "doc") { format!(" # {}", g(s, "doc", "")) } else { String::new() };
    format!("{} | L{}-{} | {}{doc}", g(s, "id", "None"), g(s, "start_line", "None"), g(s, "end_line", "None"), g(s, "signature", ""))
}

/// Returns `None` when the response needs a Python-only formatter.
pub fn format_mcp_response(action: &str, payload: &Value, revision: bool, fmt: &str) -> Option<String> {
    let Some(p) = payload.as_object().filter(|o| !o.contains_key("error")) else {
        return Some(pyjson::dumps(payload, pyjson::COMPACT));
    };
    let mode = norm_mode(fmt);
    if mode == "json" {
        return Some(pyjson::dumps(payload, pyjson::COMPACT));
    }
    if mode == "munch" || mode == "gcx1" {
        return Some(encode_wire(action, payload, &mode));
    }
    if ATLAS_ACTIONS.contains(&action) && action != "record_project_fact" {
        return None;
    }
    if action == "get_code_graph" && list(p, "edges").is_some() {
        return None;
    }
    if let Some(t) = format_graph_response(action, p) {
        return Some(t);
    }
    if CODE_MODE_ACTIONS.contains(&action) || ANALYSIS_ACTIONS.contains(&action) {
        return None;
    }
    let repo = || g(p, "repo", "");

    if action == "search_symbols" {
        if let Some(matches) = list(p, "matches") {
            let meta = p.get("_meta").and_then(|m| m.as_object()).cloned().unwrap_or_default();
            let verdict = meta.get("verdict").filter(|v| truthy(v)).map(py_str).unwrap_or_default();
            let mut warn = String::new();
            if verdict == "degraded" || verdict == "low_confidence" || get_tr(&meta, "truncated") || get_tr(&meta, "size_withheld") {
                let v = if verdict.is_empty() { "degraded".to_string() } else { verdict.clone() };
                warn = format!(" [verdict={v}, conf={}]", g(&meta, "confidence", "0"));
            }
            if matches.is_empty() {
                return Some(format!("repo={} matches=0{warn}", repo()));
            }
            let mut lines = vec![format!("repo={} ({} matches{warn}):", repo(), matches.len())];
            lines.extend(matches.iter().filter_map(as_obj).map(sym_line));
            return Some(lines.join("\n"));
        }
    }
    if action == "get_file_outline" {
        if let Some(syms) = list(p, "symbols") {
            let mut lines = vec![format!("file={} ({} symbols):", g(p, "file", ""), syms.len())];
            lines.extend(syms.iter().filter_map(as_obj).map(sym_line));
            return Some(lines.join("\n"));
        }
    }
    if action == "search_text" {
        if let Some(matches) = list(p, "matches") {
            if matches.is_empty() {
                return Some(format!("repo={} matches=0", repo()));
            }
            let mut grouped: Vec<(String, Vec<String>)> = Vec::new();
            for m in matches.iter().filter_map(as_obj) {
                let file = m.get("file").map(py_str).unwrap_or_default();
                let hit = format!("  {}: {}", g(m, "line", "None"), g(m, "text", ""));
                match grouped.iter_mut().find(|(f, _)| *f == file) {
                    Some(gr) => gr.1.push(hit),
                    None => grouped.push((file, vec![hit])),
                }
            }
            let trunc = get_tr(p, "truncated");
            let mut lines = vec![format!("repo={} ({} hits{}):", repo(), matches.len(), if trunc { " truncated" } else { "" })];
            for (f, hits) in grouped {
                lines.push(format!("{f}:"));
                lines.extend(hits);
            }
            if trunc {
                lines.push("Narrow with `path` or `glob`, or raise `limit` up to 100.".into());
            }
            return Some(lines.join("\n"));
        }
    }
    if action == "hud" {
        return Some(hud_summary_text(p));
    }
    if action == "get_blast_radius" {
        if let Some(imp) = list(p, "impacted_files") {
            let mut lines = vec![format!("repo={} symbol={} ({} files):", repo(), g(p, "symbol", ""), imp.len())];
            for item in imp.iter().filter_map(as_obj) {
                let mut tags = Vec::new();
                if get_tr(item, "defines") {
                    tags.push("def");
                }
                if get_tr(item, "importer") {
                    tags.push("imp");
                }
                let tag_s = if tags.is_empty() { String::new() } else { format!(" [{}]", tags.join(",")) };
                lines.push(format!("  {} ({} refs){tag_s}", g(item, "file", "None"), g(item, "references", "None")));
            }
            return Some(lines.join("\n"));
        }
    }
    if action == "get_file_tree" {
        if let Some(files) = list(p, "files") {
            let files: Vec<String> = files.iter().map(py_str).collect();
            return Some(format!("repo={} ({} files):\n{}", repo(), files.len(), compact_file_list(&files)));
        }
    }
    if action == "get_symbol_source" {
        if let Some(Value::String(src)) = p.get("source") {
            let stamp = if revision && get_tr(p, "_revision") { format!(" [rev={}]", g(p, "_revision", "")) } else { String::new() };
            return Some(format!(
                "{} ({} L{}-{}){stamp}:\n{src}",
                g(p, "id", "None"),
                g(p, "file", "None"),
                g(p, "start_line", "None"),
                g(p, "end_line", "None")
            ));
        }
    }
    if action == "get_symbols" || action == "assemble_task_context" {
        if let Some(symbols) = list(p, "symbols") {
            let mut blocks: Vec<String> = Vec::new();
            if action == "assemble_task_context" {
                blocks.push(format!("repo={} (~{} tok, {} symbols):", repo(), g(p, "approx_tokens", "0"), symbols.len()));
                for r in slice(p, "deferred").iter().filter_map(as_obj) {
                    blocks.push(format!(
                        "  Use ranged source for {} ({} L{}-{}).",
                        g(r, "id", "None"),
                        g(r, "file", "None"),
                        g(r, "start_line", "None"),
                        g(r, "end_line", "None")
                    ));
                }
            }
            for s in symbols.iter().filter_map(as_obj) {
                if let Some(Value::String(src)) = s.get("source") {
                    blocks.push(format!(
                        "--- {} ({} L{}-{}) ---\n{src}",
                        g(s, "id", "None"),
                        g(s, "file", "None"),
                        g(s, "start_line", "None"),
                        g(s, "end_line", "None")
                    ));
                } else if get_tr(s, "error") {
                    blocks.push(g(s, "error", ""));
                }
            }
            if !blocks.is_empty() {
                let full = blocks.join("\n");
                let mut packed = if symbols.is_empty() { Vec::new() } else { compact_source_batch(symbols) };
                if !packed.is_empty() {
                    if action == "assemble_task_context" {
                        packed.insert(0, format!("repo={} ({} symbols):", repo(), symbols.len()));
                    }
                    let compact = packed.join("\n");
                    if clen(&compact) < clen(&full) {
                        return Some(compact);
                    }
                }
                return Some(full);
            }
        }
    }
    if action == "search_sandbox" {
        if let Some(Value::String(r)) = p.get("result") {
            return Some(r.clone());
        }
    }
    if action == "expand_sandbox" {
        if let Some(Value::String(c)) = p.get("content") {
            return Some(format!("[Terser Sandbox `{}`]\n{c}", g(p, "archive_id", "")));
        }
    }
    if action == "get_repo_outline" {
        if let Some(outline) = list(p, "outline") {
            let header = format!("repo={} ({} files, {} symbols):", repo(), g(p, "files", "0"), g(p, "symbols", "0"));
            let body = if outline.is_empty() {
                " (empty)".to_string()
            } else {
                format!("\n{}", outline.iter().map(py_str).collect::<Vec<_>>().join("\n"))
            };
            return Some(header + &body);
        }
    }
    if action == "list_repos" {
        if let Some(repos) = list(p, "repos") {
            if repos.is_empty() {
                return Some("No indexed repositories.".into());
            }
            let mut lines = vec![format!("Indexed repositories ({}):", repos.len())];
            for r in repos.iter().filter_map(as_obj) {
                lines.push(format!(
                    "  {} ({} files, {} symbols) -> {}",
                    g(r, "repo", ""),
                    g(r, "files", "0"),
                    g(r, "symbols", "0"),
                    g(r, "source_root", "")
                ));
            }
            return Some(lines.join("\n"));
        }
    }
    if action == "menu" {
        if let Some(Value::Object(actions)) = p.get("actions") {
            let mut lines = vec![format!("Terser index actions ({}):", actions.len())];
            for (k, v) in actions {
                if let Some(v) = as_obj(v) {
                    lines.push(format!("  {k} {} — {}", g(v, "args", "{}"), g(v, "desc", "")));
                }
            }
            if get_tr(p, "more") {
                lines.push(format!("{} more matches. Narrow `query` or use `offset`.", g(p, "more", "")));
            }
            return Some(lines.join("\n"));
        }
    }
    if action == "execute_batch" && p.contains_key("batch") {
        return Some(g(p, "batch", ""));
    }
    if action == "fetch_and_index" && p.contains_key("outline") {
        return None;
    }
    if action == "execute_filtered" && p.contains_key("returncode") {
        let mut head = format!(
            "exit={} filtered={} raw_bytes={}",
            g(p, "returncode", "0"),
            g(p, "filtered", "False"),
            g(p, "raw_bytes", "0")
        );
        if get_tr(p, "archive_id") {
            head.push_str(&format!(" archive_id={}", g(p, "archive_id", "")));
        }
        let mut parts = vec![head];
        let stdout = p.get("output").or_else(|| p.get("stdout"));
        if let Some(v) = stdout.filter(|v| truthy(v)) {
            parts.push(py_str(v));
        }
        if get_tr(p, "stderr") {
            parts.push(format!("--- stderr ---\n{}", g(p, "stderr", "")));
        }
        return Some(parts.join("\n"));
    }
    Some(encode_wire(action, payload, "auto"))
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    fn fmt(action: &str, p: Value) -> String {
        format_mcp_response(action, &p, false, "auto").unwrap()
    }

    #[test]
    fn error_payload_is_compact_ascii_json() {
        assert_eq!(fmt("x", json!({"error": "é"})), r#"{"error":"\u00e9"}"#);
    }

    #[test]
    fn search_symbols_lines() {
        let out = fmt(
            "search_symbols",
            json!({"repo": "r", "matches": [{"id": "a.py::f", "start_line": 1, "end_line": 3, "signature": "def f()", "doc": "d"}]}),
        );
        assert_eq!(out, "repo=r (1 matches):\na.py::f | L1-3 | def f() # d");
    }

    #[test]
    fn menu_text() {
        let out = fmt("menu", json!({"actions": {"a": {"args": "{}", "desc": "x"}}, "more": 2}));
        assert_eq!(out, "Terser index actions (1):\n  a {} — x\n2 more matches. Narrow `query` or use `offset`.");
    }

    #[test]
    fn graph_refs() {
        let out = fmt(
            "find_references",
            json!({"repo": "r", "symbol": "s", "references": [{"file": "a.py", "lines": [1, 2]}], "definitions": []}),
        );
        assert_eq!(out, "repo=r symbol=s (2 refs in 1 files; def: none indexed):\n  a.py: 1,2");
    }

    #[test]
    fn munch_falls_back_to_json_when_small() {
        assert_eq!(fmt("index_folder", json!({"k": 1})), r#"{"k":1}"#);
    }

    #[test]
    fn python_only_formatters_signal_fallback() {
        assert!(format_mcp_response("run_script", &json!({"a": 1}), false, "auto").is_none());
    }
}
