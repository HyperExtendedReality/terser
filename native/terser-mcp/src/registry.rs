//! Native action registry. A handler returns the same JSON payload the Python
//! `dispatch_action` returns; text formatting stays in `format.rs`.
//! Actions with no native handler fall through to the Python engine.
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
    pub fn actions(&self) -> Vec<&'static str> {
        let mut v: Vec<_> = self.map.keys().copied().collect();
        v.sort();
        v
    }
}

pub fn build() -> Registry {
    let mut r = Registry::default();
    crate::handlers::core::register(&mut r);
    crate::handlers::store::register(&mut r);
    crate::handlers::graph::register(&mut r);
    r
}
