//! Dev/parity tool: run one native index-store action and print the result as JSON.
//!
//!   store_probe <action> '<json args>'   ->  {"ok": <payload>} | {"fallback": "<why>"}
//!
//! Used by `scripts/parity_store.py`. Compiles `handlers/store.rs` against a stub
//! registry so it stays independent of the core/graph units.
#![allow(dead_code)]

mod registry {
    use serde_json::{Map, Value};
    use std::collections::HashMap;
    pub type Args = Map<String, Value>;
    pub type HandlerFn = fn(&Args) -> Result<Value, String>;
    #[derive(Default)]
    pub struct Registry {
        map: HashMap<&'static str, HandlerFn>,
    }
    impl Registry {
        pub fn add(&mut self, action: &'static str, f: HandlerFn) {
            self.map.insert(action, f);
        }
        pub fn get(&self, action: &str) -> Option<HandlerFn> {
            self.map.get(action).copied()
        }
    }
}

#[path = "../handlers/store.rs"]
mod store;

fn main() {
    let mut argv = std::env::args().skip(1);
    let action = argv.next().unwrap_or_default();
    let raw = argv.next().unwrap_or_else(|| "{}".to_string());
    let args: registry::Args = match serde_json::from_str::<serde_json::Value>(&raw) {
        Ok(serde_json::Value::Object(m)) => m,
        _ => {
            println!("{}", serde_json::json!({"error": "args must be a JSON object"}));
            std::process::exit(2);
        }
    };
    let mut reg = registry::Registry::default();
    store::register(&mut reg);
    let out = match reg.get(&action) {
        None => serde_json::json!({"fallback": format!("no native handler for `{action}`")}),
        Some(f) => match f(&args) {
            Ok(v) => serde_json::json!({"ok": v}),
            Err(e) => match e.strip_prefix("FALLBACK: ") {
                Some(why) => serde_json::json!({"fallback": why}),
                None => serde_json::json!({"error": e}),
            },
        },
    };
    println!("{out}");
}
