"""VCP-Gemini-Bridge 桌面端控制设置中心后端服务（仅监听 127.0.0.1）。"""

from __future__ import annotations

import asyncio
from collections import deque
from contextlib import asynccontextmanager
from datetime import datetime
import hmac
import json
import os
from pathlib import Path
import re
import secrets
import subprocess
import sys
import threading
import time
from typing import Any

if sys.platform == "win32":
    import winreg
else:  # pragma: no cover
    winreg = None  # type: ignore[assignment]

import httpx
from starlette.applications import Starlette
from starlette.concurrency import run_in_threadpool
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse, PlainTextResponse, Response
from starlette.routing import Route

import server as mcp_server
from bridge_logging import (
    CALL_LOG_FILE_NAME,
    EVENT_LOG_FILE_NAME,
    append_bridge_event,
    count_jsonl_lines,
    read_jsonl_tail,
)
from godot_bridge import GodotBridge
from vcp_client import VcpBridgeClient, VcpClientError
from vcp_config import (
    ConfigError,
    default_state_dir,
    invalidate_config_caches,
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
STARTUP_REG_PATH = r"Software\Microsoft\Windows\CurrentVersion\Run"
STARTUP_VALUE_NAME = "VCPGeminiBridge"
SAFE_RECORD_ID_RE = re.compile(r"^[A-Za-z0-9._-]{4,96}$")
TAILSCALE_CACHE_TTL_SECONDS = 6.0


def _now_time() -> str:
    return datetime.now().strftime("%H:%M:%S")


def _now_dt() -> datetime:
    return datetime.now().astimezone()


def _parse_ts(raw: str | None) -> float:
    text = str(raw or "").strip()
    if not text:
        return 0.0
    try:
        return datetime.fromisoformat(text.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return 0.0


def _format_display_time(raw: str | None, fallback: str = "") -> str:
    text = str(raw or "").strip()
    if not text:
        return fallback or "--:--:--"
    try:
        dt = datetime.fromisoformat(text.replace("Z", "+00:00")).astimezone()
        return dt.strftime("%m-%d %H:%M:%S")
    except ValueError:
        return fallback or text[:19]


def _count_mcp_call_logs(state_dir: Path) -> int:
    """快速统计本地 MCP 调用日志与运行事件条数（字节扫描低开销）。"""
    return (
        count_jsonl_lines(state_dir / CALL_LOG_FILE_NAME)
        + count_jsonl_lines(state_dir / EVENT_LOG_FILE_NAME)
    )


def get_windows_startup_command() -> str:
    """生成 HKCU Run 静默开机自启命令行（优先无黑框 pythonw.exe）。"""
    pythonw = PROJECT_ROOT / ".venv" / "Scripts" / "pythonw.exe"
    exe = pythonw if pythonw.is_file() else PYTHON_EXE
    app_script = PROJECT_ROOT / "desktop_app.py"
    return f'"{exe}" "{app_script}" --no-window'


def inspect_windows_startup() -> bool:
    """检查当前用户是否已启用 Windows 登录静默自启。"""
    if winreg is None:
        return False
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, STARTUP_REG_PATH, 0, winreg.KEY_READ) as key:
            val, _ = winreg.QueryValueEx(key, STARTUP_VALUE_NAME)
            return bool(str(val or "").strip())
    except OSError:
        return False


def set_windows_startup(enabled: bool) -> bool:
    """写入或移除 HKCU Run 开机自启项（免管理员权限）。"""
    if winreg is None:
        raise ConfigError("仅支持在 Windows 上设置开机自启。")
    try:
        with winreg.CreateKey(winreg.HKEY_CURRENT_USER, STARTUP_REG_PATH) as key:
            if enabled:
                winreg.SetValueEx(key, STARTUP_VALUE_NAME, 0, winreg.REG_SZ, get_windows_startup_command())
                return True
            try:
                winreg.DeleteValue(key, STARTUP_VALUE_NAME)
            except FileNotFoundError:
                pass
            return False
    except OSError as exc:
        raise ConfigError(f"设置 Windows 开机自启失败：{exc}") from None


def _read_mcp_call_logs(state_dir: Path, *, max_read: int = 400) -> list[dict[str, Any]]:
    """读取 server.py 写入的脱敏 Gemini MCP 调用审计记录。"""
    return read_jsonl_tail(state_dir / CALL_LOG_FILE_NAME, max_read=max_read)


def _read_bridge_events(state_dir: Path, *, max_read: int = 400) -> list[dict[str, Any]]:
    """读取持久化结构化运行事件日志（bridge-events.jsonl）。"""
    return read_jsonl_tail(state_dir / EVENT_LOG_FILE_NAME, max_read=max_read)


def _normalize_tcr_record(rec: dict[str, Any], *, detail_loaded: bool = False) -> dict[str, Any]:
    """将 VCPToolBox ToolCallRecordQuery 记录规范化为桌面控制中心统一日志条目。"""
    status_val = str(rec.get("status") or ("success" if rec.get("success") else "failure"))
    level = "success" if status_val == "success" else ("warn" if status_val == "running" else "error")
    started = str(rec.get("startedAt") or rec.get("finishedAt") or "")
    tool_name = str(rec.get("toolName") or "UnknownTool")
    caller_parts = [p for p in [rec.get("callerSignature"), rec.get("callerType"), rec.get("sourceNode")] if p]
    caller = " · ".join(str(p) for p in caller_parts) or "VCPToolBox"
    call_content = rec.get("callContent")
    args_val = call_content.get("arguments") if isinstance(call_content, dict) and "arguments" in call_content else call_content
    return_val = rec.get("returnContent")
    err_text = str(rec.get("errorText") or "").strip()

    summary_parts = []
    if isinstance(args_val, dict):
        if args_val.get("command"):
            summary_parts.append(f"cmd={args_val['command']}")
        if args_val.get("maid"):
            summary_parts.append(f"maid={args_val['maid']}")
    if err_text:
        summary_parts.append(err_text[:220])
    elif status_val == "running":
        summary_parts.append("执行中")
    else:
        summary_parts.append("执行成功")

    return {
        "id": str(rec.get("id") or ""),
        "ts": started,
        "time": _format_display_time(started),
        "source": "tcr",
        "sourceLabel": "VCP TCR",
        "level": level,
        "status": status_val,
        "toolName": tool_name,
        "caller": caller,
        "durationMs": rec.get("durationMs"),
        "recordId": str(rec.get("id") or ""),
        "detailLoaded": detail_loaded,
        "summary": " · ".join(summary_parts),
        "arguments": mcp_server.redact_log_value(args_val) if args_val is not None else None,
        "result": mcp_server.redact_log_value(return_val, max_str=3600) if return_val is not None else None,
        "error": err_text or None,
        "hasMultimodal": bool(rec.get("hasMultimodal")),
    }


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

    def __init__(
        self,
        *,
        state_dir: Path | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
        manage_startup_registry: bool = True,
    ) -> None:
        self.state_dir = state_dir or default_state_dir()
        self._transport = transport
        self._manage_startup_registry = manage_startup_registry
        self._lock = threading.RLock()
        self._proc: subprocess.Popen[str] | None = None
        self._proc_port: int | None = None
        self._proc_mount: str | None = None
        self._cached_client: VcpBridgeClient | None = None
        self._local_http: httpx.AsyncClient | None = None
        self._local_http_loop: asyncio.AbstractEventLoop | None = None
        self._ts_cache: tuple[float, tuple[int, str], dict[str, Any]] | None = None
        self._manual_stopped = False
        self._manual_funnel_off = False
        self._ensure_lock: asyncio.Lock | None = None
        self._watchdog_state: dict[str, Any] = {
            "consecutiveFailures": 0,
            "lastCheckAt": "",
            "lastRecoveryAt": "",
            "lastError": "",
            "backoffSeconds": 0,
        }
        self._log_level: str = str(load_local_bridge_config(self.state_dir).get("logLevel") or "verbose")
        self._logs: deque[dict[str, Any]] = deque(maxlen=400)
        self.log("info", "桌面控制设置中心已就绪。")

    def log(self, level: str, message: str, *, module: str = "console", detail: dict[str, Any] | None = None) -> None:
        now_dt = _now_dt()
        clean_msg = str(message).strip()
        with self._lock:
            self._logs.append({
                "id": f"con-{int(now_dt.timestamp() * 1000)}-{len(self._logs)}",
                "ts": now_dt.isoformat(timespec="milliseconds"),
                "time": now_dt.strftime("%H:%M:%S"),
                "level": level,
                "message": clean_msg,
            })
        # 将关键事件同步持久化到 bridge-events.jsonl，重启控制中心后仍可溯源（读取内存缓存级别，避免频繁读盘）
        if level in {"warn", "error", "success"} or module != "console":
            try:
                append_bridge_event(
                    self.state_dir,
                    level=level,
                    module=module,
                    message=clean_msg,
                    detail=detail,
                    configured_level=self._log_level,
                )
            except Exception:
                pass

    def get_logs(self) -> list[dict[str, Any]]:
        with self._lock:
            return list(self._logs)

    def clear_logs(self, scope: str = "console") -> None:
        clean_scope = str(scope or "console").strip().lower()
        with self._lock:
            if clean_scope in {"console", "all_local"}:
                self._logs.clear()
                now_dt = _now_dt()
                self._logs.append({
                    "id": f"con-{int(now_dt.timestamp() * 1000)}-0",
                    "ts": now_dt.isoformat(timespec="milliseconds"),
                    "time": now_dt.strftime("%H:%M:%S"),
                    "level": "info",
                    "message": "控制台日志已清空。",
                })
        if clean_scope in {"mcp", "all_local"}:
            for fname in (CALL_LOG_FILE_NAME, EVENT_LOG_FILE_NAME):
                log_path = self.state_dir / fname
                try:
                    if log_path.exists() and not log_path.is_symlink():
                        log_path.unlink()
                except OSError:
                    pass

    async def get_all_call_logs(
        self,
        *,
        source: str = "all",
        status: str = "all",
        level: str = "all",
        search: str = "",
        limit: int = 100,
        include_tcr: bool = True,
    ) -> dict[str, Any]:
        """聚合 Gemini MCP 调用明细、结构化运行事件、VCPToolBox 全量 TCR 审计与控制台输出。"""
        norm_source = str(source or "all").strip().lower()
        if norm_source not in {"all", "mcp", "event", "tcr", "console"}:
            norm_source = "all"
        norm_status = str(status or "all").strip().lower()
        if norm_status not in {"all", "success", "failure", "running"}:
            norm_status = "all"
        norm_level = str(level or "all").strip().lower()
        if norm_level not in {"all", "debug", "info", "success", "warn", "error"}:
            norm_level = "all"
        clean_limit = max(10, min(400, int(limit or 100)))
        clean_search = str(search or "").strip()

        entries: list[dict[str, Any]] = []
        counts = {"mcp": 0, "event": 0, "tcr": 0, "console": 0}
        tcr_total = 0
        tcr_error = ""

        # 1. 本地 Gemini MCP 调用明细（含 traceId/目标设备/通道/重试/分段耗时）
        mcp_items = _read_mcp_call_logs(self.state_dir, max_read=500)
        for item in mcp_items:
            ts_str = str(item.get("ts") or "")
            normalized = {
                "id": str(item.get("id") or ""),
                "traceId": str(item.get("traceId") or ""),
                "ts": ts_str,
                "time": _format_display_time(ts_str, str(item.get("time") or "")),
                "source": "mcp",
                "sourceLabel": "Gemini MCP",
                "level": str(item.get("level") or ("success" if item.get("status") == "success" else "error")),
                "status": str(item.get("status") or "success"),
                "toolName": str(item.get("toolName") or item.get("rawTool") or "mcp_tool"),
                "caller": str(item.get("caller") or "GeminiWeb"),
                "durationMs": item.get("durationMs"),
                "targetDevice": str(item.get("targetDevice") or ""),
                "deviceSource": str(item.get("deviceSource") or ""),
                "transport": str(item.get("transport") or ""),
                "retryCount": int(item.get("retryCount") or 0),
                "argSizeBytes": item.get("argSizeBytes"),
                "resultSizeBytes": item.get("resultSizeBytes"),
                "phaseTimings": item.get("phaseTimings"),
                "attempts": item.get("attempts"),
                "recordId": str(item.get("recordId") or ""),
                "summary": str(item.get("summary") or ""),
                "arguments": item.get("arguments"),
                "result": item.get("result"),
                "error": item.get("error"),
                "errorType": item.get("errorType"),
            }
            counts["mcp"] += 1
            if norm_source in {"all", "mcp"}:
                entries.append(normalized)

        # 1.5 持久化结构化运行事件（HTTP 重试、连接重置、守护重连、Tailscale 等）
        evt_items = _read_bridge_events(self.state_dir, max_read=500)
        for item in evt_items:
            ts_str = str(item.get("ts") or "")
            mod = str(item.get("module") or "bridge")
            lvl = str(item.get("level") or "info").lower()
            normalized_evt = {
                "id": str(item.get("id") or ""),
                "traceId": str(item.get("traceId") or ""),
                "ts": ts_str,
                "time": _format_display_time(ts_str, str(item.get("time") or "")),
                "source": "event",
                "sourceLabel": f"事件·{mod}",
                "level": lvl,
                "status": str(item.get("status") or ("failure" if lvl == "error" else ("success" if lvl == "success" else "info"))),
                "toolName": f"[{mod}]",
                "caller": "BridgeRuntime",
                "durationMs": None,
                "recordId": "",
                "summary": str(item.get("summary") or ""),
                "arguments": item.get("detail"),
                "result": None,
                "error": str(item.get("summary") or "") if lvl == "error" else None,
            }
            counts["event"] += 1
            if norm_source in {"all", "event"}:
                entries.append(normalized_evt)

        # 2. VCPToolBox 全量 TCR 调用实况
        if include_tcr and norm_source in {"all", "tcr"}:
            try:
                client = self._build_vcp_client()
                tcr_limit = min(100, clean_limit)
                raw_tcr = await client.query_tool_call_records(
                    status=norm_status,
                    search=clean_search,
                    limit=tcr_limit,
                    detail=False,
                )
                if isinstance(raw_tcr, dict) and isinstance(raw_tcr.get("records"), list):
                    tcr_total = int(raw_tcr.get("total") or len(raw_tcr["records"]))
                    for rec in raw_tcr["records"]:
                        if isinstance(rec, dict):
                            counts["tcr"] += 1
                            entries.append(_normalize_tcr_record(rec, detail_loaded=False))
                elif isinstance(raw_tcr, dict) and raw_tcr.get("error"):
                    tcr_error = str(raw_tcr["error"])
            except (ConfigError, VcpClientError) as exc:
                tcr_error = str(exc)

        # 3. 控制中心操作日志与托管 MCP 子进程输出
        console_rows = self.get_logs()
        for row in console_rows:
            msg = str(row.get("message") or "")
            is_mcp_proc = msg.startswith("[MCP] ")
            ts_str = str(row.get("ts") or "")
            lvl = str(row.get("level") or "info")
            row_status = "failure" if lvl == "error" else ("success" if lvl == "success" else "info")
            counts["console"] += 1
            if norm_source in {"all", "console"}:
                entries.append({
                    "id": str(row.get("id") or ""),
                    "traceId": "",
                    "ts": ts_str,
                    "time": _format_display_time(ts_str, str(row.get("time") or "")),
                    "source": "console",
                    "sourceLabel": "MCP 进程" if is_mcp_proc else "控制台",
                    "level": lvl,
                    "status": row_status,
                    "toolName": "MCP 子进程输出" if is_mcp_proc else "控制中心",
                    "caller": "DesktopConsole",
                    "durationMs": None,
                    "recordId": "",
                    "summary": msg[6:] if is_mcp_proc else msg,
                    "arguments": None,
                    "result": None,
                    "error": msg if lvl == "error" else None,
                })

        # 按 status / level / search 统一过滤并按时间戳倒序排列
        kw = clean_search.lower()
        filtered: list[dict[str, Any]] = []
        for entry in entries:
            if norm_status != "all" and entry["status"] != norm_status:
                continue
            if norm_level != "all" and str(entry.get("level") or "").lower() != norm_level:
                continue
            if kw:
                hay = " ".join([
                    str(entry.get("toolName") or ""),
                    str(entry.get("caller") or ""),
                    str(entry.get("traceId") or ""),
                    str(entry.get("targetDevice") or ""),
                    str(entry.get("transport") or ""),
                    str(entry.get("recordId") or ""),
                    str(entry.get("summary") or ""),
                    str(entry.get("error") or ""),
                ]).lower()
                if kw not in hay:
                    continue
            filtered.append(entry)

        filtered.sort(key=lambda item: _parse_ts(item.get("ts")), reverse=True)
        total_matched = len(filtered)
        page_items = filtered[:clean_limit]
        if norm_source == "all" and not clean_search and total_matched > clean_limit:
            has_local = any(item["source"] in {"mcp", "event", "console"} for item in page_items)
            if not has_local:
                local_head = [item for item in filtered if item["source"] in {"mcp", "event", "console"}][:20]
                tcr_keep = max(0, clean_limit - len(local_head))
                tcr_head = [item for item in filtered if item["source"] == "tcr"][:tcr_keep]
                page_items = sorted([*local_head, *tcr_head], key=lambda item: _parse_ts(item.get("ts")), reverse=True)

        return {
            "ok": True,
            "logs": page_items,
            "hasMore": total_matched > len(page_items),
            "counts": {
                "total": total_matched,
                "mcp": counts["mcp"],
                "event": counts["event"],
                "tcr": counts["tcr"],
                "tcrTotal": tcr_total,
                "console": counts["console"],
            },
            "tcrError": tcr_error or None,
        }

    def _current_config(self) -> dict[str, Any]:
        cfg = load_local_bridge_config(self.state_dir)
        if self._manage_startup_registry and winreg is not None:
            cfg["windowsStartup"] = inspect_windows_startup()
        return cfg

    def _get_local_http(self) -> httpx.AsyncClient:
        loop = asyncio.get_running_loop()
        if self._local_http is None or self._local_http.is_closed or self._local_http_loop is not loop:
            self._local_http = httpx.AsyncClient(
                limits=httpx.Limits(max_connections=8, max_keepalive_connections=4, keepalive_expiry=30.0),
                follow_redirects=False,
            )
            self._local_http_loop = loop
        return self._local_http

    def _invalidate_ts_cache(self) -> None:
        self._ts_cache = None

    def _build_vcp_client(self) -> VcpBridgeClient:
        settings = load_vcp_settings(state_dir=self.state_dir)
        if self._cached_client is not None and self._cached_client.settings == settings:
            return self._cached_client
        self._cached_client = VcpBridgeClient(settings, transport=self._transport)
        return self._cached_client

    async def aclose(self) -> None:
        if self._cached_client is not None:
            await self._cached_client.aclose()
            self._cached_client = None
        local_http = self._local_http
        self._local_http = None
        self._local_http_loop = None
        if local_http is not None and not local_http.is_closed:
            await local_http.aclose()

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
            http = self._get_local_http()
            res = await http.request(
                method,
                url,
                headers={"Host": f"127.0.0.1:{port}", "X-Bridge-Proof": sig},
                timeout=httpx.Timeout(timeout),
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

    def inspect_tailscale(self, port: int, mount_path: str, *, force: bool = False) -> dict[str, Any]:
        """检查 Tailscale 在线状态与目标路径 Funnel 状态（单次 funnel 查询 + 短缓存）。"""
        norm_mount = mcp_server.normalize_mount_path(mount_path)
        cache_key = (port, norm_mount)
        now = time.monotonic()
        if not force and self._ts_cache and self._ts_cache[1] == cache_key and (now - self._ts_cache[0]) < TAILSCALE_CACHE_TTL_SECONDS:
            return dict(self._ts_cache[2])

        exe = _find_tailscale_exe()
        if not exe:
            return {"available": False, "hostname": None, "funnel": "unavailable", "message": "未检测到 Tailscale CLI", "otherHandlers": {}}
        host = _ts_hostname(exe)
        if not host:
            return {"available": True, "hostname": None, "funnel": "off", "message": "Tailscale 未运行或未启用 MagicDNS", "otherHandlers": {}}

        authority = f"{host}:443"
        proxy = f"http://127.0.0.1:{port}"
        try:
            funnel_cfg = _ts_json(exe, "funnel", "status")
        except (RuntimeError, ValueError, OSError, subprocess.SubprocessError) as exc:
            return {"available": True, "hostname": host, "funnel": "unknown", "message": str(exc), "otherHandlers": {}}

        f_info = inspect_funnel_handler(funnel_cfg, authority, norm_mount, proxy)
        other = f_info["otherHandlers"]
        if f_info["state"] == "on":
            result = {"available": True, "hostname": host, "funnel": "on", "proxy": proxy, "otherHandlers": other, "message": "Funnel 公网转发运行中"}
        elif f_info["state"] == "off":
            result = {"available": True, "hostname": host, "funnel": "off", "proxy": "", "otherHandlers": other, "message": "Funnel 未开启"}
        else:
            conflict_proxy = f_info["proxy"]
            if conflict_proxy == "http://127.0.0.1:18770":
                conflict_msg = f"目标路径 {norm_mount or '/'} 当前由浏览器扩展托管服务（127.0.0.1:18770）占用"
            else:
                conflict_msg = f"目标路径 {norm_mount or '/'} 已被其他目标占用（{conflict_proxy or '未知'}）"
            result = {
                "available": True,
                "hostname": host,
                "funnel": "conflict",
                "proxy": conflict_proxy,
                "otherHandlers": other,
                "message": conflict_msg,
            }
        self._ts_cache = (now, cache_key, result)
        return dict(result)

    async def get_full_state(self, *, force_ts: bool = False) -> dict[str, Any]:
        """组装总览页面所需的完整脱敏状态。"""
        cfg = self._current_config()
        port = cfg["port"]
        mount_path = mcp_server.normalize_mount_path(cfg["mountPath"])
        key = self._ensure_key()

        ext_coro = self.inspect_service_running(18770) if port != 18770 else None
        if ext_coro is not None:
            (running, live_status, source_desc), (ext_running, _, _), ts = await asyncio.gather(
                self.inspect_service_running(port),
                ext_coro,
                run_in_threadpool(self.inspect_tailscale, port, mount_path, force=force_ts),
            )
        else:
            (running, live_status, source_desc), ts = await asyncio.gather(
                self.inspect_service_running(port),
                run_in_threadpool(self.inspect_tailscale, port, mount_path, force=force_ts),
            )
            ext_running = False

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
                "extensionHostRunning": ext_running,
            },
            "tailscale": ts,
            "vcp": vcp_info,
            "watchdog": dict(self._watchdog_state),
            "config": cfg,
            "logsCount": len(self._logs) + await run_in_threadpool(_count_mcp_call_logs, self.state_dir),
        }

    async def start_service(self) -> dict[str, Any]:
        self._manual_stopped = False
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
            "-X",
            "utf8",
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
        self._manual_stopped = True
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
        self._manual_funnel_off = not enabled
        self._invalidate_ts_cache()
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
        after = await run_in_threadpool(self.inspect_tailscale, port, mount_path, force=True)
        expected = "on" if enabled else "off"
        if after["funnel"] != expected:
            stderr_msg = res.stderr.decode("utf-8", errors="replace").strip()
            detail = f"（{stderr_msg}）" if stderr_msg else ""
            raise ConfigError(f"Tailscale 未能切换 Funnel 状态{detail}。若首次开启，请在 PowerShell 交互运行一次完成授权。")

        self.log("success", f"Tailscale Funnel（{mount_path or '/'}）已{'开启' if enabled else '关闭'}。")
        return await self.get_full_state()

    def _get_ensure_lock(self) -> asyncio.Lock:
        if self._ensure_lock is None:
            self._ensure_lock = asyncio.Lock()
        return self._ensure_lock

    async def ensure_bridge_online(self, *, source_tag: str = "一键接通") -> dict[str, Any]:
        """自动确保 MCP 服务与 Tailscale Funnel 处于可用在线状态。"""
        async with self._get_ensure_lock():
            cfg = self._current_config()
            port = cfg["port"]
            mount_path = mcp_server.normalize_mount_path(cfg["mountPath"])
            running, _, _ = await self.inspect_service_running(port)
            if not running:
                self.log("info", f"[{source_tag}] 正在自动拉起 VCP MCP 服务…")
                await self.start_service()

            ts_info = await run_in_threadpool(self.inspect_tailscale, port, mount_path, force=True)
            if ts_info.get("hostname") and ts_info.get("funnel") == "off" and not self._manual_funnel_off:
                self.log("info", f"[{source_tag}] 正在自动挂载 Tailscale Funnel（{mount_path or '/'}）…")
                try:
                    await self.set_funnel(True)
                except ConfigError as exc:
                    self.log("warn", f"[{source_tag}] 自动开启 Funnel 未完成：{exc}")
            elif ts_info.get("funnel") == "conflict":
                self.log("warn", f"[{source_tag}] {ts_info.get('message')}")
            return await self.get_full_state(force_ts=True)

    async def watchdog_loop(self, interval: float = 12.0) -> None:
        """后台链路守护协程：检测服务或 Funnel 掉线时自动修复，内置指数退避与低频 Tailscale 巡检。"""
        base_interval = max(5.0, float(interval))
        ts_tick = 0
        try:
            cfg = self._current_config()
            if cfg.get("autoStartService", True):
                try:
                    await self.ensure_bridge_online(source_tag="启动自连")
                except (ConfigError, OSError) as exc:
                    self._watchdog_state["lastError"] = str(exc)
                    self.log("warn", f"[启动自连] 自动接通未完成：{exc}", module="watchdog")
            while True:
                fails = int(self._watchdog_state.get("consecutiveFailures") or 0)
                sleep_sec = min(60.0, base_interval * (2 ** min(fails, 3))) if fails > 0 else base_interval
                self._watchdog_state["backoffSeconds"] = int(sleep_sec)
                await asyncio.sleep(sleep_sec)
                self._watchdog_state["lastCheckAt"] = _now_dt().strftime("%H:%M:%S")
                cfg = self._current_config()
                if not cfg.get("autoKeepAlive", True) or self._manual_stopped:
                    continue
                port = cfg["port"]
                mount_path = mcp_server.normalize_mount_path(cfg["mountPath"])
                running, _, _ = await self.inspect_service_running(port)
                if not running:
                    try:
                        await self.ensure_bridge_online(source_tag="守护重连")
                        self._watchdog_state["consecutiveFailures"] = 0
                        self._watchdog_state["lastError"] = ""
                        self._watchdog_state["lastRecoveryAt"] = _now_dt().strftime("%m-%d %H:%M:%S")
                        self.log("success", "[守护重连] MCP 服务已恢复在线。", module="watchdog")
                    except (ConfigError, OSError) as exc:
                        self._watchdog_state["consecutiveFailures"] = fails + 1
                        self._watchdog_state["lastError"] = str(exc)
                        self.log("warn", f"[守护重连] 服务重连失败（第 {fails + 1} 次）：{exc}", module="watchdog")
                    continue
                if fails > 0:
                    self._watchdog_state["consecutiveFailures"] = 0
                    self._watchdog_state["lastError"] = ""
                    self._watchdog_state["lastRecoveryAt"] = _now_dt().strftime("%m-%d %H:%M:%S")

                # 降低 tailscale.exe 子进程调用频率：每 3 轮巡检一次（约 36s）
                ts_tick += 1
                if not self._manual_funnel_off and ts_tick % 3 == 0:
                    ts_info = await run_in_threadpool(self.inspect_tailscale, port, mount_path, force=True)
                    if ts_info.get("hostname") and ts_info.get("funnel") == "off":
                        try:
                            await self.set_funnel(True)
                            self._watchdog_state["lastRecoveryAt"] = _now_dt().strftime("%m-%d %H:%M:%S")
                            self.log("success", f"[守护重连] 已自动恢复 Tailscale Funnel（{mount_path or '/'}）。", module="watchdog")
                        except (ConfigError, OSError) as exc:
                            self._watchdog_state["consecutiveFailures"] = fails + 1
                            self._watchdog_state["lastError"] = str(exc)
                            self.log("warn", f"[守护重连] Funnel 恢复失败：{exc}", module="watchdog")
        except asyncio.CancelledError:
            return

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
        self._invalidate_ts_cache()
        updated = save_local_bridge_config(patch, self.state_dir)
        self._log_level = str(updated.get("logLevel") or "verbose")
        invalidate_config_caches()
        if "windowsStartup" in patch and patch["windowsStartup"] is not None:
            want_startup = bool(patch["windowsStartup"])
            if self._manage_startup_registry and winreg is not None:
                actual = await run_in_threadpool(set_windows_startup, want_startup)
                updated["windowsStartup"] = actual
                self.log("success", f"已{'启用' if actual else '关闭'} Windows 开机静默自启。")
        self.log("success", f"已保存本地配置至 {updated['configPath']}（端口 {updated['port']}，挂载 {updated['mountPath']}）。")
        return await self.get_full_state(force_ts=True)

    async def get_tcr_detail(self, record_id: str) -> dict[str, Any]:
        """按需拉取单条 VCP TCR 调用的完整入参/返回值详情。"""
        clean_id = str(record_id or "").strip()
        if not SAFE_RECORD_ID_RE.fullmatch(clean_id):
            raise ConfigError("无效的记录编号 recordId。")
        client = self._build_vcp_client()
        raw = await client.query_tool_call_records(record_id=clean_id, limit=1, detail=True)
        rec = raw.get("record") if isinstance(raw, dict) and isinstance(raw.get("record"), dict) else None
        if rec is None and isinstance(raw, dict) and isinstance(raw.get("records"), list) and raw["records"]:
            first = raw["records"][0]
            if isinstance(first, dict):
                rec = first
        if rec is None:
            raise VcpClientError(f"未在 VCP 审计库中找到记录 {clean_id}。")
        return {"ok": True, "item": _normalize_tcr_record(rec, detail_loaded=True)}

    async def list_agents(self) -> dict[str, Any]:
        return self._build_vcp_client().list_agents()

    async def preview_agent(self, agent_name: str, *, include_onering: bool = True) -> dict[str, Any]:
        client = self._build_vcp_client()
        return await client.activate_agent(agent_name, include_onering=include_onering, onering_limit=6)

    async def list_tools(
        self,
        *,
        keyword: str = "",
        plugin_type: str = "all",
        origin: str = "all",
        include_non_callable: bool = False,
    ) -> dict[str, Any]:
        return self._build_vcp_client().list_tools(
            keyword=keyword,
            plugin_type=plugin_type,
            origin=origin,
            include_non_callable=include_non_callable,
        )

    async def open_state_dir(self) -> dict[str, Any]:
        """在 Windows 资源管理器中打开本地独立状态目录（含 config.json）。"""
        self.state_dir.mkdir(parents=True, exist_ok=True)
        explorer = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "explorer.exe"
        await run_in_threadpool(
            lambda: subprocess.Popen([str(explorer), str(self.state_dir)], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        )
        return {"ok": True, "path": str(self.state_dir)}

    async def get_tool_detail(self, tool_name: str) -> dict[str, Any]:
        return self._build_vcp_client().get_tool_detail(tool_name)

    async def test_tool(self, tool_name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        started = time.perf_counter()
        client = self._build_vcp_client()
        result = await client.call_human_tool(tool_name, arguments, timeout_seconds=60.0)
        elapsed_ms = int((time.perf_counter() - started) * 1000)
        self.log("info", f"桌面端测试调用 VCP 工具 {tool_name} 完成（{elapsed_ms}ms）。")
        return {"ok": True, "toolName": tool_name, "elapsedMs": elapsed_ms, "result": result}

    async def list_devices(self, *, online_only: bool = False) -> dict[str, Any]:
        client = self._build_vcp_client()
        data = await client.list_devices(online_only=online_only)
        return {"ok": True, **data}

    async def update_device(self, payload: dict[str, Any]) -> dict[str, Any]:
        client = self._build_vcp_client()
        res = await client.update_device(payload)
        self.log("info", f"已更新分布式设备配置：{payload.get('serverName', '')}")
        return {"ok": True, **res}

    async def cleanup_stale_devices(self) -> dict[str, Any]:
        client = self._build_vcp_client()
        res = await client.cleanup_stale_devices()
        self.log("info", f"已清理历史僵尸设备条目：{res.get('removedCount', 0)} 条。")
        return {"ok": True, **res}

    async def lock_device(self, device: str, *, action: str = "lock", lock_key: str = "default", force: bool = False) -> dict[str, Any]:
        client = self._build_vcp_client()
        res = await client.lock_device_for_session(device, action=action, lock_key=lock_key, force=force)
        return {"ok": True, **res}

    async def godot_status(self, *, target_device: str = "", project_path: str = "", transport: str = "") -> dict[str, Any]:
        godot = GodotBridge(self._build_vcp_client())
        data = await godot.get_status(target_device=target_device, project_path=project_path, transport=transport)
        self.log("info", f"探测 Godot 状态完成（设备 {data.get('targetDevice')}，通道 {data.get('transport')}）。")
        return data

    async def godot_list_projects(self, *, root_dir: str = "", target_device: str = "", transport: str = "") -> dict[str, Any]:
        godot = GodotBridge(self._build_vcp_client())
        data = await godot.project_action(
            "list_projects", root_dir=root_dir, target_device=target_device, transport=transport
        )
        self.log("info", f"扫描 Godot 工程完成（发现 {data.get('count', 0)} 个）。")
        return data


def build_desktop_app(
    manager: DesktopBridgeManager,
    *,
    ui_port: int = DEFAULT_UI_PORT,
    session_token: str | None = None,
    shutdown_cb: Any = None,
    enable_watchdog: bool = False,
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
        force_ts = request.query_params.get("force", "").lower() in {"1", "true"}
        return await api_wrapper(request, lambda _req: manager.get_full_state(force_ts=force_ts))

    async def api_service_start(request: Request) -> Response:
        return await api_wrapper(request, lambda _req: manager.start_service())

    async def api_service_stop(request: Request) -> Response:
        return await api_wrapper(request, lambda _req: manager.stop_service())

    async def api_service_restart(request: Request) -> Response:
        return await api_wrapper(request, lambda _req: manager.restart_service())

    async def api_service_ensure_online(request: Request) -> Response:
        return await api_wrapper(request, lambda _req: manager.ensure_bridge_online(source_tag="手动接通"))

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
            orig = req.query_params.get("origin", "all")
            inc = req.query_params.get("includeNonCallable", "").lower() == "true"
            return await manager.list_tools(keyword=kw, plugin_type=ptype, origin=orig, include_non_callable=inc)
        return await api_wrapper(request, handle)

    async def api_config_open_dir(request: Request) -> Response:
        return await api_wrapper(request, lambda _req: manager.open_state_dir())

    async def api_console_exit(request: Request) -> Response:
        async def handle(req: Request) -> dict[str, Any]:
            body = await _read_json(req)
            if body.get("stopService"):
                try:
                    await manager.stop_service()
                except ConfigError:
                    pass
            await manager.aclose()
            if callable(shutdown_cb):
                shutdown_cb()
            return {"ok": True, "exiting": True}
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

    async def api_devices(request: Request) -> Response:
        online_only = request.query_params.get("onlineOnly", "").lower() == "true"
        return await api_wrapper(request, lambda _req: manager.list_devices(online_only=online_only))

    async def api_device_update(request: Request) -> Response:
        async def handle(req: Request) -> dict[str, Any]:
            body = await _read_json(req)
            return await manager.update_device(body)
        return await api_wrapper(request, handle)

    async def api_device_cleanup(request: Request) -> Response:
        return await api_wrapper(request, lambda _req: manager.cleanup_stale_devices())

    async def api_device_lock(request: Request) -> Response:
        async def handle(req: Request) -> dict[str, Any]:
            body = await _read_json(req)
            return await manager.lock_device(
                str(body.get("device", "")).strip(),
                action=str(body.get("action", "lock")).strip() or "lock",
                lock_key=str(body.get("lockKey", "default")).strip() or "default",
                force=bool(body.get("force", False)),
            )
        return await api_wrapper(request, handle)

    async def api_godot_status(request: Request) -> Response:
        dev = request.query_params.get("targetDevice", "").strip()
        proj = request.query_params.get("projectPath", "").strip()
        tr = request.query_params.get("transport", "").strip()
        return await api_wrapper(request, lambda _req: manager.godot_status(target_device=dev, project_path=proj, transport=tr))

    async def api_godot_projects(request: Request) -> Response:
        async def handle(req: Request) -> dict[str, Any]:
            body = await _read_json(req)
            return await manager.godot_list_projects(
                root_dir=str(body.get("rootDir", "")).strip(),
                target_device=str(body.get("targetDevice", "")).strip(),
                transport=str(body.get("transport", "")).strip(),
            )
        return await api_wrapper(request, handle)

    async def api_logs(request: Request) -> Response:
        return await api_wrapper(request, lambda _req: _async_val({"ok": True, "logs": manager.get_logs()}))

    async def api_call_logs(request: Request) -> Response:
        async def handle(req: Request) -> dict[str, Any]:
            source = req.query_params.get("source", "all")
            status = req.query_params.get("status", "all")
            level = req.query_params.get("level", "all")
            search = req.query_params.get("search", "")
            limit_raw = req.query_params.get("limit", "100")
            try:
                limit_val = int(limit_raw)
            except ValueError:
                limit_val = 100
            include_tcr = req.query_params.get("includeTcr", "true").lower() != "false"
            return await manager.get_all_call_logs(
                source=source,
                status=status,
                level=level,
                search=search,
                limit=limit_val,
                include_tcr=include_tcr,
            )
        return await api_wrapper(request, handle)

    async def api_logs_export(request: Request) -> Response:
        auth_err = _check_api_auth(request)
        if auth_err:
            return auth_err
        source = request.query_params.get("source", "all")
        status = request.query_params.get("status", "all")
        level = request.query_params.get("level", "all")
        search = request.query_params.get("search", "")
        data = await manager.get_all_call_logs(
            source=source,
            status=status,
            level=level,
            search=search,
            limit=400,
            include_tcr=True,
        )
        lines = "\n".join(json.dumps(item, ensure_ascii=False) for item in data.get("logs", []))
        return Response(
            (lines + "\n") if lines else "",
            media_type="application/x-ndjson; charset=utf-8",
            headers={
                "Cache-Control": "no-store",
                "Content-Disposition": 'attachment; filename="vcp-gemini-bridge-logs.jsonl"',
            },
        )

    async def api_tcr_detail(request: Request) -> Response:
        return await api_wrapper(request, lambda req: manager.get_tcr_detail(req.path_params["record_id"]))

    async def api_logs_clear(request: Request) -> Response:
        async def handle(req: Request) -> dict[str, Any]:
            body = await _read_json(req)
            scope = str(body.get("scope", "all_local"))
            manager.clear_logs(scope=scope)
            return await manager.get_all_call_logs(
                source=str(body.get("source", "all")),
                status=str(body.get("status", "all")),
                search=str(body.get("search", "")),
            )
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
        Route("/api/service/ensure-online", api_service_ensure_online, methods=["POST"]),
        Route("/api/funnel/on", api_funnel_on, methods=["POST"]),
        Route("/api/funnel/off", api_funnel_off, methods=["POST"]),
        Route("/api/url/copy", api_url_copy, methods=["POST"]),
        Route("/api/key/rotate", api_key_rotate, methods=["POST"]),
        Route("/api/config", api_config_save, methods=["POST"]),
        Route("/api/config/open-dir", api_config_open_dir, methods=["POST"]),
        Route("/api/console/exit", api_console_exit, methods=["POST"]),
        Route("/api/agents", api_agents, methods=["GET"]),
        Route("/api/agents/preview", api_agent_preview, methods=["POST"]),
        Route("/api/tools", api_tools, methods=["GET"]),
        Route("/api/tools/test", api_tool_test, methods=["POST"]),
        Route("/api/tools/{tool_name:str}", api_tool_detail, methods=["GET"]),
        Route("/api/devices", api_devices, methods=["GET"]),
        Route("/api/devices/update", api_device_update, methods=["POST"]),
        Route("/api/devices/cleanup", api_device_cleanup, methods=["POST"]),
        Route("/api/devices/lock", api_device_lock, methods=["POST"]),
        Route("/api/godot/status", api_godot_status, methods=["GET"]),
        Route("/api/godot/projects", api_godot_projects, methods=["POST"]),
        Route("/api/logs", api_logs, methods=["GET"]),
        Route("/api/call-logs", api_call_logs, methods=["GET"]),
        Route("/api/logs/export", api_logs_export, methods=["GET"]),
        Route("/api/tcr/{record_id:str}", api_tcr_detail, methods=["GET"]),
        Route("/api/logs/clear", api_logs_clear, methods=["POST"]),
    ]
    @asynccontextmanager
    async def desktop_lifespan(_app: Starlette):
        watchdog_task: asyncio.Task[Any] | None = None
        if enable_watchdog:
            watchdog_task = asyncio.create_task(manager.watchdog_loop())
        try:
            yield
        finally:
            if watchdog_task is not None:
                watchdog_task.cancel()
                try:
                    await watchdog_task
                except asyncio.CancelledError:
                    pass
            await manager.aclose()

    return Starlette(routes=routes, lifespan=desktop_lifespan), token
