"""面向网页端 Gemini 与 Tailscale Funnel 的 VCP Streamable HTTP MCP 服务端。"""

from __future__ import annotations

import argparse
import asyncio
from contextlib import asynccontextmanager
from contextvars import ContextVar
from datetime import datetime
from functools import wraps
import hmac
import json
import logging
import os
from pathlib import Path
import re
import secrets
import subprocess
import sys
import threading
import time
from typing import Annotated, Any

from mcp.server.fastmcp import FastMCP
from mcp.server.transport_security import TransportSecuritySettings
from mcp.types import ToolAnnotations
from pydantic import Field
from starlette.responses import JSONResponse, PlainTextResponse
import uvicorn

from bridge_logging import (
    CALL_LOG_FILE_NAME,
    CALL_LOG_KEEP_LINES,
    CALL_LOG_MAX_BYTES,
    append_bridge_event,
    append_jsonl_record,
    estimate_json_bytes,
    finish_trace,
    get_log_profile,
    redact_value,
    start_trace,
)
from godot_bridge import GodotBridge
from vcp_client import VcpBridgeClient, VcpClientError, format_result_text
from vcp_config import (
    ConfigError,
    default_state_dir,
    load_or_create_endpoint_key,
    load_vcp_settings,
)


SHUTDOWN_ROUTE = "/local/shutdown"
STATUS_ROUTE = "/local/status"
_MCP_LOCK_KEY: ContextVar[str] = ContextVar("mcp_session_lock_key", default="default")
HOST_FORMAT = re.compile(r"(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+ts\.net", re.ASCII)
MOUNT_PATH_FORMAT = re.compile(r"(?:/[a-z0-9_-]{1,32})*")
BODY_LIMIT = 2 * 1024 * 1024
MAX_SAFE_DICT_CHARS = 48_000
TCR_ID_RE = re.compile(r"\btcr-[A-Za-z0-9_-]+\b")
_LOG_WRITE_LOCK = threading.Lock()
Limit = Annotated[int, Field(ge=1, le=100)]


class ToolError(ValueError):
    """可安全透传给 MCP 客户端的工具执行异常。"""


def proof(key: bytes, payload: bytes) -> str:
    """计算本地管理控制通道的 HMAC-SHA256 签名。"""
    return hmac.digest(key, payload, "sha256").hex()


def normalize_mount_path(raw: str | None) -> str:
    """规范化挂载路径：'' 表示根挂载，'/vcp' 表示子路径挂载。"""
    cleaned = "/" + str(raw or "").strip().strip("/")
    if cleaned == "/":
        return ""
    lowered = cleaned.lower()
    if not MOUNT_PATH_FORMAT.fullmatch(lowered):
        raise ConfigError("--mount-path 仅支持字母、数字、下划线或连字符组成的前缀（例如 /vcp 或 /）。")
    return lowered


def build_public_url(host: str | None, port: int, mount_path: str, key: bytes) -> str:
    """生成用于 Gemini 自定义应用的完整 Streamable HTTP MCP URL。"""
    origin = f"https://{host}" if host else f"http://127.0.0.1:{port}"
    return f"{origin}{mount_path}/mcp/{key.decode('ascii')}"


def redact_log_value(value: Any, *, max_str: int = 1200, depth: int = 0) -> Any:
    """递归脱敏入参/返回值中的密钥字段，折叠大体积 base64 图像并限制单值体积。"""
    return redact_value(value, max_str=max_str, max_depth=5, max_keys=60, max_items=40, _depth=depth)


def _extract_record_id(data: Any) -> str:
    """从返回结构中提取首个 tool_call_record_id / tcr-... 编号。"""
    if isinstance(data, dict):
        direct = data.get("tool_call_record_id")
        if isinstance(direct, str) and direct.strip():
            return direct.strip()
        for v in data.values():
            found = _extract_record_id(v)
            if found:
                return found
    elif isinstance(data, list):
        for item in data[:10]:
            found = _extract_record_id(item)
            if found:
                return found
    elif isinstance(data, str):
        m = TCR_ID_RE.search(data)
        if m:
            return m.group(0)
    return ""


def _summarize_mcp_call(func_name: str, kwargs: dict[str, Any], result: Any, error_msg: str) -> tuple[str, str]:
    """提炼工具显示名与单行摘要文本。"""
    display_name = func_name
    target_hint = ""
    if func_name == "vcp_call_tool" and kwargs.get("tool_name"):
        target_hint = str(kwargs["tool_name"])
        display_name = f"vcp_call_tool → {target_hint}"
    elif func_name == "vcp_projectforge" and kwargs.get("command"):
        target_hint = str(kwargs["command"])
        display_name = f"vcp_projectforge.{target_hint}"
    elif func_name in {"vcp_computer_exec", "vcp_computer_file", "vcp_computer_desktop"} and kwargs.get("action"):
        target_hint = str(kwargs["action"])
        display_name = f"{func_name}.{target_hint}"
        if kwargs.get("target_device"):
            target_hint += f"@{kwargs['target_device']}"
    elif func_name == "vcp_computer_search":
        mode_s = str(kwargs.get("mode") or "code")
        q_s = str(kwargs.get("query") or "")[:28]
        display_name = f"vcp_computer_search.{mode_s}"
        target_hint = f"{q_s}" + (f"@{kwargs['target_device']}" if kwargs.get("target_device") else "")
    elif func_name in {"vcp_godot_project", "vcp_godot_scene", "vcp_godot_runtime"} and kwargs.get("action"):
        target_hint = str(kwargs["action"])
        display_name = f"{func_name}.{target_hint}"
    elif func_name == "vcp_godot_exec" and kwargs.get("command"):
        target_hint = str(kwargs["command"])
        display_name = f"vcp_godot_exec.{target_hint}"
    elif func_name == "vcp_godot_status":
        target_hint = str(kwargs.get("target_device") or "默认目标机")
    elif func_name == "vcp_recall_memory":
        ag = kwargs.get("agent_name") or (result.get("agentName") if isinstance(result, dict) else "") or "默认角色"
        q = str(kwargs.get("query") or "")[:36]
        target_hint = f"{ag} · {q}" if q else f"{ag}（近期流水）"
    elif func_name == "vcp_save_memory":
        ag = kwargs.get("agent_name") or (result.get("agentName") if isinstance(result, dict) else "") or "默认角色"
        t = str(kwargs.get("title") or "").strip()[:28]
        target_hint = f"{ag} · {t}" if t else f"{ag}（双轨同步）"
    elif kwargs.get("agent_name"):
        target_hint = f"Agent={kwargs['agent_name']}"
    elif kwargs.get("tool_name"):
        target_hint = str(kwargs["tool_name"])

    if error_msg:
        return display_name, error_msg[:300]
    if target_hint:
        return display_name, f"{target_hint} 执行完成"
    if isinstance(result, dict):
        if "total" in result:
            return display_name, f"返回 {result.get('total')} 条"
        if "agentCount" in result:
            return display_name, f"探活成功（{result.get('agentCount')} 角色）"
    return display_name, "执行完成"


def append_mcp_call_log(state_dir: Path, entry: dict[str, Any]) -> None:
    """线程安全地追加脱敏后的 MCP 工具调用审计记录（超过阈值自动滚动）。"""
    append_jsonl_record(
        state_dir,
        CALL_LOG_FILE_NAME,
        entry,
        max_bytes=CALL_LOG_MAX_BYTES,
        keep_lines=CALL_LOG_KEEP_LINES,
    )


class SecretEndpoint:
    """外层 ASGI 安全网关：路径密钥鉴权、Host/Origin 校验与本地控制接口。"""

    def __init__(
        self,
        app: Any,
        key: bytes,
        host: str | None,
        port: int,
        *,
        mount_path: str = "",
        client: VcpBridgeClient | None = None,
        shutdown_cb: Any = None,
    ) -> None:
        self.app = app
        self.key = key
        self.mount_path = normalize_mount_path(mount_path)
        self.base_mcp_path = b"/mcp/" + key
        self.allowed_mcp_paths = {self.base_mcp_path}
        if self.mount_path:
            # Tailscale `--set-path` 默认剥离前缀，同时兼容保留前缀直连的场景
            self.allowed_mcp_paths.add(self.mount_path.encode("ascii") + self.base_mcp_path)

        local = f"127.0.0.1:{port}"
        self.local = local.encode("ascii")
        self.client = client
        self.shutdown_cb = shutdown_cb
        self.hosts = {self.local}
        self.origins = {b"https://gemini.google.com", f"http://{local}".encode("ascii")}
        if host:
            self.hosts.update({host.encode("ascii"), f"{host}:443".encode("ascii")})
            self.origins.add(f"https://{host}".encode("ascii"))

    @staticmethod
    async def reply(scope: dict[str, Any], receive: Any, send: Any, status: int, text: str) -> None:
        response = PlainTextResponse(text, status_code=status, headers={"Cache-Control": "no-store"})
        await response(scope, receive, send)

    def _verify_local_control(self, scope: dict[str, Any], path: bytes, expected_method: str) -> bool:
        headers = scope["headers"]
        hosts = [value for name, value in headers if name == b"host"]
        signatures = [value for name, value in headers if name == b"x-bridge-proof"]
        message = scope["method"].encode("ascii") + b" " + path
        return (
            scope["method"] == expected_method
            and hosts == [self.local]
            and not scope["query_string"]
            and not any(name == b"origin" for name, _ in headers)
            and len(signatures) == 1
            and hmac.compare_digest(signatures[0], proof(self.key, message).encode("ascii"))
        )

    async def handle_local_shutdown(self, scope: dict[str, Any], receive: Any, send: Any, path: bytes) -> None:
        if self.shutdown_cb is None or not self._verify_local_control(scope, path, "POST"):
            await self.reply(scope, receive, send, 404, "Not found.")
            return
        self.shutdown_cb()
        response = JSONResponse({"ok": True, "status": "stopping"})
        response.headers["Cache-Control"] = "no-store"
        message = b"POST " + path + b"\n" + response.body
        response.headers["X-Bridge-Proof"] = proof(self.key, message)
        await response(scope, receive, send)

    async def handle_local_status(self, scope: dict[str, Any], receive: Any, send: Any, path: bytes) -> None:
        if self.client is None or not self._verify_local_control(scope, path, "GET"):
            await self.reply(scope, receive, send, 404, "Not found.")
            return
        status_payload = await self.client.probe_health()
        response = JSONResponse({"ok": True, **status_payload})
        response.headers["Cache-Control"] = "no-store"
        message = b"GET " + path + b"\n" + response.body
        response.headers["X-Bridge-Proof"] = proof(self.key, message)
        await response(scope, receive, send)

    def _is_valid_mcp_path(self, path: bytes) -> bool:
        matched = False
        for candidate in self.allowed_mcp_paths:
            if hmac.compare_digest(path, candidate):
                matched = True
        return matched

    async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        path = scope.get("raw_path") or scope.get("path", "").encode("utf-8")
        if path == SHUTDOWN_ROUTE.encode("ascii"):
            await self.handle_local_shutdown(scope, receive, send, path)
            return
        if path == STATUS_ROUTE.encode("ascii"):
            await self.handle_local_status(scope, receive, send, path)
            return

        if not self._is_valid_mcp_path(path) or scope.get("query_string"):
            await self.reply(scope, receive, send, 404, "Not found.")
            return

        hosts = [value.lower() for name, value in scope["headers"] if name == b"host"]
        origins = [value for name, value in scope["headers"] if name == b"origin"]
        if len(hosts) != 1 or hosts[0] not in self.hosts:
            await self.reply(scope, receive, send, 421, "Invalid Host.")
            return
        if origins and (len(origins) != 1 or origins[0] not in self.origins):
            await self.reply(scope, receive, send, 403, "Invalid Origin.")
            return

        clean_scope = {**scope, "path": "/mcp", "raw_path": b"/mcp"}
        if scope["method"] == "POST":
            body = bytearray()
            while True:
                message = await receive()
                if message["type"] == "http.disconnect":
                    return
                body.extend(message.get("body", b""))
                if len(body) > BODY_LIMIT:
                    await self.reply(clean_scope, receive, send, 413, "Request body too large.")
                    return
                if not message.get("more_body", False):
                    break
            original_receive = receive

            async def replay() -> dict[str, Any]:
                nonlocal body
                if body is None:
                    return await original_receive()
                msg = {"type": "http.request", "body": bytes(body), "more_body": False}
                body = None
                return msg

            receive = replay

        async def no_store(message: dict[str, Any]) -> None:
            if message["type"] == "http.response.start":
                message = {**message, "headers": [*message["headers"], (b"cache-control", b"no-store")]}
            await send(message)

        raw_session = ""
        for h_name, h_val in scope.get("headers") or []:
            if h_name == b"mcp-session-id":
                raw_session = h_val.decode("ascii", errors="ignore").strip()
                break
        lock_key_val = f"mcp-{raw_session[:24]}" if raw_session else "default"
        token = _MCP_LOCK_KEY.set(lock_key_val)
        try:
            await self.app(clean_scope, receive, no_store)
        finally:
            _MCP_LOCK_KEY.reset(token)


def build_app(
    client: VcpBridgeClient,
    key: bytes,
    host: str | None,
    port: int,
    *,
    mount_path: str = "/vcp",
    state_dir: Path | None = None,
    shutdown_cb: Any = None,
) -> SecretEndpoint:
    """构建带 26 个 VCP MCP 工具（含 4 个计算机控制工具与 5 个 Godot 远程双模工具）与快捷 Prompts 的 Streamable HTTP 应用。"""
    godot = GodotBridge(client)
    mcp = FastMCP(
        "VCP Gemini Bridge",
        instructions=(
            "你已连接到用户的本机 VCPToolBox 完整记忆与多电脑分布式工具生态（移动端/网页端通用纯 MCP 模式）。\n"
            "【VCPChat 同级记忆闭环铁律】\n"
            "1. 开局唤醒与角色记忆：首轮对话可直接调用 `vcp_recall_memory(query=用户首问, include_persona=True)` 一次取回默认 VCP 角色定位、长期记忆与 OneRing 跨端流水；若需完整原版人设可调 `vcp_activate_agent`（`agent_name` 留空即自动选用默认活跃角色）。\n"
            "2. 多轮动态主动召回：后续每当用户切换话题、提及历史项目/偏好/人名/旧配置或出现未明上下文时，"
            "务必先主动调用 `vcp_recall_memory(query=本轮关键词, conversation_context=前几轮要点)` 召唤 VCP 原生 RAG（含元思考拓扑/TimeLine/TDB）、RiverMemo 与 OneRing 流水；需要深查时间因果演进时传 `deep=True`（触发 LightMemo 调查）。严禁凭空猜测或脑补历史！\n"
            "3. 一键写回闭环：当对话达成重要结论、确立长期偏好/规则、排障收口或跨端信息值得保留时，"
            "务必在回复前/末尾主动调用 `vcp_save_memory(content=..., tags=[...], user_summary=..., assistant_summary=...)` 一次并发写入 DailyNote 长期日记与 OneRing 跨端流水。\n"
            "4. 多电脑控制与设备锁：先调 `vcp_list_devices` 查看在线的 VCPChat 电脑；用 `vcp_lock_device(device=别名, action='lock')` 把当前对话锁定到指定电脑。控制电脑优先使用 4 个一等工具：`vcp_computer_exec`（执行 PowerShell/管理终端池与后台任务）、`vcp_computer_file`（文件读写/diff/目录/下载）、`vcp_computer_search`（Everything 毫秒搜文件与 ripgrep 代码搜索）、`vcp_computer_desktop`（ScreenPilot 截图/UI 树/点击/输入/滚动/打开浏览器）。传 `target_device='server'` 可直操作主服务器后端；未传时严格遵循当前对话设备锁，离线时绝不偷偷切去其他电脑！\n"
            "5. Godot 远程控制（默认优先目标电脑如 home-pc）：先调 `vcp_godot_status` 查看 Godot 版本/工程/实时编辑器插件状态；项目管理、读写脚本、`--check-only` 检查、UID 与安装插件用 `vcp_godot_project`；场景树检查与节点增删改用 `vcp_godot_scene`（实时插件在线走 Undo/Redo，离线自动无头执行 `godot_operations.gd`）；启动编辑器/运行/停止/看日志/截图用 `vcp_godot_runtime`；扩展命令用 `vcp_godot_exec`。\n"
            "6. V工程协同用 `vcp_projectforge`；其他 VCP 插件先用 `vcp_list_tools` / `vcp_get_tool_detail` 查参数，再用 `vcp_call_tool` 执行。"
        ),
        stateless_http=True,
        json_response=True,
        streamable_http_path="/mcp",
        transport_security=TransportSecuritySettings(
            enable_dns_rebinding_protection=True,
            allowed_hosts=[f"127.0.0.1:{port}", *([host, f"{host}:443"] if host else [])],
            allowed_origins=[
                "https://gemini.google.com",
                f"http://127.0.0.1:{port}",
                *([f"https://{host}"] if host else []),
            ],
        ),
    )

    log_state_dir = state_dir or default_state_dir()

    def vcp_tool(*, read_only: bool, open_world: bool = False):
        def register(function):
            @wraps(function)
            async def run(*args, **kwargs):
                started = time.perf_counter()
                now_dt = datetime.now().astimezone()
                log_lvl = getattr(client.settings, "log_level", "verbose")
                profile = get_log_profile(log_lvl)
                raw_args_obj = kwargs if kwargs else {"args": list(args)}
                safe_args = redact_value(
                    raw_args_obj,
                    max_str=profile["arg_str"],
                    max_depth=profile["depth"],
                    max_keys=profile["max_keys"],
                    max_items=profile["max_items"],
                )
                arg_bytes = estimate_json_bytes(raw_args_obj)
                tok_id, tok_ctx, trace_ctx = start_trace()
                result: Any = None
                error_msg = ""
                error_type = ""
                status = "success"
                try:
                    result = await function(*args, **kwargs)
                    return result
                except (ToolError, VcpClientError, ConfigError) as exc:
                    status = "failure"
                    error_type = type(exc).__name__
                    error_msg = str(exc)
                    raise ToolError(error_msg) from None
                except Exception as exc:
                    status = "failure"
                    error_type = type(exc).__name__
                    error_msg = f"VCP 工具执行异常（{error_type}）。"
                    raise ToolError(error_msg) from None
                finally:
                    duration_ms = int((time.perf_counter() - started) * 1000)
                    display_name, summary = _summarize_mcp_call(function.__name__, kwargs, result, error_msg)
                    record_id = _extract_record_id(result) if status == "success" else ""
                    res_bytes = estimate_json_bytes(result) if status == "success" else 0
                    attempts = list(trace_ctx.get("attempts") or [])
                    retry_count = int(trace_ctx.get("retryCount") or 0)
                    target_dev = str(trace_ctx.get("targetDevice") or kwargs.get("target_device") or "")
                    dev_src = str(trace_ctx.get("deviceSource") or "")
                    transport_used = str(trace_ctx.get("transport") or "")
                    if isinstance(result, dict) and not transport_used and result.get("transport"):
                        transport_used = str(result.get("transport"))
                    if isinstance(result, dict) and not target_dev and result.get("targetDevice"):
                        target_dev = str(result.get("targetDevice"))

                    entry = {
                        "id": f"mcp-{int(now_dt.timestamp() * 1000)}-{secrets.token_hex(4)}",
                        "traceId": trace_ctx["traceId"],
                        "ts": now_dt.isoformat(timespec="milliseconds"),
                        "time": now_dt.strftime("%H:%M:%S"),
                        "source": "mcp",
                        "sourceLabel": "Gemini MCP",
                        "level": "success" if status == "success" else "error",
                        "status": status,
                        "toolName": display_name,
                        "rawTool": function.__name__,
                        "caller": str(kwargs.get("agent_name") or "GeminiWeb"),
                        "durationMs": duration_ms,
                        "targetDevice": target_dev or None,
                        "deviceSource": dev_src or None,
                        "transport": transport_used or None,
                        "retryCount": retry_count,
                        "argSizeBytes": arg_bytes,
                        "resultSizeBytes": res_bytes,
                        "phaseTimings": dict(trace_ctx.get("timings") or {}) or None,
                        "attempts": attempts if (attempts and log_lvl in {"verbose", "debug"}) else None,
                        "recordId": record_id,
                        "summary": summary,
                        "arguments": safe_args,
                        "result": (
                            redact_value(
                                result,
                                max_str=profile["res_str"],
                                max_depth=profile["depth"],
                                max_keys=profile["max_keys"],
                                max_items=profile["max_items"],
                            )
                            if status == "success"
                            else None
                        ),
                        "error": error_msg or None,
                        "errorType": error_type or None,
                    }
                    finish_trace(tok_id, tok_ctx)
                    await asyncio.to_thread(append_mcp_call_log, log_state_dir, entry)
                    if status == "failure" or retry_count > 0 or duration_ms >= 3000:
                        await asyncio.to_thread(
                            append_bridge_event,
                            log_state_dir,
                            level="error" if status == "failure" else "warn",
                            module="mcp",
                            message=(
                                f"{display_name} {'失败' if status == 'failure' else '慢请求/发生重试'}："
                                f"{duration_ms}ms · 重试 {retry_count} 次"
                                + (f" · 目标 {target_dev}" if target_dev else "")
                                + (f" · {error_msg[:180]}" if error_msg else "")
                            ),
                            trace_id=entry["traceId"],
                            detail={
                                "tool": display_name,
                                "durationMs": duration_ms,
                                "retryCount": retry_count,
                                "targetDevice": target_dev,
                                "errorType": error_type,
                            },
                            configured_level=log_lvl,
                        )
                    tcr_suffix = f" ({record_id})" if record_id else ""
                    dev_suffix = f" @{target_dev}" if target_dev else ""
                    retry_suffix = f" [重试{retry_count}]" if retry_count > 0 else ""
                    print(
                        f"[CALL] [{entry['traceId']}] {display_name}{dev_suffix} · {status} · {duration_ms}ms{retry_suffix}{tcr_suffix}",
                        flush=True,
                    )

            mcp.add_tool(
                run,
                annotations=ToolAnnotations(
                    readOnlyHint=read_only,
                    destructiveHint=not read_only,
                    openWorldHint=open_world,
                ),
            )
            return run

        return register

    @vcp_tool(read_only=True)
    async def vcp_get_status() -> dict[str, Any]:
        """探测本机 VCP 服务（主服、HumanTool、AntigravityBridge、ProjectForge）连通状态、插件规模及当前锁定电脑。"""
        health = await client.probe_health()
        lock = client.get_session_lock(_MCP_LOCK_KEY.get())
        health["deviceLock"] = lock
        health["defaultTargetDevice"] = client.settings.default_target_device
        try:
            dev_info = await client.list_devices(online_only=True)
            health["onlineDevices"] = [
                {
                    "serverName": d.get("serverName"),
                    "friendlyNames": d.get("friendlyNames"),
                    "toolCount": d.get("toolCount", 0),
                }
                for d in (dev_info.get("devices") or [])[:12]
                if isinstance(d, dict) and d.get("online") is True
            ]
        except VcpClientError:
            health["onlineDevices"] = []
        return health

    @vcp_tool(read_only=True)
    async def vcp_list_agents() -> dict[str, Any]:
        """列出所有可用的 VCP Agent 角色、头衔、署名、绑定日记本及记忆/OneRing 开关。"""
        return client.list_agents()

    @vcp_tool(read_only=True)
    async def vcp_activate_agent(
        agent_name: str = "",
        include_onering: bool = True,
        onering_limit: int = 8,
        query: str = "",
        compact: bool = True,
    ) -> dict[str, Any]:
        """[角色与开局] 加载指定（或留空使用默认）VCP Agent 的人设铁律、OneRing 跨端近期流水与可选记忆召回；默认开启 compact 瘦身以加快移动端响应。"""
        data = await client.activate_agent(
            agent_name=agent_name,
            include_onering=include_onering,
            onering_limit=onering_limit,
            query=query,
        )
        if not compact:
            return data
        ring = data.get("oneRing")
        compact_ring = None
        if isinstance(ring, dict):
            msgs = ring.get("messages") if isinstance(ring.get("messages"), list) else []
            compact_ring = {
                "memoSummary": str((ring.get("memo") or {}).get("summary") or "")[:600],
                "recent": [
                    f"[{str(m.get('timestamp') or '')[-8:]} {m.get('senderName') or m.get('role')}@{m.get('frontendSource') or 'VCP'}] {str(m.get('content') or '')[:200]}"
                    for m in msgs[-6:]
                    if isinstance(m, dict)
                ],
            }
        return {
            "agent": data.get("agent"),
            "persona": data.get("persona"),
            "oneRing": compact_ring,
            "oneRingError": data.get("oneRingError"),
            "memoryRecall": data.get("memoryRecall"),
            "memoryError": data.get("memoryError"),
            "nextStepHint": "对话出现新线索或需要跨端历史时调用 vcp_recall_memory；重要收口时调用 vcp_save_memory 同步日记与 OneRing。",
        }

    @vcp_tool(read_only=True)
    async def vcp_recall_memory(
        query: str = "",
        agent_name: str = "",
        conversation_context: str = "",
        deep: bool = False,
        include_onering: bool = True,
        onering_limit: int = 6,
        include_persona: bool = False,
        diaries: list[str] = Field(default_factory=list),
        k: int = 0,
        mode: str = "auto",
        max_chars: int = 9000,
        raw_detail: bool = False,
    ) -> dict[str, Any]:
        """[首要记忆工具] 主动召唤 VCP 原生 RAG（元思考/TimeLine/TDB）、RiverMemo 长期记忆与 OneRing 跨端流水；支持传 conversation_context 提升连贯性、deep=True 启用 LightMemo 因果调查、include_persona=True 首轮一并带人设。agent_name 留空自动用默认角色。"""
        full = await client.recall_memory(
            query=query,
            agent_name=agent_name,
            diaries=diaries or None,
            k=k if k > 0 else None,
            include_onering=include_onering,
            onering_limit=onering_limit,
            include_persona=include_persona,
            conversation_context=conversation_context,
            deep=deep,
            mode=mode or "auto",
            max_chars=max_chars,
        )
        if raw_detail:
            return full
        current_lock = client.get_session_lock(_MCP_LOCK_KEY.get())
        return {
            "agentName": full.get("agentName"),
            "query": full.get("query"),
            "summaryText": full.get("summaryText"),
            "metaFormula": full.get("metaFormula"),
            "hitCount": full.get("hitCount"),
            "oneringCount": full.get("oneringCount"),
            "activeDeviceLock": current_lock.get("device") if current_lock else (client.settings.default_target_device or ""),
            "errors": full.get("errors"),
            "nextStepHint": "后续切换新话题或需追问历史时继续调用 vcp_recall_memory；达成关键结论请调用 vcp_save_memory 沉淀。",
        }

    @vcp_tool(read_only=False)
    async def vcp_save_memory(
        agent_name: str = "",
        title: str = "",
        content: str = "",
        tags: list[str] = Field(default_factory=list),
        folder: str = "",
        user_summary: str = "",
        assistant_summary: str = "",
        frontend_source: str = "GeminiMobile",
    ) -> dict[str, Any]:
        """[一站式记忆写回] 单次调用并发保存 DailyNote 长期日记（传 content/tags）与 OneRing 跨端流水（传 user_summary/assistant_summary）。agent_name 留空自动选用默认角色，适合手机端减少授权轮次。"""
        return await client.save_memory(
            agent_name=agent_name,
            folder=folder,
            title=title,
            content=content,
            tags=tags or None,
            user_summary=user_summary,
            assistant_summary=assistant_summary,
            frontend_source=frontend_source or "GeminiMobile",
        )

    @vcp_tool(read_only=True)
    async def vcp_memory_search(
        query: str,
        agent_name: str = "",
        diaries: list[str] = Field(default_factory=list),
        k: int = 0,
        associate_mode: str = "auto",
        core_tags: list[str] = Field(default_factory=list),
        meta_thinking_mode: str = "auto",
        meta_thinking_pool: str = "",
        mode: str = "auto",
        max_chars: int = 9000,
    ) -> dict[str, Any]:
        """检索 VCP 长期日记记忆（RiverMemo / 原生 RAG 管线）。mode 可选 auto、native 或 api；associate_mode / meta_thinking_mode 可选 auto、on 或 off。"""
        assoc_flag = None if associate_mode == "auto" else (associate_mode == "on")
        if meta_thinking_mode == "auto":
            meta_opt: bool | dict[str, Any] | None = None
        elif meta_thinking_mode == "off":
            meta_opt = False
        else:
            pool_name = meta_thinking_pool.strip()
            meta_opt = {"pool": pool_name} if pool_name else True

        return await client.memory_search(
            query=query,
            agent_name=agent_name or None,
            diaries=diaries or None,
            k=k if k > 0 else None,
            associate=assoc_flag,
            core_tags=core_tags or None,
            meta_thinking=meta_opt,
            mode=mode or "auto",
            max_chars=max_chars,
        )

    @vcp_tool(read_only=False)
    async def vcp_diary_write(
        agent_name: str,
        mode: str = "create",
        folder: str = "",
        title: str = "",
        content: str = "",
        tags: list[str] = Field(default_factory=list),
        target: str = "",
        replace: str = "",
        date: str = "",
    ) -> dict[str, Any]:
        """创建或更新 VCP 长期日记（DailyNote）。create 需提供 content 与 tags；update 需提供至少 15 字符的唯一 target 与 replace。"""
        result = await client.diary_write(
            agent_name=agent_name,
            mode=mode,
            folder=folder,
            title=title,
            content=content,
            tags=tags,
            target=target,
            replace=replace,
            date=date,
        )
        return result if isinstance(result, dict) else {"result": format_result_text(result)}

    @vcp_tool(read_only=True)
    async def vcp_diary_search(
        query: str = "",
        mode: str = "bm25",
        folder: str = "",
        root_path: str = "dailynote",
        bm25_limit: int = 10,
        bm25_search_mode: str = "body",
        is_regex: bool = False,
        context_lines: int = 2,
        max_results: int = 30,
        start_date: str = "",
        end_date: str = "",
    ) -> dict[str, Any]:
        """使用 DailyNoteSearcher 快速检索日记/冷知识库（mode=bm25 或 text），或使用 mode=list 列出日记文件。"""
        result = await client.diary_search(
            mode=mode,
            query=query,
            folder=folder,
            root_path=root_path,
            bm25_limit=bm25_limit,
            bm25_search_mode=bm25_search_mode,
            is_regex=is_regex,
            context_lines=context_lines,
            max_results=max_results,
            start_date=start_date,
            end_date=end_date,
        )
        return result if isinstance(result, dict) else {"result": format_result_text(result)}

    @vcp_tool(read_only=True)
    async def vcp_onering_read(agent_name: str = "", limit: Limit = 10) -> dict[str, Any]:
        """读取指定 Agent 的 OneRingMemo 短期摘要及最近跨端消息流水（来自 VCPChat / 企微 / Antigravity / GeminiWeb）。"""
        result = await client.onering_read(agent_name=agent_name, limit=limit)
        return result if isinstance(result, dict) else {"result": format_result_text(result)}

    @vcp_tool(read_only=False)
    async def vcp_onering_sync(
        agent_name: str = "",
        user_text: str = "",
        assistant_text: str = "",
        sender_name: str = "",
        frontend_source: str = "GeminiWeb",
    ) -> dict[str, Any]:
        """将网页端 Gemini 中的精炼对话结论同步回 OneRing，供 VCPChat 与 Antigravity 实时共享。"""
        result = await client.onering_sync(
            agent_name=agent_name,
            user_text=user_text,
            assistant_text=assistant_text,
            sender_name=sender_name,
            frontend_source=frontend_source,
        )
        return result if isinstance(result, dict) else {"result": format_result_text(result)}

    @vcp_tool(read_only=False)
    async def vcp_projectforge(
        command: str,
        agent_name: str = "",
        params: dict[str, Any] = Field(default_factory=dict),
    ) -> dict[str, Any]:
        """调用 VCPChat 同库 ProjectForge（V工程），支持工程列表、代码大纲、符号定位、快照编辑、回滚等命令。"""
        result = await client.projectforge(command=command, agent_name=agent_name, params=params)
        return result if isinstance(result, dict) else {"result": format_result_text(result)}

    @vcp_tool(read_only=True)
    async def vcp_list_tools(
        keyword: str = "",
        plugin_type: str = "all",
        origin: str = "all",
        include_non_callable: bool = False,
    ) -> dict[str, Any]:
        """列出本地与 VCPChat 分布式已启用插件目录，支持按关键词、plugin_type 或 origin（all/toolbox/distributed）筛选。"""
        return client.list_tools(
            keyword=keyword,
            plugin_type=plugin_type,
            origin=origin,
            include_non_callable=include_non_callable,
        )

    @vcp_tool(read_only=True)
    async def vcp_get_tool_detail(tool_name: str) -> dict[str, Any]:
        """获取指定 VCP 插件的详细命令列表、参数字段说明及调用示例。"""
        return client.get_tool_detail(tool_name)

    @vcp_tool(read_only=True)
    async def vcp_list_devices(online_only: bool = False) -> dict[str, Any]:
        """列出全部已登记与实时在线的 VCPChat 分布式电脑设备（含别名、Tailscale IP、备注与各自开放的工具清单）。"""
        return await client.list_devices(online_only=online_only)

    @vcp_tool(read_only=False)
    async def vcp_lock_device(
        device: str = "",
        action: str = "lock",
        lock_key: str = "",
        force: bool = False,
    ) -> dict[str, Any]:
        """锁定/解锁/查看当前对话绑定的 VCPChat 目标电脑。action 支持 lock/unlock/status；锁定后本对话的分布式工具严格定向该电脑，记忆与日记仍走主服务器。"""
        effective_key = lock_key.strip() or _MCP_LOCK_KEY.get()
        return await client.lock_device_for_session(
            device=device,
            action=action,
            lock_key=effective_key,
            force=force,
        )

    @vcp_tool(read_only=False, open_world=True)
    async def vcp_computer_exec(
        action: str = "run",
        script: str = "",
        working_directory: str = "",
        terminal_id: str = "",
        terminal_label: str = "",
        terminal_target: str = "",
        new_session: bool = False,
        return_mode: str = "",
        require_admin: bool = False,
        is_long_running: bool = False,
        task_id: str = "",
        max_lines: int = 200,
        tail_chars: int = 4000,
        target_device: str = "",
        lock_key: str = "",
    ) -> dict[str, Any]:
        """[计算机控制·终端] 在目标 VCPChat 电脑（PowerShellExecutor，默认遵循设备锁）或主服务器（target_device='server'）执行 PowerShell 命令、查询终端屏幕或管理后台任务。action 支持 run/query/interrupt/list_terminals/bg_query/bg_list/bg_cancel/end_interactive。"""
        effective_key = lock_key.strip() or _MCP_LOCK_KEY.get()
        return await client.computer_exec(
            action=action,
            script=script,
            working_directory=working_directory,
            terminal_id=terminal_id,
            terminal_label=terminal_label,
            terminal_target=terminal_target,
            new_session=new_session,
            return_mode=return_mode,
            require_admin=require_admin,
            is_long_running=is_long_running,
            task_id=task_id,
            max_lines=max_lines,
            tail_chars=tail_chars,
            target_device=target_device,
            lock_key=effective_key,
        )

    @vcp_tool(read_only=False, open_world=True)
    async def vcp_computer_file(
        action: str,
        path: str = "",
        content: str = "",
        dest: str = "",
        lines: str = "",
        target: str = "",
        replace: str = "",
        show_hidden: bool = False,
        url: str = "",
        file_name: str = "",
        target_device: str = "",
        lock_key: str = "",
    ) -> dict[str, Any]:
        """[计算机控制·文件] 在目标 VCPChat 电脑（FileOperator，默认遵循设备锁）或主服务器（target_device='server'）执行文件读写、局部 diff、目录管理、复制移动删除与网络下载。action 支持 allowed_dirs/list/info/read/write/append/edit/diff/mkdir/copy/move/rename/delete/web_read/download。"""
        effective_key = lock_key.strip() or _MCP_LOCK_KEY.get()
        return await client.computer_file(
            action=action,
            path=path,
            content=content,
            dest=dest,
            lines=lines,
            target=target,
            replace=replace,
            show_hidden=show_hidden,
            url=url,
            file_name=file_name,
            target_device=target_device,
            lock_key=effective_key,
        )

    @vcp_tool(read_only=True)
    async def vcp_computer_search(
        query: str,
        mode: str = "code",
        search_path: str = "",
        include: str = "",
        is_regex: bool = False,
        case_sensitive: bool = False,
        whole_word: bool = False,
        context_lines: int = 2,
        max_results: int = 50,
        target_device: str = "",
        lock_key: str = "",
    ) -> dict[str, Any]:
        """[计算机控制·搜索] 在目标 VCPChat 电脑或主服务器（target_device='server'）搜索代码内容（mode='code'，ripgrep）或按文件名毫秒级搜索（mode='file'，Everything）。"""
        effective_key = lock_key.strip() or _MCP_LOCK_KEY.get()
        return await client.computer_search(
            query=query,
            mode=mode,
            search_path=search_path,
            include=include,
            is_regex=is_regex,
            case_sensitive=case_sensitive,
            whole_word=whole_word,
            context_lines=context_lines,
            max_results=max_results,
            target_device=target_device,
            lock_key=effective_key,
        )

    @vcp_tool(read_only=False, open_world=True)
    async def vcp_computer_desktop(
        action: str = "capture",
        x: float = 0.0,
        y: float = 0.0,
        button: str = "left",
        clicks: int = 1,
        text: str = "",
        enter: bool = False,
        direction: str = "down",
        amount: int = 3,
        window_title: str = "",
        process_name: str = "",
        hwnd: int = 0,
        element_id: str = "",
        name: str = "",
        automation_id: str = "",
        control_type: str = "",
        ui_action: str = "",
        description: str = "",
        verify_text: str = "",
        match_mode: str = "fuzzy",
        index: int = 1,
        background: bool = False,
        relative_to_window: bool = False,
        report_changes: bool = False,
        max_depth: int = 5,
        max_items: int = 80,
        ocr: bool = False,
        save: bool = False,
        filename: str = "",
        image_format: str = "jpeg",
        quality: int = 75,
        timeout_ms: int = 5000,
        url: str = "",
        target_device: str = "",
        lock_key: str = "",
    ) -> dict[str, Any]:
        """[计算机控制·桌面 GUI] 控制目标 VCPChat 电脑桌面（ScreenPilot）或打开 VCPChat 共享浏览器（LoomController）。action 支持 capture/windows/inspect/click_at/click_text/type/scroll/ui_action/interact/wait_for_text/wait_for_element/open_browser。截图建议配合 ocr=True 或 save=True。"""
        effective_key = lock_key.strip() or _MCP_LOCK_KEY.get()
        return await client.computer_desktop(
            action=action,
            x=x,
            y=y,
            button=button,
            clicks=clicks,
            text=text,
            enter=enter,
            direction=direction,
            amount=amount,
            window_title=window_title,
            process_name=process_name,
            hwnd=hwnd,
            element_id=element_id,
            name=name,
            automation_id=automation_id,
            control_type=control_type,
            ui_action=ui_action,
            description=description,
            verify_text=verify_text,
            match_mode=match_mode,
            index=index,
            background=background,
            relative_to_window=relative_to_window,
            report_changes=report_changes,
            max_depth=max_depth,
            max_items=max_items,
            ocr=ocr,
            save=save,
            filename=filename,
            image_format=image_format,
            quality=quality,
            timeout_ms=timeout_ms,
            url=url,
            target_device=target_device,
            lock_key=effective_key,
        )

    @vcp_tool(read_only=False, open_world=True)
    async def vcp_call_tool(
        tool_name: str,
        arguments: dict[str, Any] = Field(default_factory=dict),
        target_device: str = "",
        lock_key: str = "",
    ) -> dict[str, Any]:
        """通过 HumanTool 执行任意已启用的 VCP 插件；分布式电脑工具默认遵循当前对话设备锁（可用 target_device 单次覆盖，离线时严格报错防误操作）。"""
        effective_key = lock_key.strip() or _MCP_LOCK_KEY.get()
        result = await client.call_human_tool(
            tool_name,
            arguments,
            timeout_seconds=115.0,
            target_device=target_device,
            lock_key=effective_key,
        )
        if isinstance(result, dict):
            serialized = format_result_text(result)
            if len(serialized) < MAX_SAFE_DICT_CHARS:
                return result
            return {"summary": serialized}
        return {"result": format_result_text(result)}

    @vcp_tool(read_only=True)
    async def vcp_tool_call_records(
        record_id: str = "",
        tool_name: str = "",
        caller: str = "",
        status: str = "all",
        search: str = "",
        limit: Limit = 20,
        detail: bool = False,
    ) -> dict[str, Any]:
        """查询 VCP 工具调用审计记录，支持按 tcr-... 记录号查看详情或按工具名、调用者、状态筛选列表。"""
        result = await client.query_tool_call_records(
            record_id=record_id,
            tool_name=tool_name,
            caller=caller,
            status=status,
            search=search,
            limit=limit,
            detail=detail,
        )
        return result if isinstance(result, dict) else {"result": format_result_text(result)}

    @vcp_tool(read_only=True)
    async def vcp_godot_status(
        target_device: str = "",
        project_path: str = "",
        transport: str = "",
    ) -> dict[str, Any]:
        """探测目标电脑（默认跟随设备锁或 godotTargetDevice，如 home-pc）上的 Godot 引擎版本、运行进程、实时插件（vcp_godot_mcp）与默认工程状态。"""
        return await godot.get_status(
            target_device=target_device,
            project_path=project_path,
            lock_key=_MCP_LOCK_KEY.get(),
            transport=transport,
        )

    @vcp_tool(read_only=False)
    async def vcp_godot_project(
        action: str,
        project_path: str = "",
        root_dir: str = "",
        rel_path: str = "",
        content: str = "",
        backup: bool = True,
        extensions: list[str] = Field(default_factory=list),
        enable_addon: bool = False,
        target_device: str = "",
        transport: str = "",
    ) -> dict[str, Any]:
        """管理目标电脑 Godot 工程：action 支持 list_projects / info / list_files / read_file / write_file / check_script / get_uid / update_uids / install_addon（含目录穿越防护）。"""
        return await godot.project_action(
            action,
            project_path=project_path,
            root_dir=root_dir,
            rel_path=rel_path,
            content=content,
            backup=backup,
            extensions=extensions or None,
            enable_addon=enable_addon,
            target_device=target_device,
            lock_key=_MCP_LOCK_KEY.get(),
            transport=transport,
        )

    @vcp_tool(read_only=False)
    async def vcp_godot_scene(
        action: str,
        project_path: str = "",
        scene_path: str = "",
        parent_path: str = ".",
        node_path: str = "",
        node_type: str = "",
        node_name: str = "",
        root_type: str = "Node3D",
        script_path: str = "",
        instance_path: str = "",
        texture_path: str = "",
        output_path: str = "",
        save_as: str = "",
        properties: dict[str, Any] = Field(default_factory=dict),
        max_depth: int = 8,
        include_properties: bool = False,
        prefer_live: bool = True,
        target_device: str = "",
        transport: str = "",
    ) -> dict[str, Any]:
        """读写目标电脑 Godot 场景与节点树：action 支持 tree / create_scene / add_node / update_node / remove_node / attach_script / instantiate_scene / load_sprite / export_mesh_library / save_scene。实时插件在线优先走 Undo/Redo，离线自动无头执行。"""
        return await godot.scene_action(
            action,
            project_path=project_path,
            scene_path=scene_path,
            parent_path=parent_path,
            node_path=node_path,
            node_type=node_type,
            node_name=node_name,
            root_type=root_type,
            script_path=script_path,
            instance_path=instance_path,
            texture_path=texture_path,
            output_path=output_path,
            save_as=save_as,
            properties=properties or None,
            max_depth=max_depth,
            include_properties=include_properties,
            prefer_live=prefer_live,
            target_device=target_device,
            lock_key=_MCP_LOCK_KEY.get(),
            transport=transport,
        )

    @vcp_tool(read_only=False, open_world=True)
    async def vcp_godot_runtime(
        action: str,
        project_path: str = "",
        scene_path: str = "",
        headless: bool = False,
        viewport: str = "3d",
        expression: str = "",
        wait_seconds: float = 0.0,
        tail_lines: int = 80,
        target_device: str = "",
        transport: str = "",
    ) -> dict[str, Any]:
        """控制目标电脑 Godot 编辑器与运行态：action 支持 launch_editor / run_project / stop / logs / capture_screenshot / eval_script。stop 仅停止托管运行 PID，不误杀手动打开的编辑器。"""
        return await godot.runtime_action(
            action,
            project_path=project_path,
            scene_path=scene_path,
            headless=headless,
            viewport=viewport,
            expression=expression,
            wait_seconds=wait_seconds,
            tail_lines=tail_lines,
            target_device=target_device,
            lock_key=_MCP_LOCK_KEY.get(),
            transport=transport,
        )

    @vcp_tool(read_only=False, open_world=True)
    async def vcp_godot_exec(
        command: str,
        params: dict[str, Any] = Field(default_factory=dict),
        project_path: str = "",
        prefer_live: bool = True,
        target_device: str = "",
        transport: str = "",
    ) -> dict[str, Any]:
        """高级通用 Godot 命令入口：将自定义 command 与 params 路由至实时编辑器插件或无头 godot_operations.gd。"""
        return await godot.exec_raw(
            command,
            params or None,
            project_path=project_path,
            prefer_live=prefer_live,
            target_device=target_device,
            lock_key=_MCP_LOCK_KEY.get(),
            transport=transport,
        )

    @mcp.prompt()
    def vcp_memory_session(agent_name: str = "", topic: str = "") -> str:
        """一键开启与 VCPChat 同步的记忆会话（自动唤醒默认角色、召唤记忆并启用收口写回）。"""
        target = agent_name.strip() or "当前默认活跃角色"
        topic_hint = f"当前主题：{topic.strip()}" if topic.strip() else "请先了解近期跨端上下文"
        return (
            f"请立即调用 `vcp_recall_memory`（agent_name='{agent_name.strip()}', include_persona=True, "
            f"query='{topic.strip() or '近期工作与重要上下文'}'）加载【{target}】的 VCP 人设、长期日记与 OneRing 跨端流水。"
            f"{topic_hint}。在后续对话中遇到历史背景请主动再调 `vcp_recall_memory`，形成重要结论请用 `vcp_save_memory` 写回 VCP。"
        )

    @mcp.prompt()
    def vcp_deep_recall(query: str, agent_name: str = "") -> str:
        """深度调查指定问题在 VCP 日记库中的完整时间线与因果记忆。"""
        return (
            f"请立即调用 `vcp_recall_memory`（query='{query.strip()}', agent_name='{agent_name.strip()}', "
            "deep=True）启用 LightMemo 因果调查与 RiverMemo 关联记忆，严格依据召回实文回答。"
        )

    streamable_app = mcp.streamable_http_app()
    orig_lifespan = streamable_app.router.lifespan_context

    @asynccontextmanager
    async def managed_lifespan(app_instance: Any):
        try:
            async with orig_lifespan(app_instance):
                await client.warmup()
                yield
        finally:
            await client.aclose()

    streamable_app.router.lifespan_context = managed_lifespan

    return SecretEndpoint(
        streamable_app,
        key,
        host,
        port,
        mount_path=mount_path,
        client=client,
        shutdown_cb=shutdown_cb,
    )


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="VCP-Gemini-Bridge Streamable HTTP MCP 服务端")
    parser.add_argument("--port", type=int, default=8770, help="本机回环监听端口（默认 8770）")
    parser.add_argument("--public-host", type=str.lower, help="Tailscale HTTPS 主机名（不含协议和端口）")
    parser.add_argument("--mount-path", type=str, default="/vcp", help="Tailscale 挂载子路径前缀（默认 /vcp，设为 / 则独占根路径）")
    parser.add_argument("--state-dir", type=Path, help="私有状态目录（默认 %%LOCALAPPDATA%%\\VCPGeminiBridge）")
    parser.add_argument("--secrets-file", type=Path, help="覆盖 vcp-studio-secrets.json 路径")
    parser.add_argument("--studio-root", type=Path, help="覆盖 vcp-agent-studio 目录路径")
    parser.add_argument("--copy-url", action="store_true", help="复制完整连接地址到剪贴板并退出")
    args = parser.parse_args(argv)
    if not 1 <= args.port <= 65535:
        parser.error("--port 必须在 1 到 65535 之间")
    if args.public_host and (len(args.public_host) > 253 or not HOST_FORMAT.fullmatch(args.public_host)):
        parser.error("--public-host 必须是以 .ts.net 结尾的 Tailscale 主机名")
    return args


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if callable(reconfigure):
            try:
                reconfigure(encoding="utf-8", errors="replace")
            except (OSError, ValueError):
                pass
    args = parse_args(argv)
    logging.disable(logging.CRITICAL)
    try:
        mount_path = normalize_mount_path(args.mount_path)
        state = args.state_dir or default_state_dir()
        key = load_or_create_endpoint_key(state, create=True)
        if args.copy_url:
            url = build_public_url(args.public_host, args.port, mount_path, key)
            clip = Path(os.environ["SystemRoot"]) / "System32" / "clip.exe"
            subprocess.run([str(clip)], input=url.encode("ascii"), check=True)
            print("连接地址已复制到 Windows 剪贴板。")
            return 0

        settings = load_vcp_settings(
            state_dir=state,
            secrets_file=args.secrets_file,
            studio_root=args.studio_root,
        )
        client = VcpBridgeClient(settings)
        server_ref: dict[str, uvicorn.Server] = {}

        def request_shutdown() -> None:
            instance = server_ref.get("server")
            if instance is not None:
                instance.should_exit = True

        app = build_app(
            client,
            key,
            args.public_host,
            args.port,
            mount_path=mount_path,
            state_dir=state,
            shutdown_cb=request_shutdown,
        )
        print(f"VCP MCP 正在监听本机回环端口 {args.port}（挂载路径：{mount_path or '/'}）。", flush=True)
        config = uvicorn.Config(
            app,
            host="127.0.0.1",
            port=args.port,
            access_log=False,
            log_config=None,
            proxy_headers=False,
            ws="none",
            limit_concurrency=32,
            timeout_keep_alive=65,
            backlog=64,
        )
        server = uvicorn.Server(config)
        server_ref["server"] = server
        server.run()
    except ConfigError as error:
        print(f"启动配置错误：{error}", flush=True)
        return 1
    except (OSError, KeyError, subprocess.SubprocessError) as error:
        print(f"启动失败：{error}", flush=True)
        return 1
    except SystemExit:
        print("VCP MCP 启动失败，请检查端口是否被占用。", flush=True)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
