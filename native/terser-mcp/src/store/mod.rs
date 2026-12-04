//! Index store: native port of the SQLite code index in `runtime/index_mcp.py`.
#![allow(dead_code)]
pub mod db;
pub mod extract;
pub mod files;
pub mod index;
pub mod paths;
pub mod prune;
pub mod pyextract;
pub mod query;
pub mod source;
