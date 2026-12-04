//! Core native handlers. `menu` is the only core action that is also reachable
//! through `order`; `route` and the `order` router live in `crate::menu`.
use crate::registry::{Args, Registry};
use serde_json::Value;

fn menu(args: &Args) -> Result<Value, String> {
    Ok(crate::menu::menu_payload(args))
}

pub fn register(r: &mut Registry) {
    r.add("menu", menu);
}
