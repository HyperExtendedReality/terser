//! `terser-snapshot create|restore|verify` - bounded SQLite snapshot CLI (feature `snapshot`).
//! Not invoked by any Terser hook or installer; run it explicitly.
use std::path::PathBuf;
use terser_fast::snapshot::{create, restore, verify, Options, Report};

fn usage() -> ! {
    eprintln!(
        "usage: terser-snapshot create <db> <out.zst> [--level N] [--memory-mb N]\n       \
         terser-snapshot restore <in.zst> <db> [--force] [--memory-mb N]\n       \
         terser-snapshot verify <in.zst> [--memory-mb N]"
    );
    std::process::exit(2);
}

fn print(r: &Report) {
    println!(
        "{{\"uncompressed_bytes\":{},\"compressed_bytes\":{},\"window_log\":{},\"estimated_peak_bytes\":{},\"sha256\":\"{}\"}}",
        r.uncompressed_bytes, r.compressed_bytes, r.window_log, r.estimated_peak_bytes, r.sha256
    );
}

fn main() {
    let args: Vec<String> = std::env::args().skip(1).collect();
    let mut opts = Options::default();
    let mut pos: Vec<String> = Vec::new();
    let mut i = 0;
    while i < args.len() {
        match args[i].as_str() {
            "--force" => opts.overwrite = true,
            "--level" => {
                i += 1;
                opts.zstd_level = args.get(i).and_then(|v| v.parse().ok()).unwrap_or_else(|| usage());
            }
            "--memory-mb" => {
                i += 1;
                let mb: usize = args.get(i).and_then(|v| v.parse().ok()).unwrap_or_else(|| usage());
                opts.memory_limit_bytes = mb.saturating_mul(1024 * 1024);
            }
            other => pos.push(other.to_string()),
        }
        i += 1;
    }
    let result = match (pos.first().map(String::as_str), pos.len()) {
        (Some("create"), 3) => create(&PathBuf::from(&pos[1]), &PathBuf::from(&pos[2]), &opts),
        (Some("restore"), 3) => restore(&PathBuf::from(&pos[1]), &PathBuf::from(&pos[2]), &opts),
        (Some("verify"), 2) => verify(&PathBuf::from(&pos[1]), &opts),
        _ => usage(),
    };
    match result {
        Ok(r) => print(&r),
        Err(e) => {
            eprintln!("terser-snapshot: {e}");
            std::process::exit(1);
        }
    }
}
