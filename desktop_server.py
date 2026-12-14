"""VCP-Gemini-Bridge 桌面端控制设置中心后端服务（仅监听 127.0.0.1）。"""

from __future__ import annotations

from collections import deque
from datetime import datetime
import hmac
import json
import os
from pathlib import Path
import secrets
import subprocess
import sys
import threading
import time
from typing import Any

import httpx
from starlette.applications import Starlette
from starlette.concurrency import run_in_threadpool
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse, PlainTextResponse, Response
from starlette.routing import Route

import server as mcp_server
from vcp_client import VcpBridgeClient, VcpClientError
from vcp_config import (
    ConfigError,
    default_state_dir,
    load_local_bridge_config,
    load_or_create_endpoint_key,
    load_vcp_settings,
    rotate_endpoint_key,
    save_local_bridge_config,
)


PROJECT_ROOT = Path(__file__).resolve().parent
UI_DIR = PROJECT_ROOT / "desktop_ui"
PYTHON_EXE = PROJECT_ROOT / ".venv" / "Scripts" / "python.exe"
SERVER_SCRIPT = PROJECT_ROOT / "server.py"
DEFAULT_UI_PORT = 18771


def _now_time() -> str:
    return datetime.now().strftime("%H:%M:%S")


def _find_tailscale_exe() -> Path | None:
    for var in ("ProgramW6432", "ProgramFiles"):
        base = os.environ.get(var)
        if base:
            candidate = Path(base) / "Tailscale" / "tailscale.exe"
            if candidate.is_file():
                return candidate
    for part in os.get_exec_path():
        directory = Path(part.strip('"'))
        if directory.is_absolute():
            candidate = directory / "tailscale.exe"
            if candidate.is_file():
                return candidate
    return None


def _run_silent(args: list[str], *, timeout: float = 10.0) -> subprocess.CompletedProcess[bytes]:
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    return subprocess.run(
        args,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        timeout=timeout,
        creationflags=flags,
        check=False,
    )


def _ts_json(exe: Path, *args: str) -> dict[str, Any]:
    res = _run_silent([str(exe), *args, "--json"], timeout=8.0)
    if res.returncode != 0:
        raise RuntimeError("无法获取 Tailscale 状态，请确认 Tailscale 客户端已启动并登录。")
    data = json.loads(res.stdout.decode("utf-8-sig") or "{}")
    if data is None:
        return {}
    if not isinstance(data, dict):
        raise RuntimeError("Tailscale 返回了无法识别的状态数据。")
    return data


def _ts_hostname(exe: Path | None) -> str | None:
    if not exe:
        return None
    try:
        data = _ts_json(exe, "status")
    except (RuntimeError, ValueError, OSError, subprocess.SubprocessError):
        return None
    if data.get("BackendState") != "Running":
        return None
    peer = data.get("Self")
    dns = peer.get("DNSName") if isinstance(peer, dict) else None
    if isinstance(dns, str) and dns.strip():
        cleaned = dns.rstrip(".").lower()
        if mcp_server.HOST_FORMAT.fullmatch(cleaned):
            return cleaned
    return None


def inspect_funnel_handler(
    config: dict[str, Any],
    authority: str | None,
    mount_path: str,
    target_proxy: str,
) -> dict[str, Any]:
    """仅检测目标 mount_path 对应 443 端口的 Handler 状态，绝不干扰根路径 '/' 其他服务。"""
    handler_key = mount_path or "/"
    tcp443 = (config.get("TCP") or {}).get("443")
    web = config.get("Web") or {}
    allow_funnel = config.get("AllowFunnel") or {}

    other_handlers: dict[str, str] = {}
    if authority and isinstance(web.get(authority), dict):
        handlers = (web[authority].get("Handlers") or {})
        for path_key, handler_val in handlers.items():
            if path_key != handler_key and isinstance(handler_val, dict) and handler_val.get("Proxy"):
                other_handlers[path_key] = str(handler_val["Proxy"])

    if tcp443 is not None and tcp443 != {"HTTPS": True}:
        return {"state": "conflict", "proxy": "", "otherHandlers": other_handlers}
    if not authority:
        return {"state": "off" if tcp443 is None else "conflict", "proxy": "", "otherHandlers": other_handlers}

    handlers = (web.get(authority) or {}).get("Handlers") or {}
    target = handlers.get(handler_key)
    if target is None:
        return {"state": "off", "proxy": "", "otherHandlers": other_handlers}

    proxy_val = str(target.get("Proxy", "")) if isinstance(target, dict) else ""
    if proxy_val == target_proxy and tcp443 == {"HTTPS": True} and allow_funnel.get(authority) is True:
        return {"state": "on", "proxy": proxy_val, "otherHandlers": other_handlers}
    return {"state": "conflict", "proxy": proxy_val, "otherHandlers": other_handlers}


class DesktopBridgeManager:
    """桌面控制中心核心管理器：负责 MCP 子进程、Tailscale、配置、剪贴板与日志。"""

    def __init__(self, *, state_dir: Path | None = None, transport: httpx.AsyncBaseTransport | None = None) -> None:
        self.state_dir = state_dir or default_state_dir()
        self._transport = transport
        self._lock = threading.RLock()
        self._proc: subprocess.Popen[str] | None = None
        self._proc_port: int | None = None
        self._proc_mount: str | None = None
        self._logs: deque[dict[str, str]] = deque(maxlen=300)
        self.log("info", "桌面控制设置中心已就绪。")

    def log(self, level: str, message: str) -> None:
        with self._lock:
            self._logs.append({"time": _now_time(), "level": level, "message": str(message).strip()})

    def get_logs(self) -> list[dict[str, str]]:
        with self._lock:
            return list(self._logs)

    def clear_logs(self) -> None:
        with self._lock:
            self._logs.clear()
            self._logs.append({"time": _now_time(), "level": "info", "message": "日志已清空。"})

    def _current_config(self) -> dict[str, Any]:
        return load_local_bridge_config(self.state_dir)

    def _build_vcp_client(self) -> VcpBridgeClient:
        settings = load_vcp_settings(state_dir=self.state_dir)
        return VcpBridgeClient(settings, transport=self._transport)

    def _ensure_key(self) -> bytes:
        return load_or_create_endpoint_key(self.state_dir, create=True)

    def _masked_url_preview(self, host: str | None, port: int, mount_path: str, key: bytes) -> str:
        origin = f"https://{host}" if host else f"http://127.0.0.1:{port}"
        k = key.decode("ascii")
        return f"{origin}{mount_path}/mcp/{k[:6]}…{k[-6:]}"

    async def _signed_local_request(self, port: int, method: str, route: str, *, timeout: float = 4.0) -> dict[str, Any] | None:
        try:
            key = load_or_create_endpoint_key(self.state_dir, create=False)
        except ConfigError:
            return None
        message = f"{method} {route}".encode("ascii")
        sig = mcp_server.proof(key, message)
        url = f"http://127.0.0.1:{port}{route}"
        try:
            async with httpx.AsyncClient(timeout=httpx.Timeout(timeout), follow_redirects=False) as http:
                res = await http.request(
                    method,
                    url,
                    headers={"Host": f"127.0.0.1:{port}", "X-Bridge-Proof": sig},
                )
        except httpx.HTTPError:
            return None
        if res.status_code != 200:
            return None
        reply_sig = res.headers.get("X-Bridge-Proof", "").encode("ascii", errors="replace")
        expected = mcp_server.proof(key, message + b"\n" + res.content).encode("ascii")
        if not hmac.compare_digest(reply_sig, expected):
            return None
        try:
            data = res.json()
            return data if isinstance(data, dict) else None
        except ValueError:
            return None

    def _drain_stream(self, stream: Any, level: str) -> None:
        try:
            for line in iter(stream.readline, ""):
                cleaned = line.strip()
                if cleaned:
                    self.log(level, f"[MCP] {cleaned}")
        except OSError:
            pass
        finally:
            try:
                stream.close()
            except OSError:
                pass

    def _get_managed_pid(self) -> int | None:
        with self._lock:
            if self._proc is not None and self._proc.poll() is None:
                return self._proc.pid
            self._proc = None
            return None

    async def inspect_service_running(self, port: int) -> tuple[bool, dict[str, Any] | None, str]:
        """探测目标端口是否运行着本项目的 VCP MCP 服务。"""
        live = await self._signed_local_request(port, "GET", mcp_server.STATUS_ROUTE, timeout=4.0)
        if live and live.get("ok") is True:
            managed_pid = self._get_managed_pid()
            source = f"本控制中心托管 (PID {managed_pid})" if managed_pid and self._proc_port == port else "外部启动（已验证）"
            return True, live, source
        return False, None, ""

    def inspect_tailscale(self, port: int, mount_path: str) -> dict[str, Any]:
        """检查 Tailscale 在线状态与目标路径 Funnel 状态。"""
        exe = _find_tailscale_exe()
        if not exe:
            return {"available": False, "hostname": None, "funnel": "unavailable", "message": "未检测到 Tailscale CLI", "otherHandlers": {}}
        host = _ts_hostname(exe)
        if not host:
            return {"available": True, "hostname": None, "funnel": "off", "message": "Tailscale 未运行或未启用 MagicDNS", "otherHandlers": {}}

        authority = f"{host}:443"
        proxy = f"http://127.0.0.1:{port}"
        norm_mount = mcp_server.normalize_mount_path(mount_path)
        try:
            serve_cfg = _ts_json(exe, "serve", "status")
            funnel_cfg = _ts_json(exe, "funnel", "status")
        except (RuntimeError, ValueError, OSError, subprocess.SubprocessError) as exc:
            return {"available": True, "hostname": host, "funnel": "unknown", "message": str(exc), "otherHandlers": {}}

        s_info = inspect_funnel_handler(serve_cfg, authority, norm_mount, proxy)
        f_info = inspect_funnel_handler(funnel_cfg, authority, norm_mount, proxy)
        other = s_info["otherHandlers"] or f_info["otherHandlers"]
        if s_info["state"] == "on" and f_info["state"] == "on":
            return {"available": True, "hostname": host, "funnel": "on", "proxy": proxy, "otherHandlers": other, "message": "Funnel 公网转发运行中"}
        if s_info["state"] == "off" and f_info["state"] == "off":
            return {"available": True, "hostname": host, "funnel": "off", "proxy": "", "otherHandlers": other, "message": "Funnel 未开启"}
        return {
            "available": True,
            "hostname": host,
            "funnel": "conflict",
            "proxy": f_info["proxy"] or s_info["proxy"],
            "otherHandlers": other,
            "message": f"目标路径 {norm_mount or '/'} 已被其他目标占用（{f_info['proxy'] or s_info['proxy'] or '未知'}）",
        }

    async def get_full_state(self) -> dict[str, Any]:
        """组装总览页面所需的完整脱敏状态。"""
        cfg = self._current_config()
        port = cfg["port"]
        mount_path = mcp_server.normalize_mount_path(cfg["mountPath"])
        key = self._ensure_key()

        running, live_status, source_desc = await self.inspect_service_running(port)
        ts = await run_in_threadpool(self.inspect_tailscale, port, mount_path)

        if live_status:
            vcp_info = live_status
        else:
            try:
                client = self._build_vcp_client()
                vcp_info = await client.probe_health()
            except ConfigError as exc:
                vcp_info = {"error": str(exc), "health": {}}

        return {
            "ok": True,
            "service": {
                "running": running,
                "port": port,
                "mountPath": mount_path or "/",
                "source": source_desc,
                "urlPreview": self._masked_url_preview(ts.get("hostname"), port, mount_path, key),
                "hasPublicHost": bool(ts.get("hostname")),
            },
            "tailscale": ts,
            "vcp": vcp_info,
            "config": cfg,
            "logsCount": len(self._logs),
        }

    async def start_service(self) -> dict[str, Any]:
        cfg = self._current_config()
        port = cfg["port"]
        mount_path = mcp_server.normalize_mount_path(cfg["mountPath"])

        running, _, source = await self.inspect_service_running(port)
        if running:
            self.log("info", f"VCP MCP 服务已在端口 {port} 运行（{source}）。")
            return await self.get_full_state()

        if not PYTHON_EXE.is_file():
            raise ConfigError("项目虚拟环境 .venv 缺失，无法启动 MCP 服务。")

        ts_host = await run_in_threadpool(_ts_hostname, _find_tailscale_exe())
        args = [
            str(PYTHON_EXE),
            "-E",
            "-s",
            "-B",
            str(SERVER_SCRIPT),
            "--port",
            str(port),
            "--mount-path",
            mount_path or "/",
            "--state-dir",
            str(self.state_dir),
        ]
        if ts_host:
            args.extend(["--public-host", ts_host])

        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
        with self._lock:
            proc = subprocess.Popen(
                args,
                cwd=str(PROJECT_ROOT),
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                errors="replace",
                creationflags=flags,
            )
            self._proc = proc
            self._proc_port = port
            self._proc_mount = mount_path
            if proc.stdout:
                threading.Thread(target=self._drain_stream, args=(proc.stdout, "info"), daemon=True).start()
            if proc.stderr:
                threading.Thread(target=self._drain_stream, args=(proc.stderr, "warn"), daemon=True).start()

        self.log("info", f"正在启动 VCP MCP 服务（127.0.0.1:{port}，挂载路径 {mount_path or '/'}）…")
        deadline = time.monotonic() + 8.0
        while time.monotonic() < deadline:
            if proc.poll() is not None:
                self.log("error", f"VCP MCP 进程启动后异常退出（退出码 {proc.returncode}）。")
                raise ConfigError(f"VCP MCP 启动失败（退出码 {proc.returncode}），请检查端口 {port} 是否已被占用。")
            ok, _, _ = await self.inspect_service_running(port)
            if ok:
                self.log("success", f"VCP MCP 服务启动成功（PID {proc.pid}，端口 {port}）。")
                return await self.get_full_state()
            await run_in_threadpool(time.sleep, 0.2)

        raise ConfigError("VCP MCP 启动等待超时，请查看运行日志。")

    async def stop_service(self) -> dict[str, Any]:
        cfg = self._current_config()
        port = cfg["port"]
        stopped = await self._signed_local_request(port, "POST", mcp_server.SHUTDOWN_ROUTE, timeout=3.0)
        if stopped and stopped.get("ok") is True:
            self.log("info", f"已向端口 {port} 发送优雅停机信号。")

        deadline = time.monotonic() + 4.0
        while time.monotonic() < deadline:
            running, _, _ = await self.inspect_service_running(port)
            if not running:
                break
            await run_in_threadpool(time.sleep, 0.2)

        with self._lock:
            proc = self._proc
            if proc is not None and proc.poll() is None:
                try:
                    proc.terminate()
                    proc.wait(timeout=3.0)
                except (OSError, subprocess.TimeoutExpired):
                    proc.kill()
            self._proc = None

        running, _, _ = await self.inspect_service_running(port)
        if running:
            raise ConfigError(f"端口 {port} 上的服务未能正常退出，请手动检查。")
        self.log("success", f"VCP MCP 服务（端口 {port}）已停止。")
        return await self.get_full_state()

    async def restart_service(self) -> dict[str, Any]:
        await self.stop_service()
        return await self.start_service()

    async def set_funnel(self, enabled: bool) -> dict[str, Any]:
        cfg = self._current_config()
        port = cfg["port"]
        mount_path = mcp_server.normalize_mount_path(cfg["mountPath"])
        exe = _find_tailscale_exe()
        if not exe:
            raise ConfigError("未检测到 Tailscale CLI。")

        ts_info = await run_in_threadpool(self.inspect_tailscale, port, mount_path)
        if not ts_info.get("hostname"):
            raise ConfigError("Tailscale 未连接或未启用 MagicDNS，无法操作 Funnel。")
        if enabled:
            running, _, _ = await self.inspect_service_running(port)
            if not running:
                raise ConfigError("请先启动 VCP MCP 服务，再开启 Tailscale Funnel。")
            if ts_info["funnel"] == "conflict":
                raise ConfigError(ts_info["message"])

        args = [str(exe), "funnel", "--bg", "--https=443"]
        if mount_path:
            args.append(f"--set-path={mount_path}")
        args.append(f"http://127.0.0.1:{port}" if enabled else "off")

        self.log("info", f"执行 Tailscale 命令：{' '.join(args[1:])}")
        res = await run_in_threadpool(_run_silent, args, timeout=15.0)
        after = await run_in_threadpool(self.inspect_tailscale, port, mount_path)
        expected = "on" if enabled else "off"
        if after["funnel"] != expected:
            stderr_msg = res.stderr.decode("utf-8", errors="replace").strip()
            detail = f"（{stderr_msg}）" if stderr_msg else ""
            raise ConfigError(f"Tailscale 未能切换 Funnel 状态{detail}。若首次开启，请在 PowerShell 交互运行一次完成授权。")

        self.log("success", f"Tailscale Funnel（{mount_path or '/'}）已{'开启' if enabled else '关闭'}。")
        return await self.get_full_state()

    async def copy_connection_url(self) -> dict[str, Any]:
        cfg = self._current_config()
        port = cfg["port"]
        mount_path = mcp_server.normalize_mount_path(cfg["mountPath"])
        key = self._ensure_key()
        ts_host = await run_in_threadpool(_ts_hostname, _find_tailscale_exe())
        url = mcp_server.build_public_url(ts_host, port, mount_path, key)
        clip = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32" / "clip.exe"
        await run_in_threadpool(
            lambda: subprocess.run([str(clip)], input=url.encode("ascii"), check=True, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        )
        self.log("success", "完整 Gemini MCP 连接地址已复制到剪贴板。")
        return {
            "ok": True,
            "urlPreview": self._masked_url_preview(ts_host, port, mount_path, key),
            "isPublic": bool(ts_host),
        }

    async def rotate_key(self) -> dict[str, Any]:
        cfg = self._current_config()
        port = cfg["port"]
        was_running, _, _ = await self.inspect_service_running(port)
        if was_running:
            await self.stop_service()
        new_key = rotate_endpoint_key(self.state_dir)
        self.log("warn", "已轮换新的 64 位端点密钥（旧地址已失效，请在 Gemini 网页更新连接地址）。")
        if was_running:
            await self.start_service()
        state = await self.get_full_state()
        state["rotated"] = True
        state["keyLength"] = len(new_key)
        return state

    async def save_config(self, patch: dict[str, Any]) -> dict[str, Any]:
        updated = save_local_bridge_config(patch, self.state_dir)
        self.log("success", f"已保存本地配置至 {updated['configPath']}（端口 {updated['port']}，挂载 {updated['mountPath']}）。")
        return await self.get_full_state()

    async def list_agents(self) -> dict[str, Any]:
        return self._build_vcp_client().list_agents()

    async def preview_agent(self, agent_name: str, *, include_onering: bool = True) -> dict[str, Any]:
        client = self._build_vcp_client()
        return await client.activate_agent(agent_name, include_onering=include_onering, onering_limit=6)

    async def list_tools(self, *, keyword: str = "", plugin_type: str = "all", include_non_callable: bool = False) -> dict[str, Any]:
        return self._build_vcp_client().list_tools(
            keyword=keyword,
            plugin_type=plugin_type,
            include_non_callable=include_non_callable,
        )

    async def get_tool_detail(self, tool_name: str) -> dict[str, Any]:
        return self._build_vcp_client().get_tool_detail(tool_name)

    async def test_tool(self, tool_name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        started = time.perf_counter()
        client = self._build_vcp_client()
        result = await client.call_human_tool(tool_name, arguments, timeout_seconds=60.0)
        elapsed_ms = int((time.perf_counter() - started) * 1000)
        self.log("info", f"桌面端测试调用 VCP 工具 {tool_name} 完成（{elapsed_ms}ms）。")
        return {"ok": True, "toolName": tool_name, "elapsedMs": elapsed_ms, "result": result}


def build_desktop_app(
    manager: DesktopBridgeManager,
    *,
    ui_port: int = DEFAULT_UI_PORT,
    session_token: str | None = None,
) -> tuple[Starlette, str]:
    """构建带本地回环与 Session Token 校验的桌面端设置面板 ASGI 应用。"""
    token = session_token or secrets.token_hex(24)
    allowed_hosts = {f"127.0.0.1:{ui_port}", f"localhost:{ui_port}"}
    allowed_origins = {f"http://127.0.0.1:{ui_port}", f"http://localhost:{ui_port}"}

    def _check_host(request: Request) -> Response | None:
        host = (request.headers.get("host") or "").lower()
        if host not in allowed_hosts:
            return PlainTextResponse("Invalid Host.", status_code=421, headers={"Cache-Control": "no-store"})
        return None

    def _check_api_auth(request: Request) -> Response | None:
        host_err = _check_host(request)
        if host_err:
            return host_err
        origin = request.headers.get("origin")
        if origin and origin not in allowed_origins:
            return JSONResponse({"ok": False, "error": "Invalid Origin."}, status_code=403)
        provided = request.headers.get("x-desktop-token", "")
        if not hmac.compare_digest(provided, token):
            return JSONResponse({"ok": False, "error": "Unauthorized desktop token."}, status_code=401)
        return None

    def _json_ok(payload: dict[str, Any], status: int = 200) -> JSONResponse:
        return JSONResponse(payload, status_code=status, headers={"Cache-Control": "no-store"})

    async def _read_json(request: Request) -> dict[str, Any]:
        raw = await request.body()
        if not raw:
            return {}
        data = json.loads(raw.decode("utf-8"))
        if not isinstance(data, dict):
            raise ConfigError("请求体必须为 JSON 对象。")
        return data

    async def index_page(request: Request) -> Response:
        host_err = _check_host(request)
        if host_err:
            return host_err
        html = (UI_DIR / "index.html").read_text(encoding="utf-8")
        html = html.replace("__VCP_DESKTOP_TOKEN__", token)
        return HTMLResponse(html, headers={"Cache-Control": "no-store"})

    async def serve_asset(request: Request) -> Response:
        host_err = _check_host(request)
        if host_err:
            return host_err
        name = request.path_params["name"]
        allowed_files = {
            "app.css": ("text/css; charset=utf-8", UI_DIR / "app.css"),
            "app.js": ("application/javascript; charset=utf-8", UI_DIR / "app.js"),
            "icon.png": ("image/png", PROJECT_ROOT / "extension" / "icons" / "icon128.png"),
        }
        entry = allowed_files.get(name)
        if not entry or not entry[1].is_file():
            return PlainTextResponse("Not found.", status_code=404)
        return Response(entry[1].read_bytes(), media_type=entry[0], headers={"Cache-Control": "no-store"})

    async def api_wrapper(request: Request, handler) -> Response:
        auth_err = _check_api_auth(request)
        if auth_err:
            return auth_err
        try:
            data = await handler(request)
            return _json_ok(data)
        except (ConfigError, VcpClientError, ValueError) as exc:
            return _json_ok({"ok": False, "error": str(exc)}, status=400)
        except Exception as exc:
            manager.log("error", f"控制中心异常：{type(exc).__name__}: {exc}")
            return _json_ok({"ok": False, "error": f"操作失败（{type(exc).__name__}）。"}, status=500)

    async def api_state(request: Request) -> Response:
        return await api_wrapper(request, lambda _req: manager.get_full_state())

    async def api_service_start(request: Request) -> Response:
        return await api_wrapper(request, lambda _req: manager.start_service())

    async def api_service_stop(request: Request) -> Response:
        return await api_wrapper(request, lambda _req: manager.stop_service())

    async def api_service_restart(request: Request) -> Response:
        return await api_wrapper(request, lambda _req: manager.restart_service())

    async def api_funnel_on(request: Request) -> Response:
        return await api_wrapper(request, lambda _req: manager.set_funnel(True))

    async def api_funnel_off(request: Request) -> Response:
        return await api_wrapper(request, lambda _req: manager.set_funnel(False))

    async def api_url_copy(request: Request) -> Response:
        return await api_wrapper(request, lambda _req: manager.copy_connection_url())

    async def api_key_rotate(request: Request) -> Response:
        return await api_wrapper(request, lambda _req: manager.rotate_key())

    async def api_config_save(request: Request) -> Response:
        async def handle(req: Request) -> dict[str, Any]:
            body = await _read_json(req)
            return await manager.save_config(body)
        return await api_wrapper(request, handle)

    async def api_agents(request: Request) -> Response:
        return await api_wrapper(request, lambda _req: manager.list_agents())

    async def api_agent_preview(request: Request) -> Response:
        async def handle(req: Request) -> dict[str, Any]:
            body = await _read_json(req)
            name = str(body.get("agentName", "")).strip()
            return await manager.preview_agent(name, include_onering=bool(body.get("includeOneRing", True)))
        return await api_wrapper(request, handle)

    async def api_tools(request: Request) -> Response:
        async def handle(req: Request) -> dict[str, Any]:
            kw = req.query_params.get("keyword", "")
            ptype = req.query_params.get("pluginType", "all")
            inc = req.query_params.get("includeNonCallable", "").lower() == "true"
            return await manager.list_tools(keyword=kw, plugin_type=ptype, include_non_callable=inc)
        return await api_wrapper(request, handle)

    async def api_tool_detail(request: Request) -> Response:
        return await api_wrapper(request, lambda req: manager.get_tool_detail(req.path_params["tool_name"]))

    async def api_tool_test(request: Request) -> Response:
        async def handle(req: Request) -> dict[str, Any]:
            body = await _read_json(req)
            name = str(body.get("toolName", "")).strip()
            args = body.get("arguments")
            if args is None:
                args = {}
            if not isinstance(args, dict):
                raise ConfigError("arguments 必须为 JSON 对象。")
            return await manager.test_tool(name, args)
        return await api_wrapper(request, handle)

    async def api_logs(request: Request) -> Response:
        return await api_wrapper(request, lambda _req: _async_val({"ok": True, "logs": manager.get_logs()}))

    async def api_logs_clear(request: Request) -> Response:
        async def handle(_req: Request) -> dict[str, Any]:
            manager.clear_logs()
            return {"ok": True, "logs": manager.get_logs()}
        return await api_wrapper(request, handle)

    async def _async_val(val: dict[str, Any]) -> dict[str, Any]:
        return val

    routes = [
        Route("/", index_page, methods=["GET"]),
        Route("/assets/{name:str}", serve_asset, methods=["GET"]),
        Route("/api/state", api_state, methods=["GET"]),
        Route("/api/service/start", api_service_start, methods=["POST"]),
        Route("/api/service/stop", api_service_stop, methods=["POST"]),
        Route("/api/service/restart", api_service_restart, methods=["POST"]),
        Route("/api/funnel/on", api_funnel_on, methods=["POST"]),
        Route("/api/funnel/off", api_funnel_off, methods=["POST"]),
        Route("/api/url/copy", api_url_copy, methods=["POST"]),
        Route("/api/key/rotate", api_key_rotate, methods=["POST"]),
        Route("/api/config", api_config_save, methods=["POST"]),
        Route("/api/agents", api_agents, methods=["GET"]),
        Route("/api/agents/preview", api_agent_preview, methods=["POST"]),
        Route("/api/tools", api_tools, methods=["GET"]),
        Route("/api/tools/test", api_tool_test, methods=["POST"]),
        Route("/api/tools/{tool_name:str}", api_tool_detail, methods=["GET"]),
        Route("/api/logs", api_logs, methods=["GET"]),
        Route("/api/logs/clear", api_logs_clear, methods=["POST"]),
    ]
    return Starlette(routes=routes), token
