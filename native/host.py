"""VCP-Gemini-Bridge Windows Native Messaging 宿主进程（固定管理 18770 端口与 /vcp Funnel）。"""

from __future__ import annotations

from contextlib import contextmanager
import ctypes as C
from ctypes import wintypes as W
from dataclasses import dataclass
import hmac
from http.client import HTTPConnection, HTTPException
import json
import os
from pathlib import Path
import re
import socket
import struct
import subprocess
import sys
import time


PROJECT = Path(__file__).resolve().parent.parent
PYTHON = PROJECT / ".venv" / "Scripts" / "python.exe"
SERVER = PROJECT / "server.py"
PORT = 18770
PROXY = f"http://127.0.0.1:{PORT}"
SHUTDOWN_ROUTE = "/local/shutdown"
STATUS_ROUTE = "/local/status"
MAX_FRAME = 32768
ACTIONS = {"status", "start", "stop", "copy_url", "funnel_on", "funnel_off", "ensure_online", "recall_memory", "record_onering", "list_devices"}
HOSTNAME = re.compile(r"(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+ts\.net", re.ASCII)
MOUNT_PATH_RE = re.compile(r"(?:/[a-z0-9_-]{1,32})*")
CONFLICT = f"端口 {PORT} 已被本宿主无法验证的其他进程占用。"
FUNNEL_CONFLICT = "Tailscale 443 端口的目标挂载路径已被其他配置占用，请先检查 `tailscale funnel status`。"


class HostError(Exception):
    """可安全返回给扩展前端的宿主异常。"""


def api(dll, name, result, *arguments):
    fn = getattr(dll, name)
    fn.restype = result
    fn.argtypes = arguments
    return fn


kernel = C.WinDLL("kernel32", use_last_error=True)
shell = C.WinDLL("shell32", use_last_error=True)
nt = C.WinDLL("ntdll", use_last_error=True)
ip = C.WinDLL("iphlpapi", use_last_error=True)
user = C.WinDLL("user32", use_last_error=True)
close_handle = api(kernel, "CloseHandle", W.BOOL, W.HANDLE)
wait = api(kernel, "WaitForSingleObject", W.DWORD, W.HANDLE, W.DWORD)
open_process = api(kernel, "OpenProcess", W.HANDLE, W.DWORD, W.BOOL, W.DWORD)
terminate = api(kernel, "TerminateProcess", W.BOOL, W.HANDLE, W.UINT)
read_memory = api(kernel, "ReadProcessMemory", W.BOOL, W.HANDLE, C.c_void_p, C.c_void_p,
                  C.c_size_t, C.POINTER(C.c_size_t))
query_image_name = api(kernel, "QueryFullProcessImageNameW", W.BOOL, W.HANDLE, W.DWORD,
                       W.LPWSTR, C.POINTER(W.DWORD))
is_wow64 = api(kernel, "IsWow64Process", W.BOOL, W.HANDLE, C.POINTER(W.BOOL))
current_process = api(kernel, "GetCurrentProcess", W.HANDLE)
process_id = api(kernel, "GetProcessId", W.DWORD, W.HANDLE)
in_job = api(kernel, "IsProcessInJob", W.BOOL, W.HANDLE, W.HANDLE, C.POINTER(W.BOOL))
query_process = api(nt, "NtQueryInformationProcess", W.LONG, W.HANDLE, W.ULONG,
                    C.c_void_p, W.ULONG, C.c_void_p)
argv_windows = api(shell, "CommandLineToArgvW", C.POINTER(W.LPWSTR), W.LPCWSTR, C.POINTER(C.c_int))
local_free = api(kernel, "LocalFree", W.HANDLE, W.HANDLE)
get_tcp_table = api(ip, "GetExtendedTcpTable", W.DWORD, C.c_void_p, C.POINTER(W.DWORD),
                    W.BOOL, W.ULONG, W.ULONG, W.ULONG)
create_mutex = api(kernel, "CreateMutexW", W.HANDLE, C.c_void_p, W.BOOL, W.LPCWSTR)
release_mutex = api(kernel, "ReleaseMutex", W.BOOL, W.HANDLE)


@contextmanager
def operation_lock():
    handle = create_mutex(None, False, rf"Local\com.vcp_gemini_tailscale.mcp.{PORT}")
    if not handle:
        raise C.WinError(C.get_last_error())
    try:
        if wait(handle, 20000) not in (0, 0x80):
            raise HostError("另一项 VCP MCP 操作正在进行中，请稍后重试。")
        try:
            yield
        finally:
            release_mutex(handle)
    finally:
        close_handle(handle)


def listeners():
    found = set()
    for family, row_size in ((socket.AF_INET, 24), (socket.AF_INET6, 56)):
        size = W.DWORD()
        table = None
        for _ in range(4):
            result = get_tcp_table(table, C.byref(size), False, family, 3, 0)
            if result == 0:
                break
            if result != 122 or size.value > 16 * 1024 * 1024:
                raise HostError("Windows 无法读取 TCP 监听表。")
            table = C.create_string_buffer(size.value)
        else:
            raise HostError("TCP 监听表持续变化，请稍后重试。")
        count, = struct.unpack_from("<I", table)
        for offset in range(4, 4 + count * row_size, row_size):
            if family == socket.AF_INET:
                address = table[offset + 4:offset + 8]
                port, pid = offset + 8, offset + 20
            else:
                address = table[offset:offset + 16]
                port, pid = offset + 20, offset + 52
            if struct.unpack_from("!H", table, port)[0] == PORT:
                found.add((socket.inet_ntop(family, address), struct.unpack_from("<I", table, pid)[0]))
    return found


@contextmanager
def process_handle(pid, stopping=False):
    handle = open_process(0x100410 | int(stopping), False, pid)
    if not handle:
        raise HostError(CONFLICT)
    try:
        yield handle
    finally:
        close_handle(handle)


def read_remote(handle, address, size):
    data = C.create_string_buffer(size)
    read = C.c_size_t()
    if not read_memory(handle, address, data, size, C.byref(read)) or read.value != size:
        raise HostError(CONFLICT)
    return data.raw


def read_peb_unicode_string(handle, params, offset, wide):
    entry = read_remote(handle, params + offset, 16 if wide else 8)
    length, = struct.unpack_from("<H", entry)
    address, = struct.unpack_from("P", entry, 8 if wide else 4)
    if not address or not length or length % 2 or length > 65534:
        raise HostError(CONFLICT)
    return read_remote(handle, address, length).decode("utf-16-le")


def process_peb_params(handle):
    target_wow, self_wow = W.BOOL(), W.BOOL()
    if (not is_wow64(handle, C.byref(target_wow))
            or not is_wow64(current_process(), C.byref(self_wow))
            or target_wow.value != self_wow.value):
        raise HostError(CONFLICT)
    wide = C.sizeof(C.c_void_p) == 8
    info = (C.c_void_p * 6)()
    if query_process(handle, 0, info, C.sizeof(info), None) != 0 or not info[1]:
        raise HostError(CONFLICT)
    params, = struct.unpack("P", read_remote(handle, info[1] + (0x20 if wide else 0x10),
                                             C.sizeof(C.c_void_p)))
    if not params:
        raise HostError(CONFLICT)
    parent_pid = int(info[5] or 0)
    return params, wide, parent_pid


def process_image_path(handle):
    size = W.DWORD(2048)
    buffer = C.create_unicode_buffer(size.value)
    if not query_image_name(handle, 0, buffer, C.byref(size)):
        raise HostError(CONFLICT)
    return buffer.value


def process_directory(handle):
    params, wide, _ = process_peb_params(handle)
    return Path(read_peb_unicode_string(handle, params, 0x38 if wide else 0x24, wide))


def process_info(handle):
    params, wide, parent_pid = process_peb_params(handle)
    executable = process_image_path(handle)
    cmdline = read_peb_unicode_string(handle, params, 0x70 if wide else 0x40, wide)
    return executable, cmdline, parent_pid


def command_line(value):
    if not isinstance(value, str) or not value:
        raise HostError(CONFLICT)
    count = C.c_int()
    args = argv_windows(value, C.byref(count))
    if not args:
        raise HostError(CONFLICT)
    try:
        return args[:count.value]
    finally:
        local_free(C.cast(args, W.HANDLE))


def run_cli(args, timeout=8):
    return subprocess.run(args, stdin=subprocess.DEVNULL, capture_output=True, timeout=timeout,
                          creationflags=subprocess.CREATE_NO_WINDOW, check=False)


def same_path(a, b):
    return Path(a) == Path(b)


def file_path_checked(value):
    if (not isinstance(value, str) or len(value) > 1024
            or not re.match(r"\A[A-Za-z]:[\\/]", value)
            or any(ord(c) < 32 or c in '<>:"|?*' for c in value[2:])):
        raise HostError("请使用有效的本地 Windows 绝对路径。")
    return Path(value)


def normalize_mount_path(value):
    if value is None:
        return "/vcp"
    if not isinstance(value, str):
        raise HostError("挂载路径格式无效。")
    cleaned = "/" + value.strip().strip("/")
    if cleaned == "/":
        return ""
    lowered = cleaned.lower()
    if not MOUNT_PATH_RE.fullmatch(lowered):
        raise HostError("挂载路径仅支持 /vcp 等字母数字路径前缀，或留空表示根路径。")
    return lowered


def hostname(value):
    if isinstance(value, str) and len(value) <= 253 and HOSTNAME.fullmatch(value):
        return value
    return None


@dataclass(frozen=True)
class Server:
    mount_path: str
    public_host: str | None
    state: Path
    secrets_file: Path | None


def server_arguments(args, handle):
    args = iter(args[1:])
    script = next(args, "")
    while script in {"-B", "-E", "-s", "-u"}:
        script = next(args, "")
    if not script or script.startswith("-"):
        raise HostError(CONFLICT)
    path = Path(script)
    if not path.is_absolute():
        path = process_directory(handle) / path
    if not same_path(path.resolve(strict=True), SERVER):
        raise HostError(CONFLICT)

    options = {}
    for arg in args:
        name, separator, value = arg.partition("=")
        if name in options or name not in {"--port", "--public-host", "--mount-path", "--state-dir", "--secrets-file", "--studio-root"}:
            raise HostError(CONFLICT)
        options[name] = value if separator else next(args, "")
    if options.get("--port") != str(PORT):
        raise HostError(CONFLICT)
    public = options.get("--public-host", "").lower()
    if "--public-host" in options and not hostname(public):
        raise HostError(CONFLICT)
    mount_path = normalize_mount_path(options.get("--mount-path", "/vcp"))
    state = options.get("--state-dir", str(Path(os.environ["LOCALAPPDATA"]) / "VCPGeminiBridge"))
    secrets_raw = options.get("--secrets-file")
    return Server(
        mount_path=mount_path,
        public_host=hostname(public),
        state=file_path_checked(state),
        secrets_file=file_path_checked(secrets_raw) if secrets_raw else None,
    )


def verify_server(pid, handle):
    try:
        executable, cmdline, parent_pid = process_info(handle)
        args = command_line(cmdline)
        if not same_path(executable, args[0]):
            raise HostError(CONFLICT)
        if same_path(executable, PYTHON):
            return server_arguments(args, handle)

        cfg = (PYTHON.parents[1] / "pyvenv.cfg").read_text(encoding="utf-8")
        base = next(line.partition("=")[2].strip() for line in cfg.splitlines()
                    if line.partition("=")[0].strip().lower() == "executable")
        if not same_path(executable, base) or not parent_pid:
            raise HostError(CONFLICT)
        with process_handle(parent_pid) as parent_handle:
            parent_exe, parent_cmdline, _ = process_info(parent_handle)
            if not same_path(parent_exe, PYTHON):
                raise HostError(CONFLICT)
            parent_args = command_line(parent_cmdline)
            if not same_path(parent_args[0], PYTHON) or parent_args[1:] != args[1:]:
                raise HostError(CONFLICT)
            server = server_arguments(args, handle)
            if server_arguments(parent_args, parent_handle) != server or wait(parent_handle, 0) != 258:
                raise HostError(CONFLICT)
            return server
    except (HostError, OSError, ValueError, KeyError, TypeError, IndexError, StopIteration):
        raise HostError(CONFLICT) from None


@contextmanager
def running_server(stopping=False):
    found = listeners()
    if not found:
        yield None, None
        return
    if len(found) != 1:
        raise HostError(CONFLICT)
    address, pid = next(iter(found))
    if address != "127.0.0.1":
        raise HostError(CONFLICT)
    with process_handle(pid, stopping) as handle:
        server = verify_server(pid, handle)
        if listeners() != found or wait(handle, 0) != 258:
            raise HostError("检查期间 MCP 监听进程发生变化，请稍后重试。")
        yield server, handle


def tailscale_path():
    for variable in ("ProgramW6432", "ProgramFiles"):
        if os.environ.get(variable):
            exe = Path(os.environ[variable]) / "Tailscale" / "tailscale.exe"
            if exe.is_file():
                return exe
    for part in os.get_exec_path():
        directory = Path(part.strip('"'))
        if directory.is_absolute():
            exe = directory / "tailscale.exe"
            if exe.is_file():
                return exe
    return None


def ts_json(exe, *args):
    result = run_cli([exe, *args, "--json"])
    if result.returncode:
        raise HostError("无法获取 Tailscale 状态，请确认 Tailscale 已启动并登录。")
    try:
        data = json.loads(result.stdout.decode("utf-8-sig"))
        if isinstance(data, dict):
            return data
        if data is None and args in {("serve", "status"), ("funnel", "status")}:
            return {}
    except ValueError:
        pass
    raise HostError("Tailscale 返回了无法识别的状态数据。")


def ts_hostname(exe):
    data = ts_json(exe, "status")
    peer = data.get("Self")
    dns = peer.get("DNSName") if isinstance(peer, dict) else None
    if data.get("BackendState") == "Running" and isinstance(dns, str):
        return hostname(dns.rstrip(".").lower())
    return None


def handler_state_for_mount(config, authority, mount_path, target_proxy=PROXY):
    """仅检查 443 端口下对应 mount_path（默认 /vcp）的 Handler，不干扰 '/' 的其他服务。"""
    handler_key = mount_path or "/"
    foreground = config.get("Foreground")
    if isinstance(foreground, dict):
        for session in foreground.values():
            if not isinstance(session, dict):
                continue
            fg_web = session.get("Web") or {}
            if authority and authority in fg_web:
                fg_handlers = (fg_web.get(authority) or {}).get("Handlers") or {}
                if handler_key in fg_handlers:
                    return "conflict"

    tcp = config.get("TCP") or {}
    web = config.get("Web") or {}
    allow_funnel = config.get("AllowFunnel") or {}

    tcp443 = tcp.get("443")
    if tcp443 is not None and tcp443 != {"HTTPS": True}:
        return "conflict"

    if not authority:
        return "off" if tcp443 is None else "conflict"

    host_cfg = web.get(authority) or {}
    handlers = host_cfg.get("Handlers") or {}
    target_handler = handlers.get(handler_key)

    if target_handler is None:
        return "off"
    if target_handler == {"Proxy": target_proxy} and tcp443 == {"HTTPS": True} and allow_funnel.get(authority) is True:
        return "on"
    return "conflict"


def funnel_config(exe, name, mount_path, target_proxy=PROXY):
    funnel = ts_json(exe, "funnel", "status")
    authority = f"{name}:443" if name else None
    state = handler_state_for_mount(funnel, authority, mount_path, target_proxy=target_proxy)
    if state == "off":
        return False
    if name and state == "on":
        return True
    raise HostError(FUNNEL_CONFLICT)


def start_server(request, exe):
    mount_path = normalize_mount_path(request.get("mount_path", "/vcp"))
    secrets_raw = request.get("secrets_file")
    secrets_path = file_path_checked(secrets_raw) if secrets_raw else None
    if secrets_path and not secrets_path.is_file():
        raise HostError("指定的 vcp-studio-secrets.json 文件不存在。")

    public = ts_hostname(exe) if exe else None
    args = [PYTHON, "-X", "utf8", "-E", "-s", "-B", SERVER, "--port", str(PORT), "--mount-path", mount_path or "/"]
    if public:
        args.extend(["--public-host", public])
    if secrets_path:
        args.extend(["--secrets-file", str(secrets_path)])
    if listeners():
        raise HostError(CONFLICT)

    flags = subprocess.CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP
    job = W.BOOL()
    if not in_job(current_process(), None, C.byref(job)):
        raise C.WinError(C.get_last_error())
    if job.value:
        flags |= subprocess.CREATE_BREAKAWAY_FROM_JOB
    startup = subprocess.STARTUPINFO()
    startup.dwFlags |= subprocess.STARTF_USESHOWWINDOW
    startup.wShowWindow = subprocess.SW_HIDE
    child = subprocess.Popen(
        args,
        cwd=PROJECT,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        creationflags=flags,
        startupinfo=startup,
    )
    deadline = time.monotonic() + 8
    while time.monotonic() < deadline:
        if listeners():
            with running_server() as (server, _):
                if server and server.mount_path == mount_path and server.public_host == public:
                    return server
            raise HostError("启动期间 MCP 监听进程发生变化，请刷新状态。")
        if child.poll() is not None:
            raise HostError("VCP MCP 启动失败，请检查 Python 环境与配置状态。")
        time.sleep(0.1)
    raise HostError("VCP MCP 启动超时，请刷新状态核查。")


def read_endpoint_key(state_dir: Path) -> bytes:
    sys.path.insert(0, str(PROJECT))
    from vcp_config import ConfigError, load_or_create_endpoint_key

    try:
        return load_or_create_endpoint_key(state_dir, create=False)
    except ConfigError as exc:
        raise HostError(str(exc)) from None


def _signed_probe_port(port: int, state_dir: Path, route: str = STATUS_ROUTE):
    try:
        key = read_endpoint_key(state_dir)
    except HostError:
        return None
    message = f"GET {route}".encode("ascii")
    sig = hmac.digest(key, message, "sha256").hex()
    connection = HTTPConnection("127.0.0.1", port, timeout=3)
    try:
        connection.request("GET", route, headers={
            "Host": f"127.0.0.1:{port}",
            "X-Bridge-Proof": sig,
        })
        response = connection.getresponse()
        body = response.read(65536)
        reply_sig = response.getheader("X-Bridge-Proof", "").encode("ascii", errors="replace")
        expected = hmac.digest(key, message + b"\n" + body, "sha256").hex().encode("ascii")
        if response.status != 200 or not hmac.compare_digest(reply_sig, expected):
            return None
        return json.loads(body.decode("utf-8"))
    except (OSError, HTTPException, ValueError):
        return None
    finally:
        connection.close()


def detect_desktop_managed_server():
    """检查桌面控制中心配置的端口（默认 8770）是否已在本机运行有效 VCP MCP 服务。"""
    sys.path.insert(0, str(PROJECT))
    from vcp_config import default_state_dir, load_local_bridge_config

    state_dir = default_state_dir()
    cfg = load_local_bridge_config(state_dir)
    port = int(cfg.get("port") or 8770)
    if port == PORT:
        return None
    live = _signed_probe_port(port, state_dir)
    if live and live.get("ok") is True:
        return {
            "port": port,
            "mount_path": normalize_mount_path(cfg.get("mountPath") or "/vcp"),
            "state": state_dir,
            "vcp": live,
        }
    return None


def local_control_request(server: Server, method: str, route: str):
    try:
        key = read_endpoint_key(server.state)
    except HostError:
        return None
    message = f"{method} {route}".encode("ascii")
    sig = hmac.digest(key, message, "sha256").hex()
    connection = HTTPConnection("127.0.0.1", PORT, timeout=6)
    try:
        connection.request(method, route, headers={
            "Host": f"127.0.0.1:{PORT}",
            "X-Bridge-Proof": sig,
        })
        response = connection.getresponse()
        body = response.read(65536)
        reply_sig = response.getheader("X-Bridge-Proof", "").encode("ascii", errors="replace")
        expected = hmac.digest(key, message + b"\n" + body, "sha256").hex().encode("ascii")
        if response.status != 200 or not hmac.compare_digest(reply_sig, expected):
            return None
        return json.loads(body.decode("utf-8"))
    except (OSError, HTTPException, ValueError):
        return None
    finally:
        connection.close()


def request_graceful_shutdown(server: Server) -> bool:
    reply = local_control_request(server, "POST", SHUTDOWN_ROUTE)
    return bool(reply and reply.get("ok") is True)


def set_clipboard(text):
    create_window = api(user, "CreateWindowExW", W.HWND, W.DWORD, W.LPCWSTR, W.LPCWSTR,
                        W.DWORD, C.c_int, C.c_int, C.c_int, C.c_int, W.HWND, W.HMENU,
                        W.HINSTANCE, C.c_void_p)
    destroy_window = api(user, "DestroyWindow", W.BOOL, W.HWND)
    open_clipboard = api(user, "OpenClipboard", W.BOOL, W.HWND)
    close_clipboard = api(user, "CloseClipboard", W.BOOL)
    empty_clipboard = api(user, "EmptyClipboard", W.BOOL)
    set_data = api(user, "SetClipboardData", W.HANDLE, W.UINT, W.HANDLE)
    alloc = api(kernel, "GlobalAlloc", W.HANDLE, W.UINT, C.c_size_t)
    lock = api(kernel, "GlobalLock", C.c_void_p, W.HANDLE)
    unlock = api(kernel, "GlobalUnlock", W.BOOL, W.HANDLE)
    free = api(kernel, "GlobalFree", W.HANDLE, W.HANDLE)
    data = (text + "\0").encode("utf-16-le")
    memory = alloc(2, len(data))
    window = None
    try:
        pointer = lock(memory) if memory else None
        if not pointer:
            raise HostError("无法准备剪贴板缓冲区。")
        try:
            C.memmove(pointer, data, len(data))
        finally:
            unlock(memory)
        window = create_window(0, "STATIC", None, 0, 0, 0, 0, 0, None, None, None, None)
        if not window:
            raise HostError("当前会话无法访问 Windows 剪贴板。")
        for _ in range(10):
            if open_clipboard(window):
                break
            time.sleep(0.05)
        else:
            raise HostError("Windows 剪贴板正被占用，请稍后重试。")
        try:
            if not empty_clipboard() or not set_data(13, memory):
                raise HostError("写入 Windows 剪贴板失败。")
            memory = None
        finally:
            close_clipboard()
    finally:
        if window:
            destroy_window(window)
        if memory:
            free(memory)


def clipboard_server_url(server: Server):
    key = read_endpoint_key(server.state)
    origin = f"https://{server.public_host}" if server.public_host else PROXY
    set_clipboard(f"{origin}{server.mount_path}/mcp/{key.decode('ascii')}")


def change_funnel(exe, server: Server | None, handle, enabled: bool, mount_path: str):
    if not exe:
        raise HostError("未找到 Tailscale CLI。")
    name = ts_hostname(exe)
    if not name:
        raise HostError("请先登录 Tailscale 并启用 MagicDNS。")
    effective_mount = server.mount_path if server else normalize_mount_path(mount_path)
    if enabled and (not server or server.public_host != name):
        raise HostError("请先使用本机 Tailscale 主机名启动 VCP MCP 服务，再开启 Funnel。")
    current = funnel_config(exe, name, effective_mount)
    if current == enabled:
        return current
    if enabled and (wait(handle, 0) != 258 or listeners() != {("127.0.0.1", process_id(handle))}):
        raise HostError("开启 Funnel 期间 MCP 监听进程发生变化，请刷新状态后重试。")
    args = ["funnel", "--bg", "--https=443"]
    if effective_mount:
        args.append(f"--set-path={effective_mount}")
    args.append(PROXY if enabled else "off")
    try:
        run_cli([exe, *args], timeout=15)
    except subprocess.TimeoutExpired:
        pass
    if funnel_config(exe, name, effective_mount) == enabled:
        return enabled
    command = f"tailscale {' '.join(args)}"
    raise HostError(f"Tailscale 未应用更改。请在 PowerShell 中手动执行一次 `{command}` 完成授权后再刷新。")


def local_vcp_summary(secrets_file: Path | None = None):
    sys.path.insert(0, str(PROJECT))
    from vcp_config import ConfigError, load_agents, load_vcp_settings, scan_vcp_plugins

    try:
        settings = load_vcp_settings(secrets_file=secrets_file)
        agents = load_agents(settings)
        plugins = scan_vcp_plugins(settings)
        return {
            "activeAgent": agents.get("activeAgent") or "",
            "agentCount": len(agents.get("agents") or []),
            "pluginCount": len(plugins),
            "callablePluginCount": sum(1 for p in plugins if p["callable"]),
            "config": settings.public_summary(),
        }
    except ConfigError as exc:
        return {"error": str(exc)}


def state_response(server: Server | None, requested_mount: str = "/vcp", **details):
    effective_mount = server.mount_path if server else normalize_mount_path(requested_mount)
    response = {
        "ok": True,
        "running": server is not None,
        "mount_path": effective_mount or "/",
        "public_host": server.public_host if server else None,
        **details,
    }
    if server:
        live = local_control_request(server, "GET", STATUS_ROUTE)
        if live and live.get("ok"):
            response["vcp"] = live
        else:
            response["vcp"] = local_vcp_summary(server.secrets_file)
    else:
        response["vcp"] = local_vcp_summary()
    return response


def run_recall_memory(request):
    """直接调用本机 VcpBridgeClient 执行 VCP 长期日记记忆与 OneRing 跨端召回（供扩展快捷注入）。"""
    import asyncio
    sys.path.insert(0, str(PROJECT))
    from vcp_client import VcpBridgeClient, VcpClientError
    from vcp_config import ConfigError, load_vcp_settings

    query = str(request.get("query") or "").strip()[:1000]
    agent_name = str(request.get("agent_name") or "").strip()[:120]
    include_onering = request.get("include_onering") is not False
    include_persona = request.get("include_persona") is True
    try:
        k_val = int(request.get("k") or 0)
    except (TypeError, ValueError):
        k_val = 0
    k_opt = max(1, min(20, k_val)) if k_val > 0 else None
    try:
        max_chars = max(1000, min(9000, int(request.get("max_chars") or 3600)))
    except (TypeError, ValueError):
        max_chars = 3600

    raw_conv = request.get("conversation")
    conv_list = []
    if isinstance(raw_conv, list):
        for msg in raw_conv[-8:]:
            if isinstance(msg, dict) and msg.get("role") in {"user", "assistant"}:
                content = str(msg.get("content") or "").strip()[:800]
                if content:
                    conv_list.append({"role": msg["role"], "content": content})

    async def _run():
        settings = load_vcp_settings()
        client = VcpBridgeClient(settings)
        try:
            return await client.recall_memory(
                query=query,
                agent_name=agent_name,
                k=k_opt,
                include_onering=include_onering,
                include_persona=include_persona,
                conversation=conv_list or None,
                max_chars=max_chars,
            )
        finally:
            await client.aclose()

    try:
        data = asyncio.run(_run())
        return {
            "ok": True,
            "agentName": data.get("agentName") or "",
            "summaryText": data.get("summaryText") or "",
            "persona": data.get("persona") or "",
            "errors": data.get("errors"),
        }
    except (ConfigError, VcpClientError) as exc:
        raise HostError(str(exc)) from None


def _compact_onering_text(raw: str, max_chars: int = 1600) -> str:
    """精炼网页端对话文本并折叠超长代码块，避免冗长日志灌入 OneRing。"""
    text = str(raw or "").strip()
    if not text:
        return ""
    text = re.sub(r"```[\s\S]*?```", "[代码块已折叠]", text)
    text = re.sub(r"\n{3,}", "\n\n", text).strip()
    return text if len(text) <= max_chars else text[: max_chars - 1] + "…"


def run_record_onering(request):
    """自动将网页端 Gemini 本轮问答同步写入 OneRing 跨端流水（frontendSource=GeminiWeb）。"""
    import asyncio
    sys.path.insert(0, str(PROJECT))
    from vcp_client import VcpBridgeClient, VcpClientError, _resolve_effective_agent
    from vcp_config import ConfigError, load_agents, load_vcp_settings

    agent_name = str(request.get("agent_name") or "").strip()[:120]
    user_text = _compact_onering_text(request.get("user_text") or "", 1500)
    assistant_text = _compact_onering_text(request.get("assistant_text") or "", 1800)
    frontend_source = str(request.get("frontend_source") or "GeminiWeb").strip()[:48] or "GeminiWeb"
    if not user_text and not assistant_text:
        return {"ok": False, "message": "无有效内容可同步 OneRing。"}

    async def _run():
        settings = load_vcp_settings()
        target_name = agent_name
        if not target_name:
            agents_state = load_agents(settings)
            eff = _resolve_effective_agent(agents_state, None)
            target_name = eff["name"] if eff else ""
        if not target_name:
            raise HostError("未配置默认活跃 VCP 角色，跳过 OneRing 同步。")
        client = VcpBridgeClient(settings)
        try:
            return await client.onering_sync(
                agent_name=target_name,
                user_text=user_text,
                assistant_text=assistant_text,
                frontend_source=frontend_source,
            )
        finally:
            await client.aclose()

    try:
        res = asyncio.run(_run())
        return {"ok": True, "result": res}
    except (ConfigError, VcpClientError) as exc:
        raise HostError(str(exc)) from None


def run_list_devices(request):
    import asyncio
    sys.path.insert(0, str(PROJECT))
    from vcp_client import VcpBridgeClient, VcpClientError
    from vcp_config import ConfigError, load_vcp_settings

    online_only = bool(request.get("online_only", False))

    async def _run():
        settings = load_vcp_settings()
        client = VcpBridgeClient(settings)
        try:
            return await client.list_devices(online_only=online_only)
        finally:
            await client.aclose()

    try:
        res = asyncio.run(_run())
        return {"ok": True, **res}
    except (ConfigError, VcpClientError) as exc:
        raise HostError(str(exc)) from None


def dispatch(request):
    action = request["action"]
    if action == "recall_memory":
        return run_recall_memory(request)
    if action == "record_onering":
        return run_record_onering(request)
    if action == "list_devices":
        return run_list_devices(request)
    req_mount = request.get("mount_path", "/vcp")
    exe = tailscale_path()
    with operation_lock(), running_server(stopping=action == "stop") as (server, handle):
        effective_mount = server.mount_path if server else normalize_mount_path(req_mount)
        if action == "status":
            desktop = None if server else detect_desktop_managed_server()
            if desktop:
                d_port = desktop["port"]
                d_mount = desktop["mount_path"]
                ts_host = ts_hostname(exe) if exe else None
                funnel_ok = False
                msg = f"桌面控制中心托管服务（{d_port}）运行中。"
                if exe:
                    try:
                        funnel_ok = funnel_config(exe, ts_host, d_mount, target_proxy=f"http://127.0.0.1:{d_port}")
                    except HostError as err:
                        msg = str(err)
                return {
                    "ok": True,
                    "running": True,
                    "desktopManaged": True,
                    "activePort": d_port,
                    "mount_path": d_mount or "/",
                    "public_host": ts_host,
                    "funnel": funnel_ok,
                    "vcp": desktop["vcp"],
                    "message": msg,
                }
            if not exe:
                return state_response(server, effective_mount, message="未检测到 Tailscale CLI。")
            try:
                return state_response(
                    server,
                    effective_mount,
                    funnel=funnel_config(exe, ts_hostname(exe), effective_mount),
                )
            except HostError as error:
                return state_response(server, effective_mount, message=str(error))
        if action == "ensure_online":
            desktop = None if server else detect_desktop_managed_server()
            if desktop:
                d_port = desktop["port"]
                d_mount = desktop["mount_path"]
                ts_host = ts_hostname(exe) if exe else None
                funnel_ok = False
                if exe:
                    try:
                        funnel_ok = funnel_config(exe, ts_host, d_mount, target_proxy=f"http://127.0.0.1:{d_port}")
                    except HostError:
                        funnel_ok = False
                return {
                    "ok": True,
                    "running": True,
                    "desktopManaged": True,
                    "activePort": d_port,
                    "mount_path": d_mount or "/",
                    "public_host": ts_host,
                    "funnel": funnel_ok,
                    "vcp": desktop["vcp"],
                    "message": (
                        f"桌面控制中心服务（{d_port}）与 Funnel 已在线。"
                        if funnel_ok
                        else f"桌面控制中心服务（{d_port}）在线，请在桌面端开启 Funnel。"
                    ),
                }
            target_server = server
            target_handle = handle
            if not target_server:
                target_server = start_server(request, exe)
            funnel_ok = False
            msg = "VCP MCP 服务已启动并接通。"
            if exe and target_server.public_host:
                if target_handle is not None:
                    funnel_ok = change_funnel(exe, target_server, target_handle, True, target_server.mount_path)
                else:
                    with running_server() as (fresh_srv, fresh_handle):
                        if fresh_srv and fresh_handle:
                            funnel_ok = change_funnel(exe, fresh_srv, fresh_handle, True, fresh_srv.mount_path)
            else:
                msg = "VCP MCP 服务已启动（尚未检测到 Tailscale 节点）。"
            return state_response(target_server, target_server.mount_path, funnel=funnel_ok, message=msg)
        if action == "start":
            if not server:
                started = start_server(request, exe)
                return state_response(started, started.mount_path, message="VCP MCP 服务已启动。")
            req_norm = normalize_mount_path(req_mount)
            if req_norm != server.mount_path:
                raise HostError("服务已按不同挂载路径运行，请先停止服务再切换配置。")
            return state_response(server, server.mount_path, message="VCP MCP 服务已在运行中。")
        if action == "stop":
            if handle:
                graceful = server is not None and request_graceful_shutdown(server) and wait(handle, 4000) == 0
                if not graceful and (not terminate(handle, 0) or wait(handle, 5000) != 0):
                    raise HostError("Windows 无法停止 VCP MCP 进程。")
                if listeners():
                    raise HostError(f"进程已退出，但端口 {PORT} 仍被占用，请刷新状态。")
            return state_response(None, effective_mount, message="VCP MCP 服务已停止。")
        if action == "copy_url":
            desktop = None if server else detect_desktop_managed_server()
            if desktop:
                key = read_endpoint_key(desktop["state"])
                ts_host = ts_hostname(exe) if exe else None
                origin = f"https://{ts_host}" if ts_host else f"http://127.0.0.1:{desktop['port']}"
                set_clipboard(f"{origin}{desktop['mount_path']}/mcp/{key.decode('ascii')}")
                return {
                    "ok": True,
                    "running": True,
                    "desktopManaged": True,
                    "mount_path": desktop["mount_path"] or "/",
                    "public_host": ts_host,
                    "vcp": desktop["vcp"],
                    "message": "连接地址已复制到剪贴板。",
                }
            if not server:
                raise HostError("请先启动 VCP MCP 服务再复制连接地址。")
            clipboard_server_url(server)
            return state_response(server, server.mount_path, message="连接地址已复制到剪贴板。")
        enabled = change_funnel(exe, server, handle, action == "funnel_on", effective_mount)
        return state_response(
            server,
            effective_mount,
            funnel=enabled,
            message=f"Funnel（{effective_mount or '/'}）已开启。" if enabled else f"Funnel（{effective_mount or '/'}）已关闭。",
        )


def unique_object(pairs):
    data = dict(pairs)
    if len(data) != len(pairs):
        raise ValueError("Duplicate object key")
    return data


def read_request(stream):
    header = stream.read(4)
    if not header:
        return None
    if len(header) != 4:
        raise HostError("Native 消息头不完整。")
    size, = struct.unpack("<I", header)
    if not 1 <= size <= MAX_FRAME:
        raise HostError("Native 消息长度无效。")
    payload = stream.read(size)
    if len(payload) != size:
        raise HostError("Native 消息体不完整。")
    try:
        request = json.loads(payload.decode("utf-8"), object_pairs_hook=unique_object)
    except (ValueError, RecursionError):
        raise HostError("Native 消息 JSON 格式无效。") from None
    if not isinstance(request, dict) or not isinstance(request.get("action"), str):
        raise HostError("Native 消息缺少有效的 action。")
    action = request["action"]
    if action not in ACTIONS:
        raise HostError("不支持的 Native 操作类型。")
    allowed = {"action", "mount_path"}
    if action == "start":
        allowed.add("secrets_file")
    elif action == "recall_memory":
        allowed = {"action", "query", "agent_name", "include_onering", "include_persona", "k", "max_chars", "conversation"}
    elif action == "record_onering":
        allowed = {"action", "agent_name", "user_text", "assistant_text", "frontend_source"}
    elif action == "list_devices":
        allowed = {"action", "online_only"}
    if request.keys() - allowed:
        raise HostError("包含未允许的参数字段。")
    if "mount_path" in request:
        normalize_mount_path(request["mount_path"])
    if "secrets_file" in request and request["secrets_file"] is not None:
        file_path_checked(request["secrets_file"])
    if action == "recall_memory":
        for str_key in ("query", "agent_name"):
            val = request.get(str_key)
            if val is not None and not isinstance(val, str):
                raise HostError(f"参数 {str_key} 必须为字符串。")
        if "conversation" in request and request["conversation"] is not None and not isinstance(request["conversation"], list):
            raise HostError("参数 conversation 必须为列表。")
    elif action == "record_onering":
        for str_key in ("agent_name", "user_text", "assistant_text", "frontend_source"):
            val = request.get(str_key)
            if val is not None and not isinstance(val, str):
                raise HostError(f"参数 {str_key} 必须为字符串。")
    return request


def main():
    try:
        request = read_request(sys.stdin.buffer)
        if request is None:
            return
        response = dispatch(request)
    except HostError as error:
        response = {"ok": False, "message": str(error)}
    except subprocess.TimeoutExpired:
        response = {"ok": False, "message": "Windows 或 Tailscale 操作超时，请刷新状态后重试。"}
    except Exception:
        response = {"ok": False, "message": "本机宿主执行失败，请检查 VCP 服务与 Tailscale 配置。"}
    payload = json.dumps(response, ensure_ascii=True).encode("utf-8")
    sys.stdout.buffer.write(struct.pack("<I", len(payload)) + payload)
    sys.stdout.buffer.flush()


if __name__ == "__main__":
    main()
