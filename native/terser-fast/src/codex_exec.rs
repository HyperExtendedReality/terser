use std::env;
use std::ffi::{OsStr, OsString};
use std::io::{self, Write};
use std::path::Path;
use std::process::{Command, ExitStatus, Stdio};

pub fn run_cli(args: &[OsString]) -> i32 {
    match args {
        [separator, argv @ ..] if separator == "--" && !argv.is_empty() => run(argv, None),
        [flag, session, separator, argv @ ..]
            if flag == "--sid" && separator == "--" && !argv.is_empty() =>
        {
            run(argv, Some(session.to_str().unwrap_or_default()))
        }
        _ => {
            let _ = writeln!(
                io::stderr(),
                "Usage: terse exec [--sid <session-id>] -- <program> [args...]"
            );
            2
        }
    }
}

pub fn run(argv: &[OsString], session: Option<&str>) -> i32 {
    let Some(program) = argv.first() else {
        return 2;
    };
    let child = command(program)
        .args(&argv[1..])
        .stdin(Stdio::null())
        .stdout(Stdio::piped())
        .stderr(Stdio::piped())
        .spawn();
    let child = match child {
        Ok(child) => child,
        Err(err) => {
            let _ = writeln!(io::stderr(), "{}: {err}", program.to_string_lossy());
            return if err.kind() == io::ErrorKind::NotFound {
                127
            } else {
                126
            };
        }
    };
    let output = match child.wait_with_output() {
        Ok(output) => output,
        Err(err) => {
            let _ = writeln!(io::stderr(), "{}: {err}", program.to_string_lossy());
            return 1;
        }
    };
    let session = session.map(str::to_owned).unwrap_or_else(|| {
        env::var("TERSER_SESSION_ID")
            .ok()
            .filter(|value| !value.is_empty())
            .or_else(|| env::var("CODEX_THREAD_ID").ok())
            .unwrap_or_default()
    });
    let mut stdout = output.stdout;
    if !crate::config::load_config().sensitive_persistence_guard
        && output.status.success()
        && output.stderr.is_empty()
        && !session.is_empty()
        && program
            .to_str()
            .is_some_and(|name| maybe_delta(name, &stdout))
        && argv.iter().all(|arg| arg.to_str().is_some())
    {
        if let Some(delta) = archived_delta(&session, argv, &stdout) {
            stdout = delta;
        }
    }
    let _ = io::stdout().lock().write_all(&stdout);
    let _ = io::stderr().lock().write_all(&output.stderr);
    exit_code(output.status)
}

#[cfg(windows)]
fn command(program: &OsStr) -> Command {
    use std::os::windows::process::CommandExt;
    let mut child = Command::new(program);
    child.creation_flags(0x0800_0000); // CREATE_NO_WINDOW
    child
}

#[cfg(not(windows))]
fn command(program: &OsStr) -> Command {
    Command::new(program)
}

fn maybe_delta(program: &str, stdout: &[u8]) -> bool {
    // A conservative prefilter. Python still owns eligibility, exact-redaction checks,
    // archive transactions, and the existing per-session delta state format.
    if !(300..=32768 * 4).contains(&stdout.len()) || !program.is_ascii() {
        return false;
    }
    let program = program.to_ascii_lowercase();
    [
        "python",
        "uv",
        "pytest",
        "unittest",
        "jest",
        "vitest",
        "mocha",
        "npm",
        "pnpm",
        "yarn",
        "cargo",
        "go",
        "dotnet",
        "gradle",
        "mvn",
        "gh",
        "terraform",
        "tofu",
        "kubectl",
        "docker",
        "npx",
        "tsc",
        "mypy",
        "pyright",
        "ruff",
        "eslint",
        "biome",
        "oxlint",
        "flake8",
        "git",
    ]
    .iter()
    .any(|prefix| program.starts_with(prefix))
        && std::str::from_utf8(stdout)
            .is_ok_and(|text| (300..=32768).contains(&text.chars().count()))
}

fn archived_delta(session: &str, argv: &[OsString], stdout: &[u8]) -> Option<Vec<u8>> {
    let hook = super::resolve_hook_script(None)?;
    let script = Path::new(&hook).with_file_name("output_compressor.py");
    let (python, prefix) = super::find_python_bin()?;
    let mut child = command(OsStr::new(&python))
        .args(prefix)
        .args(["-E", "-s", "-X", "utf8"])
        .arg(script)
        .args(["--codex-delta", session, "--"])
        .args(argv)
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .stderr(Stdio::null())
        .spawn()
        .ok()?;
    let mut input = child.stdin.take()?;
    let (output, sent) = std::thread::scope(|scope| {
        let sender = scope.spawn(move || input.write_all(stdout));
        (child.wait_with_output(), sender.join().ok())
    });
    let output = output.ok()?;
    (sent?.is_ok() && output.status.success()).then_some(output.stdout)
}

fn exit_code(status: ExitStatus) -> i32 {
    #[cfg(unix)]
    {
        use std::os::unix::process::ExitStatusExt;
        if let Some(signal) = status.signal() {
            return 128 + signal;
        }
    }
    status.code().unwrap_or(1)
}
