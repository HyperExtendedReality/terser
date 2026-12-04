//! Handler-level tests over a throwaway repo and index directory.
use super::*;
use std::sync::Mutex;

static ENV_LOCK: Mutex<()> = Mutex::new(());

struct Fixture {
    _guard: std::sync::MutexGuard<'static, ()>,
    dir: PathBuf,
}

impl Fixture {
    fn new(tag: &str) -> Fixture {
        let guard = ENV_LOCK.lock().unwrap_or_else(|e| e.into_inner());
        let dir = std::env::temp_dir().join(format!("terser-mcp-store-{tag}-{}", std::process::id()));
        let _ = std::fs::remove_dir_all(&dir);
        std::fs::create_dir_all(dir.join("repo/pkg")).unwrap();
        std::fs::create_dir_all(dir.join("repo/src")).unwrap();
        std::env::set_var("TERSER_INDEX_PATH", dir.join("idx"));
        std::env::set_var("TERSER_HOME", dir.join("home"));
        std::env::set_var("TERSER_NATIVE_TS_AVAILABLE", "0");
        std::fs::write(
            dir.join("repo/pkg/a.py"),
            "\"\"\"Module.\"\"\"\nimport os\nfrom pkg.b import helper\n\n\nclass Foo:\n    \"\"\"A foo.\"\"\"\n\n    def bar(self):\n        return helper(1)\n\n\ndef helper(x):\n    return x + 1\n",
        )
        .unwrap();
        std::fs::write(
            dir.join("repo/src/b.rs"),
            "pub fn helper(x: i32) -> i32 {\n    x + 1\n}\n\nstruct Widget {\n    a: i32,\n}\n",
        )
        .unwrap();
        Fixture { _guard: guard, dir }
    }
    fn repo(&self) -> String {
        self.dir.join("repo").to_string_lossy().to_string()
    }
}

impl Drop for Fixture {
    fn drop(&mut self) {
        let _ = std::fs::remove_dir_all(&self.dir);
    }
}

fn a(v: Value) -> Args {
    v.as_object().unwrap().clone()
}

fn indexed(f: &Fixture) -> String {
    let r = index_folder(&a(json!({"path": f.repo()}))).unwrap();
    assert!(r.get("error").is_none(), "{r}");
    r["repo"].as_str().unwrap().to_string()
}

#[test]
fn index_then_incremental_reuse() {
    let f = Fixture::new("incr");
    let r = index_folder(&a(json!({"path": f.repo()}))).unwrap();
    assert_eq!(r["files"], 2, "{r}");
    assert_eq!(r["reparsed"], 2);
    assert_eq!(r["symbols"], 5, "{r}"); // Foo, Foo.bar, helper (py) + helper, Widget (rs)
    let again = index_folder(&a(json!({"path": f.repo()}))).unwrap();
    assert_eq!(again["reused"], 2, "{again}");
    assert_eq!(again["reparsed"], 0);
    std::fs::write(f.dir.join("repo/src/b.rs"), "pub fn helper(x: i32) -> i32 { x }\n").unwrap();
    let third = index_folder(&a(json!({"path": f.repo()}))).unwrap();
    assert_eq!(third["reparsed"], 1, "{third}");
    assert_eq!(third["symbols"], 4, "{third}");
}

#[test]
fn reads_round_trip() {
    let f = Fixture::new("reads");
    let slug = indexed(&f);
    let repos = list_repos(&a(json!({}))).unwrap();
    assert_eq!(repos["repos"][0]["repo"], slug.as_str());
    let tree = get_file_tree(&a(json!({"repo": slug}))).unwrap();
    assert_eq!(tree["files"], json!(["pkg/a.py", "src/b.rs"]));
    let ol = get_file_outline(&a(json!({"repo": slug, "file_path": "pkg\\a.py"}))).unwrap();
    let names: Vec<_> = ol["symbols"].as_array().unwrap().iter().map(|s| s["qualified_name"].as_str().unwrap()).collect();
    assert_eq!(names, vec!["Foo", "Foo.bar", "helper"]);
    assert_eq!(ol["symbols"][0]["doc"], "A foo.");
    let ro = get_repo_outline(&a(json!({"repo": slug}))).unwrap();
    assert_eq!(ro["outline"][0], "pkg/a.py: Foo, bar, helper");
    let ss = search_symbols(&a(json!({"repo": slug, "query": "helper"}))).unwrap();
    assert_eq!(ss["matches"].as_array().unwrap().len(), 2);
    assert_eq!(ss["_meta"]["freshness"], "cached");
    assert_eq!(ss["_meta"]["verdict"], "low_confidence"); // lexical-only fusion is below 0.35
    let none = search_symbols(&a(json!({"repo": slug, "query": "zzzzqqq"}))).unwrap();
    assert_eq!(none["_meta"]["verdict"], "absent");
}

#[test]
fn symbol_source_and_batches() {
    let f = Fixture::new("source");
    let slug = indexed(&f);
    let src = get_symbol_source(&a(json!({"repo": slug, "symbol_id": "pkg/a.py::Foo.bar"}))).unwrap();
    assert_eq!(src["start_line"], 9);
    assert_eq!(src["end_line"], 10);
    assert_eq!(src["source"], "9:     def bar(self):\n10:         return helper(1)");
    let rev = src["_revision"].clone();
    let same = get_symbol_source(&a(json!({"repo": slug, "symbol_id": "pkg/a.py::Foo.bar", "if_revision": rev}))).unwrap();
    assert_eq!(same["unchanged"], true);
    let ranged = get_symbol_source(&a(json!({"repo": slug, "symbol_id": "pkg/a.py::Foo.bar", "start_line": 10}))).unwrap();
    assert_eq!(ranged["source"], "10:         return helper(1)");
    let bad = get_symbol_source(&a(json!({"repo": slug, "symbol_id": "pkg/a.py::Foo.bar", "start_line": 0}))).unwrap();
    assert!(bad["error"].as_str().unwrap().contains("positive integers"));
    let missing = get_symbol_source(&a(json!({"repo": slug, "symbol_id": "nope"}))).unwrap();
    assert!(missing["error"].as_str().unwrap().contains("not found"));
    let many = get_symbols(&a(json!({"repo": slug, "symbol_ids": ["pkg/a.py::helper", "pkg/a.py::Foo"]}))).unwrap();
    assert_eq!(many["symbols"].as_array().unwrap().len(), 2);
    let asm = assemble_task_context(&a(json!({"repo": slug, "task": "fix `helper` bug", "token_budget": 4000}))).unwrap();
    assert!(asm["approx_tokens"].as_i64().unwrap() > 0, "{asm}");
    assert_eq!(asm["offloadable"]["status"], "offloadable");
    let with_session = get_symbol_source(&a(json!({"repo": slug, "symbol_id": "pkg/a.py::Foo.bar", "session_id": "s1"})));
    assert!(with_session.unwrap_err().starts_with("FALLBACK:"));
}

#[test]
fn text_search_blast_and_invalidate() {
    let f = Fixture::new("text");
    let slug = indexed(&f);
    let t = search_text(&a(json!({"repo": slug, "query": "HELPER"}))).unwrap();
    assert_eq!(t["matches"].as_array().unwrap().len(), 4, "{t}");
    let cs = search_text(&a(json!({"repo": slug, "query": "HELPER", "case_sensitive": true}))).unwrap();
    assert_eq!(cs["matches"].as_array().unwrap().len(), 0);
    let lim = search_text(&a(json!({"repo": slug, "query": "helper", "limit": 1}))).unwrap();
    assert_eq!(lim["truncated"], true);
    let scoped = search_text(&a(json!({"repo": slug, "query": "helper", "path": "src"}))).unwrap();
    assert_eq!(scoped["matches"].as_array().unwrap().len(), 1);
    let outside = search_text(&a(json!({"repo": slug, "query": "x", "path": "../.."}))).unwrap();
    assert!(outside["error"].as_str().unwrap().contains("within"));
    assert!(search_text(&a(json!({"repo": slug, "query": "x", "regex": true})))
        .unwrap_err()
        .starts_with("FALLBACK:"));
    let br = get_blast_radius(&a(json!({"repo": slug, "symbol": "helper"}))).unwrap();
    let files: Vec<_> = br["impacted_files"].as_array().unwrap().iter().map(|x| x["file"].as_str().unwrap()).collect();
    assert_eq!(files.len(), 2);
    assert_eq!(br["impacted_files"][0]["defines"], true);
    let inv = invalidate_cache(&a(json!({"repo": slug}))).unwrap();
    assert_eq!(inv["invalidated"], slug.as_str());
    let gone = get_file_tree(&a(json!({"repo": slug}))).unwrap();
    assert!(gone["error"].as_str().unwrap().contains("not indexed"));
    let no_repo = invalidate_cache(&a(json!({}))).unwrap();
    assert!(no_repo["error"].as_str().unwrap().contains("explicit"));
}

#[test]
fn unsupported_inputs_defer_to_python() {
    let f = Fixture::new("fallback");
    std::fs::create_dir_all(f.dir.join("repo/.terser")).unwrap();
    std::fs::write(f.dir.join("repo/.terser/config.toml"), "[index]\nskip = [\"x\"]\n").unwrap();
    let r = index_folder(&a(json!({"path": f.repo()})));
    assert!(r.unwrap_err().starts_with("FALLBACK:"));
    let missing = index_folder(&a(json!({"path": f.dir.join("nope").to_string_lossy().to_string()}))).unwrap();
    assert!(missing["error"].as_str().unwrap().starts_with("Directory not found"));
    let overlay = get_file_outline(&a(json!({"repo": "x", "overlay_session": "s"})));
    assert!(overlay.unwrap_err().starts_with("FALLBACK:"));
}

#[test]
fn tree_sitter_languages_defer_when_python_would_use_it() {
    let f = Fixture::new("ts");
    // The probe result is cached per process, so exercise the predicate directly.
    assert!(store_impl::extract::needs_tree_sitter("src/b.rs"));
    assert!(!store_impl::extract::needs_tree_sitter("pkg/a.py"));
    assert!(!store_impl::extract::needs_tree_sitter("a.sol"));
    drop(f);
}
