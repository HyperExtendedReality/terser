//! stdio JSON-RPC loop: port of `_serve_stdio` / `_handle_request` / `_rpc_error`
//! from `runtime/index_mcp.py`.
//!
//! The handshake, `ping`, `tools/list`, `resources/*`, and the `menu`/`route`
//! tools (plus unknown-action errors) are answered natively and never start
//! Python. A `tools/call` for an action with a native handler runs in-process;
//! everything else is forwarded verbatim to the lazily spawned Python engine.
use crate::engine::{self, Engine};
use crate::format;
use crate::menu::{self, Plan};
use crate::menu_data;
use crate::pyjson::{self, py_str};
use crate::registry::{Args, Registry};
use serde_json::{json, Map, Value};
use std::io::{BufRead, Write};
use std::sync::OnceLock;

const MINIMAL_DROP_KEYS: &[&str] = &[
    "minimum", "maximum", "exclusiveMinimum", "exclusiveMaximum", "minItems", "maxItems",
    "minLength", "maxLength", "pattern", "additionalProperties", "$schema", "title",
];
const HUD_TOOLS: &[&str] = &["terser_hud", "terser_hud_snapshot", "terser_hud_set_config"];
const IDENTITY_URI: &str = "terser://runtime/identity";

pub struct Server {
    registry: Registry,
    engine: Option<Engine>,
    client_params: Value,
    schema_minimal_flag: bool,
    instance_id: String,
}

pub fn rpc_error(id: Value, code: i32, message: &str) -> Value {
    json!({"jsonrpc": "2.0", "id": id, "error": {"code": code, "message": message}})
}

fn strip_schema_for_minimal(v: &Value) -> Value {
    match v {
        Value::Array(a) => Value::Array(a.iter().map(strip_schema_for_minimal).collect()),
        Value::Object(o) => {
            let mut out = Map::new();
            for (k, x) in o {
                if MINIMAL_DROP_KEYS.contains(&k.as_str()) {
                    continue;
                }
                if k == "properties" {
                    if let Value::Object(props) = x {
                        out.insert(k.clone(), Value::Object(props.iter().map(|(pk, pv)| (pk.clone(), strip_schema_for_minimal(pv))).collect()));
                        continue;
                    }
                }
                out.insert(k.clone(), strip_schema_for_minimal(x));
            }
            Value::Object(out)
        }
        other => other.clone(),
    }
}

fn base_tools() -> &'static (Vec<Value>, Vec<Value>) {
    static TOOLS: OnceLock<(Vec<Value>, Vec<Value>)> = OnceLock::new();
    TOOLS.get_or_init(|| {
        let parse = |s: &str| serde_json::from_str::<Vec<Value>>(s).expect("embedded tool schema");
        (parse(menu_data::TOOLS_JSON), parse(menu_data::APP_TOOLS_JSON))
    })
}

fn env_lower(name: &str) -> String {
    std::env::var(name).unwrap_or_default().trim().to_lowercase()
}

fn mcp_apps_enabled() -> bool {
    env_lower("TERSER_CLIENT_ID") == "antigravity" || matches!(env_lower("TERSER_MCP_APP").as_str(), "1" | "true" | "yes")
}

/// `_is_zero`-style check for `payload.get("returncode", 0) != 0`.
fn differs_from_zero(v: Option<&Value>) -> bool {
    match v {
        None => false,
        Some(Value::Null) => true,
        Some(Value::Bool(b)) => *b,
        Some(Value::Number(n)) => n.as_f64().map(|f| f != 0.0).unwrap_or(true),
        Some(_) => true,
    }
}

fn valid_id(id: &Value) -> bool {
    match id {
        Value::Null | Value::String(_) => true,
        Value::Number(_) => menu::is_py_int(id),
        _ => false,
    }
}

fn type_ok(v: &Value, kind: &str) -> bool {
    match kind {
        "string" => v.is_string(),
        "integer" => menu::is_py_int(v),
        "object" => v.is_object(),
        "boolean" => v.is_boolean(),
        _ => false,
    }
}

fn random_hex32() -> String {
    use sha2::{Digest, Sha256};
    let nanos = std::time::SystemTime::now().duration_since(std::time::UNIX_EPOCH).map(|d| d.as_nanos()).unwrap_or(0);
    let marker = 0u8;
    let mut h = Sha256::new();
    h.update(nanos.to_le_bytes());
    h.update(std::process::id().to_le_bytes());
    h.update((&marker as *const u8 as usize).to_le_bytes());
    let d = h.finalize();
    let mut bytes = [0u8; 16];
    bytes.copy_from_slice(&d[..16]);
    bytes[6] = (bytes[6] & 0x0f) | 0x40;
    bytes[8] = (bytes[8] & 0x3f) | 0x80;
    bytes.iter().map(|b| format!("{b:02x}")).collect()
}

/// `detect_corrupted_mcp_args`.
fn detect_corrupted_args(tool_name: &str, arguments: &Args) -> Option<String> {
    let type_name = |v: &Value| if v.is_null() { "NoneType" } else { "bool" };
    for key in ["args", "updates"] {
        if let Some(v) = arguments.get(key) {
            if v.is_null() || v.is_boolean() {
                return Some(format!(
                    "[Terser] Argument serialization corrupted by host (`{tool_name}.{key}` arrived as {}). Do NOT retry the exact same MCP payload; pass `{key}` as a JSON string or fall back to parallel built-in tools / `terse index` CLI.",
                    type_name(v)
                ));
            }
        }
    }
    let inner = if tool_name == "order" { arguments.get("args").and_then(|a| a.as_object()).unwrap_or(arguments) } else { arguments };
    let act = {
        let a = menu::str_or_empty(arguments.get("action"));
        if a.is_empty() { tool_name.to_string() } else { a }
    };
    for key in ["edits", "queries", "checks", "symbol_ids", "argv", "files", "items"] {
        if let Some(v) = inner.get(key) {
            if v.is_null() || v.is_boolean() {
                return Some(format!(
                    "[Terser] Nested array `{act}.{key}` collapsed to {} by host bridge. Do NOT retry the same payload; use built-in tools or `terse index` CLI.",
                    type_name(v)
                ));
            }
            if matches!(act.as_str(), "code_edit" | "code_search_batch" | "run_checks") && v.as_array().is_some_and(|a| a.is_empty()) {
                return Some(format!(
                    "[Terser] Nested array `{act}.{key}` collapsed to empty `[]`. Do NOT retry the same MCP call; use parallel built-in tools or `terse index` CLI."
                ));
            }
        }
    }
    None
}

impl Server {
    pub fn new(registry: Registry, schema_minimal_flag: bool) -> Server {
        Server { registry, engine: None, client_params: json!({}), schema_minimal_flag, instance_id: random_hex32() }
    }

    fn active_tools(&self) -> Vec<Value> {
        let (core, app) = base_tools();
        let mut tools: Vec<Value> = core.clone();
        if mcp_apps_enabled() {
            tools.extend(app.iter().cloned());
        }
        let minimal = self.schema_minimal_flag || env_lower("TERSER_SCHEMA_COMPAT") == "minimal";
        if !minimal {
            return tools;
        }
        tools
            .into_iter()
            .map(|mut t| {
                if let Some(o) = t.as_object_mut() {
                    let schema = o.get("inputSchema").map(strip_schema_for_minimal).unwrap_or_else(|| json!({}));
                    o.insert("inputSchema".into(), schema);
                }
                t
            })
            .collect()
    }

    // -- Python engine ------------------------------------------------------

    fn engine_args(&self) -> Vec<String> {
        if self.schema_minimal_flag { vec!["--schema-compat=minimal".to_string()] } else { Vec::new() }
    }

    /// Forward a request to the Python engine (spawning it on first use) and
    /// return the reply message with the client's id restored.
    fn forward(&mut self, req_id: &Value, method: &str, params: &Value) -> Value {
        for attempt in 0..2 {
            if self.engine.as_mut().is_some_and(|e| !e.is_alive()) {
                self.engine = None;
            }
            if self.engine.is_none() {
                let Some(script) = engine::find_engine_script() else {
                    return rpc_error(req_id.clone(), engine::ERR_ENGINE, "Terser Python engine not found (set TERSER_ENGINE)");
                };
                match Engine::spawn(&script, &self.client_params, &self.engine_args()) {
                    Ok(e) => self.engine = Some(e),
                    Err(err) => {
                        eprintln!("terser-mcp: {err}");
                        return rpc_error(req_id.clone(), engine::ERR_ENGINE, "Terser Python engine unavailable");
                    }
                }
            }
            match self.engine.as_mut().unwrap().forward(method, params) {
                Ok(mut reply) => {
                    reply["id"] = req_id.clone();
                    return reply;
                }
                Err(err) => {
                    eprintln!("terser-mcp: engine error: {err}");
                    self.engine = None;
                    if attempt == 1 {
                        return rpc_error(req_id.clone(), engine::ERR_ENGINE, "Internal index error");
                    }
                }
            }
        }
        rpc_error(req_id.clone(), engine::ERR_ENGINE, "Internal index error")
    }

    // -- request handling ---------------------------------------------------

    pub fn handle_request(&mut self, req: &Value) -> Option<Value> {
        let Some(obj) = req.as_object() else { return Some(rpc_error(Value::Null, -32600, "Invalid request")) };
        let method = match obj.get("method") {
            Some(Value::String(m)) if obj.get("jsonrpc").and_then(|j| j.as_str()) == Some("2.0") => m.clone(),
            _ => return Some(rpc_error(Value::Null, -32600, "Invalid request")),
        };
        let req_id = obj.get("id")?.clone(); // notifications never get a response
        if !valid_id(&req_id) {
            return Some(rpc_error(Value::Null, -32600, "Invalid request id"));
        }
        let params = match obj.get("params") {
            None => Value::Object(Map::new()),
            Some(p @ Value::Object(_)) => p.clone(),
            Some(_) => return Some(rpc_error(req_id, -32602, "params must be an object")),
        };
        let ok = |result: Value| Some(json!({"jsonrpc": "2.0", "id": req_id, "result": result}));
        match method.as_str() {
            "initialize" => {
                self.client_params = params.clone();
                let requested = params.get("protocolVersion").and_then(|v| v.as_str());
                let version = match requested {
                    Some(v @ ("2025-11-25" | "2025-06-18" | "2025-03-26")) => v,
                    _ => menu_data::PROTOCOL_VERSION,
                };
                ok(json!({
                    "protocolVersion": version,
                    "capabilities": {"tools": {}, "resources": {}},
                    "serverInfo": {"name": menu_data::SERVER_NAME, "version": menu_data::SERVER_VERSION},
                }))
            }
            "tools/list" => ok(json!({"tools": self.active_tools()})),
            "resources/list" => {
                let mut resources: Vec<Value> = Vec::new();
                if mcp_apps_enabled() {
                    resources.push(json!({
                        "uri": menu_data::HUD_APP_URI,
                        "name": "Terser HUD",
                        "description": "Live Terser token savings, API usage, costs, quality grade, router, and engine controls.",
                        "mimeType": menu_data::HUD_APP_MIME,
                        "_meta": serde_json::from_str::<Value>(menu_data::HUD_APP_META_JSON).unwrap_or(Value::Null),
                    }));
                }
                resources.push(json!({
                    "uri": IDENTITY_URI,
                    "name": "Terser runtime identity",
                    "description": "Privacy-preserving process identity for diagnosing restarts.",
                    "mimeType": "application/json",
                }));
                ok(json!({"resources": resources}))
            }
            "resources/read" => Some(self.resources_read(&req_id, &params)),
            "tools/call" => Some(self.tools_call(&req_id, &params)),
            "ping" => ok(json!({})),
            _ => Some(rpc_error(req_id, -32601, &format!("Method not found: {method}"))),
        }
    }

    fn identity_json(&self) -> String {
        let v = json!({
            "schema_version": 1, "product": menu_data::SERVER_NAME, "version": menu_data::SERVER_VERSION,
            "transport": "stdio", "instance_id": self.instance_id, "started_at": null
        });
        pyjson::dumps(&v, pyjson::WIRE)
    }

    fn resources_read(&self, req_id: &Value, params: &Value) -> Value {
        let uri = params.get("uri");
        if uri.and_then(|u| u.as_str()) == Some(IDENTITY_URI) {
            return json!({"jsonrpc": "2.0", "id": req_id, "result": {"contents": [
                {"uri": IDENTITY_URI, "mimeType": "application/json", "text": self.identity_json()}
            ]}});
        }
        if uri.and_then(|u| u.as_str()) != Some(menu_data::HUD_APP_URI) || !mcp_apps_enabled() {
            let shown = uri.map(py_str).unwrap_or_else(|| "None".into());
            return rpc_error(req_id.clone(), -32602, &format!("Unknown resource URI: {shown}"));
        }
        let path = match std::env::var("TERSER_HUD_APP_HTML").map(|s| s.trim().to_string()) {
            Ok(p) if !p.is_empty() => std::path::PathBuf::from(p),
            _ => engine::plugin_root().unwrap_or_default().join("assets").join("hud_app.html"),
        };
        match std::fs::read_to_string(&path) {
            Ok(html) => {
                let meta = serde_json::from_str::<Value>(menu_data::HUD_APP_META_JSON).unwrap_or(Value::Null);
                json!({"jsonrpc": "2.0", "id": req_id, "result": {"contents": [
                    {"uri": menu_data::HUD_APP_URI, "mimeType": menu_data::HUD_APP_MIME, "text": html, "_meta": meta}
                ]}})
            }
            Err(e) => rpc_error(req_id.clone(), -32603, &format!("HUD UI asset unavailable: {e}")),
        }
    }

    fn tools_call(&mut self, req_id: &Value, params: &Value) -> Value {
        const BAD: &str = "Expected a known tool name and an arguments object";
        let name_v = params.get("name");
        let arguments_v = params.get("arguments").cloned().unwrap_or_else(|| json!({}));
        let tools = self.active_tools();
        let tool = name_v.and_then(|n| n.as_str()).and_then(|n| tools.iter().find(|t| t["name"].as_str() == Some(n)));
        let (Some(tool), Value::Object(arguments)) = (tool, &arguments_v) else {
            return rpc_error(req_id.clone(), -32602, BAD);
        };
        let name = name_v.and_then(|n| n.as_str()).unwrap_or_default().to_string();
        if let Some(msg) = detect_corrupted_args(&name, arguments) {
            return json!({"jsonrpc": "2.0", "id": req_id, "result": {"content": [{"type": "text", "text": msg}], "isError": true}});
        }
        let schema = &tool["inputSchema"];
        if let Some(required) = schema.get("required").and_then(|r| r.as_array()) {
            for key in required.iter().filter_map(|k| k.as_str()) {
                if !arguments.contains_key(key) {
                    return rpc_error(req_id.clone(), -32602, &format!("Missing required argument: {key}"));
                }
            }
        }
        let mut arguments = arguments.clone();
        if let Some(props) = schema.get("properties").and_then(|p| p.as_object()) {
            for (key, field) in props {
                let kind = field.get("type").and_then(|t| t.as_str()).unwrap_or("string");
                if let Some(v) = arguments.get(key) {
                    let c = menu::coerce_arg(v, kind);
                    if !type_ok(&c, kind) {
                        return rpc_error(req_id.clone(), -32602, &format!("{key} must be of type {kind}"));
                    }
                    arguments.insert(key.clone(), c);
                }
            }
        }
        // HUD tools and retrieval-budget accounting still live in Python.
        if HUD_TOOLS.contains(&name.as_str()) {
            return self.forward(req_id, "tools/call", params);
        }
        let inner: Option<Args> = if name == "order" {
            arguments.get("args").and_then(|a| a.as_object()).cloned()
        } else {
            Some(arguments.clone())
        };
        if inner.as_ref().and_then(|i| i.get("session_retrieval_budget")).is_some_and(|b| !b.is_null()) {
            return self.forward(req_id, "tools/call", params);
        }
        let plan = match menu::plan_tool_call(&name, &arguments) {
            Ok(p) => p,
            Err(msg) => return rpc_error(req_id.clone(), -32602, &msg),
        };
        let (action, payload) = match plan {
            Plan::Ready(action, payload) => (action, payload),
            Plan::Dispatch(action, args) => match self.registry.get(&action) {
                None => return self.forward(req_id, "tools/call", params),
                Some(handler) => match handler(&args) {
                    Ok(payload) => (action, payload),
                    Err(msg) => {
                        if let Some(rest) = msg.strip_prefix("ValueError: ") {
                            return rpc_error(req_id.clone(), -32602, rest);
                        }
                        eprintln!("terser-mcp: native `{action}` failed ({msg}); falling back to Python engine");
                        return self.forward(req_id, "tools/call", params);
                    }
                },
            },
        };
        let use_revision = inner.as_ref().and_then(|i| i.get("reuse_visible_result")) == Some(&Value::Bool(true));
        let wire_fmt = inner
            .as_ref()
            .map(|i| menu::str_or_empty(i.get("format")))
            .filter(|f| !f.is_empty())
            .unwrap_or_else(|| "auto".into());
        let Some(message) = format::format_mcp_response(&action, &payload, use_revision, &wire_fmt) else {
            return self.forward(req_id, "tools/call", params);
        };
        let mut result = json!({"content": [{"type": "text", "text": message}]});
        let is_err = match payload.as_object() {
            Some(p) => {
                p.contains_key("error") || differs_from_zero(p.get("returncode")) || p.get("failed_commands").is_some_and(menu::truthy)
            }
            None => false,
        };
        if is_err {
            result["isError"] = Value::Bool(true);
        }
        json!({"jsonrpc": "2.0", "id": req_id, "result": result})
    }
}

/// `_serve_stdio`: one JSON-RPC message per line.
pub fn serve(mut server: Server) -> i32 {
    let stdin = std::io::stdin();
    let mut input = stdin.lock();
    let stdout = std::io::stdout();
    let mut buf: Vec<u8> = Vec::new();
    loop {
        buf.clear();
        match input.read_until(b'\n', &mut buf) {
            Ok(0) | Err(_) => break,
            Ok(_) => {}
        }
        let text = String::from_utf8_lossy(&buf);
        let line = text.trim();
        if line.is_empty() {
            continue;
        }
        let resp = match serde_json::from_str::<Value>(line) {
            Err(_) => Some(rpc_error(Value::Null, -32700, "Parse error")),
            Ok(req) => {
                let outcome = std::panic::catch_unwind(std::panic::AssertUnwindSafe(|| server.handle_request(&req)));
                match outcome {
                    Ok(r) => r,
                    Err(_) => {
                        eprintln!("{} request failed (panic)", menu_data::SERVER_NAME);
                        match req.as_object().and_then(|o| o.get("id")) {
                            Some(id) => Some(rpc_error(id.clone(), -32603, "Internal index error")),
                            None => None,
                        }
                    }
                }
            }
        };
        if let Some(resp) = resp {
            let mut out = stdout.lock();
            let line = pyjson::dumps(&resp, pyjson::WIRE);
            if out.write_all(line.as_bytes()).and_then(|_| out.write_all(b"\n")).and_then(|_| out.flush()).is_err() {
                break;
            }
        }
    }
    0
}

/// Entry point used by `main`.
pub fn run(args: &[String]) -> i32 {
    let minimal = args.iter().any(|a| a == "--schema-compat=minimal");
    serve(Server::new(crate::registry::build(), minimal))
}

#[cfg(test)]
mod tests {
    use super::*;

    fn call(s: &mut Server, req: Value) -> Value {
        s.handle_request(&req).expect("response")
    }

    #[test]
    fn handshake_negotiates_protocol_without_python() {
        let mut s = Server::new(Registry::default(), false);
        let r = call(&mut s, json!({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-06-18"}}));
        assert_eq!(r["result"]["protocolVersion"], "2025-06-18");
        let r = call(&mut s, json!({"jsonrpc": "2.0", "id": 2, "method": "initialize", "params": {"protocolVersion": "1999"}}));
        assert_eq!(r["result"]["protocolVersion"], "2024-11-05");
        assert!(s.engine.is_none());
    }

    #[test]
    fn error_codes() {
        let mut s = Server::new(Registry::default(), false);
        assert_eq!(call(&mut s, json!([1]))["error"]["code"], -32600);
        assert_eq!(call(&mut s, json!({"jsonrpc": "2.0", "id": 1.5, "method": "ping"}))["error"]["message"], "Invalid request id");
        assert_eq!(call(&mut s, json!({"jsonrpc": "2.0", "id": 1, "method": "nope"}))["error"]["code"], -32601);
        assert_eq!(call(&mut s, json!({"jsonrpc": "2.0", "id": 1, "method": "ping", "params": []}))["error"]["code"], -32602);
        assert!(s.handle_request(&json!({"jsonrpc": "2.0", "method": "notifications/initialized"})).is_none());
    }

    #[test]
    fn menu_and_route_are_native() {
        let mut s = Server::new(Registry::default(), false);
        let r = call(&mut s, json!({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "route", "arguments": {"task": "who imports x"}}}));
        assert!(r["result"]["content"][0]["text"].as_str().unwrap().contains("find_importers"));
        let r = call(&mut s, json!({"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "order", "arguments": {"action": "serch_text"}}}));
        assert_eq!(r["result"]["isError"], true);
        assert!(r["result"]["content"][0]["text"].as_str().unwrap().contains("Did you mean"));
        assert!(s.engine.is_none());
    }

    #[test]
    fn schema_validation_errors() {
        let mut s = Server::new(Registry::default(), false);
        let r = call(&mut s, json!({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "route", "arguments": {}}}));
        assert_eq!(r["error"]["message"], "Missing required argument: task");
        let r = call(&mut s, json!({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "bogus", "arguments": {}}}));
        assert_eq!(r["error"]["code"], -32602);
    }
}
