//! `terser-confine`: run one command with OS-enforced filesystem and network confinement.
//!
//! Usage: `terser-confine [--ro DIR]... [--rw DIR]... [--cwd DIR] [--env K=V]... -- CMD [ARGS...]`
//!
//! With any `--env`, the child gets exactly those variables (the helper keeps its own).
//!
//! * Windows: the child runs in a fresh AppContainer (no capabilities, so no network and no
//!   access to files outside the grants). `--ro`/`--rw` grant the container's SID an ACE on
//!   each directory for the child's lifetime; the grants and the profile are removed on exit.
//! * Linux: network is cut with an unprivileged user+net namespace; the filesystem is limited
//!   with Landlock (read/exec on `--ro`, full access on `--rw`).
//! * Anything else, or any step that fails: exit 125 without running the command (fail closed).
//!
//! Exit status is the child's. The caller must still verify enforcement with a probe; this
//! binary never reports success for confinement it could not apply.

const FAIL_CLOSED: i32 = 125;

struct Args {
    ro: Vec<String>,
    rw: Vec<String>,
    cwd: Option<String>,
    env: Option<Vec<(String, String)>>,
    cmd: Vec<String>,
}

fn parse(args: &[String]) -> Result<Args, String> {
    let mut out = Args { ro: vec![], rw: vec![], cwd: None, env: None, cmd: vec![] };
    let mut i = 0;
    while i < args.len() {
        match args[i].as_str() {
            "--" => {
                out.cmd = args[i + 1..].to_vec();
                break;
            }
            "--ro" | "--rw" | "--cwd" | "--env" => {
                let v = args.get(i + 1).ok_or_else(|| format!("{} needs a value", args[i]))?.clone();
                match args[i].as_str() {
                    "--ro" => out.ro.push(v),
                    "--rw" => out.rw.push(v),
                    "--env" => {
                        let (k, val) = v.split_once('=').ok_or("--env needs K=V")?;
                        out.env.get_or_insert_with(Vec::new).push((k.to_string(), val.to_string()));
                    }
                    _ => out.cwd = Some(v),
                }
                i += 2;
            }
            other => return Err(format!("unknown argument {other}")),
        }
    }
    if out.cmd.is_empty() {
        return Err("no command after --".into());
    }
    Ok(out)
}

fn main() {
    let argv: Vec<String> = std::env::args().skip(1).collect();
    let args = match parse(&argv) {
        Ok(a) => a,
        Err(e) => {
            eprintln!("terser-confine: {e}");
            std::process::exit(FAIL_CLOSED);
        }
    };
    match platform::run(&args) {
        Ok(code) => std::process::exit(code),
        Err(e) => {
            eprintln!("terser-confine: cannot confine: {e}");
            std::process::exit(FAIL_CLOSED);
        }
    }
}

#[cfg(windows)]
mod platform {
    use super::Args;
    use std::ffi::{c_void, OsStr};
    use std::os::windows::ffi::OsStrExt;
    use std::ptr::{null, null_mut};

    type Handle = *mut c_void;
    type Psid = *mut c_void;

    #[repr(C)]
    struct SidAndAttributes { sid: Psid, attributes: u32 }
    #[repr(C)]
    struct SecurityCapabilities { app_container_sid: Psid, capabilities: *mut SidAndAttributes, capability_count: u32, reserved: u32 }
    #[repr(C)]
    struct Trustee { multiple: *mut c_void, operation: u32, form: u32, kind: u32, name: *mut u16 }
    #[repr(C)]
    struct ExplicitAccess { permissions: u32, mode: u32, inheritance: u32, trustee: Trustee }
    #[repr(C)]
    struct StartupInfoW {
        cb: u32, reserved: *mut u16, desktop: *mut u16, title: *mut u16, x: u32, y: u32, xs: u32, ys: u32,
        xc: u32, yc: u32, fill: u32, flags: u32, show: u16, cb_reserved2: u16, reserved2: *mut u8,
        std_in: Handle, std_out: Handle, std_err: Handle,
    }
    #[repr(C)]
    struct StartupInfoExW { info: StartupInfoW, attrs: *mut c_void }
    #[repr(C)]
    struct ProcessInformation { process: Handle, thread: Handle, pid: u32, tid: u32 }

    #[link(name = "userenv")]
    extern "system" {
        fn CreateAppContainerProfile(name: *const u16, display: *const u16, desc: *const u16, caps: *mut SidAndAttributes, n: u32, sid: *mut Psid) -> i32;
        fn DeleteAppContainerProfile(name: *const u16) -> i32;
    }
    #[link(name = "advapi32")]
    extern "system" {
        fn GetNamedSecurityInfoW(path: *const u16, kind: u32, info: u32, o: *mut Psid, g: *mut Psid, dacl: *mut *mut c_void, sacl: *mut *mut c_void, sd: *mut *mut c_void) -> u32;
        fn SetEntriesInAclW(n: u32, entries: *mut ExplicitAccess, old: *mut c_void, new: *mut *mut c_void) -> u32;
        fn SetNamedSecurityInfoW(path: *const u16, kind: u32, info: u32, o: Psid, g: Psid, dacl: *mut c_void, sacl: *mut c_void) -> u32;
        fn FreeSid(sid: Psid) -> *mut c_void;
    }
    #[link(name = "kernel32")]
    extern "system" {
        fn LocalFree(p: *mut c_void) -> *mut c_void;
        fn GetStdHandle(n: u32) -> Handle;
        fn InitializeProcThreadAttributeList(list: *mut c_void, count: u32, flags: u32, size: *mut usize) -> i32;
        fn UpdateProcThreadAttribute(list: *mut c_void, flags: u32, attr: usize, value: *mut c_void, size: usize, prev: *mut c_void, ret: *mut usize) -> i32;
        fn DeleteProcThreadAttributeList(list: *mut c_void);
        fn CreateProcessW(app: *const u16, cmd: *mut u16, pa: *const c_void, ta: *const c_void, inherit: i32, flags: u32, env: *const c_void, cwd: *const u16, si: *const StartupInfoW, pi: *mut ProcessInformation) -> i32;
        fn WaitForSingleObject(h: Handle, ms: u32) -> u32;
        fn GetExitCodeProcess(h: Handle, code: *mut u32) -> i32;
        fn CloseHandle(h: Handle) -> i32;
        fn SetHandleInformation(h: Handle, mask: u32, flags: u32) -> i32;
        fn GetCurrentProcessId() -> u32;
    }

    const EXTENDED_STARTUPINFO_PRESENT: u32 = 0x0008_0000;
    const CREATE_NO_WINDOW: u32 = 0x0800_0000;
    const CREATE_UNICODE_ENVIRONMENT: u32 = 0x400;
    const STARTF_USESTDHANDLES: u32 = 0x100;
    const ATTR_SECURITY_CAPABILITIES: usize = 0x0002_0009;
    const ATTR_HANDLE_LIST: usize = 0x0002_0002;
    const ALREADY_EXISTS: i32 = 0x800700B7u32 as i32;
    const READ_EXEC: u32 = 0x0012_00A9; // FILE_GENERIC_READ | FILE_GENERIC_EXECUTE
    const ALL_ACCESS: u32 = 0x001F_01FF;
    const SET_ACCESS: u32 = 2;
    const REVOKE_ACCESS: u32 = 4;
    const INHERIT_ALL: u32 = 3; // container + object inherit

    fn wide(s: &str) -> Vec<u16> {
        OsStr::new(s).encode_wide().chain(std::iter::once(0)).collect()
    }

    /// Windows command-line quoting that `CommandLineToArgvW` reverses.
    fn quote(arg: &str) -> String {
        if !arg.is_empty() && !arg.contains([' ', '\t', '\n', '\x0b', '"']) {
            return arg.to_string();
        }
        let mut out = String::from("\"");
        let mut slashes = 0usize;
        for c in arg.chars() {
            match c {
                '\\' => slashes += 1,
                '"' => { out.extend(std::iter::repeat('\\').take(slashes * 2 + 1)); out.push('"'); slashes = 0; }
                _ => { out.extend(std::iter::repeat('\\').take(slashes)); out.push(c); slashes = 0; }
            }
        }
        out.extend(std::iter::repeat('\\').take(slashes * 2));
        out.push('"');
        out
    }

    fn set_ace(path: &str, sid: Psid, perms: u32, mode: u32) -> Result<(), String> {
        let wpath = wide(path);
        unsafe {
            let (mut dacl, mut sd): (*mut c_void, *mut c_void) = (null_mut(), null_mut());
            let rc = GetNamedSecurityInfoW(wpath.as_ptr(), 1, 4, null_mut(), null_mut(), &mut dacl, null_mut(), &mut sd);
            if rc != 0 { return Err(format!("GetNamedSecurityInfo {path}: {rc}")); }
            let mut ea = ExplicitAccess {
                permissions: perms, mode, inheritance: INHERIT_ALL,
                trustee: Trustee { multiple: null_mut(), operation: 0, form: 0 /* TRUSTEE_IS_SID */, kind: 0, name: sid as *mut u16 },
            };
            let mut new: *mut c_void = null_mut();
            let rc = SetEntriesInAclW(1, &mut ea, dacl, &mut new);
            if rc != 0 { LocalFree(sd); return Err(format!("SetEntriesInAcl {path}: {rc}")); }
            let rc = SetNamedSecurityInfoW(wpath.as_ptr(), 1, 4, null_mut(), null_mut(), new, null_mut());
            LocalFree(new);
            LocalFree(sd);
            if rc != 0 { return Err(format!("SetNamedSecurityInfo {path}: {rc}")); }
        }
        Ok(())
    }

    pub fn run(args: &Args) -> Result<i32, String> {
        let name = format!("terser.sbx.{}", unsafe { GetCurrentProcessId() });
        let wname = wide(&name);
        let mut sid: Psid = null_mut();
        let mut granted: Vec<String> = vec![];
        let result = (|| -> Result<i32, String> {
            let hr = unsafe { CreateAppContainerProfile(wname.as_ptr(), wname.as_ptr(), wname.as_ptr(), null_mut(), 0, &mut sid) };
            if hr != 0 && hr != ALREADY_EXISTS { return Err(format!("CreateAppContainerProfile: 0x{:08x}", hr as u32)); }
            if sid.is_null() { return Err("no AppContainer SID".into()); }
            for (dirs, perms) in [(&args.ro, READ_EXEC), (&args.rw, ALL_ACCESS)] {
                for d in dirs {
                    set_ace(d, sid, perms, SET_ACCESS)?;
                    granted.push(d.clone());
                }
            }
            let cwd = args.cwd.clone().or_else(|| args.rw.first().cloned()).ok_or("no --cwd or --rw directory")?;
            let wcwd = wide(&cwd);
            let mut cmdline = wide(&args.cmd.iter().map(|a| quote(a)).collect::<Vec<_>>().join(" "));
            unsafe {
                let std = [GetStdHandle(0xFFFF_FFF6), GetStdHandle(0xFFFF_FFF5), GetStdHandle(0xFFFF_FFF4)]; // in, out, err
                for h in std { if !h.is_null() && h as isize != -1 { SetHandleInformation(h, 1, 1); } }
                let mut size = 0usize;
                InitializeProcThreadAttributeList(null_mut(), 2, 0, &mut size);
                let mut buf = vec![0u8; size];
                let list = buf.as_mut_ptr() as *mut c_void;
                if InitializeProcThreadAttributeList(list, 2, 0, &mut size) == 0 { return Err("InitializeProcThreadAttributeList".into()); }
                let mut caps = SecurityCapabilities { app_container_sid: sid, capabilities: null_mut(), capability_count: 0, reserved: 0 };
                if UpdateProcThreadAttribute(list, 0, ATTR_SECURITY_CAPABILITIES, &mut caps as *mut _ as *mut c_void, std::mem::size_of::<SecurityCapabilities>(), null_mut(), null_mut()) == 0 {
                    return Err("UpdateProcThreadAttribute(security capabilities)".into());
                }
                let mut hl = std;
                if UpdateProcThreadAttribute(list, 0, ATTR_HANDLE_LIST, hl.as_mut_ptr() as *mut c_void, std::mem::size_of_val(&hl), null_mut(), null_mut()) == 0 {
                    return Err("UpdateProcThreadAttribute(handle list)".into());
                }
                // Explicit child environment (UTF-16 block, sorted per CreateProcess rules).
                let env_block: Option<Vec<u16>> = args.env.as_ref().map(|vars| {
                    // CreateProcess for an AppContainer fails (203) unless LOCALAPPDATA is set.
                    let fallback = (String::from("LOCALAPPDATA"), cwd.clone());
                    let mut v: Vec<&(String, String)> = vars.iter().collect();
                    if !vars.iter().any(|(k, _)| k.eq_ignore_ascii_case("LOCALAPPDATA")) { v.push(&fallback); }
                    v.sort_by_key(|(k, _)| k.to_uppercase());
                    let mut b: Vec<u16> = vec![];
                    for (k, val) in v { b.extend(format!("{k}={val}").encode_utf16()); b.push(0); }
                    b.push(0);
                    if b.len() == 1 { b.push(0); }
                    b
                });
                let mut si: StartupInfoExW = std::mem::zeroed();
                si.info.cb = std::mem::size_of::<StartupInfoExW>() as u32;
                si.info.flags = STARTF_USESTDHANDLES;
                si.info.std_in = std[0]; si.info.std_out = std[1]; si.info.std_err = std[2];
                si.attrs = list;
                let mut pi: ProcessInformation = std::mem::zeroed();
                let ok = CreateProcessW(null(), cmdline.as_mut_ptr(), null(), null(), 1, EXTENDED_STARTUPINFO_PRESENT | CREATE_NO_WINDOW | CREATE_UNICODE_ENVIRONMENT, env_block.as_ref().map_or(null(), |b| b.as_ptr() as *const c_void), wcwd.as_ptr(), &si.info, &mut pi);
                let err = std::io::Error::last_os_error();
                DeleteProcThreadAttributeList(list);
                if ok == 0 { return Err(format!("CreateProcess: {err}")); }
                WaitForSingleObject(pi.process, 0xFFFF_FFFF);
                let mut code = 1u32;
                GetExitCodeProcess(pi.process, &mut code);
                CloseHandle(pi.process);
                CloseHandle(pi.thread);
                Ok(code as i32)
            }
        })();
        // Always undo the grants and the profile, whether or not the child ran.
        for d in &granted { let _ = set_ace(d, sid, 0, REVOKE_ACCESS); }
        unsafe {
            DeleteAppContainerProfile(wname.as_ptr());
            if !sid.is_null() { FreeSid(sid); }
        }
        result
    }
}

#[cfg(target_os = "linux")]
mod platform {
    use super::Args;
    use std::ffi::CString;
    use std::os::unix::ffi::OsStrExt;
    use std::os::unix::process::CommandExt;

    #[repr(C)]
    struct RulesetAttr { handled_access_fs: u64 }
    #[repr(C, packed)]
    struct PathBeneath { allowed_access: u64, parent_fd: i32 }

    const EXEC: u64 = 1 << 0;
    const READ_FILE: u64 = 1 << 2;
    const READ_DIR: u64 = 1 << 3;
    const ALL_FS_V1: u64 = (1 << 13) - 1;

    fn landlock(ro: &[String], rw: &[String]) -> Result<(), String> {
        unsafe {
            if libc::prctl(libc::PR_SET_NO_NEW_PRIVS, 1, 0, 0, 0) != 0 { return Err("PR_SET_NO_NEW_PRIVS".into()); }
            let attr = RulesetAttr { handled_access_fs: ALL_FS_V1 };
            let fd = libc::syscall(444, &attr as *const _, std::mem::size_of::<RulesetAttr>(), 0u32) as i32;
            if fd < 0 { return Err(format!("landlock unavailable: {}", std::io::Error::last_os_error())); }
            for (dirs, access) in [(ro, READ_FILE | READ_DIR | EXEC), (rw, ALL_FS_V1)] {
                for d in dirs {
                    let c = CString::new(std::ffi::OsStr::new(d).as_bytes()).map_err(|e| e.to_string())?;
                    let pfd = libc::open(c.as_ptr(), libc::O_PATH | libc::O_CLOEXEC);
                    if pfd < 0 { return Err(format!("open {d}: {}", std::io::Error::last_os_error())); }
                    let rule = PathBeneath { allowed_access: access, parent_fd: pfd };
                    let rc = libc::syscall(445, fd, 1u32, &rule as *const _, 0u32);
                    libc::close(pfd);
                    if rc != 0 { return Err(format!("landlock_add_rule {d}: {}", std::io::Error::last_os_error())); }
                }
            }
            if libc::syscall(446, fd, 0u32) != 0 { return Err(format!("landlock_restrict_self: {}", std::io::Error::last_os_error())); }
            libc::close(fd);
        }
        Ok(())
    }

    pub fn run(args: &Args) -> Result<i32, String> {
        unsafe {
            if libc::unshare(libc::CLONE_NEWUSER | libc::CLONE_NEWNET) != 0 {
                return Err(format!("unshare user+net namespace: {}", std::io::Error::last_os_error()));
            }
        }
        // System dirs the interpreter needs; the caller adds its own via --ro.
        let mut ro = args.ro.clone();
        for d in ["/usr", "/lib", "/lib64", "/bin", "/sbin", "/etc"] {
            if std::path::Path::new(d).exists() { ro.push(d.to_string()); }
        }
        landlock(&ro, &args.rw)?;
        let mut cmd = std::process::Command::new(&args.cmd[0]);
        cmd.args(&args.cmd[1..]);
        if let Some(cwd) = args.cwd.as_ref().or(args.rw.first()) { cmd.current_dir(cwd); }
        if let Some(vars) = &args.env { cmd.env_clear().envs(vars.iter().map(|(k, v)| (k, v))); }
        Err(format!("exec {}: {}", args.cmd[0], cmd.exec()))
    }
}

#[cfg(not(any(windows, target_os = "linux")))]
mod platform {
    use super::Args;
    pub fn run(_: &Args) -> Result<i32, String> {
        Err("no OS confinement backend on this platform".into())
    }
}

#[cfg(test)]
mod tests {
    use super::parse;

    fn v(items: &[&str]) -> Vec<String> { items.iter().map(|s| s.to_string()).collect() }

    #[test]
    fn parses_grants_and_command() {
        let a = parse(&v(&["--ro", "a", "--rw", "b", "--cwd", "c", "--", "py", "-I"])).unwrap();
        assert_eq!((a.ro, a.rw, a.cwd, a.cmd), (v(&["a"]), v(&["b"]), Some("c".into()), v(&["py", "-I"])));
    }

    #[test]
    fn rejects_missing_command_and_unknown_flags() {
        assert!(parse(&v(&["--ro", "a"])).is_err());
        assert!(parse(&v(&["--bogus", "--", "x"])).is_err());
        assert!(parse(&v(&["--ro"])).is_err());
    }

    #[test]
    fn collects_explicit_environment() {
        let a = parse(&v(&["--env", "A=1", "--env", "B=x=y", "--", "p"])).unwrap();
        assert_eq!(a.env, Some(vec![("A".into(), "1".into()), ("B".into(), "x=y".into())]));
        assert!(parse(&v(&["--env", "NOEQ", "--", "p"])).is_err());
        assert_eq!(parse(&v(&["--", "p"])).unwrap().env, None);
    }
}
