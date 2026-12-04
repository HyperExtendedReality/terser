"""Resource-limited execution backend for generated programs.

Honest scope.  This module bounds what a child process can CONSUME and kills it
reliably; it does not, on every platform, confine what it can ACCESS.

=================  =============================================  ==========================
Limit              Windows (Job Object via ctypes)                POSIX
=================  =============================================  ==========================
memory             enforced (per-process + job commit limit)      enforced (RLIMIT_AS)
cpu time           enforced (job user-time limit)                 enforced (RLIMIT_CPU)
wall time          enforced (parent watchdog + job terminate)     enforced (parent + killpg)
output size        enforced (bounded drain, kill on overflow)     enforced (same)
process count      enforced (ActiveProcessLimit)                  NOT enforced (see below)
kill descendants   enforced (KILL_ON_JOB_CLOSE / TerminateJob)    enforced via process group*
filesystem         enforced via terser-confine (AppContainer)*    enforced via terser-confine
                                                                   (Landlock)*; else NOT enforced
network            enforced via terser-confine (AppContainer)*    enforced via terser-confine
                                                                   (user+net namespace)* or `unshare -rn`
secret env         enforced by scrubbing the child environment    same
=================  =============================================  ==========================

* ``terser-confine`` (native/terser-fast, Rust) is used only when ``require_confinement=True`` and a
  startup probe has PROVEN that this host denies a file read/write outside the grants and a loopback
  connect. Otherwise the capability is reported as not enforced and ``run`` fails closed. On Windows the
  child sees a private copy of the interpreter and only the scratch dir is writable; world-readable
  system files stay readable (AppContainer cannot hide them). Interpreters other than ``sys.executable``
  need their directory passed via ``allow_read``.

* a descendant that calls ``setsid`` can leave the group; POSIX RLIMIT_NPROC is per-user and
  cannot cap this child's tree safely, so it is reported as not enforced.

``run(mode="isolated")`` fails closed (``SandboxUnavailable``) when no limiting backend
exists or when ``require_confinement=True`` is asked for filesystem/network confinement the
host cannot enforce.  ``run(mode="trusted-local")`` is plain subprocess execution with a wall
clock and output cap; its result is labelled ``trusted-local`` and ``sandboxed=False``.  Even
in isolated mode ``fully_confined`` is False unless both filesystem and network are enforced,
so callers must not describe the result as a sandbox boundary.

Brokered programs use a line protocol on stdout/stdin served by ``mcp_broker.Broker``
(per-call authorization, budgets, audit). By default they require confinement and fail
closed on this backend. If confinement is explicitly disabled, the child can still use
the user's filesystem and network privileges directly, bypassing broker policy.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Callable

RPC_MARKER = b"\x01TERSER-RPC "


class SandboxUnavailable(RuntimeError):
    """The requested isolation cannot be provided on this host; nothing was executed."""


@dataclass
class SandboxLimits:
    memory_bytes: int = 512 * 1024 * 1024
    cpu_seconds: float = 30.0
    wall_seconds: float = 30.0
    max_processes: int = 8
    output_bytes: int = 1_000_000
    file_size_bytes: int = 64 * 1024 * 1024


@dataclass
class SandboxResult:
    returncode: int | None
    stdout: bytes
    stderr: bytes
    mode: str
    killed_reason: str | None  # timeout | cancelled | output_limit | None
    enforcement: dict[str, str]
    elapsed: float = 0.0
    output_truncated: bool = False
    notes: list[str] = field(default_factory=list)

    @property
    def sandboxed(self) -> bool:
        return self.fully_confined

    @property
    def fully_confined(self) -> bool:
        return self.mode == "isolated" and self.enforcement.get("filesystem", "").startswith("enforced") \
            and self.enforcement.get("network", "").startswith("enforced")

    def label(self) -> str:
        if self.mode != "isolated":
            return "trusted-local (plain subprocess; NOT sandboxed)"
        if self.fully_confined:
            return "isolated (resource limits + filesystem/network confinement)"
        return "resource-limited (OS limits on memory/CPU/time/processes; filesystem/network NOT confined)"


# --- environment scrubbing ---------------------------------------------------------------

_SECRET_RE = re.compile(
    r"(KEY|TOKEN|SECRET|PASSW|PASSWD|CREDENTIAL|AUTH|COOKIE|SESSION|BEARER|PRIVATE|CERT|SIGNATURE|"
    r"^AWS_|^AZURE_|^GOOGLE_|^GCP_|^GH_|^GITHUB_|^NPM_|^PYPI_|^OPENAI_|^ANTHROPIC_|^HF_|DSN|CONNECTION)",
    re.IGNORECASE,
)
_SAFE_ENV = frozenset({
    "PATH", "PATHEXT", "SYSTEMROOT", "SYSTEMDRIVE", "WINDIR", "COMSPEC", "TEMP", "TMP", "TMPDIR",
    "LANG", "LC_ALL", "LC_CTYPE", "TZ", "PYTHONIOENCODING", "PYTHONUTF8", "TERSER_CODE_MODE_ROOT",
    "NUMBER_OF_PROCESSORS", "PROCESSOR_ARCHITECTURE", "OS",
})


def is_secret_name(name: str) -> bool:
    return bool(_SECRET_RE.search(name))


def scrub_env(env: dict[str, str] | None = None, *, allow: tuple[str, ...] = (), home: str | None = None) -> dict[str, str]:
    """Allowlist environment: only known-safe names pass; ``allow`` adds explicit names."""
    src = dict(os.environ if env is None else env)
    explicit = {a.upper() for a in allow}
    out: dict[str, str] = {}
    for key, val in src.items():
        up = key.upper()
        if up in explicit or (up in _SAFE_ENV and not is_secret_name(key)):
            out[key] = val
    if home:
        out["HOME"] = home
        out["USERPROFILE"] = home
    return out


# --- Windows Job Object backend --------------------------------------------------------------

_WIN = None


def _win_api() -> Any:
    global _WIN
    if _WIN is not None:
        return _WIN
    import ctypes
    from ctypes import wintypes

    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    ntdll = ctypes.WinDLL("ntdll")

    class IO_COUNTERS(ctypes.Structure):
        _fields_ = [(n, ctypes.c_uint64) for n in (
            "ReadOperationCount", "WriteOperationCount", "OtherOperationCount",
            "ReadTransferCount", "WriteTransferCount", "OtherTransferCount")]

    class BASIC(ctypes.Structure):
        _fields_ = [("PerProcessUserTimeLimit", ctypes.c_int64), ("PerJobUserTimeLimit", ctypes.c_int64),
                    ("LimitFlags", wintypes.DWORD), ("MinimumWorkingSetSize", ctypes.c_size_t),
                    ("MaximumWorkingSetSize", ctypes.c_size_t), ("ActiveProcessLimit", wintypes.DWORD),
                    ("Affinity", ctypes.c_size_t), ("PriorityClass", wintypes.DWORD),
                    ("SchedulingClass", wintypes.DWORD)]

    class EXTENDED(ctypes.Structure):
        _fields_ = [("BasicLimitInformation", BASIC), ("IoInfo", IO_COUNTERS),
                    ("ProcessMemoryLimit", ctypes.c_size_t), ("JobMemoryLimit", ctypes.c_size_t),
                    ("PeakProcessMemoryUsed", ctypes.c_size_t), ("PeakJobMemoryUsed", ctypes.c_size_t)]

    class UI(ctypes.Structure):
        _fields_ = [("UIRestrictionsClass", wintypes.DWORD)]

    k32.CreateJobObjectW.restype = wintypes.HANDLE
    k32.CreateJobObjectW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR]
    k32.SetInformationJobObject.restype = wintypes.BOOL
    k32.SetInformationJobObject.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD]
    k32.AssignProcessToJobObject.restype = wintypes.BOOL
    k32.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
    k32.TerminateJobObject.restype = wintypes.BOOL
    k32.TerminateJobObject.argtypes = [wintypes.HANDLE, wintypes.UINT]
    k32.IsProcessInJob.restype = wintypes.BOOL
    k32.IsProcessInJob.argtypes = [wintypes.HANDLE, wintypes.HANDLE, ctypes.POINTER(wintypes.BOOL)]
    k32.CloseHandle.restype = wintypes.BOOL
    k32.CloseHandle.argtypes = [wintypes.HANDLE]
    ntdll.NtResumeProcess.argtypes = [wintypes.HANDLE]

    _WIN = {"ctypes": ctypes, "k32": k32, "ntdll": ntdll, "BASIC": BASIC, "EXTENDED": EXTENDED, "UI": UI}
    return _WIN


_JOB_LIMIT_PROCESS_TIME = 0x2
_JOB_LIMIT_JOB_TIME = 0x4
_JOB_LIMIT_ACTIVE_PROCESS = 0x8
_JOB_LIMIT_DIE_ON_UNHANDLED = 0x400  # no crash dialogs / WER hangs for the child
_JOB_LIMIT_PROCESS_MEMORY = 0x100
_JOB_LIMIT_JOB_MEMORY = 0x200
_JOB_LIMIT_KILL_ON_CLOSE = 0x2000
_CREATE_SUSPENDED = 0x4


def _win_create_job(limits: SandboxLimits) -> Any:
    api = _win_api()
    ct, k32 = api["ctypes"], api["k32"]
    job = k32.CreateJobObjectW(None, None)
    if not job:
        raise SandboxUnavailable(f"CreateJobObject failed (error {ct.get_last_error()})")
    try:
        info = api["EXTENDED"]()
        basic = info.BasicLimitInformation
        basic.LimitFlags = (_JOB_LIMIT_KILL_ON_CLOSE | _JOB_LIMIT_ACTIVE_PROCESS | _JOB_LIMIT_PROCESS_MEMORY
                            | _JOB_LIMIT_JOB_MEMORY | _JOB_LIMIT_JOB_TIME | _JOB_LIMIT_PROCESS_TIME
                            | _JOB_LIMIT_DIE_ON_UNHANDLED)
        # Breakaway flags are deliberately NOT set: a child cannot escape the job.
        basic.PerProcessUserTimeLimit = int(max(0.1, limits.cpu_seconds) * 10_000_000)
        basic.ActiveProcessLimit = max(1, int(limits.max_processes))
        basic.PerJobUserTimeLimit = int(max(0.1, limits.cpu_seconds) * 10_000_000)  # 100ns units
        info.ProcessMemoryLimit = int(limits.memory_bytes)
        info.JobMemoryLimit = int(limits.memory_bytes)
        if not k32.SetInformationJobObject(job, 9, ct.byref(info), ct.sizeof(info)):
            raise SandboxUnavailable(f"SetInformationJobObject(limits) failed (error {ct.get_last_error()})")
        ui = api["UI"]()
        ui.UIRestrictionsClass = 0xFF  # handles, clipboard, system params, display, atoms, desktop, exit
        if not k32.SetInformationJobObject(job, 4, ct.byref(ui), ct.sizeof(ui)):
            raise SandboxUnavailable(f"SetInformationJobObject(ui) failed (error {ct.get_last_error()})")
    except BaseException:
        k32.CloseHandle(job)
        raise
    return job


# --- OS confinement (terser-confine, Rust) -------------------------------------------------------

_ROOT = __import__("pathlib").Path(__file__).resolve().parent.parent
_PROBE_SRC = r"""
import os, socket, sys
d, canary, port = sys.argv[1], sys.argv[2], int(sys.argv[3])
def denied(fn):
    try:
        fn()
    except OSError:
        return True
    return False
def conn():
    s = socket.socket(); s.settimeout(2); s.connect(("127.0.0.1", port)); s.close()
def wr():
    with open(os.path.join(d, "w.txt"), "w") as f:
        f.write("ok")
print("fs_read_denied=%d fs_write_denied=%d net_denied=%d scratch_write_ok=%d" % (
    denied(lambda: open(canary).read()), denied(lambda: open(canary + ".w", "w").write("x")),
    denied(conn), not denied(wr)))
"""
_CONFINE: dict[str, Any] | None = None


def _confine_helper() -> str | None:
    name = "terser-confine.exe" if os.name == "nt" else "terser-confine"
    for base in (_ROOT / "bin", _ROOT / "native" / "terser-fast" / "target" / "release"):
        if (base / name).is_file():
            return str(base / name)
    return None


def _confine_runtime() -> tuple[str, list[str]]:
    """Interpreter path and read-only grants for a confined Python child.

    Windows: an AppContainer cannot be granted access to an admin-owned install, so a private
    copy (python, DLLs, stdlib; no site-packages) is staged once under the state dir.
    """
    if os.name != "nt":
        return sys.executable, [sys.base_prefix]
    from runtime.config import state_home
    base = os.path.realpath(sys.base_prefix)
    exe = os.path.join(base, "python.exe")
    stamp = f"{sys.version_info[0]}.{sys.version_info[1]}.{sys.version_info[2]}-{int(os.stat(exe).st_mtime)}"
    dest = state_home() / "confine-python" / stamp
    if not (dest / "python.exe").is_file():
        tmp = dest.with_name(dest.name + f".tmp{os.getpid()}")
        shutil.rmtree(tmp, ignore_errors=True)
        tmp.mkdir(parents=True)
        for f in os.listdir(base):
            if f.lower().endswith((".dll", ".exe")) and not f.lower().startswith(("pythonw", "python3.dll.")):
                shutil.copy2(os.path.join(base, f), tmp / f)
        skip = shutil.ignore_patterns("site-packages", "test", "tests", "idlelib", "__pycache__", "turtledemo")
        for sub in ("DLLs", "Lib"):
            if os.path.isdir(os.path.join(base, sub)):
                shutil.copytree(os.path.join(base, sub), tmp / sub, ignore=skip)
        try:
            os.replace(tmp, dest)
        except OSError:
            shutil.rmtree(tmp, ignore_errors=True)  # a concurrent run staged it first
    return str(dest / "python.exe"), [str(dest)]


def _confine_cmd(helper: str, argv: list[str], scratch: str, allow_read: tuple[str, ...],
                 child_env: dict[str, str] | None = None) -> list[str]:
    exe, ro = _confine_runtime()
    out = [helper]
    for d in [*ro, *allow_read]:
        out += ["--ro", d]
    out += ["--rw", scratch, "--cwd", scratch]
    # The helper keeps the full environment (profile creation needs it); the child gets only this.
    for k, v in (child_env if child_env is not None else scrub_env(None, home=scratch)).items():
        out += ["--env", f"{k}={v}"]
    out += ["--"]
    rest = list(argv)
    if rest and os.path.realpath(rest[0]) == os.path.realpath(sys.executable):
        rest[0] = exe
    return out + rest


def _confine_probe() -> dict[str, Any]:
    """Prove confinement on this host with a harmless child; unproven means unavailable."""
    global _CONFINE
    if _CONFINE is not None:
        return dict(_CONFINE)
    info: dict[str, Any] = {"available": False, "helper": None, "mechanism": "", "reason": ""}
    helper = _confine_helper()
    info["helper"] = helper
    if not helper:
        info["reason"] = "terser-confine not built (python scripts/install.py --build-native)"
    elif sys.platform not in ("win32",) and not sys.platform.startswith("linux"):
        info["reason"] = f"no OS confinement backend on {sys.platform}"
    else:
        import socket
        outer = tempfile.mkdtemp(prefix="terser-probe-")
        scratch = tempfile.mkdtemp(prefix="terser-probe-rw-")
        srv = socket.socket()
        try:
            canary = os.path.join(outer, "canary.txt")
            with open(canary, "w") as fh:
                fh.write("secret")
            with open(os.path.join(scratch, "probe.py"), "w") as fh:
                fh.write(_PROBE_SRC)
            srv.bind(("127.0.0.1", 0))
            srv.listen(1)
            argv = [sys.executable, "-I", os.path.join(scratch, "probe.py"), scratch, canary, str(srv.getsockname()[1])]
            from runtime.config import no_window_kwargs
            r = subprocess.run(_confine_cmd(helper, argv, scratch, ()), capture_output=True, timeout=60, check=False,
                               **no_window_kwargs())
            out = r.stdout.decode("utf-8", "replace").strip()
            want = "fs_read_denied=1 fs_write_denied=1 net_denied=1 scratch_write_ok=1"
            if r.returncode == 0 and out == want:
                info.update(available=True, mechanism="appcontainer" if os.name == "nt" else "landlock+netns")
            else:
                info["reason"] = (f"probe did not prove confinement (rc={r.returncode}): "
                                  f"{(out or r.stderr.decode('utf-8', 'replace')).strip()[:200]}")
        except (OSError, subprocess.SubprocessError) as exc:
            info["reason"] = f"probe failed: {type(exc).__name__}: {exc}"
        finally:
            srv.close()
            shutil.rmtree(outer, ignore_errors=True)
            shutil.rmtree(scratch, ignore_errors=True)
    _CONFINE = info
    return dict(info)


# --- capability detection --------------------------------------------------------------------

_DETECT: dict[str, Any] | None = None


def _unshare_net_works() -> bool:
    exe = shutil.which("unshare")
    if not exe:
        return False
    try:
        from runtime.config import no_window_kwargs
        return subprocess.run([exe, "-rn", "true"], capture_output=True, timeout=5, check=False,
                              **no_window_kwargs()).returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def detect(*, refresh: bool = False) -> dict[str, Any]:
    """What this host can really enforce. Probes once and caches (no child code is run)."""
    global _DETECT
    if _DETECT is not None and not refresh:
        return dict(_DETECT)
    ne = "not-enforced"
    info: dict[str, Any] = {"platform": sys.platform, "backend": "none", "enforcement": {
        "memory": ne, "cpu_time": ne, "wall_time": "enforced:watchdog", "output": "enforced:bounded-drain",
        "process_count": ne, "kill_descendants": ne, "filesystem": ne, "network": ne,
        "secret_env": "enforced:scrubbed-allowlist"}}
    if sys.platform == "win32":
        try:
            job = _win_create_job(SandboxLimits())
            _win_api()["k32"].CloseHandle(job)
            info["backend"] = "windows-job-object"
            info["enforcement"].update({
                "memory": "enforced:job-object", "cpu_time": "enforced:job-object",
                "process_count": "enforced:job-object", "kill_descendants": "enforced:kill-on-job-close"})
        except Exception as exc:  # incl. SandboxUnavailable / ctypes failures
            info["reason"] = f"{type(exc).__name__}: {exc}"
    elif os.name == "posix":
        try:
            import resource  # noqa: F401

            info["backend"] = "posix-rlimit"
            info["enforcement"].update({
                "memory": "enforced:rlimit-as", "cpu_time": "enforced:rlimit-cpu",
                "kill_descendants": "enforced:process-group"})
            if _unshare_net_works():
                info["enforcement"]["network"] = "enforced:unshare-net"
                info["unshare"] = shutil.which("unshare")
        except ImportError as exc:
            info["reason"] = str(exc)
    else:
        info["reason"] = "unsupported platform"
    if info["backend"] != "none":
        conf = _confine_probe()
        info["confine"] = conf
        if conf["available"]:
            tag = f"enforced:{conf['mechanism']}"
            info["enforcement"]["filesystem"] = tag
            info["enforcement"]["network"] = tag
    _DETECT = info
    return dict(info)


# --- execution -------------------------------------------------------------------------------

def run(
    argv: list[str],
    *,
    cwd: str,
    env: dict[str, str] | None = None,
    limits: SandboxLimits | None = None,
    mode: str = "isolated",
    cancel: threading.Event | None = None,
    rpc_handler: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
    require_confinement: bool = False,
    scrub: bool | None = None,
    allow_env: tuple[str, ...] = (),
    stdin_bytes: bytes = b"",
    allow_read: tuple[str, ...] = (),
) -> SandboxResult:
    """Run ``argv`` under limits. ``mode`` is ``isolated`` (fail closed) or ``trusted-local``."""
    if mode not in ("isolated", "trusted-local"):
        raise ValueError("mode must be 'isolated' or 'trusted-local'")
    limits = limits or SandboxLimits()
    caps = detect()
    isolated = mode == "isolated"
    if isolated:
        if caps["backend"] == "none":
            raise SandboxUnavailable(
                f"no resource-limiting backend on {sys.platform} ({caps.get('reason', 'unsupported')}); "
                "refusing resource-limited execution. Use mode='trusted-local' only for code you trust.")
        if require_confinement and not all(caps["enforcement"][k].startswith("enforced") for k in ("filesystem", "network")):
            raise SandboxUnavailable(
                "filesystem/network confinement is not enforceable on this host "
                f"(filesystem={caps['enforcement']['filesystem']}, network={caps['enforcement']['network']})")
    scrub = isolated if scrub is None else scrub
    scratch = tempfile.mkdtemp(prefix="terser-sbx-")
    notes: list[str] = []
    try:
        child_env = scrub_env(env, allow=allow_env, home=scratch) if scrub else dict(os.environ if env is None else env)
        enforcement = dict(caps["enforcement"]) if isolated else {k: "not-enforced" for k in caps["enforcement"]}
        enforcement["wall_time"] = "enforced:watchdog"
        enforcement["output"] = "enforced:bounded-drain"
        enforcement["secret_env"] = "enforced:scrubbed-allowlist" if scrub else "not-enforced"
        cmd = list(argv)
        confine = isolated and require_confinement and bool(caps.get("confine", {}).get("available"))
        if confine:
            child_env = dict(child_env, TEMP=scratch, TMP=scratch, TMPDIR=scratch)
            cmd = _confine_cmd(caps["confine"]["helper"], cmd, scratch, tuple(allow_read), child_env)
            child_env = dict(os.environ)  # helper only; the child's environment is passed explicitly
        elif isolated:
            # Capability exists but was not requested: report what this run really enforced.
            enforcement["filesystem"] = "not-enforced"
            enforcement["network"] = "not-enforced"
            if os.name == "posix" and caps.get("unshare"):
                cmd = [caps["unshare"], "-rn", *cmd]
                enforcement["network"] = "enforced:unshare-net"
        return _spawn_and_watch(cmd, cwd, child_env, limits, isolated, cancel, rpc_handler,
                                stdin_bytes, enforcement, notes)
    finally:
        shutil.rmtree(scratch, ignore_errors=True)


def _spawn_and_watch(cmd, cwd, env, limits, isolated, cancel, rpc_handler, stdin_bytes, enforcement, notes) -> SandboxResult:
    from runtime.config import no_window_kwargs

    kwargs: dict[str, Any] = {}
    job = None
    api = None
    if os.name == "nt":
        kwargs.update(no_window_kwargs())
        if isolated:
            job = _win_create_job(limits)
            api = _win_api()
            kwargs["creationflags"] = kwargs.get("creationflags", 0) | _CREATE_SUSPENDED
    else:
        kwargs["start_new_session"] = True
        if isolated:
            kwargs["preexec_fn"] = _posix_preexec(limits)
    # no_window_kwargs() is already merged into kwargs above on Windows.
    try:
        proc = subprocess.Popen(cmd, cwd=cwd, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE, **kwargs)
    except OSError:
        if job is not None:
            api["k32"].CloseHandle(job)
        raise
    started = time.monotonic()
    if job is not None:
        try:
            if not api["k32"].AssignProcessToJobObject(job, int(proc._handle)):  # type: ignore[attr-defined]
                raise SandboxUnavailable(f"AssignProcessToJobObject failed (error {api['ctypes'].get_last_error()})")
            from ctypes import wintypes as _wt
            member = _wt.BOOL(0)
            # Fail closed: never resume a child that is not verifiably inside the job.
            if not api["k32"].IsProcessInJob(int(proc._handle), job, api["ctypes"].byref(member)) or not member.value:  # type: ignore[attr-defined]
                raise SandboxUnavailable("child is not a member of the limiting job object")
            api["ntdll"].NtResumeProcess(int(proc._handle))  # type: ignore[attr-defined]
        except BaseException:
            proc.kill()
            proc.wait()
            api["k32"].CloseHandle(job)
            raise

    state = {"killed": None, "truncated": False}
    out_buf = bytearray()
    err_buf = bytearray()
    lock = threading.Lock()

    def kill_tree(reason: str) -> None:
        with lock:
            if state["killed"] is None:
                state["killed"] = reason
        try:
            if job is not None:
                api["k32"].TerminateJobObject(job, 1)
            elif os.name == "posix":
                os.killpg(proc.pid, signal.SIGKILL)
        except OSError:
            pass
        try:
            proc.kill()
        except OSError:
            pass

    def pump(stream: Any, buf: bytearray, is_out: bool) -> None:
        try:
            while True:
                # An untrusted program can omit the newline indefinitely.  A plain
                # readline() buffers that entire line before the output cap runs.
                line = stream.readline(limits.output_bytes + 1) if (is_out and rpc_handler) else stream.read1(65536)
                if not line:
                    return
                if is_out and rpc_handler and len(line) > limits.output_bytes:
                    with lock:
                        state["truncated"] = True
                    kill_tree("output_limit")
                    return
                if is_out and rpc_handler and line.startswith(RPC_MARKER):
                    try:
                        req = json.loads(line[len(RPC_MARKER):].decode("utf-8"))
                        resp = rpc_handler(req)
                    except Exception as exc:
                        resp = {"ok": False, "error": {"code": "rpc_error", "message": str(exc)[:200]}}
                    try:
                        proc.stdin.write((json.dumps(resp, default=str) + "\n").encode("utf-8"))
                        proc.stdin.flush()
                    except (OSError, ValueError):
                        return
                    continue
                with lock:
                    room = limits.output_bytes - len(buf)
                    if len(line) > room:
                        buf.extend(line[:max(0, room)])
                        state["truncated"] = True
                        overflow = True
                    else:
                        buf.extend(line)
                        overflow = False
                if overflow:
                    kill_tree("output_limit")
                    return
        except (OSError, ValueError):
            return

    threads = [threading.Thread(target=pump, args=(proc.stdout, out_buf, True), daemon=True),
               threading.Thread(target=pump, args=(proc.stderr, err_buf, False), daemon=True)]
    for th in threads:
        th.start()
    try:
        if stdin_bytes and not rpc_handler:
            proc.stdin.write(stdin_bytes)
        if not rpc_handler:
            proc.stdin.close()
    except (OSError, ValueError):
        pass
    deadline = started + max(0.05, limits.wall_seconds)
    try:
        while proc.poll() is None:
            if cancel is not None and cancel.is_set():
                kill_tree("cancelled")
                break
            if time.monotonic() >= deadline:
                kill_tree("timeout")
                break
            time.sleep(0.01)
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            kill_tree(state["killed"] or "timeout")
            proc.wait(timeout=5)
    finally:
        # Reap any survivors: descendants die with the job / process group.
        if job is not None:
            api["k32"].TerminateJobObject(job, 1)
        elif os.name == "posix" and isolated:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except OSError:
                pass
        for th in threads:
            th.join(timeout=2)
        for stream in (proc.stdin, proc.stdout, proc.stderr):
            try:
                stream.close()
            except (OSError, ValueError):
                pass
        if job is not None:
            api["k32"].CloseHandle(job)
    return SandboxResult(proc.returncode, bytes(out_buf), bytes(err_buf), "isolated" if isolated else "trusted-local",
                         state["killed"], enforcement, time.monotonic() - started, state["truncated"], notes)


def _posix_preexec(limits: SandboxLimits) -> Callable[[], None]:
    def apply() -> None:
        import resource

        def cap(which: int, value: int, *, required: bool = True) -> None:
            try:
                _, hard = resource.getrlimit(which)
                target = value if hard == resource.RLIM_INFINITY else min(value, hard)
                resource.setrlimit(which, (target, hard))
                if resource.getrlimit(which)[0] != target:
                    raise OSError("rlimit not applied")
            except (ValueError, OSError):
                if required:
                    # Fail closed: a limit that cannot be applied must not be silently skipped.
                    os._exit(126)

        # macOS rejects RLIMIT_AS in many configurations; elsewhere it is mandatory.
        cap(resource.RLIMIT_AS, int(limits.memory_bytes), required=sys.platform != "darwin")
        cap(resource.RLIMIT_CPU, max(1, int(limits.cpu_seconds)))
        cap(resource.RLIMIT_FSIZE, int(limits.file_size_bytes))
        cap(resource.RLIMIT_NOFILE, 256)
        cap(resource.RLIMIT_CORE, 0)
        if sys.platform.startswith("linux"):
            try:  # PR_SET_NO_NEW_PRIVS: no setuid/capability escalation in the child tree
                import ctypes

                ctypes.CDLL(None, use_errno=True).prctl(38, 1, 0, 0, 0)
            except Exception:
                pass
    return apply


# --- brokered programs -----------------------------------------------------------------------

_CHILD_PRELUDE = r'''
import sys, json
_M = "\x01TERSER-RPC "
class BrokerCallError(Exception):
    def __init__(self, err):
        super().__init__(err.get("message", "broker call failed")); self.error = err
def call(server, tool, args=None):
    sys.stdout.write(_M + json.dumps({"op": "call", "server": server, "tool": tool, "args": args or {}}) + "\n")
    sys.stdout.flush()
    line = sys.stdin.readline()
    if not line:
        raise BrokerCallError({"code": "closed", "message": "broker closed"})
    r = json.loads(line)
    if not r.get("ok"):
        raise BrokerCallError(r.get("error", {}))
    return r["value"]
_src = open(sys.argv[1], encoding="utf-8").read()
exec(compile(_src, "<program>", "exec"), {"call": call, "BrokerCallError": BrokerCallError, "__name__": "__main__"})
'''


def run_brokered(
    code: str,
    broker: Any,
    *,
    cwd: str,
    limits: SandboxLimits | None = None,
    cancel: threading.Event | None = None,
    require_confinement: bool = True,
) -> dict[str, Any]:
    """Run a Python program with broker-mediated MCP calls.

    The child sees ``call(server, tool, args)``.  Every call is authorized, budgeted and
    audited by the broker; the program's stdout is returned (bounded) as the emitted output.
    By default, raises ``SandboxUnavailable`` before executing if filesystem and
    network confinement are unavailable. Setting ``require_confinement=False``
    permits ambient filesystem and network access and is suitable only for trusted code.
    """
    limits = limits or SandboxLimits()
    scratch = tempfile.mkdtemp(prefix="terser-prog-")
    try:
        script = os.path.join(scratch, "program.py")
        with open(script, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(code)
        prelude = os.path.join(scratch, "prelude.py")
        with open(prelude, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(_CHILD_PRELUDE)
        holder: dict[str, SandboxResult] = {}

        def program(ctx: Any) -> None:
            def handler(req: dict[str, Any]) -> dict[str, Any]:
                if req.get("op") != "call":
                    return {"ok": False, "error": {"code": "bad_request", "message": "unknown op"}}
                res = ctx.try_call(str(req.get("server") or ""), str(req.get("tool") or ""),
                                   req.get("args") if isinstance(req.get("args"), dict) else {})
                return res

            ev = cancel or broker._cancel
            holder["r"] = run([sys.executable, "-I", "-X", "utf8", prelude, script], cwd=cwd, limits=limits,
                              cancel=ev, rpc_handler=handler, require_confinement=require_confinement,
                              allow_read=(scratch,))

        result = broker.run(program)
        sbx = holder.get("r")
        if sbx is not None:
            text = sbx.stdout.decode("utf-8", errors="replace")
            result["program_stdout"] = text
            result["program_stderr"] = sbx.stderr.decode("utf-8", errors="replace")[-4000:]
            result["returncode"] = sbx.returncode
            result["killed_reason"] = sbx.killed_reason
            result["isolation"] = {"label": sbx.label(), "enforcement": sbx.enforcement,
                                   "fully_confined": sbx.fully_confined}
        return result
    finally:
        shutil.rmtree(scratch, ignore_errors=True)
