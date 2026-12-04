//! Fixture-index tests plus a parity dump driven by `scripts/parity_graph.py`.
use super::db::Env;
use super::util::*;
use super::run_with;
use crate::registry::Args;
use rusqlite::{params, Connection};
use serde_json::{json, Value};
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicUsize, Ordering};

static SEQ: AtomicUsize = AtomicUsize::new(0);

struct Fixture {
    base: PathBuf,
    env: Env,
}

impl Drop for Fixture {
    fn drop(&mut self) {
        let _ = std::fs::remove_dir_all(&self.base);
    }
}

fn write(root: &Path, rel: &str, body: &str) {
    let p = root.join(rel);
    std::fs::create_dir_all(p.parent().unwrap()).unwrap();
    std::fs::write(p, body).unwrap();
}

fn fixture() -> Fixture {
    let n = SEQ.fetch_add(1, Ordering::SeqCst);
    let base = std::env::temp_dir().join(format!("terser-graph-test-{}-{n}", std::process::id()));
    let _ = std::fs::remove_dir_all(&base);
    let src = base.join("src");
    let idx = base.join("idx");
    std::fs::create_dir_all(&idx).unwrap();
    write(&src, "pkg/a.py", "def foo(x):\n    return bar(x)\n\ndef bar(y):\n    return y\n\ndef lonely():\n    pass\n");
    write(&src, "pkg/b.py", "from pkg.a import foo\n\ndef use():\n    return foo(1)\n");
    write(&src, "pkg/c.py", "import d\n\ndef cee():\n    return 1\n");
    write(&src, "pkg/d.py", "import c\n\ndef dee():\n    return 2\n");
    write(&src, "tests/test_a.py", "from pkg.a import foo\n\ndef helper_t():\n    return foo(2)\n");
    let db = idx.join("fx-1.db");
    let conn = Connection::open(&db).unwrap();
    conn.execute_batch(
        "CREATE TABLE meta (k TEXT PRIMARY KEY, v TEXT);
         CREATE TABLE files (path TEXT PRIMARY KEY);
         CREATE TABLE file_digests (path TEXT PRIMARY KEY, digest TEXT NOT NULL);
         CREATE TABLE symbols (id TEXT PRIMARY KEY, name TEXT, qualified_name TEXT, kind TEXT, file TEXT,
            start_line INTEGER, end_line INTEGER, signature TEXT, doc TEXT);
         CREATE TABLE imports (src_file TEXT, token TEXT);",
    )
    .unwrap();
    for f in ["pkg/a.py", "pkg/b.py", "pkg/c.py", "pkg/d.py", "tests/test_a.py"] {
        conn.execute("INSERT INTO files VALUES (?1)", [f]).unwrap();
    }
    let syms = [
        ("pkg/a.py::foo", "foo", "function", "pkg/a.py", 1, 2),
        ("pkg/a.py::bar", "bar", "function", "pkg/a.py", 4, 5),
        ("pkg/a.py::lonely", "lonely", "function", "pkg/a.py", 7, 8),
        ("pkg/b.py::use", "use", "function", "pkg/b.py", 3, 4),
        ("pkg/c.py::cee", "cee", "function", "pkg/c.py", 3, 4),
        ("pkg/d.py::dee", "dee", "function", "pkg/d.py", 3, 4),
        ("tests/test_a.py::helper_t", "helper_t", "function", "tests/test_a.py", 3, 4),
    ];
    for (id, name, kind, file, s, e) in syms {
        conn.execute(
            "INSERT INTO symbols (id,name,qualified_name,kind,file,start_line,end_line) VALUES (?1,?2,?2,?3,?4,?5,?6)",
            params![id, name, kind, file, s, e],
        )
        .unwrap();
    }
    for (f, t) in [
        ("pkg/b.py", "pkg"),
        ("pkg/b.py", "a"),
        ("pkg/b.py", "foo"),
        ("pkg/c.py", "d"),
        ("pkg/d.py", "c"),
        ("tests/test_a.py", "pkg"),
        ("tests/test_a.py", "a"),
        ("tests/test_a.py", "foo"),
    ] {
        conn.execute("INSERT INTO imports VALUES (?1, ?2)", [f, t]).unwrap();
    }
    drop(conn);
    let meta = json!({"repo": "fx-1", "source_root": src.to_string_lossy(), "file_count": 5, "symbol_count": 7});
    std::fs::write(idx.join("fx-1.meta.json"), meta.to_string()).unwrap();
    Fixture { env: Env { index_dir: idx, cwd: base.clone() }, base }
}

fn call(fx: &Fixture, action: &str, args: Value) -> Result<Value, String> {
    let mut a: Args = args.as_object().cloned().unwrap();
    a.entry("repo").or_insert(json!("fx-1"));
    run_with(&fx.env, action, &a)
}

#[test]
fn python_compat_helpers() {
    assert_eq!(simple_name("Foo.bar"), "bar");
    assert_eq!(simple_name("a::b"), "b");
    assert_eq!(simple_name("Vec<T>"), "Vec");
    assert_eq!(py_splitlines("a\n\nb\x0cc\n"), vec!["a", "", "b", "c"]);
    assert_eq!(suffix("a/.gitignore"), "");
    assert_eq!(suffix("a/b.tar.gz"), ".gz");
    assert_eq!(stem("a/b.py"), "b");
    assert_eq!(parent("b.py"), ".");
    assert_eq!(parent_name("a/b/c.py"), "b");
    assert!(word_match("x = foo(1)", "foo"));
    assert!(!word_match("x = foobar(1)", "foo"));
    assert!(!word_match("x = $foo", "foo"));
    assert!(is_test_path("tests/test_a.py") && is_test_path("src/a.test.ts") && !is_test_path("src/contest.py"));
}

#[test]
fn references_and_definitions() {
    let fx = fixture();
    let r = call(&fx, "find_references", json!({"symbol": "foo"})).unwrap();
    assert_eq!(r["definitions"], json!(["pkg/a.py::foo"]));
    assert_eq!(r["source"], "text");
    let refs = r["references"].as_array().unwrap();
    let files: Vec<&str> = refs.iter().map(|h| h["file"].as_str().unwrap()).collect();
    assert_eq!(files, vec!["pkg/b.py", "tests/test_a.py"]);
    assert_eq!(refs[0]["lines"], json!([1, 4]));
    let e = call(&fx, "find_references", json!({})).unwrap();
    assert_eq!(e["error"], "Provide `symbol` name.");
    let none = call(&fx, "find_references", json!({"symbol": "a b c d e"})).unwrap();
    assert_eq!(none["error"], "SCIP symbol not found: a b c d e");
}

#[test]
fn not_indexed_and_prefix_scope() {
    let fx = fixture();
    let r = call(&fx, "find_dead_code", json!({"repo": "nope"})).unwrap();
    assert_eq!(r["error"], "Repository `nope` not indexed. Call `index_folder` first.");
    let r = call(&fx, "find_references", json!({"symbol": "foo", "path_prefix": "tests/"})).unwrap();
    assert_eq!(r["references"].as_array().unwrap().len(), 1);
}

#[test]
fn importers_rank_exact_first() {
    let fx = fixture();
    let r = call(&fx, "find_importers", json!({"module": "pkg.a"})).unwrap();
    assert_eq!(r["targets"], json!(["pkg/a.py"]));
    let imps: Vec<(&str, &str)> =
        r["importers"].as_array().unwrap().iter().map(|i| (i["file"].as_str().unwrap(), i["match"].as_str().unwrap())).collect();
    assert_eq!(imps, vec![("pkg/b.py", "exact"), ("tests/test_a.py", "exact")]);
    let e = call(&fx, "find_importers", json!({})).unwrap();
    assert!(e["error"].as_str().unwrap().starts_with("Provide `module`"));
}

#[test]
fn call_hierarchy_walks_both_ways() {
    let fx = fixture();
    let r = call(&fx, "get_call_hierarchy", json!({"symbol": "foo"})).unwrap();
    assert_eq!(r["symbol"], "pkg/a.py::foo");
    assert_eq!(r["depth"], 2);
    let callees = r["callees"].as_array().unwrap();
    assert_eq!(callees[0]["id"], "pkg/a.py::bar");
    assert_eq!(callees[0]["line"], 4);
    let callers: Vec<&str> = r["callers"].as_array().unwrap().iter().map(|c| c["id"].as_str().unwrap()).collect();
    assert_eq!(callers, vec!["pkg/b.py::use", "tests/test_a.py::helper_t"]);
    assert_eq!(r["truncated"], false);
    let r = call(&fx, "get_call_hierarchy", json!({"symbol": "foo", "depth": "x"})).unwrap();
    assert_eq!(r["error"], "`depth` must be an integer.");
    let r = call(&fx, "get_call_hierarchy", json!({"symbol": "zzz"})).unwrap();
    assert_eq!(r["error"], "Symbol `zzz` not found in `fx-1`.");
    let r = call(&fx, "get_call_hierarchy", json!({"symbol": "foo", "depth": 99})).unwrap();
    assert_eq!(r["depth"], 4);
}

#[test]
fn safety_verdicts() {
    let fx = fixture();
    let r = call(&fx, "check_delete_safe", json!({"symbol": "bar"})).unwrap();
    assert_eq!(r["verdict"], "UNSAFE");
    assert_eq!(r["reason"], "1 reference(s) in 1 file(s) would break.");
    assert_eq!(r["stop_rule"]["terminal"], true);
    let r = call(&fx, "check_delete_safe", json!({"symbol": "lonely"})).unwrap();
    assert_eq!(r["verdict"], "SAFE");
    let r = call(&fx, "check_edit_safe", json!({"symbol": "foo"})).unwrap();
    assert_eq!(r["verdict"], "CAUTION");
    assert_eq!(r["affected_files"][0]["file"], "pkg/a.py");
    assert_eq!(r["affected_files"][0]["defines"], true);
    let r = call(&fx, "check_rename_safe", json!({"symbol": "foo", "new_name": "bar"})).unwrap();
    assert_eq!(r["verdict"], "CONFLICT");
    assert_eq!(r["new_name"], "bar");
    let r = call(&fx, "check_edit_safe", json!({"symbol": "ghost"})).unwrap();
    assert_eq!(r["verdict"], "UNKNOWN");
    assert_eq!(r["stop_rule"]["terminal"], false);
}

#[test]
fn dead_code_skips_tests_and_used() {
    let fx = fixture();
    let r = call(&fx, "find_dead_code", json!({})).unwrap();
    let ids: Vec<&str> = r["candidates"].as_array().unwrap().iter().map(|c| c["id"].as_str().unwrap()).collect();
    assert_eq!(ids, vec!["pkg/a.py::lonely", "pkg/b.py::use", "pkg/c.py::cee", "pkg/d.py::dee"]);
    assert_eq!(r["total"], 4);
    let r = call(&fx, "find_dead_code", json!({"include_tests": true, "limit": 1})).unwrap();
    assert_eq!(r["total"], 5);
    assert_eq!(r["candidates"].as_array().unwrap().len(), 1);
}

#[test]
fn dependency_cycle_detected() {
    let fx = fixture();
    let r = call(&fx, "get_dependency_cycles", json!({})).unwrap();
    let cycles = r["cycles"].as_array().unwrap();
    assert_eq!(cycles.len(), 1);
    assert_eq!(cycles[0]["members"], json!(["pkg/c.py", "pkg/d.py"]));
    assert_eq!(cycles[0]["cycle"], json!(["pkg/c.py", "pkg/d.py", "pkg/c.py"]));
    assert_eq!(r["edges"], 2 + 2 + 0);
}

#[test]
fn changed_symbols_defers_to_python() {
    let fx = fixture();
    let e = call(&fx, "get_changed_symbols", json!({})).unwrap_err();
    assert!(e.starts_with("FALLBACK:"));
}

#[test]
fn missing_sqlite_or_scip_rows_fall_back() {
    let fx = fixture();
    let conn = Connection::open(fx.env.index_dir.join("fx-1.db")).unwrap();
    conn.execute_batch(
        "CREATE TABLE scip_occ (symbol TEXT, name TEXT, file TEXT, line INTEGER, is_def INTEGER);
         INSERT INTO scip_occ VALUES ('s','foo','pkg/a.py',1,1);",
    )
    .unwrap();
    drop(conn);
    let e = call(&fx, "find_references", json!({"symbol": "foo"})).unwrap_err();
    assert!(e.starts_with("FALLBACK:"));
    // precise=false bypasses SCIP and stays native.
    assert!(call(&fx, "find_references", json!({"symbol": "foo", "precise": false})).is_ok());
    std::fs::remove_file(fx.env.index_dir.join("fx-1.db")).unwrap();
    let e = call(&fx, "find_dead_code", json!({})).unwrap_err();
    assert!(e.starts_with("FALLBACK:"));
}

/// Driven by `scripts/parity_graph.py`: `TERSER_PARITY_CASES` -> `TERSER_PARITY_OUT`.
#[test]
#[ignore]
fn parity_dump() {
    let (Ok(cases), Ok(out)) = (std::env::var("TERSER_PARITY_CASES"), std::env::var("TERSER_PARITY_OUT")) else {
        return;
    };
    let cases: Vec<Value> = serde_json::from_str(&std::fs::read_to_string(cases).unwrap()).unwrap();
    let env = Env::from_process();
    let results: Vec<Value> = cases
        .iter()
        .map(|c| {
            let args: Args = c["args"].as_object().cloned().unwrap_or_default();
            match run_with(&env, c["action"].as_str().unwrap(), &args) {
                Ok(v) => json!({"ok": v}),
                Err(e) => json!({"err": e}),
            }
        })
        .collect();
    std::fs::write(out, serde_json::to_string(&results).unwrap()).unwrap();
}
