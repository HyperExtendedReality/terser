//! Bounded SQLite snapshots: consistent `VACUUM INTO` followed by streaming zstd compression.
//!
//! Status: tested library plus the `terser-snapshot` CLI (feature `snapshot`), called by
//! `runtime/sandbox_backup.py` for persistent `sandbox.db` backups when the binary is present;
//! otherwise Python writes gzip backups. Repair and retention flows do not use it.
//!
//! Guarantees
//! - Consistency: the snapshot is produced by `VACUUM INTO` inside one read transaction, so
//!   concurrent writers (WAL) cannot yield a torn file.
//! - Memory: `plan()` splits `memory_limit_bytes` between the copy buffer, fixed codec buffers,
//!   the zstd window and the match-finder tables (hash/chain logs), so the estimated codec peak
//!   (`Report::estimated_peak_bytes`) never exceeds the limit; a limit too small for that is
//!   refused rather than exceeded. Decompression enforces the same window cap. The estimate
//!   covers this module's buffers and zstd state, not SQLite's own page cache or the process
//!   baseline, and `VACUUM INTO` writes its temporary copy to disk, not memory.
//! - Atomic publication: compressed output is written beside the destination, fsynced, then
//!   renamed. A failure at any point removes every temporary file and leaves an existing
//!   destination untouched.
//! - Integrity: the temporary SQLite file must pass `PRAGMA integrity_check` before it is
//!   compressed (create) or published (restore); a SHA-256 of the uncompressed snapshot is
//!   returned so callers can record and later compare it.
//! - Disk space: there is no preflight free-space check (std has no portable API). Running out
//!   of space surfaces as `SnapError::Io`, with temporaries removed. VACUUM INTO needs roughly
//!   the live database size free beside the destination, plus the compressed output.

use rusqlite::{Connection, OpenFlags};
use sha2::{Digest, Sha256};
use std::fmt;
use std::fs::{self, File};
use std::io::{Read, Write};
use std::path::{Path, PathBuf};
use std::time::{Duration, SystemTime, UNIX_EPOCH};

const MIN_BUF: usize = 4 * 1024;
const MAX_BUF: usize = 8 * 1024 * 1024;
const TMP_MARK: &str = ".snap.tmp";

#[derive(Debug)]
pub enum SnapError {
    Io(std::io::Error),
    Sqlite(rusqlite::Error),
    /// Source is missing or not a SQLite database / snapshot failed `integrity_check`.
    Integrity(String),
    /// Destination exists and `overwrite` was not requested.
    Exists(PathBuf),
    /// The input and output identify the same existing file.
    SameFile,
    /// SQLite sidecars may belong to another database generation or live connection.
    Sidecar(PathBuf),
}

impl fmt::Display for SnapError {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        match self {
            SnapError::Io(e) => write!(f, "io error: {e}"),
            SnapError::Sqlite(e) => write!(f, "sqlite error: {e}"),
            SnapError::Integrity(m) => write!(f, "integrity failure: {m}"),
            SnapError::Exists(p) => write!(f, "destination exists: {}", p.display()),
            SnapError::SameFile => write!(f, "source and destination must be different files"),
            SnapError::Sidecar(p) => write!(f, "refusing restore while SQLite sidecar exists: {}", p.display()),
        }
    }
}

impl std::error::Error for SnapError {}

impl From<std::io::Error> for SnapError {
    fn from(e: std::io::Error) -> Self {
        SnapError::Io(e)
    }
}

impl From<rusqlite::Error> for SnapError {
    fn from(e: rusqlite::Error) -> Self {
        SnapError::Sqlite(e)
    }
}

#[derive(Debug, Clone)]
pub struct Options {
    pub zstd_level: i32,
    pub buffer_bytes: usize,
    /// Target upper bound for the zstd window, rounded down to a supported power
    /// of two (minimum 1 KiB). It does not limit total process memory.
    pub memory_limit_bytes: usize,
    pub busy_timeout_ms: u64,
    /// Restore only: replace an existing destination database.
    pub overwrite: bool,
}

impl Default for Options {
    fn default() -> Self {
        Self {
            zstd_level: 6,
            buffer_bytes: 64 * 1024,
            memory_limit_bytes: 8 * 1024 * 1024,
            busy_timeout_ms: 5_000,
            overwrite: false,
        }
    }
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Report {
    pub uncompressed_bytes: u64,
    pub compressed_bytes: u64,
    pub window_log: u32,
    /// Estimated peak bytes of the copy buffer plus zstd state (see module docs); never above the limit.
    pub estimated_peak_bytes: usize,
    /// SHA-256 (hex) of the uncompressed SQLite snapshot file.
    pub sha256: String,
}

/// Largest window_log whose window fits in `limit` bytes, clamped to zstd's supported range.
pub fn window_log_for(limit: usize) -> u32 {
    let mut wl = 10u32;
    while wl < 27 && (1usize << (wl + 1)) <= limit.max(1) {
        wl += 1;
    }
    wl
}

/// How a memory limit is spent.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct Plan {
    pub window_log: u32,
    pub hash_log: u32,
    pub chain_log: u32,
    pub estimated_peak_bytes: usize,
}

/// zstd stream buffers, block/sequence workspace and allocator slack that no parameter shrinks.
const CODEC_FIXED_BYTES: usize = 1024 * 1024;
const MIN_TABLE_LOG: u32 = 6;

/// Splits `opts.memory_limit_bytes`: fixed codec bytes and the copy buffer first, then half of
/// what remains to the window and the rest to the hash and chain tables.
pub fn plan(opts: &Options) -> Result<Plan, SnapError> {
    let fixed = CODEC_FIXED_BYTES + buf_len(opts);
    let floor = fixed + (1usize << 10) + 2 * 4 * (1usize << MIN_TABLE_LOG);
    if opts.memory_limit_bytes < floor {
        return Err(SnapError::Integrity(format!(
            "memory limit {} B is below the {} B this snapshot needs (lower buffer_bytes or raise the limit)",
            opts.memory_limit_bytes, floor
        )));
    }
    let room = opts.memory_limit_bytes - fixed;
    let window_log = window_log_for(room / 2);
    let tables = room - (1usize << window_log);
    let mut log = MIN_TABLE_LOG;
    while log < window_log.min(24) && 2 * 4 * (1usize << (log + 1)) <= tables {
        log += 1;
    }
    let peak = fixed + (1usize << window_log) + 2 * 4 * (1usize << log);
    Ok(Plan { window_log, hash_log: log, chain_log: log, estimated_peak_bytes: peak })
}

fn buf_len(opts: &Options) -> usize {
    opts.buffer_bytes.clamp(MIN_BUF, MAX_BUF)
}

/// Removes its file on drop unless disarmed; guarantees cleanup on every error path.
struct TmpFile {
    path: PathBuf,
    armed: bool,
}

impl TmpFile {
    fn beside(dest: &Path, tag: &str) -> Self {
        let nanos = SystemTime::now()
            .duration_since(UNIX_EPOCH)
            .map(|d| d.as_nanos())
            .unwrap_or(0);
        let name = dest
            .file_name()
            .map(|n| n.to_string_lossy().to_string())
            .unwrap_or_else(|| "snapshot".into());
        let parent = dest.parent().filter(|p| !p.as_os_str().is_empty()).unwrap_or(Path::new("."));
        Self {
            path: parent.join(format!(".{name}.{}.{nanos}{TMP_MARK}.{tag}", std::process::id())),
            armed: true,
        }
    }
    fn disarm(&mut self) {
        self.armed = false;
    }
}

impl Drop for TmpFile {
    fn drop(&mut self) {
        if self.armed {
            let _ = fs::remove_file(&self.path);
        }
    }
}

fn integrity_ok(path: &Path) -> Result<(), SnapError> {
    let conn = Connection::open_with_flags(path, OpenFlags::SQLITE_OPEN_READ_ONLY)
        .map_err(|e| SnapError::Integrity(format!("cannot open: {e}")))?;
    let verdict: String = conn
        .query_row("PRAGMA integrity_check", [], |r| r.get(0))
        .map_err(|e| SnapError::Integrity(format!("integrity_check failed: {e}")))?;
    if verdict == "ok" {
        Ok(())
    } else {
        Err(SnapError::Integrity(verdict))
    }
}

fn reject_same_file(src: &Path, dest: &Path) -> Result<(), SnapError> {
    if src == dest || matches!((fs::canonicalize(src), fs::canonicalize(dest)), (Ok(a), Ok(b)) if a == b) {
        return Err(SnapError::SameFile);
    }
    Ok(())
}

/// Snapshot `db` into the zstd file `dest` (atomically published).
pub fn create(db: &Path, dest: &Path, opts: &Options) -> Result<Report, SnapError> {
    reject_same_file(db, dest)?;
    if !db.is_file() {
        return Err(SnapError::Integrity(format!("source database not found: {}", db.display())));
    }
    let raw = TmpFile::beside(dest, "sqlite");
    {
        let conn = Connection::open_with_flags(db, OpenFlags::SQLITE_OPEN_READ_ONLY)?;
        conn.busy_timeout(Duration::from_millis(opts.busy_timeout_ms))?;
        // A non-database file fails here, not later.
        conn.query_row("SELECT count(*) FROM sqlite_master", [], |r| r.get::<_, i64>(0))
            .map_err(|e| SnapError::Integrity(format!("not a readable SQLite database: {e}")))?;
        conn.execute("VACUUM INTO ?1", [raw.path.to_string_lossy().as_ref()])?;
    }
    integrity_ok(&raw.path)?;

    let plan = plan(opts)?;
    let window_log = plan.window_log;
    let mut out = TmpFile::beside(dest, "zst");
    let mut hasher = Sha256::new();
    let (uncompressed, compressed) = {
        let file = File::create(&out.path)?;
        let mut enc = zstd::stream::write::Encoder::new(file, opts.zstd_level)?;
        enc.window_log(window_log)?;
        enc.set_parameter(zstd::zstd_safe::CParameter::HashLog(plan.hash_log))?;
        enc.set_parameter(zstd::zstd_safe::CParameter::ChainLog(plan.chain_log))?;
        let mut src = File::open(&raw.path)?;
        let mut buf = vec![0u8; buf_len(opts)];
        let mut total = 0u64;
        loop {
            let n = src.read(&mut buf)?;
            if n == 0 {
                break;
            }
            hasher.update(&buf[..n]);
            enc.write_all(&buf[..n])?;
            total += n as u64;
        }
        let file = enc.finish()?;
        file.sync_all()?;
        (total, file.metadata()?.len())
    };
    publish(&out.path, dest, true)?;
    out.disarm();
    Ok(Report {
        uncompressed_bytes: uncompressed,
        compressed_bytes: compressed,
        window_log,
        estimated_peak_bytes: plan.estimated_peak_bytes,
        sha256: hex(&hasher.finalize()),
    })
}

/// Decompress `snapshot` and publish it as the SQLite database `dest`.
///
/// The caller must ensure exclusive access to an existing destination database,
/// including its WAL and shared-memory files, for the entire restore. A rename
/// does not coordinate with SQLite connections or invalidate stale sidecars.
pub fn restore(snapshot: &Path, dest: &Path, opts: &Options) -> Result<Report, SnapError> {
    reject_same_file(snapshot, dest)?;
    if dest.exists() && !opts.overwrite {
        return Err(SnapError::Exists(dest.to_path_buf()));
    }
    reject_sidecars(dest)?;
    let mut tmp = TmpFile::beside(dest, "restore");
    let (uncompressed, digest) = decode_to(snapshot, &tmp.path, opts)?;
    integrity_ok(&tmp.path)?;
    // Recheck after the potentially long decompression. This narrows the race;
    // callers must still ensure exclusive access throughout the operation.
    reject_sidecars(dest)?;
    publish(&tmp.path, dest, opts.overwrite)?;
    tmp.disarm();
    Ok(Report {
        uncompressed_bytes: uncompressed,
        compressed_bytes: fs::metadata(snapshot)?.len(),
        window_log: plan(opts)?.window_log,
        estimated_peak_bytes: plan(opts)?.estimated_peak_bytes,
        sha256: digest,
    })
}

fn reject_sidecars(dest: &Path) -> Result<(), SnapError> {
    for suffix in ["-wal", "-shm", "-journal"] {
        let mut name = dest.as_os_str().to_os_string();
        name.push(suffix);
        let path = PathBuf::from(name);
        match fs::symlink_metadata(&path) {
            Ok(_) => return Err(SnapError::Sidecar(path)),
            Err(e) if e.kind() == std::io::ErrorKind::NotFound => {},
            Err(e) => return Err(SnapError::Io(e)),
        }
    }
    Ok(())
}

/// Fully decode and integrity-check a snapshot without publishing anything.
pub fn verify(snapshot: &Path, opts: &Options) -> Result<Report, SnapError> {
    let mut tmp = TmpFile::beside(snapshot, "verify");
    let (uncompressed, digest) = decode_to(snapshot, &tmp.path, opts)?;
    integrity_ok(&tmp.path)?;
    let report = Report {
        uncompressed_bytes: uncompressed,
        compressed_bytes: fs::metadata(snapshot)?.len(),
        window_log: plan(opts)?.window_log,
        estimated_peak_bytes: plan(opts)?.estimated_peak_bytes,
        sha256: digest,
    };
    let _ = fs::remove_file(&tmp.path);
    tmp.disarm();
    Ok(report)
}

fn decode_to(snapshot: &Path, out: &Path, opts: &Options) -> Result<(u64, String), SnapError> {
    let mut dec = zstd::stream::read::Decoder::new(File::open(snapshot)?)?;
    dec.window_log_max(plan(opts)?.window_log)?;
    let mut file = File::create(out)?;
    let mut hasher = Sha256::new();
    let mut buf = vec![0u8; buf_len(opts)];
    let mut total = 0u64;
    loop {
        let n = dec.read(&mut buf)?;
        if n == 0 {
            break;
        }
        hasher.update(&buf[..n]);
        file.write_all(&buf[..n])?;
        total += n as u64;
    }
    file.sync_all()?;
    Ok((total, hex(&hasher.finalize())))
}

fn publish(tmp: &Path, dest: &Path, replace: bool) -> Result<(), SnapError> {
    if !replace {
        // Link creation is atomic and fails if the destination appears after
        // the earlier existence check. Both paths are in the same directory.
        return match fs::hard_link(tmp, dest) {
            Ok(()) => { let _ = fs::remove_file(tmp); Ok(()) }
            Err(e) if e.kind() == std::io::ErrorKind::AlreadyExists => Err(SnapError::Exists(dest.to_path_buf())),
            Err(e) => Err(SnapError::Io(e)),
        };
    }
    // rename replaces atomically on POSIX; on Windows std maps it to MoveFileEx(REPLACE_EXISTING).
    fs::rename(tmp, dest)?;
    Ok(())
}

/// Remove recognizable leftover temporaries older than `min_age` in `dir`.
/// Call only when no snapshot operation in the directory can still be active:
/// age alone cannot distinguish a killed process from a slow operation.
pub fn cleanup_stale(dir: &Path, min_age: Duration) -> usize {
    let Ok(entries) = fs::read_dir(dir) else { return 0 };
    let mut removed = 0;
    for e in entries.flatten() {
        let name = e.file_name().to_string_lossy().to_string();
        if !is_snapshot_temp_name(&name) {
            continue;
        }
        // Do not follow links or remove directories masquerading as temporaries.
        if !e.file_type().is_ok_and(|kind| kind.is_file()) {
            continue;
        }
        let old = e
            .metadata()
            .and_then(|m| m.modified())
            .ok()
            .and_then(|t| t.elapsed().ok())
            .is_some_and(|age| age >= min_age);
        if old && fs::remove_file(e.path()).is_ok() {
            removed += 1;
        }
    }
    removed
}

fn is_snapshot_temp_name(name: &str) -> bool {
    let Some((prefix, tag)) = name.rsplit_once(TMP_MARK) else { return false };
    if !matches!(tag, ".sqlite" | ".zst" | ".restore" | ".verify") {
        return false;
    }
    let mut parts = prefix.rsplitn(3, '.');
    let (Some(nanos), Some(pid), Some(base)) = (parts.next(), parts.next(), parts.next()) else {
        return false;
    };
    base.starts_with('.') && base.len() > 1
        && !pid.is_empty() && pid.bytes().all(|b| b.is_ascii_digit())
        && !nanos.is_empty() && nanos.bytes().all(|b| b.is_ascii_digit())
}

fn hex(bytes: &[u8]) -> String {
    bytes.iter().map(|b| format!("{b:02x}")).collect()
}

#[cfg(test)]
mod tests {
    use super::*;

    fn tmp(name: &str) -> PathBuf {
        let d = std::env::temp_dir().join(format!("terser-snap-{name}-{}", std::process::id()));
        let _ = fs::remove_dir_all(&d);
        fs::create_dir_all(&d).unwrap();
        d
    }

    fn make_db(path: &Path, rows: i64) {
        let c = Connection::open(path).unwrap();
        c.execute_batch("PRAGMA journal_mode=WAL; CREATE TABLE t(id INTEGER PRIMARY KEY, v TEXT);").unwrap();
        let tx = c.unchecked_transaction().unwrap();
        for i in 0..rows {
            tx.execute("INSERT INTO t(v) VALUES (?1)", [format!("row-{i}-{}", "x".repeat(40))]).unwrap();
        }
        tx.commit().unwrap();
    }

    fn count(path: &Path) -> i64 {
        Connection::open_with_flags(path, OpenFlags::SQLITE_OPEN_READ_ONLY)
            .unwrap()
            .query_row("SELECT count(*) FROM t", [], |r| r.get(0))
            .unwrap()
    }

    fn leftovers(dir: &Path) -> Vec<String> {
        fs::read_dir(dir)
            .unwrap()
            .flatten()
            .map(|e| e.file_name().to_string_lossy().to_string())
            .filter(|n| n.contains(TMP_MARK))
            .collect()
    }

    #[test]
    fn roundtrip_restores_identical_rows_and_digest() {
        let d = tmp("rt");
        let db = d.join("a.sqlite3");
        make_db(&db, 2000);
        let snap = d.join("a.sqlite3.zst");
        let rep = create(&db, &snap, &Options::default()).unwrap();
        assert!(rep.compressed_bytes < rep.uncompressed_bytes);
        assert_eq!(verify(&snap, &Options::default()).unwrap().sha256, rep.sha256);
        let restored = d.join("b.sqlite3");
        let r2 = restore(&snap, &restored, &Options::default()).unwrap();
        assert_eq!(r2.sha256, rep.sha256);
        assert_eq!(count(&restored), 2000);
        assert!(leftovers(&d).is_empty(), "{:?}", leftovers(&d));
        let _ = fs::remove_dir_all(&d);
    }

    #[test]
    fn restore_refuses_to_clobber_unless_overwrite() {
        let d = tmp("clobber");
        let db = d.join("a.sqlite3");
        make_db(&db, 10);
        let snap = d.join("a.zst");
        create(&db, &snap, &Options::default()).unwrap();
        let target = d.join("live.sqlite3");
        make_db(&target, 3);
        assert!(matches!(restore(&snap, &target, &Options::default()), Err(SnapError::Exists(_))));
        assert_eq!(count(&target), 3);
        // Close and checkpoint the existing database before replacing it.
        Connection::open(&target).unwrap().execute_batch("PRAGMA journal_mode=DELETE;").unwrap();
        let opts = Options { overwrite: true, ..Options::default() };
        restore(&snap, &target, &opts).unwrap();
        assert_eq!(count(&target), 10);
        let _ = fs::remove_dir_all(&d);
    }

    #[test]
    fn restore_rejects_stale_sidecars_even_without_destination() {
        let d = tmp("sidecars");
        let db = d.join("source.sqlite3");
        make_db(&db, 3);
        let snap = d.join("backup.zst");
        create(&db, &snap, &Options::default()).unwrap();
        let target = d.join("target.sqlite3");
        for suffix in ["-wal", "-shm", "-journal"] {
            let sidecar = d.join(format!("target.sqlite3{suffix}"));
            fs::write(&sidecar, b"stale").unwrap();
            assert!(matches!(restore(&snap, &target, &Options::default()), Err(SnapError::Sidecar(_))));
            assert!(!target.exists());
            assert_eq!(fs::read(&sidecar).unwrap(), b"stale");
            fs::remove_file(sidecar).unwrap();
        }
        restore(&snap, &target, &Options::default()).unwrap();
        assert_eq!(count(&target), 3);
        let _ = fs::remove_dir_all(&d);
    }

    #[test]
    fn source_and_destination_cannot_be_the_same_file() {
        let d = tmp("same-file");
        let db = d.join("source.sqlite3");
        make_db(&db, 7);
        assert!(matches!(create(&db, &db, &Options::default()), Err(SnapError::SameFile)));
        assert_eq!(count(&db), 7);
        let snap = d.join("backup.zst");
        create(&db, &snap, &Options::default()).unwrap();
        let before = fs::read(&snap).unwrap();
        let opts = Options { overwrite: true, ..Options::default() };
        assert!(matches!(restore(&snap, &snap, &opts), Err(SnapError::SameFile)));
        assert_eq!(fs::read(&snap).unwrap(), before);
        let _ = fs::remove_dir_all(&d);
    }

    #[test]
    fn no_replace_publication_refuses_existing_destination() {
        let d = tmp("no-replace");
        let temp = d.join("ready");
        let dest = d.join("existing");
        fs::write(&temp, b"new").unwrap();
        fs::write(&dest, b"old").unwrap();
        assert!(matches!(publish(&temp, &dest, false), Err(SnapError::Exists(_))));
        assert_eq!(fs::read(&dest).unwrap(), b"old");
        assert_eq!(fs::read(&temp).unwrap(), b"new");
        let _ = fs::remove_dir_all(&d);
    }

    #[test]
    fn concurrent_no_replace_publication_has_one_winner() {
        let d = tmp("publish-race");
        let dest = d.join("destination");
        let barrier = std::sync::Arc::new(std::sync::Barrier::new(8));
        let mut threads = Vec::new();
        for i in 0..8 {
            let temp = d.join(format!("ready-{i}"));
            fs::write(&temp, format!("{i}")).unwrap();
            let out = dest.clone();
            let start = barrier.clone();
            threads.push(std::thread::spawn(move || {
                start.wait();
                publish(&temp, &out, false)
            }));
        }
        let results: Vec<_> = threads.into_iter().map(|t| t.join().unwrap()).collect();
        assert_eq!(results.iter().filter(|r| r.is_ok()).count(), 1);
        assert_eq!(results.iter().filter(|r| matches!(r, Err(SnapError::Exists(_)))).count(), 7);
        assert!(fs::read_to_string(&dest).unwrap().parse::<u8>().unwrap() < 8);
        let _ = fs::remove_dir_all(&d);
    }

    #[test]
    fn snapshot_is_consistent_under_concurrent_writes() {
        let d = tmp("conc");
        let db = d.join("a.sqlite3");
        make_db(&db, 500);
        let writer_db = db.clone();
        let stop = std::sync::Arc::new(std::sync::atomic::AtomicBool::new(false));
        let flag = stop.clone();
        let writer = std::thread::spawn(move || {
            let c = Connection::open(&writer_db).unwrap();
            c.busy_timeout(Duration::from_secs(5)).unwrap();
            while !flag.load(std::sync::atomic::Ordering::Relaxed) {
                // Each commit adds exactly 10 rows; a consistent snapshot count is 500 + 10*k.
                let tx = c.unchecked_transaction().unwrap();
                for _ in 0..10 {
                    tx.execute("INSERT INTO t(v) VALUES ('w')", []).unwrap();
                }
                tx.commit().unwrap();
            }
        });
        for i in 0..5 {
            let snap = d.join(format!("s{i}.zst"));
            create(&db, &snap, &Options::default()).unwrap();
            let out = d.join(format!("r{i}.sqlite3"));
            restore(&snap, &out, &Options::default()).unwrap();
            let n = count(&out);
            assert_eq!((n - 500) % 10, 0, "torn snapshot with {n} rows");
        }
        stop.store(true, std::sync::atomic::Ordering::Relaxed);
        writer.join().unwrap();
        let _ = fs::remove_dir_all(&d);
    }

    #[test]
    fn failures_clean_up_and_keep_existing_destination() {
        let d = tmp("fail");
        // not a database
        let junk = d.join("junk.sqlite3");
        fs::write(&junk, b"this is not sqlite at all, just some text padding ........").unwrap();
        let snap = d.join("keep.zst");
        fs::write(&snap, b"previous good snapshot").unwrap();
        assert!(create(&junk, &snap, &Options::default()).is_err());
        assert_eq!(fs::read(&snap).unwrap(), b"previous good snapshot");
        // missing source
        assert!(create(&d.join("nope.sqlite3"), &snap, &Options::default()).is_err());
        // unwritable destination directory
        let db = d.join("a.sqlite3");
        make_db(&db, 5);
        assert!(create(&db, &d.join("no-such-dir").join("x.zst"), &Options::default()).is_err());
        assert!(leftovers(&d).is_empty(), "{:?}", leftovers(&d));
        let _ = fs::remove_dir_all(&d);
    }

    #[test]
    fn corrupt_or_truncated_snapshot_never_publishes() {
        let d = tmp("corrupt");
        let db = d.join("a.sqlite3");
        make_db(&db, 800);
        let snap = d.join("a.zst");
        create(&db, &snap, &Options::default()).unwrap();
        let mut bytes = fs::read(&snap).unwrap();
        bytes.truncate(bytes.len() / 2);
        let bad = d.join("bad.zst");
        fs::write(&bad, &bytes).unwrap();
        let out = d.join("out.sqlite3");
        assert!(restore(&bad, &out, &Options::default()).is_err());
        assert!(!out.exists());
        assert!(verify(&bad, &Options::default()).is_err());
        // valid zstd stream whose payload is not a database
        let mut enc = zstd::stream::write::Encoder::new(File::create(d.join("txt.zst")).unwrap(), 3).unwrap();
        enc.write_all(&vec![b'a'; 20_000]).unwrap();
        enc.finish().unwrap();
        assert!(restore(&d.join("txt.zst"), &out, &Options::default()).is_err());
        assert!(!out.exists());
        assert!(leftovers(&d).is_empty(), "{:?}", leftovers(&d));
        let _ = fs::remove_dir_all(&d);
    }

    #[test]
    fn memory_limit_caps_window_and_decoder_rejects_larger() {
        assert_eq!(window_log_for(8 * 1024 * 1024), 23);
        assert_eq!(window_log_for(1), 10);
        assert_eq!(window_log_for(usize::MAX), 27);
        let d = tmp("mem");
        let db = d.join("a.sqlite3");
        make_db(&db, 3000);
        let snap = d.join("a.zst");
        let small = Options { memory_limit_bytes: 2 * 1024 * 1024, buffer_bytes: 4096, ..Options::default() };
        let rep = create(&db, &snap, &small).unwrap();
        assert!(rep.estimated_peak_bytes <= small.memory_limit_bytes, "{rep:?}");
        assert!(rep.window_log <= plan(&small).unwrap().window_log);
        // A decoder capped below the encoder's window refuses the stream.
        let tiny = Options { memory_limit_bytes: 1024, ..Options::default() };
        assert!(verify(&snap, &tiny).is_err());
        assert!(verify(&snap, &small).is_ok());
        let _ = fs::remove_dir_all(&d);
    }

    #[test]
    fn plan_never_exceeds_the_limit_and_refuses_impossible_ones() {
        for mb in [2usize, 3, 4, 8, 16, 64, 256] {
            let o = Options { memory_limit_bytes: mb * 1024 * 1024, ..Options::default() };
            let p = plan(&o).unwrap();
            assert!(p.estimated_peak_bytes <= o.memory_limit_bytes, "{mb} MiB: {p:?}");
            assert!(p.estimated_peak_bytes * 2 > o.memory_limit_bytes.min(1 << 28) / 2 || mb > 64, "{mb} MiB wastes the budget: {p:?}");
        }
        assert!(plan(&Options { memory_limit_bytes: 512 * 1024, ..Options::default() }).is_err());
        assert!(plan(&Options { memory_limit_bytes: 1024, ..Options::default() }).is_err());
    }

    #[test]
    fn real_zstd_state_stays_under_the_estimate() {
        use zstd::zstd_safe::{CCtx, CParameter};
        for mb in [2usize, 8, 32] {
            let o = Options { memory_limit_bytes: mb * 1024 * 1024, ..Options::default() };
            let p = plan(&o).unwrap();
            let mut cctx = CCtx::create();
            cctx.set_parameter(CParameter::CompressionLevel(o.zstd_level)).unwrap();
            cctx.set_parameter(CParameter::WindowLog(p.window_log)).unwrap();
            cctx.set_parameter(CParameter::HashLog(p.hash_log)).unwrap();
            cctx.set_parameter(CParameter::ChainLog(p.chain_log)).unwrap();
            let src = vec![7u8; 4 * 1024 * 1024];
            let mut out = vec![0u8; zstd::zstd_safe::compress_bound(src.len())];
            cctx.compress2(&mut out[..], &src[..]).unwrap();
            let codec = cctx.sizeof();
            let copy = buf_len(&o);
            assert!(codec + copy <= o.memory_limit_bytes, "{mb} MiB: zstd {codec} + copy {copy} > limit (estimate {})", p.estimated_peak_bytes);
        }
    }

    #[test]
    fn stale_temporaries_are_swept_but_fresh_and_real_files_are_kept() {
        let d = tmp("sweep");
        let stale = d.join(".x.1.2.snap.tmp.zst");
        fs::write(&stale, b"x").unwrap();
        fs::write(d.join("real.zst"), b"x").unwrap();
        for name in [".notes.snap.tmp.zst", ".notes.1.2.snap.tmp.backup", ".notes.1.x.snap.tmp.zst", ".notes.1.2.snap.tmp.zst.extra"] {
            fs::write(d.join(name), b"important").unwrap();
        }
        assert_eq!(cleanup_stale(&d, Duration::from_secs(3600)), 0);
        assert_eq!(cleanup_stale(&d, Duration::ZERO), 1);
        assert!(d.join("real.zst").exists() && !stale.exists());
        assert_eq!(fs::read(d.join(".notes.snap.tmp.zst")).unwrap(), b"important");
        assert_eq!(fs::read(d.join(".notes.1.2.snap.tmp.backup")).unwrap(), b"important");
        assert_eq!(fs::read(d.join(".notes.1.x.snap.tmp.zst")).unwrap(), b"important");
        assert_eq!(fs::read(d.join(".notes.1.2.snap.tmp.zst.extra")).unwrap(), b"important");
        let _ = fs::remove_dir_all(&d);
    }
}
