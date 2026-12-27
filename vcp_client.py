"""VCPToolBox 异步桥接客户端：封装 HumanTool、RiverMemo、OneRing、DailyNote 与插件调用。"""

from __future__ import annotations

import asyncio
from datetime import datetime
import json
import os
import random
import re
import time
from typing import Any

import httpx

from bridge_logging import (
    BridgeMetrics,
    append_bridge_event,
    record_trace_attempt,
    record_trace_timing,
)
from vcp_config import (
    ConfigError,
    VcpSettings,
    is_endpoint_allowed,
    list_available_diaries,
    load_agents,
    read_agent_persona,
    sanitize_agent_name,
    scan_vcp_plugins,
)


MAX_RESULT_CHARS = 48_000
SAFE_FILENAME_RE = re.compile(r'[\\/:*?"<>|\r\n]')


class VcpClientError(RuntimeError):
    """VCP 工具或服务调用失败（已脱敏，不含敏感凭据）。"""


def unwrap_tool_payload(raw: Any) -> Any:
    """解包 VCP 插件返回中常见的 `result` 或 MCP `content[0].text` JSON 字符串。"""
    if isinstance(raw, dict):
        if isinstance(raw.get("result"), str):
            text = raw["result"].strip()
            if text.startswith("{") or text.startswith("["):
                try:
                    return json.loads(text)
                except ValueError:
                    return raw["result"]
            return raw["result"]
        content = raw.get("content")
        if isinstance(content, list) and content:
            first = content[0]
            if isinstance(first, dict) and first.get("type") == "text" and isinstance(first.get("text"), str):
                text = first["text"].strip()
                if text.startswith("{") or text.startswith("["):
                    try:
                        return json.loads(text)
                    except ValueError:
                        return raw
    return raw


def format_result_text(data: Any, *, max_chars: int = MAX_RESULT_CHARS) -> str:
    """格式化工具返回值为文本，超长时保留头尾并提示省略长度与 TCR 复查途径。"""
    text = data if isinstance(data, str) else json.dumps(data, ensure_ascii=False, indent=2)
    if len(text) <= max_chars:
        return text
    min_guard = 1200
    if max_chars <= min_guard:
        return text[:max_chars]
    head_len = int(max_chars * 0.70)
    tail_len = max(250, int(max_chars * 0.22))
    omitted = max(0, len(text) - head_len - tail_len)
    middle = (
        f"\n\n... [中间已省略 {omitted} 字符，原始共 {len(text)} 字符；"
        "若含 tcr- 记录号，可用 vcp_tool_call_records 查看完整详情] ...\n\n"
    )
    if head_len + tail_len + len(middle) > max_chars:
        head_len = max(400, max_chars - tail_len - len(middle))
    return f"{text[:head_len]}{middle}{text[-tail_len:]}"


def _sanitize_file_segment(name: str) -> str:
    return SAFE_FILENAME_RE.sub("_", str(name or "").strip())


def _resolve_agent_record(agents_state: dict[str, Any], agent_name: str | None) -> dict[str, Any] | None:
    by_name: dict[str, dict[str, Any]] = agents_state.get("agentsByName") or {}
    target = str(agent_name or agents_state.get("activeAgent") or "").strip()
    if not target:
        return None
    if target in by_name:
        return by_name[target]
    lowered = target.lower()
    for name, entry in by_name.items():
        if name.lower() == lowered:
            return entry
    return None


def _resolve_effective_agent(agents_state: dict[str, Any], agent_name: str | None) -> dict[str, Any] | None:
    """按显式名称 -> activeAgent -> 首个已配置角色 -> 首个发现角色的顺序解析默认 Agent。"""
    rec = _resolve_agent_record(agents_state, agent_name)
    if rec is not None:
        return rec
    if str(agent_name or "").strip():
        return None
    agents_list = agents_state.get("agents") or []
    for item in agents_list:
        if isinstance(item, dict) and item.get("configured"):
            return item
    return agents_list[0] if agents_list and isinstance(agents_list[0], dict) else None


def _extract_memory_snippets(mem_data: Any, *, max_items: int = 8) -> list[str]:
    """从 Native RAG（expandedText/metaFormula）或 RiverMemo 返回载荷中抽取紧凑可读的记忆片段列表。"""
    if not isinstance(mem_data, dict):
        return []
    snippets: list[str] = []
    expanded = str(mem_data.get("expandedText") or "").strip()
    if expanded:
        snippets.append(f"[原生RAG记忆区] {expanded[:2000]}")
    if isinstance(mem_data.get("context"), str) and mem_data["context"].strip():
        snippets.append(mem_data["context"].strip()[:1600])
    key_labels = {
        "results": "RAG检索",
        "direct": "直达记忆",
        "associate": "关联扩散",
        "metaThinking": "元思考推演",
        "chunks": "记忆块",
    }
    for key, label in key_labels.items():
        items = mem_data.get(key)
        if not isinstance(items, list):
            continue
        for item in items:
            if not isinstance(item, dict):
                continue
            text = str(item.get("text") or item.get("content") or item.get("snippet") or "").strip()
            if not text:
                continue
            src_parts = [str(p) for p in (item.get("diary"), item.get("folder"), item.get("file"), item.get("fileName")) if p]
            src_label = "/".join(src_parts) if src_parts else label
            score = item.get("score")
            score_txt = f" ({float(score):.3f})" if isinstance(score, (int, float)) else ""
            snippets.append(f"[{label} · {src_label}{score_txt}] {text[:420]}")
            if len(snippets) >= max_items:
                return snippets
    return snippets


def _format_recall_summary(
    *,
    agent_name: str,
    query: str,
    memory_data: Any,
    diary_fallback: Any,
    light_memo_data: Any = None,
    one_ring_data: Any = None,
    persona_text: str = "",
    max_chars: int = 3600,
) -> str:
    """将 VCP 原生 RAG（含元思考势陷）、长期记忆、BM25 兜底、OneRing 与可选人设聚合成高密度同步块。"""
    sections: list[str] = []
    header = f"[VCP 主动记忆召回 · {agent_name or '公共记忆'}]"
    if query:
        header += f"（检索词：{query}）"
    sections.append(header)

    if persona_text:
        clean_persona = persona_text.strip()
        if len(clean_persona) > 800:
            clean_persona = clean_persona[:800] + "…"
        sections.append("### 当前 VCP 角色同步定位\n" + clean_persona)

    if isinstance(memory_data, dict):
        meta_formula = str(memory_data.get("metaFormula") or "").strip()
        if meta_formula:
            sections.append(f"### 元思考思维拓扑\n{meta_formula[:600]}")

    mem_snippets = _extract_memory_snippets(memory_data, max_items=6)
    if mem_snippets:
        sections.append("### 长期日记与原生记忆区（VCP RAG / RiverMemo）\n" + "\n".join(f"- {s}" for s in mem_snippets))

    if isinstance(diary_fallback, dict):
        fb_items = diary_fallback.get("results") or diary_fallback.get("matches") or []
        if isinstance(fb_items, list) and fb_items:
            fb_lines = []
            for item in fb_items[:5]:
                if isinstance(item, dict):
                    fname = item.get("file") or item.get("fileName") or item.get("path") or "日记"
                    txt = str(item.get("snippet") or item.get("text") or item.get("content") or "").strip()[:320]
                    if txt:
                        fb_lines.append(f"- [{fname}] {txt}")
            if fb_lines:
                sections.append("### 日记关键词检索补充\n" + "\n".join(fb_lines))
        elif isinstance(diary_fallback.get("result"), str) and diary_fallback["result"].strip():
            sections.append("### 日记关键词检索补充\n" + diary_fallback["result"].strip()[:900])

    if isinstance(light_memo_data, dict):
        lm_content = str(light_memo_data.get("markdown") or light_memo_data.get("report") or light_memo_data.get("result") or "").strip()
        if not lm_content and isinstance(light_memo_data.get("content"), list) and light_memo_data["content"]:
            first = light_memo_data["content"][0]
            if isinstance(first, dict):
                lm_content = str(first.get("text") or "").strip()
        if lm_content:
            sections.append("### LightMemo 深度因果调查\n" + lm_content[:1400])

    if isinstance(one_ring_data, dict):
        memo_summary = str((one_ring_data.get("memo") or {}).get("summary") or "").strip()
        msgs = one_ring_data.get("messages")
        ring_lines: list[str] = []
        if memo_summary:
            ring_lines.append(f"- 短期摘要：{memo_summary[:500]}")
        if isinstance(msgs, list):
            for m in msgs[-6:]:
                if not isinstance(m, dict):
                    continue
                content = str(m.get("content") or "").strip().replace("\n", " ")[:180]
                if not content:
                    continue
                sender = m.get("senderName") or m.get("role") or "user"
                src = m.get("frontendSource") or "VCP"
                ts = str(m.get("timestamp") or "")[-8:]
                ring_lines.append(f"- [{ts} {sender}@{src}] {content}")
        if ring_lines:
            sections.append("### OneRing 跨端近期流水\n" + "\n".join(ring_lines))

    if len(sections) == 1:
        sections.append("（暂无命中历史记忆或跨端流水；如需补充可指定其他日记本或关键词。）")

    joined = "\n\n".join(sections)
    if len(joined) > max_chars:
        joined = joined[: max_chars - 24] + "\n\n...（召回摘要已按上限裁剪）"
    return joined


SERVER_LOCAL_ONLY_TOOLS = frozenset({
    "dailynote",
    "dailynotemanager",
    "dailynotesearcher",
    "antigravitybridge",
    "lightmemo",
    "memorythinkingtray",
    "toolcallrecordquery",
    "shadowdistributedrouter",
    "deepwikivcp",
    "scicalculator",
    "anysearch",
    "urlfetch",
    "serverfileoperator",
    "serverpowershellexecutor",
    "serversearchcontroller",
    "servercodesearcher",
    "serverpluginsourceviewer",
})


def is_device_routable_tool(tool_name: str) -> bool:
    """判断工具是否应遵循对话级/默认分布式设备锁。"""
    base = str(tool_name or "").strip().split("#", 1)[0].strip().lower()
    if not base:
        return False
    if base.startswith("server"):
        return False
    return base not in SERVER_LOCAL_ONLY_TOOLS


def _normalize_lock_key(lock_key: str) -> str:
    cleaned = re.sub(r"\s+", "-", str(lock_key or "").strip())
    return (cleaned or "default")[:96]


class VcpBridgeClient:
    """面向网页端 Gemini MCP 服务的 VCP 异步客户端。"""

    def __init__(
        self,
        settings: VcpSettings,
        transport: httpx.AsyncBaseTransport | None = None,
        state_dir: Path | None = None,
    ) -> None:
        self.settings = settings
        self._transport = transport
        self._http_client: httpx.AsyncClient | None = None
        self._http_loop: asyncio.AbstractEventLoop | None = None
        self._state_dir = state_dir or settings.state_dir
        self._device_locks: dict[str, dict[str, Any]] = {}
        self._locks_sig: tuple[int, int] | None = None
        self._health_cache: tuple[float, dict[str, Any]] | None = None
        self._devices_cache: dict[bool, tuple[float, dict[str, Any]]] = {}
        self.metrics = BridgeMetrics()
        self._load_device_locks(force=True)

    def _locks_path(self) -> Path | None:
        return (self._state_dir / "device-locks.json") if self._state_dir else None

    def _load_device_locks(self, *, force: bool = False) -> None:
        path = self._locks_path()
        if not path:
            self._device_locks = {}
            self._locks_sig = None
            return
        try:
            st = path.stat()
        except OSError:
            self._device_locks = {}
            self._locks_sig = None
            return
        sig = (st.st_mtime_ns, st.st_size)
        if not force and self._locks_sig == sig:
            return
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            raw = data.get("locks") if isinstance(data, dict) else None
            if isinstance(raw, dict):
                self._device_locks = {
                    _normalize_lock_key(k): v
                    for k, v in raw.items()
                    if isinstance(v, dict) and str(v.get("device") or "").strip()
                }
            self._locks_sig = sig
        except (OSError, ValueError):
            self._device_locks = {}
            self._locks_sig = None

    def _save_device_locks(self) -> None:
        path = self._locks_path()
        if not path:
            return
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.with_suffix(".tmp")
            payload = {"locks": self._device_locks, "updatedAt": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}
            tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            os.replace(tmp, path)
            st = path.stat()
            self._locks_sig = (st.st_mtime_ns, st.st_size)
        except OSError:
            pass

    def get_metrics(self) -> dict[str, Any]:
        """返回客户端连接与请求延迟实时指标快照。"""
        return self.metrics.snapshot()

    def invalidate_caches(self) -> None:
        """手动清空客户端短周期健康/设备缓存。"""
        self._health_cache = None
        self._devices_cache.clear()

    def get_session_lock(self, lock_key: str = "default") -> dict[str, Any] | None:
        """读取指定会话锁；优先精确匹配，其次回退 'default' 全局锁。"""
        self._load_device_locks()
        key = _normalize_lock_key(lock_key)
        entry = self._device_locks.get(key)
        if entry:
            return {"lockKey": key, **entry}
        if key != "default" and "default" in self._device_locks:
            return {"lockKey": "default", **self._device_locks["default"]}
        return None

    def list_session_locks(self) -> list[dict[str, Any]]:
        """列出当前全部持久化的会话设备锁。"""
        self._load_device_locks()
        items = [{"lockKey": k, **v} for k, v in self._device_locks.items()]
        items.sort(key=lambda x: str(x.get("lockedAt") or ""), reverse=True)
        return items

    def set_session_device_lock(
        self,
        device: str,
        *,
        lock_key: str = "default",
        server_name: str = "",
        strict: bool | None = None,
    ) -> dict[str, Any]:
        """锁定指定会话（或默认会话）到某台 VCPChat 电脑。"""
        clean_dev = str(device or "").strip()
        if not clean_dev:
            raise VcpClientError("请提供要锁定的设备名称或别名。")
        key = _normalize_lock_key(lock_key)
        record = {
            "device": clean_dev,
            "serverName": str(server_name or clean_dev).strip(),
            "strict": self.settings.strict_device_lock if strict is None else bool(strict),
            "lockedAt": time.strftime("%Y-%m-%dT%H:%M:%S+08:00", time.localtime()),
        }
        self._device_locks[key] = record
        self._save_device_locks()
        return {"lockKey": key, **record}

    def clear_session_device_lock(self, lock_key: str = "default") -> dict[str, Any]:
        """解除指定会话的设备锁；传入 'all' 可清空全部会话锁。"""
        self._load_device_locks()
        raw = str(lock_key or "default").strip().lower()
        if raw == "all":
            count = len(self._device_locks)
            self._device_locks = {}
            self._save_device_locks()
            return {"cleared": True, "removedCount": count, "lockKey": "all"}
        key = _normalize_lock_key(lock_key)
        existed = self._device_locks.pop(key, None) is not None
        if existed:
            self._save_device_locks()
        return {"cleared": existed, "removedCount": 1 if existed else 0, "lockKey": key}

    def resolve_target_device(
        self,
        tool_name: str,
        *,
        explicit_device: str = "",
        lock_key: str = "default",
        arguments: dict[str, Any] | None = None,
    ) -> tuple[str, str]:
        """解析工具调用的目标设备：(device_alias, source)。纯服务端公共/记忆工具始终返回 ('', 'server-local')。"""
        raw_name = str(tool_name or "").strip()
        if "#" in raw_name:
            return "", "tool-suffix"
        if isinstance(arguments, dict) and str(arguments.get("_target_device") or "").strip():
            return str(arguments["_target_device"]).strip(), "arg"
        if not is_device_routable_tool(raw_name):
            return "", "server-local"
        if str(explicit_device or "").strip():
            return str(explicit_device).strip(), "explicit"
        lock = self.get_session_lock(lock_key)
        if lock and str(lock.get("device") or "").strip():
            return str(lock["device"]).strip(), f"lock:{lock['lockKey']}"
        if str(self.settings.default_target_device or "").strip():
            return str(self.settings.default_target_device).strip(), "default-config"
        return "", "auto"

    def _get_http_client(self) -> httpx.AsyncClient:
        """获取与当前事件循环绑定的复用 HTTP 连接池。"""
        loop = asyncio.get_running_loop()
        if self._http_client is None or self._http_client.is_closed or self._http_loop is not loop:
            self._http_client = httpx.AsyncClient(
                limits=httpx.Limits(max_connections=48, max_keepalive_connections=24, keepalive_expiry=90.0),
                follow_redirects=False,
                http2=False,
                transport=self._transport,
            )
            self._http_loop = loop
        return self._http_client

    async def _reset_http_client(self) -> None:
        """发生底层连接故障时安全重建连接池，避免反复复用已失效的 keep-alive 套接字。"""
        if self._transport is not None:
            return
        client = self._http_client
        self._http_client = None
        self._http_loop = None
        if client is not None and not client.is_closed:
            try:
                await client.aclose()
            except Exception:
                pass

    async def warmup(self) -> None:
        """预热 Agent 注册表、插件清单与底层 HTTP 连接池，消除冷启动第一跳延迟。"""
        self._get_http_client()
        await asyncio.gather(
            asyncio.to_thread(load_agents, self.settings),
            asyncio.to_thread(scan_vcp_plugins, self.settings),
        )
        # 后台轻量探测一次（失败不阻塞启动），提前建立本机回环 keep-alive 连接
        try:
            await self.probe_health(force=True)
        except Exception:
            pass

    async def aclose(self) -> None:
        """优雅释放持久 HTTP 连接池资源。"""
        client = self._http_client
        self._http_client = None
        self._http_loop = None
        if client is not None and not client.is_closed:
            await client.aclose()

    async def _post_json(
        self,
        url: str,
        *,
        headers: dict[str, str],
        payload: dict[str, Any],
        timeout_seconds: float,
        service_label: str,
        service_key: str = "http",
        target_device: str = "",
        device_source: str = "",
        retry_on_read_error: bool = False,
    ) -> httpx.Response:
        """发送 JSON POST 请求；区分连接/读取/写入/超时，支持连接重建与指数退避重试，并写入 trace/metrics。"""
        max_retries = int(getattr(self.settings, "http_retry_count", 2) or 0)
        attempts = (1 + max_retries) if retry_on_read_error else 1
        connect_timeout = float(getattr(self.settings, "http_connect_timeout", 5.0) or 5.0)
        effective_connect = min(connect_timeout, max(1.0, float(timeout_seconds)))
        req_timeout = httpx.Timeout(
            timeout=timeout_seconds,
            connect=effective_connect,
            read=timeout_seconds,
            write=min(20.0, max(5.0, timeout_seconds)),
            pool=5.0,
        )
        overall_start = time.perf_counter()
        retries_used = 0
        last_err_text = ""

        for attempt in range(1, attempts + 1):
            client = self._get_http_client()
            t0 = time.perf_counter()
            try:
                response = await client.post(
                    url,
                    headers=headers,
                    json=payload,
                    timeout=req_timeout,
                )
                dur_ms = int((time.perf_counter() - t0) * 1000)
                is_transient_5xx = retry_on_read_error and response.status_code in (502, 503, 504) and attempt < attempts
                record_trace_attempt(
                    service=service_key,
                    target_url=url,
                    attempt=attempt,
                    duration_ms=dur_ms,
                    status_code=response.status_code,
                    ok=not response.is_error,
                    retry_reason=f"HTTP {response.status_code} 瞬态错误" if is_transient_5xx else "",
                    target_device=target_device,
                    device_source=device_source,
                    transport=service_key,
                )
                if is_transient_5xx:
                    retries_used += 1
                    delay = min(1.5, 0.25 * (2 ** (attempt - 1)) + random.uniform(0.0, 0.12))
                    await asyncio.to_thread(
                        append_bridge_event,
                        self._state_dir,
                        level="warn",
                        module="http",
                        message=f"{service_label}返回 HTTP {response.status_code}，正在第 {attempt}/{attempts - 1} 次退避重试（{delay:.2f}s）",
                        detail={"url": url, "service": service_key, "httpStatus": response.status_code, "targetDevice": target_device},
                        configured_level=self.settings.log_level,
                    )
                    await asyncio.sleep(delay)
                    continue
                total_ms = int((time.perf_counter() - overall_start) * 1000)
                record_trace_timing(f"{service_key}Ms", total_ms)
                self.metrics.record(
                    service_key,
                    total_ms,
                    ok=not response.is_error,
                    retries=retries_used,
                    error=f"HTTP {response.status_code}" if response.is_error else "",
                )
                return response
            except httpx.TimeoutException as exc:
                dur_ms = int((time.perf_counter() - t0) * 1000)
                err_name = type(exc).__name__
                last_err_text = f"{service_label}调用超时（{err_name}，超过 {timeout_seconds:.0f} 秒）。"
                record_trace_attempt(
                    service=service_key,
                    target_url=url,
                    attempt=attempt,
                    duration_ms=dur_ms,
                    ok=False,
                    error=last_err_text,
                    target_device=target_device,
                    device_source=device_source,
                    transport=service_key,
                )
                total_ms = int((time.perf_counter() - overall_start) * 1000)
                record_trace_timing(f"{service_key}Ms", total_ms)
                self.metrics.record(service_key, total_ms, ok=False, retries=retries_used, error=last_err_text)
                await asyncio.to_thread(
                    append_bridge_event,
                    self._state_dir,
                    level="error",
                    module="http",
                    message=last_err_text,
                    detail={"url": url, "service": service_key, "timeoutSeconds": timeout_seconds, "targetDevice": target_device},
                    configured_level=self.settings.log_level,
                )
                raise VcpClientError(last_err_text) from None
            except (httpx.ConnectError, httpx.PoolTimeout) as exc:
                dur_ms = int((time.perf_counter() - t0) * 1000)
                err_name = type(exc).__name__
                # ConnectError 表示请求尚未发出，对幂等请求与安全重连做一次短退避重试
                can_retry = attempt < attempts
                last_err_text = f"无法连接{service_label}（{err_name}，服务可能未启动或端口不可达）。"
                record_trace_attempt(
                    service=service_key,
                    target_url=url,
                    attempt=attempt,
                    duration_ms=dur_ms,
                    ok=False,
                    error=last_err_text,
                    retry_reason="重建连接池重试" if can_retry else "",
                    target_device=target_device,
                    device_source=device_source,
                    transport=service_key,
                )
                if can_retry:
                    retries_used += 1
                    await self._reset_http_client()
                    delay = min(1.2, 0.2 * (2 ** (attempt - 1)) + random.uniform(0.0, 0.1))
                    await asyncio.sleep(delay)
                    continue
                total_ms = int((time.perf_counter() - overall_start) * 1000)
                record_trace_timing(f"{service_key}Ms", total_ms)
                self.metrics.record(service_key, total_ms, ok=False, retries=retries_used, error=last_err_text)
                await asyncio.to_thread(
                    append_bridge_event,
                    self._state_dir,
                    level="error",
                    module="http",
                    message=last_err_text,
                    detail={"url": url, "service": service_key, "errorType": err_name, "targetDevice": target_device},
                    configured_level=self.settings.log_level,
                )
                raise VcpClientError(last_err_text) from None
            except (httpx.ReadError, httpx.RemoteProtocolError) as exc:
                dur_ms = int((time.perf_counter() - t0) * 1000)
                err_name = type(exc).__name__
                can_retry = attempt < attempts
                last_err_text = f"与{service_label}通信中断（{err_name}，后端可能正在重启或连接被重置）。"
                record_trace_attempt(
                    service=service_key,
                    target_url=url,
                    attempt=attempt,
                    duration_ms=dur_ms,
                    ok=False,
                    error=last_err_text,
                    retry_reason="通信中断退避重试" if can_retry else "",
                    target_device=target_device,
                    device_source=device_source,
                    transport=service_key,
                )
                if can_retry:
                    retries_used += 1
                    await self._reset_http_client()
                    delay = min(1.5, 0.25 * (2 ** (attempt - 1)) + random.uniform(0.0, 0.12))
                    await asyncio.to_thread(
                        append_bridge_event,
                        self._state_dir,
                        level="warn",
                        module="http",
                        message=f"与{service_label}通信中断（{err_name}），正在第 {attempt}/{attempts - 1} 次重连重试",
                        detail={"url": url, "service": service_key, "targetDevice": target_device},
                        configured_level=self.settings.log_level,
                    )
                    await asyncio.sleep(delay)
                    continue
                total_ms = int((time.perf_counter() - overall_start) * 1000)
                record_trace_timing(f"{service_key}Ms", total_ms)
                self.metrics.record(service_key, total_ms, ok=False, retries=retries_used, error=last_err_text)
                raise VcpClientError(last_err_text) from None
            except httpx.HTTPError as exc:
                dur_ms = int((time.perf_counter() - t0) * 1000)
                last_err_text = f"请求{service_label}失败（{type(exc).__name__}）。"
                record_trace_attempt(
                    service=service_key,
                    target_url=url,
                    attempt=attempt,
                    duration_ms=dur_ms,
                    ok=False,
                    error=last_err_text,
                    target_device=target_device,
                    device_source=device_source,
                    transport=service_key,
                )
                total_ms = int((time.perf_counter() - overall_start) * 1000)
                record_trace_timing(f"{service_key}Ms", total_ms)
                self.metrics.record(service_key, total_ms, ok=False, retries=retries_used, error=last_err_text)
                raise VcpClientError(last_err_text) from None
        raise VcpClientError(last_err_text or f"请求{service_label}失败。")

    async def call_human_tool(
        self,
        tool_name: str,
        arguments: dict[str, Any] | None = None,
        *,
        timeout_seconds: float = 115.0,
        retry_on_read_error: bool = False,
        target_device: str = "",
        lock_key: str = "",
    ) -> Any:
        """通过 VCPToolBox HumanTool (`POST /v1/human/tool`) 调用指定插件，并按需注入 `_target_device`。"""
        clean_name = str(tool_name or "").strip()
        if not clean_name:
            raise VcpClientError("缺少工具名称 toolName。")
        if not self.settings.human_tool_token:
            raise VcpClientError("未配置 HumanTool Token（请检查 ~/.vcp/vcp-studio-secrets.json 或本地 config.json）。")
        if not is_endpoint_allowed(self.settings.human_tool_url):
            raise VcpClientError("HumanTool 地址不符合安全回环或 HTTPS 约束。")

        effective_args = dict(arguments) if isinstance(arguments, dict) else {}
        chosen_device = ""
        device_source = "server-local" if not is_device_routable_tool(clean_name) else "auto"
        if lock_key or target_device or self.settings.default_target_device or self._device_locks:
            chosen_device, device_source = self.resolve_target_device(
                clean_name,
                explicit_device=target_device,
                lock_key=lock_key or "default",
                arguments=effective_args,
            )
            if chosen_device and "_target_device" not in effective_args:
                effective_args["_target_device"] = chosen_device
        elif isinstance(effective_args.get("_target_device"), str) and effective_args["_target_device"].strip():
            chosen_device = effective_args["_target_device"].strip()
            device_source = "arg"

        url = f"{self.settings.human_tool_url}/v1/human/tool"
        payload = {"name": clean_name, "arguments": effective_args}
        headers = {
            "Content-Type": "application/json",
            "Authorization": f"Bearer {self.settings.human_tool_token}",
        }
        response = await self._post_json(
            url,
            headers=headers,
            payload=payload,
            timeout_seconds=timeout_seconds,
            service_label="HumanTool 服务",
            service_key="humanTool",
            target_device=chosen_device,
            device_source=device_source,
            retry_on_read_error=retry_on_read_error,
        )

        text = response.text
        try:
            data = response.json() if text else None
        except ValueError:
            data = text

        if response.is_error:
            detail = json.dumps(data, ensure_ascii=False) if isinstance(data, (dict, list)) else str(data or "")
            raise VcpClientError(f"HumanTool {clean_name} 调用失败（HTTP {response.status_code}）：{detail[:1000]}")
        return data

    async def call_memory_search_api(
        self,
        body: dict[str, Any],
        *,
        timeout_seconds: float = 15.0,
    ) -> dict[str, Any]:
        """调用 VCPToolBox 只读 RiverMemo API (`POST /v1/memory/search`)。"""
        if not self.settings.memory_token:
            raise VcpClientError("未配置 Memory Token（请检查 ~/.vcp/vcp-studio-secrets.json 或本地 config.json）。")
        if not is_endpoint_allowed(self.settings.vcp_url):
            raise VcpClientError("VCP 主服务地址不符合安全回环或 HTTPS 约束。")

        url = f"{self.settings.vcp_url}/v1/memory/search"
        headers = {
            "Content-Type": "application/json",
            "Authorization": f"Bearer {self.settings.memory_token}",
        }
        response = await self._post_json(
            url,
            headers=headers,
            payload=body,
            timeout_seconds=timeout_seconds,
            service_label="VCP 主服务",
            service_key="memoryApi",
            device_source="server-local",
            retry_on_read_error=True,
        )

        if response.is_error:
            hints = {
                400: "请求参数格式错误",
                401: "Memory Token 被拒绝（请核对 MEMORY_READ_GRANTS）",
                403: "目标日记本不在 MEMORY_READ_GRANTS 授权范围内",
                404: "/v1/memory/search 未启用（请检查 VCP config.env）",
                503: "记忆检索服务暂不可用",
            }
            hint = hints.get(response.status_code, f"HTTP {response.status_code}")
            raise VcpClientError(f"记忆检索失败（HTTP {response.status_code}）：{hint}")

        try:
            data = response.json()
        except ValueError as exc:
            raise VcpClientError("记忆检索返回了无效的 JSON。") from exc
        if not isinstance(data, dict):
            raise VcpClientError("记忆检索返回格式异常。")
        return data

    async def probe_health(self, *, force: bool = False) -> dict[str, Any]:
        """并发探测 VCP 各核心通道健康状况、真实延迟与资源规模（带 2.5s 短缓存防并发风暴）。"""
        now = time.monotonic()
        if not force and self._health_cache and (now - self._health_cache[0]) < 2.5:
            cached = dict(self._health_cache[1])
            cached["metrics"] = self.metrics.snapshot()
            return cached

        health: dict[str, Any] = {
            "memoryApi": False,
            "humanTool": False,
            "antigravityBridge": False,
            "projectForge": False,
        }
        latencies: dict[str, int | None] = {
            "memoryApiMs": None,
            "humanToolMs": None,
            "antigravityBridgeMs": None,
            "projectForgeMs": None,
        }

        async def _probe_memory() -> tuple[bool, int | None]:
            if not (self.settings.memory_token and is_endpoint_allowed(self.settings.vcp_url)):
                return False, None
            t0 = time.perf_counter()
            try:
                res = await self._get_http_client().post(
                    f"{self.settings.vcp_url}/v1/memory/search",
                    headers={
                        "Content-Type": "application/json",
                        "Authorization": f"Bearer {self.settings.memory_token}",
                    },
                    json={},
                    timeout=httpx.Timeout(3.0),
                )
                ms = int((time.perf_counter() - t0) * 1000)
                return res.status_code in (200, 400), ms
            except httpx.HTTPError:
                return False, int((time.perf_counter() - t0) * 1000)

        async def _probe_bridge() -> tuple[bool, bool, int | None]:
            if not self.settings.human_tool_token:
                return False, False, None
            t0 = time.perf_counter()
            try:
                res = await self.call_human_tool(
                    "AntigravityBridge",
                    {"command": "list"},
                    timeout_seconds=4.0,
                    retry_on_read_error=True,
                )
                ms = int((time.perf_counter() - t0) * 1000)
                return True, bool(isinstance(res, dict) and (res.get("status") == "success" or res.get("result"))), ms
            except VcpClientError as exc:
                ms = int((time.perf_counter() - t0) * 1000)
                return ("HTTP 4" in str(exc) or "HTTP 5" in str(exc)), False, ms

        async def _probe_pf() -> tuple[bool, bool, int | None]:
            if not self.settings.human_tool_token:
                return False, False, None
            t0 = time.perf_counter()
            try:
                agents_state_for_probe = load_agents(self.settings)
                active_rec = _resolve_agent_record(agents_state_for_probe, None)
                probe_maid = str((active_rec or {}).get("maid") or (active_rec or {}).get("name") or "Nova").strip() or "Nova"
                pf = await self.call_human_tool(
                    "ProjectForge",
                    {"command": "ListWorkspaces", "maid": probe_maid},
                    timeout_seconds=5.0,
                    retry_on_read_error=True,
                )
                ms = int((time.perf_counter() - t0) * 1000)
                return True, not (isinstance(pf, dict) and pf.get("status") == "error"), ms
            except VcpClientError as exc:
                ms = int((time.perf_counter() - t0) * 1000)
                return ("HTTP 4" in str(exc) or "HTTP 5" in str(exc)), False, ms

        (mem_ok, mem_ms), (ht_bridge, bridge_ok, bridge_ms), (ht_pf, pf_ok, pf_ms) = await asyncio.gather(
            _probe_memory(),
            _probe_bridge(),
            _probe_pf(),
        )
        health["memoryApi"] = mem_ok
        health["humanTool"] = bool(ht_bridge or ht_pf)
        health["antigravityBridge"] = bridge_ok
        health["projectForge"] = pf_ok if health["humanTool"] else False
        latencies["memoryApiMs"] = mem_ms
        latencies["antigravityBridgeMs"] = bridge_ms
        latencies["projectForgeMs"] = pf_ms
        ht_candidates = [x for x in (bridge_ms, pf_ms) if x is not None]
        latencies["humanToolMs"] = min(ht_candidates) if ht_candidates else None

        agents_state = load_agents(self.settings)
        plugins = scan_vcp_plugins(self.settings)
        callable_plugins = [p for p in plugins if p["callable"]]
        payload = {
            "health": health,
            "latencies": latencies,
            "activeAgent": agents_state.get("activeAgent") or "",
            "agentCount": len(agents_state.get("agents") or []),
            "pluginCount": len(plugins),
            "callablePluginCount": len(callable_plugins),
            "metrics": self.metrics.snapshot(),
            "config": self.settings.public_summary(),
        }
        self._health_cache = (time.monotonic(), payload)
        return dict(payload)

    def list_agents(self) -> dict[str, Any]:
        """列出可用 VCP Agent 及其路由与记忆配置概要。"""
        state = load_agents(self.settings)
        items = []
        for agent in state["agents"]:
            items.append({
                "name": agent["name"],
                "title": agent.get("title", ""),
                "maid": agent.get("maid", agent["name"]),
                "diaries": agent.get("diaries", []),
                "configured": bool(agent.get("configured")),
                "oneRingEnabled": agent.get("oneRingEnabled", True) is not False,
                "passiveRecallEnabled": agent.get("passiveRecallEnabled", True) is not False,
                "autoDiaryEnabled": agent.get("autoDiaryEnabled", True) is not False,
                "nativeRagBridgeEnabled": bool(agent.get("nativeRagBridgeEnabled")),
            })
        return {
            "activeAgent": state["activeAgent"],
            "defaultUserName": state["defaultUserName"],
            "total": len(items),
            "agents": items,
        }

    async def activate_agent(
        self,
        agent_name: str = "",
        *,
        include_onering: bool = True,
        onering_limit: int = 8,
        query: str = "",
    ) -> dict[str, Any]:
        """加载指定（或当前默认活跃）Agent 的清洗人设、OneRing 短期流水以及可选的记忆召回。"""
        state = load_agents(self.settings)
        if str(agent_name or "").strip():
            clean_name = sanitize_agent_name(agent_name)
            agent = _resolve_agent_record(state, clean_name)
        else:
            agent = _resolve_effective_agent(state, None)
            clean_name = agent["name"] if agent else ""
        if not agent:
            available = ", ".join(a["name"] for a in state["agents"][:20])
            raise VcpClientError(f"未找到名为「{clean_name or '默认'}」的 VCP Agent。可用：{available or '无'}")

        persona_text = read_agent_persona(self.settings, agent)
        one_ring_data: Any = None
        one_ring_error: str | None = None
        memory_recall: Any = None
        memory_error: str | None = None

        async def _fetch_onering() -> tuple[Any, str | None]:
            if not (include_onering and agent.get("oneRingEnabled", True) is not False):
                return None, None
            limit = max(1, min(30, int(onering_limit or agent.get("oneRingReadLimit") or 8)))
            try:
                raw = await self.call_human_tool(
                    "AntigravityBridge",
                    {"command": "read", "agentName": agent["name"], "limit": limit},
                    timeout_seconds=6.0,
                    retry_on_read_error=True,
                )
                return unwrap_tool_payload(raw), None
            except VcpClientError as exc:
                return None, str(exc)

        async def _fetch_memory() -> tuple[Any, str | None]:
            if not str(query or "").strip():
                return None, None
            try:
                res = await self.memory_search(query=query.strip(), agent_name=agent["name"])
                return res, None
            except VcpClientError as exc:
                return None, str(exc)

        (one_ring_data, one_ring_error), (memory_recall, memory_error) = await asyncio.gather(
            _fetch_onering(),
            _fetch_memory(),
        )

        return {
            "agent": {
                "name": agent["name"],
                "title": agent.get("title", ""),
                "maid": agent.get("maid", agent["name"]),
                "diaries": agent.get("diaries", []),
                "autoDiaryEnabled": agent.get("autoDiaryEnabled", True) is not False,
                "oneRingEnabled": agent.get("oneRingEnabled", True) is not False,
                "defaultUserName": state["defaultUserName"],
            },
            "persona": persona_text,
            "oneRing": one_ring_data,
            "oneRingError": one_ring_error,
            "memoryRecall": memory_recall,
            "memoryError": memory_error,
        }

    async def memory_search(
        self,
        *,
        query: str,
        agent_name: str | None = None,
        diaries: list[str] | None = None,
        k: int | None = None,
        associate: bool | None = None,
        core_tags: list[str] | None = None,
        meta_thinking: bool | dict[str, Any] | None = None,
        conversation: list[dict[str, str]] | None = None,
        mode: str = "auto",
        max_chars: int = 9000,
    ) -> dict[str, Any]:
        """双轨记忆检索：优先 VCP 原生 RAG 管线，按需或降级走 `/v1/memory/search`。"""
        clean_query = str(query or "").strip()
        if not clean_query:
            raise VcpClientError("参数 query 不能为空。")

        state = load_agents(self.settings)
        agent = _resolve_agent_record(state, agent_name)
        has_explicit_filters = any([
            bool(diaries),
            bool(core_tags),
            associate is not None,
            meta_thinking is not None,
        ])

        use_native = (
            mode == "native"
            or (
                mode == "auto"
                and agent is not None
                and bool(agent.get("nativeRagBridgeEnabled"))
                and not has_explicit_filters
            )
        )
        if use_native and agent is not None:
            try:
                conv_list = list(conversation or [])
                if not conv_list or conv_list[-1].get("role") != "user" or conv_list[-1].get("content") != clean_query:
                    conv_list.append({"role": "user", "content": clean_query})
                raw = await self.call_human_tool(
                    "AntigravityBridge",
                    {
                        "command": "recall",
                        "agentName": agent["name"],
                        "query": clean_query,
                        "conversation": conv_list[-12:],
                        "includeMetaV3": agent.get("nativeRagIncludeMetaV3", True) is not False,
                        "includeTdb": agent.get("nativeRagIncludeTdb", True) is not False,
                        "includeMetaV2": agent.get("nativeRagIncludeMetaV2", True) is not False,
                        "includeTimeline": agent.get("nativeRagIncludeTimeline", True) is not False,
                        "maxChars": max(1000, min(16000, int(max_chars))),
                    },
                    timeout_seconds=12.0,
                    retry_on_read_error=(mode == "native"),
                )
                parsed = unwrap_tool_payload(raw)
                if isinstance(parsed, dict) and parsed.get("source") == "vcp-native-rag":
                    return parsed
            except VcpClientError:
                if mode == "native":
                    raise

        resolved_diaries = [
            str(item).strip() for item in (diaries or (agent.get("diaries") if agent else []) or []) if str(item).strip()
        ]
        if not diaries:
            avail_diaries = list_available_diaries(self.settings)
            if avail_diaries:
                extra_candidates = []
                if agent:
                    maid = str(agent.get("maid") or agent.get("name") or "").strip()
                    ag_name = str(agent.get("name") or "").strip()
                    extra_candidates.extend([maid, f"{maid}的知识", ag_name, f"{ag_name}的知识"])
                if not resolved_diaries:
                    extra_candidates.extend(["公共的知识", "公共的日常"])
                for d in extra_candidates:
                    if d and d in avail_diaries and d not in resolved_diaries:
                        resolved_diaries.append(d)
        if not resolved_diaries:
            raise VcpClientError("未指定日记本 diaries，且未匹配到绑定日记本的 VCP Agent。")

        resolved_k = max(1, min(100, int(k if k is not None else (agent.get("defaultK") if agent else 5) or 5)))
        resolved_assoc = bool(associate if associate is not None else (agent.get("defaultAssociate") if agent else True))
        body: dict[str, Any] = {
            "query": clean_query,
            "diaries": list(dict.fromkeys(resolved_diaries)),
            "k": resolved_k,
            "associate": resolved_assoc,
        }

        effective_tags = core_tags if core_tags else (agent.get("coreTags") if agent else [])
        clean_tags = [str(t).strip() for t in (effective_tags or []) if str(t).strip()][:16]
        if clean_tags:
            body["coreTags"] = clean_tags

        if meta_thinking is not None:
            body["metaThinking"] = meta_thinking
        elif agent is None or agent.get("metaThinkingEnabled", True) is not False:
            mt: dict[str, Any] = {}
            pool = str((agent or {}).get("metaThinkingPool") or "").strip()
            if pool:
                mt["pool"] = pool[:200]
            if (agent or {}).get("metaThinkingGroup"):
                mt["group"] = True
            body["metaThinking"] = mt if mt else True

        if conversation:
            conv_clean = [
                {"role": m["role"], "content": str(m.get("content") or "")}
                for m in conversation
                if isinstance(m, dict) and m.get("role") in {"user", "assistant"} and str(m.get("content") or "").strip()
            ]
            if not conv_clean or conv_clean[-1]["role"] != "user" or conv_clean[-1]["content"] != clean_query:
                conv_clean.append({"role": "user", "content": clean_query})
            body["conversation"] = conv_clean

        try:
            return await self.call_memory_search_api(body)
        except VcpClientError as exc:
            if "metaThinking" in body and ("403" in str(exc) or "授权范围" in str(exc)):
                fallback = dict(body)
                fallback.pop("metaThinking", None)
                return await self.call_memory_search_api(fallback)
            raise

    async def recall_memory(
        self,
        *,
        query: str = "",
        agent_name: str = "",
        diaries: list[str] | None = None,
        k: int | None = None,
        include_onering: bool = True,
        onering_limit: int = 6,
        include_persona: bool = False,
        conversation: list[dict[str, str]] | None = None,
        conversation_context: str = "",
        deep: bool = False,
        mode: str = "auto",
        max_chars: int = 9000,
    ) -> dict[str, Any]:
        """一站式主动召唤 VCP 记忆（并发检索原生 RAG/元思考/RiverMemo + LightMemo 深度调查 + OneRing + BM25 兜底）。"""
        state = load_agents(self.settings)
        if str(agent_name or "").strip():
            clean_name = sanitize_agent_name(agent_name)
            agent = _resolve_agent_record(state, clean_name)
            if not agent:
                available = ", ".join(a["name"] for a in state["agents"][:20])
                raise VcpClientError(f"未找到名为「{clean_name}」的 VCP Agent。可用：{available or '无'}")
        else:
            agent = _resolve_effective_agent(state, None)

        resolved_name = agent["name"] if agent else ""
        clean_query = str(query or "").strip()
        effective_conv = list(conversation or [])
        if not effective_conv and str(conversation_context or "").strip():
            for line in str(conversation_context).strip().splitlines()[-6:]:
                cleaned = line.strip()
                if cleaned:
                    effective_conv.append({"role": "user", "content": cleaned[:500]})

        async def _do_memory() -> tuple[Any, str | None]:
            if not clean_query:
                return None, None
            try:
                res = await self.memory_search(
                    query=clean_query,
                    agent_name=resolved_name or None,
                    diaries=diaries,
                    k=k,
                    conversation=effective_conv or None,
                    mode=mode or "auto",
                    max_chars=max_chars,
                )
                return res, None
            except VcpClientError as exc:
                return None, str(exc)

        async def _do_onering() -> tuple[Any, str | None]:
            if not include_onering or not resolved_name:
                return None, None
            if agent and agent.get("oneRingEnabled", True) is False:
                return None, None
            try:
                data = await self.onering_read(agent_name=resolved_name, limit=onering_limit)
                return data, None
            except VcpClientError as exc:
                return None, str(exc)

        async def _do_light_memo() -> tuple[Any, str | None]:
            if not (deep and clean_query):
                return None, None
            avail = list_available_diaries(self.settings)
            scope_list = [str(d).strip() for d in (diaries or (agent.get("diaries") if agent else []) or []) if str(d).strip()]
            if not scope_list and avail:
                maid = str((agent or {}).get("maid") or resolved_name or "").strip()
                scope_list = [d for d in (maid, f"{maid}的知识", "公共的知识", "公共的日常") if d and d in avail]
            args: dict[str, Any] = {
                "command": "investigate",
                "query": clean_query,
                "tokenBudget": 10000,
            }
            if scope_list:
                args["folder"] = "|".join(dict.fromkeys(scope_list))
            else:
                args["search_all_knowledge_bases"] = True
            try:
                raw_lm = await self.call_human_tool("LightMemo", args, timeout_seconds=18.0, retry_on_read_error=True)
                return unwrap_tool_payload(raw_lm), None
            except VcpClientError as exc:
                return None, str(exc)

        (memory_data, memory_error), (one_ring_data, one_ring_error), (light_memo_data, light_memo_error) = await asyncio.gather(
            _do_memory(),
            _do_onering(),
            _do_light_memo(),
        )

        # 若语义记忆未命中或异常，自动使用 DailyNoteSearcher BM25 兜底补充
        diary_fallback: Any = None
        diary_fallback_error: str | None = None
        mem_snippets = _extract_memory_snippets(memory_data, max_items=6)
        if clean_query and not mem_snippets and not light_memo_data:
            try:
                target_folder = ""
                if diaries:
                    target_folder = str(diaries[0]).strip()
                elif agent:
                    agent_diaries = [str(d).strip() for d in (agent.get("diaries") or []) if str(d).strip()]
                    personal = next((d for d in agent_diaries if not d.startswith("公共")), "")
                    target_folder = personal or str(agent.get("maid") or "").strip() or (agent_diaries[0] if agent_diaries else "")
                raw_fb = await self.diary_search(
                    mode="bm25" if target_folder else "text",
                    query=clean_query,
                    folder=target_folder,
                    bm25_limit=6,
                    max_results=12,
                )
                diary_fallback = unwrap_tool_payload(raw_fb)
            except VcpClientError as exc:
                diary_fallback_error = str(exc)

        persona_text = read_agent_persona(self.settings, agent) if (include_persona and agent) else ""
        errors = {
            key: val
            for key, val in {
                "memory": memory_error,
                "oneRing": one_ring_error,
                "lightMemo": light_memo_error,
                "diaryFallback": diary_fallback_error,
            }.items()
            if val
        }
        summary_text = _format_recall_summary(
            agent_name=resolved_name,
            query=clean_query,
            memory_data=memory_data,
            diary_fallback=diary_fallback,
            light_memo_data=light_memo_data,
            one_ring_data=one_ring_data,
            persona_text=persona_text,
            max_chars=min(4800, max(1200, int(max_chars))),
        )
        meta_formula = str(memory_data.get("metaFormula") or "").strip() if isinstance(memory_data, dict) else ""
        onering_msgs = one_ring_data.get("messages") if isinstance(one_ring_data, dict) and isinstance(one_ring_data.get("messages"), list) else []
        return {
            "agentName": resolved_name,
            "query": clean_query,
            "summaryText": summary_text,
            "metaFormula": meta_formula or None,
            "hitCount": len(mem_snippets),
            "oneringCount": len(onering_msgs),
            "memory": memory_data,
            "diaryFallback": diary_fallback,
            "lightMemo": light_memo_data,
            "oneRing": one_ring_data,
            "persona": persona_text or None,
            "errors": errors or None,
        }

    async def save_memory(
        self,
        *,
        agent_name: str = "",
        folder: str = "",
        title: str = "",
        content: str = "",
        tags: list[str] | str | None = None,
        user_summary: str = "",
        assistant_summary: str = "",
        frontend_source: str = "GeminiMobile",
    ) -> dict[str, Any]:
        """一站式并发保存长期日记（DailyNote）与跨端短期流水（OneRing），适合移动端少轮次收口。"""
        state = load_agents(self.settings)
        if str(agent_name or "").strip():
            clean_name = sanitize_agent_name(agent_name)
            agent = _resolve_agent_record(state, clean_name)
            resolved_name = agent["name"] if agent else clean_name
        else:
            agent = _resolve_effective_agent(state, None)
            resolved_name = agent["name"] if agent else ""
        if not resolved_name:
            raise VcpClientError("未指定 agentName 且无默认活跃角色，无法保存记忆。")

        clean_content = str(content or "").strip()
        clean_user = str(user_summary or "").strip()
        clean_assistant = str(assistant_summary or "").strip()
        if not clean_content and not clean_user and not clean_assistant:
            raise VcpClientError("content 与 user_summary/assistant_summary 至少需提供一项。")

        effective_tags = tags
        if clean_content and not tags and not re.search(r"(?:^|\n)Tag\s*:", clean_content, flags=re.IGNORECASE):
            fallback_tags = [resolved_name, "Gemini跨端记忆"]
            if str(title or "").strip():
                fallback_tags.insert(0, str(title).strip()[:32])
            effective_tags = fallback_tags

        async def _save_diary() -> tuple[Any, str | None]:
            if not clean_content:
                return None, None
            try:
                res = await self.diary_write(
                    agent_name=resolved_name,
                    mode="create",
                    folder=folder,
                    title=title,
                    content=clean_content,
                    tags=effective_tags,
                )
                return res, None
            except VcpClientError as exc:
                return None, str(exc)

        async def _save_onering() -> tuple[Any, str | None]:
            if not clean_user and not clean_assistant:
                return None, None
            try:
                res = await self.onering_sync(
                    agent_name=resolved_name,
                    user_text=clean_user,
                    assistant_text=clean_assistant,
                    frontend_source=frontend_source or "GeminiMobile",
                )
                return res, None
            except VcpClientError as exc:
                return None, str(exc)

        (diary_res, diary_err), (onering_res, onering_err) = await asyncio.gather(
            _save_diary(),
            _save_onering(),
        )
        errors = {k: v for k, v in {"diary": diary_err, "oneRing": onering_err}.items() if v}
        return {
            "agentName": resolved_name,
            "diary": diary_res,
            "onering": onering_res,
            "errors": errors or None,
        }

    async def diary_write(
        self,
        *,
        agent_name: str,
        mode: str = "create",
        folder: str = "",
        title: str = "",
        content: str = "",
        tags: list[str] | str | None = None,
        target: str = "",
        replace: str = "",
        date: str = "",
    ) -> Any:
        """创建或更新 DailyNote 长期日记，自动补全日期/时间戳与署名隔离。"""
        clean_agent = sanitize_agent_name(agent_name)
        state = load_agents(self.settings)
        agent = _resolve_agent_record(state, clean_agent)
        if agent and agent.get("autoDiaryEnabled") is False:
            raise VcpClientError(f"「{agent['name']}」当前配置禁用了主动写日记（autoDiaryEnabled=false）。")

        owner_name = agent["name"] if agent else clean_agent
        maid = str((agent or {}).get("maid") or owner_name)
        resolved_folder = str(folder or "").strip() or maid

        if mode == "update":
            if len(target) < 15:
                raise VcpClientError("DailyNote 更新模式要求 target 至少包含 15 个字符以保证唯一命中。")
            args: dict[str, Any] = {
                "command": "update",
                "folder": resolved_folder,
                "maid": maid,
                "target": target,
                "replace": replace,
            }
            if str(title or "").strip():
                args["fileName"] = str(title).strip()
            return await self.call_human_tool("DailyNote", args, timeout_seconds=115.0)

        clean_content = str(content or "").strip()
        if not clean_content:
            raise VcpClientError("DailyNote 创建模式要求非空 content。")

        now = datetime.now()
        date_str = date.strip() if re.fullmatch(r"\d{4}-\d{2}-\d{2}", str(date or "").strip()) else now.strftime("%Y-%m-%d")
        hhmm = f"[{now.strftime('%H:%M')}]"
        content_with_time = clean_content if re.match(r"^\[\d{2}:\d{2}\]", clean_content) else f"{hhmm}\n{clean_content}"

        tag_str = ""
        if isinstance(tags, list):
            tag_str = ", ".join(str(t).strip() for t in tags if str(t).strip())
        elif isinstance(tags, str):
            tag_str = re.sub(r"^Tag\s*[:：]\s*", "", tags, flags=re.IGNORECASE).strip()

        if not tag_str and not re.search(r"(?:^|\n)Tag\s*:", content_with_time, flags=re.IGNORECASE):
            raise VcpClientError("DailyNote 创建模式必须提供 tags 参数或在正文末尾包含 `Tag:` 行。")

        args = {
            "command": "create",
            "folder": resolved_folder,
            "maid": maid,
            "Date": date_str,
            "Content": content_with_time,
        }
        if str(title or "").strip():
            args["fileName"] = _sanitize_file_segment(title)[:64]
        if tag_str:
            args["Tag"] = tag_str
        return await self.call_human_tool("DailyNote", args, timeout_seconds=115.0)

    async def diary_search(
        self,
        *,
        mode: str = "bm25",
        query: str = "",
        folder: str = "",
        root_path: str = "dailynote",
        bm25_limit: int = 10,
        bm25_search_mode: str = "body",
        is_regex: bool = False,
        context_lines: int = 2,
        max_results: int = 30,
        start_date: str = "",
        end_date: str = "",
    ) -> Any:
        """调用 DailyNoteSearcher（文本/正则/BM25）或 DailyNoteManager（列表查询）。"""
        if mode == "list":
            args: dict[str, Any] = {"command": "list"}
            if folder.strip():
                args["folder"] = folder.strip()
            if start_date.strip():
                args["startDate"] = start_date.strip()
            if end_date.strip():
                args["endDate"] = end_date.strip()
            return await self.call_human_tool("DailyNoteManager", args, timeout_seconds=30.0, retry_on_read_error=True)

        clean_query = str(query or "").strip()
        if not clean_query:
            raise VcpClientError("非 list 模式下 query 不能为空。")

        resolved_folder = folder.strip()
        effective_mode = mode
        if effective_mode == "bm25" and not resolved_folder:
            state = load_agents(self.settings)
            active_agent = _resolve_agent_record(state, None)
            if active_agent:
                diaries = [str(d).strip() for d in (active_agent.get("diaries") or []) if str(d).strip()]
                personal = next((d for d in diaries if not d.startswith("公共")), "")
                resolved_folder = personal or str(active_agent.get("maid") or "").strip() or (diaries[0] if diaries else "")
            if not resolved_folder:
                effective_mode = "text"

        search_args: dict[str, Any] = {
            "query": clean_query,
            "root_path": root_path.strip() or "dailynote",
            "max_results": max(1, min(200, int(max_results))),
        }
        if resolved_folder:
            search_args["folder"] = resolved_folder
        if effective_mode == "bm25":
            search_args["mode"] = "bm25"
            search_args["bm25_limit"] = max(1, min(100, int(bm25_limit)))
            search_args["bm25_search_mode"] = "tag" if bm25_search_mode == "tag" else "body"
        else:
            search_args["is_regex"] = bool(is_regex)
            search_args["context_lines"] = max(0, min(10, int(context_lines)))
        return await self.call_human_tool("DailyNoteSearcher", search_args, timeout_seconds=30.0, retry_on_read_error=True)

    async def onering_read(self, *, agent_name: str = "", limit: int = 10) -> Any:
        """读取指定 Agent 的 OneRingMemo 短期摘要与跨端流水。"""
        state = load_agents(self.settings)
        agent = _resolve_agent_record(state, agent_name or None)
        target = agent["name"] if agent else str(agent_name or "").strip()
        if not target:
            raise VcpClientError("请提供 agentName，或在本地配置中设置默认 activeAgent。")
        target = sanitize_agent_name(target)
        clamped_limit = max(1, min(50, int(limit)))
        raw = await self.call_human_tool(
            "AntigravityBridge",
            {"command": "read", "agentName": target, "limit": clamped_limit},
            timeout_seconds=10.0,
            retry_on_read_error=True,
        )
        return unwrap_tool_payload(raw)

    async def onering_sync(
        self,
        *,
        agent_name: str = "",
        user_text: str = "",
        assistant_text: str = "",
        sender_name: str = "",
        frontend_source: str = "GeminiWeb",
    ) -> Any:
        """写入一条精炼的跨端交互记录到 OneRing（默认来源标记 GeminiWeb）。"""
        state = load_agents(self.settings)
        agent = _resolve_agent_record(state, agent_name or None)
        target = agent["name"] if agent else str(agent_name or "").strip()
        if not target:
            raise VcpClientError("请提供 agentName，或在本地配置中设置默认 activeAgent。")
        target = sanitize_agent_name(target)
        if not str(user_text or "").strip() and not str(assistant_text or "").strip():
            raise VcpClientError("userText 与 assistantText 至少有一项非空。")

        raw = await self.call_human_tool(
            "AntigravityBridge",
            {
                "command": "record",
                "agentName": target,
                "userText": str(user_text or "").strip(),
                "assistantText": str(assistant_text or "").strip(),
                "senderName": str(sender_name or "").strip() or state["defaultUserName"],
                "frontendSource": str(frontend_source or "").strip() or "GeminiWeb",
            },
            timeout_seconds=10.0,
        )
        return unwrap_tool_payload(raw)

    async def projectforge(
        self,
        *,
        command: str,
        agent_name: str = "",
        params: dict[str, Any] | None = None,
    ) -> Any:
        """调用 VCPChat 同库 ProjectForge（V工程），自动锁定 maid 署名。"""
        clean_cmd = str(command or "").strip()
        if not clean_cmd:
            raise VcpClientError("缺少 ProjectForge command 参数。")
        state = load_agents(self.settings)
        agent = _resolve_agent_record(state, agent_name or None) if agent_name else None
        pf_args: dict[str, Any] = dict(params or {})
        pf_args["command"] = clean_cmd
        if not pf_args.get("maid") and not pf_args.get("valet"):
            resolved_maid = (agent.get("maid") if agent else "") or str(agent_name or "").strip()
            if resolved_maid:
                pf_args["maid"] = resolved_maid
        return await self.call_human_tool("ProjectForge", pf_args, timeout_seconds=115.0)

    def list_tools(
        self,
        *,
        keyword: str = "",
        plugin_type: str = "all",
        origin: str = "all",
        include_non_callable: bool = False,
    ) -> dict[str, Any]:
        """扫描并过滤 VCPToolBox 与 VCPChat 分布式已启用插件清单，返回紧凑目录。"""
        plugins = scan_vcp_plugins(self.settings)
        kw = str(keyword or "").strip().lower()
        ptype = str(plugin_type or "all").strip().lower()
        orig = str(origin or "all").strip().lower()

        filtered = []
        for plugin in plugins:
            if not include_non_callable and not plugin["callable"]:
                continue
            if ptype != "all" and plugin["pluginType"].lower() != ptype:
                continue
            if orig != "all" and plugin.get("origin", "toolbox").lower() != orig:
                continue
            if kw:
                haystack = " ".join([
                    plugin["name"],
                    plugin["displayName"],
                    plugin["description"],
                    " ".join(plugin["commandNames"]),
                ]).lower()
                if kw not in haystack:
                    continue
            filtered.append({
                "name": plugin["name"],
                "displayName": plugin["displayName"],
                "pluginType": plugin["pluginType"],
                "origin": plugin.get("origin", "toolbox"),
                "requiresVcpChat": bool(plugin.get("requiresVcpChat")),
                "callable": plugin["callable"],
                "commands": plugin["commandNames"],
                "summary": plugin["description"][:180],
            })

        return {
            "total": len(filtered),
            "tools": filtered,
            "note": "origin='distributed' 且 requiresVcpChat=true 的插件需要本机保持 VCPChat 桌面客户端在线；调用前可用 vcp_get_tool_detail 查看完整参数。",
        }

    def get_tool_detail(self, tool_name: str) -> dict[str, Any]:
        """获取指定 VCP 插件的完整调用命令、参数规范和示例。"""
        clean_name = str(tool_name or "").strip()
        if not clean_name:
            raise VcpClientError("请提供 toolName。")
        plugins = scan_vcp_plugins(self.settings)
        lowered = clean_name.lower()
        for plugin in plugins:
            if plugin["name"].lower() == lowered or plugin["folder"].lower() == lowered:
                return plugin
        raise VcpClientError(f"本地已启用插件中未找到「{clean_name}」（可能已禁用，或属于 VCPChat 动态分布式前端插件）。")

    async def query_tool_call_records(
        self,
        *,
        record_id: str = "",
        tool_name: str = "",
        caller: str = "",
        status: str = "all",
        search: str = "",
        limit: int = 20,
        detail: bool = False,
    ) -> Any:
        """查询 VCP 工具调用审计记录（封装 ToolCallRecordQuery）。"""
        args: dict[str, Any] = {
            "format": "json",
            "limit": max(1, min(100, int(limit))),
        }
        if record_id.strip():
            args["id"] = record_id.strip()
            args["detail"] = True if detail or "," not in record_id else detail
        if tool_name.strip():
            args["toolName"] = tool_name.strip()
        if caller.strip():
            args["caller"] = caller.strip()
        if status in {"running", "success", "failure"}:
            args["status"] = status
        if search.strip():
            args["search"] = search.strip()
        raw = await self.call_human_tool("ToolCallRecordQuery", args, timeout_seconds=15.0, retry_on_read_error=True)
        return unwrap_tool_payload(raw)

    def _read_aliases_fallback(self, *, online_only: bool = False) -> dict[str, Any]:
        """当后端 ShadowDistributedRouter 尚未热重载出管理命令时，只读回退解析 device-aliases.json。"""
        root = self.settings.vcp_toolbox_root
        if not root:
            return {"devices": [], "onlineCount": 0, "totalCount": 0, "source": "fallback-missing-root"}
        aliases_path = root / "Plugin" / "ShadowDistributedRouter" / "device-aliases.json"
        if not aliases_path.is_file():
            return {"devices": [], "onlineCount": 0, "totalCount": 0, "source": "fallback-no-file"}
        try:
            raw = json.loads(aliases_path.read_text(encoding="utf-8"))
            rows = raw.get("devices") if isinstance(raw, dict) else (raw if isinstance(raw, list) else [])
        except (OSError, ValueError):
            rows = []
        devices = []
        for item in rows if isinstance(rows, list) else []:
            if not isinstance(item, dict) or not str(item.get("serverName") or "").strip():
                continue
            if online_only:
                continue
            devices.append({
                "serverName": str(item["serverName"]).strip(),
                "serverId": str(item.get("serverId") or "").strip(),
                "friendlyNames": item.get("friendlyNames") if isinstance(item.get("friendlyNames"), list) else [str(item["serverName"]).strip()],
                "note": str(item.get("note") or ""),
                "enabled": item.get("enabled", True) is not False,
                "online": None,
                "lastKnownIPs": item.get("lastKnownIPs") if isinstance(item.get("lastKnownIPs"), list) else [],
                "allowedTools": item.get("allowedTools") if isinstance(item.get("allowedTools"), list) else [],
                "deniedTools": item.get("deniedTools") if isinstance(item.get("deniedTools"), list) else [],
                "autoGenerated": bool(item.get("autoGenerated", False)),
                "updatedAt": str(item.get("updatedAt") or ""),
                "toolCount": 0,
                "tools": [],
            })
        return {
            "devices": devices,
            "onlineCount": None,
            "totalCount": len(devices),
            "source": "device-aliases-fallback",
            "note": "实时在线状态需重载 VCPToolBox 使 ShadowDistributedRouter v0.3.0 管理命令生效。",
        }

    async def list_devices(self, *, online_only: bool = False, force: bool = False) -> dict[str, Any]:
        """查询全部已登记与实时在线的 VCPChat 分布式电脑设备（带 2.0s 短缓存防并发风暴）。"""
        cache_flag = bool(online_only)
        now = time.monotonic()
        if not force:
            cached = self._devices_cache.get(cache_flag)
            if cached and (now - cached[0]) < 2.0:
                data = dict(cached[1])
                data["defaultTargetDevice"] = self.settings.default_target_device
                data["sessionLocks"] = self.list_session_locks()
                return data
        try:
            raw = await self.call_human_tool(
                "ShadowDistributedRouter",
                {"command": "list_devices", "onlineOnly": cache_flag},
                timeout_seconds=12.0,
                retry_on_read_error=True,
            )
            payload = unwrap_tool_payload(raw)
            if isinstance(payload, dict) and payload.get("status") == "error":
                raise VcpClientError(str(payload.get("error") or "ShadowDistributedRouter 返回错误"))
            if isinstance(payload, dict) and "devices" in payload:
                payload["source"] = "shadow-distributed-router"
                self._devices_cache[cache_flag] = (time.monotonic(), dict(payload))
                payload["defaultTargetDevice"] = self.settings.default_target_device
                payload["sessionLocks"] = self.list_session_locks()
                return payload
        except VcpClientError:
            pass
        fallback = self._read_aliases_fallback(online_only=cache_flag)
        fallback["defaultTargetDevice"] = self.settings.default_target_device
        fallback["sessionLocks"] = self.list_session_locks()
        return fallback

    async def update_device(self, payload: dict[str, Any]) -> dict[str, Any]:
        """更新指定设备的友好别名、备注、启停开关或可选工具白黑名单。"""
        args = {"command": "update_device", **(payload or {})}
        raw = await self.call_human_tool("ShadowDistributedRouter", args, timeout_seconds=15.0)
        self._devices_cache.clear()
        res = unwrap_tool_payload(raw)
        if isinstance(res, dict) and res.get("status") == "error":
            raise VcpClientError(str(res.get("error") or "更新设备失败。"))
        return res if isinstance(res, dict) else {"result": res}

    async def cleanup_stale_devices(self) -> dict[str, Any]:
        """清理历史残留的临时 dist-* 自动生成僵尸设备记录。"""
        raw = await self.call_human_tool(
            "ShadowDistributedRouter",
            {"command": "cleanup_stale"},
            timeout_seconds=15.0,
        )
        self._devices_cache.clear()
        res = unwrap_tool_payload(raw)
        if isinstance(res, dict) and res.get("status") == "error":
            raise VcpClientError(str(res.get("error") or "清理僵尸设备失败。"))
        return res if isinstance(res, dict) else {"result": res}

    async def lock_device_for_session(
        self,
        device: str,
        *,
        action: str = "lock",
        lock_key: str = "default",
        force: bool = False,
    ) -> dict[str, Any]:
        """锁定/解锁/查看当前对话绑定的 VCPChat 目标电脑（默认严格校验在线状态防误操作）。"""
        act = str(action or "lock").strip().lower()
        key = _normalize_lock_key(lock_key)
        if act in {"status", "get", "show"}:
            current = self.get_session_lock(key)
            return {
                "lockKey": key,
                "locked": bool(current),
                "current": current,
                "defaultTargetDevice": self.settings.default_target_device,
                "strictDeviceLock": self.settings.strict_device_lock,
            }
        if act in {"unlock", "clear", "reset"}:
            res = self.clear_session_device_lock(key)
            return {**res, "locked": False, "defaultTargetDevice": self.settings.default_target_device}
        if act != "lock":
            raise VcpClientError("action 仅支持 lock、unlock 或 status。")

        target = str(device or "").strip()
        if not target:
            raise VcpClientError("请提供要锁定的设备名或中文别名（可用 vcp_list_devices 查看在线电脑）。")

        matched: dict[str, Any] | None = None
        online_labels: list[str] = []
        listing = await self.list_devices(online_only=False)
        devices = listing.get("devices") if isinstance(listing, dict) else []
        needle = target.lower()
        for dev in devices if isinstance(devices, list) else []:
            if not isinstance(dev, dict):
                continue
            names = [str(dev.get("serverName") or "").strip(), *[str(x).strip() for x in (dev.get("friendlyNames") or []) if x]]
            if dev.get("online") is True:
                online_labels.append("/".join(dict.fromkeys([n for n in names if n])))
            if any(n.lower() == needle for n in names) or str(dev.get("serverId") or "").lower() == needle:
                matched = dev

        if matched and matched.get("enabled") is False:
            raise VcpClientError(f"设备「{target}」已停用，请先在控制中心启用。")

        if not force and listing.get("source") == "shadow-distributed-router":
            if matched is None:
                online_hint = "、".join(online_labels) if online_labels else "无"
                raise VcpClientError(f"未找到设备「{target}」。当前在线设备：{online_hint}")
            if matched.get("online") is not True:
                online_hint = "、".join(online_labels) if online_labels else "无"
                raise VcpClientError(
                    f"目标设备「{target}」（{matched.get('serverName')}）当前离线，已按严格模式阻止锁定。当前在线设备：{online_hint}"
                )

        canonical_name = str((matched or {}).get("serverName") or target)
        lock_rec = self.set_session_device_lock(
            target,
            lock_key=key,
            server_name=canonical_name,
            strict=self.settings.strict_device_lock,
        )
        return {
            "locked": True,
            "lock": lock_rec,
            "online": (matched or {}).get("online"),
            "toolCount": (matched or {}).get("toolCount", 0),
            "onlineDevices": online_labels,
            "message": f"已将当前对话（{key}）锁定到电脑「{target}」（{canonical_name}）。记忆/日记工具仍走主服务器，电脑本地工具将严格定向至该设备。",
        }

    # === 计算机控制一等封装（PowerShell / 文件 / 搜索 / 桌面 GUI） ===

    async def computer_exec(
        self,
        *,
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
        """在目标 VCPChat 电脑（或 target_device='server' 主服务器）执行 PowerShell 命令或管理终端池。"""
        act = str(action or "run").strip().lower()
        is_server = str(target_device or "").strip().lower() == "server"

        if is_server:
            if act != "run":
                raise VcpClientError("server（ServerPowerShellExecutor）仅支持 action='run'。")
            cmd_text = str(script or "").strip()
            if not cmd_text:
                raise VcpClientError("执行命令时 script 不能为空。")
            if working_directory.strip():
                safe_wd = working_directory.strip().replace("'", "''")
                cmd_text = f"Set-Location -LiteralPath '{safe_wd}'\n{cmd_text}"
            raw = await self.call_human_tool(
                "ServerPowerShellExecutor",
                {
                    "command": cmd_text,
                    "executionType": "background" if is_long_running else "blocking",
                },
                timeout_seconds=115.0,
            )
            parsed = unwrap_tool_payload(raw)
            return parsed if isinstance(parsed, dict) else {"result": format_result_text(parsed)}

        cmd_map = {
            "run": "ExecutePowerShell",
            "query": "QueryVisible",
            "interrupt": "InterruptPowerShell",
            "list_terminals": "ListTerminals",
            "bg_query": "QueryBackgroundTask",
            "bg_list": "ListBackgroundTasks",
            "bg_cancel": "CancelBackgroundTask",
            "end_interactive": "EndInteractive",
        }
        vcp_cmd = cmd_map.get(act)
        if not vcp_cmd:
            raise VcpClientError(f"不支持的终端动作 action='{act}'。可选：{', '.join(cmd_map)}")

        args: dict[str, Any] = {"command": vcp_cmd}
        if act == "run":
            ps_body = str(script or "").strip()
            if not ps_body:
                raise VcpClientError("action='run' 时 script 不能为空。")
            if working_directory.strip():
                safe_wd = working_directory.strip().replace("'", "''")
                ps_body = f"Set-Location -LiteralPath '{safe_wd}'\n{ps_body}"
            args["powershell"] = ps_body
            if new_session:
                args["newSession"] = True
            if require_admin:
                args["requireAdmin"] = True
            if is_long_running:
                args["isLongRunning"] = True
            if return_mode in {"delta", "full"}:
                args["returnMode"] = return_mode
            if terminal_label.strip():
                args["terminalLabel"] = terminal_label.strip()[:32]
        elif act == "query":
            args["maxLines"] = max(1, min(2000, int(max_lines or 200)))
        elif act in {"bg_query", "bg_cancel"}:
            if not str(task_id or "").strip():
                raise VcpClientError(f"action='{act}' 时必须提供 task_id。")
            args["taskId"] = str(task_id).strip()
            if act == "bg_query":
                args["tailChars"] = max(100, min(65536, int(tail_chars or 4000)))

        if terminal_id.strip():
            args["terminalId"] = terminal_id.strip()
        if terminal_target in {"sidebar", "window"}:
            args["terminalTarget"] = terminal_target

        idempotent = act in {"query", "list_terminals", "bg_query", "bg_list"}
        raw = await self.call_human_tool(
            "PowerShellExecutor",
            args,
            timeout_seconds=115.0 if not idempotent else 20.0,
            retry_on_read_error=idempotent,
            target_device=target_device,
            lock_key=lock_key,
        )
        parsed = unwrap_tool_payload(raw)
        return parsed if isinstance(parsed, dict) else {"result": format_result_text(parsed)}

    async def computer_file(
        self,
        *,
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
        """在目标 VCPChat 电脑（或 target_device='server' 主服务器）执行文件管理操作。"""
        act = str(action or "").strip().lower()
        is_server = str(target_device or "").strip().lower() == "server"
        tool_name = "ServerFileOperator" if is_server else "FileOperator"

        cmd_map = {
            "allowed_dirs": "ListAllowedDirectories",
            "list": "ListDirectory",
            "info": "FileInfo",
            "read": "ReadFile",
            "write": "WriteFile",
            "append": "AppendFile",
            "edit": "EditFile",
            "diff": "ApplyDiff",
            "mkdir": "CreateDirectory",
            "copy": "CopyFile",
            "move": "MoveFile",
            "rename": "RenameFile",
            "delete": "DeleteFile",
            "web_read": "WebReadFile",
            "download": "DownloadFile",
        }
        vcp_cmd = cmd_map.get(act)
        if not vcp_cmd:
            raise VcpClientError(f"不支持的文件动作 action='{act}'。可选：{', '.join(cmd_map)}")

        args: dict[str, Any] = {"command": vcp_cmd}
        p = str(path or "").strip()
        d = str(dest or "").strip()

        def _require(val: str, label: str) -> str:
            if not val:
                raise VcpClientError(f"action='{act}' 必须提供参数 {label}。")
            return val

        if act == "list":
            args["directoryPath"] = _require(p, "path")
            if show_hidden:
                args["showHidden"] = True
        elif act == "mkdir":
            args["directoryPath"] = _require(p, "path")
        elif act == "info":
            args["filePath"] = _require(p, "path")
        elif act == "read":
            args["filePath"] = _require(p, "path")
            if lines.strip():
                args["lines"] = lines.strip()
        elif act in {"write", "append", "edit"}:
            args["filePath"] = _require(p, "path")
            args["content"] = content
        elif act == "diff":
            args["filePath"] = _require(p, "path")
            args["target"] = _require(target, "target")
            args["replace"] = replace
        elif act in {"copy", "move", "rename"}:
            args["sourcePath"] = _require(p, "path")
            args["destinationPath"] = _require(d, "dest")
        elif act == "delete":
            args["filePath"] = _require(p, "path")
        elif act == "web_read":
            args["url"] = _require(str(url or "").strip(), "url")
            if lines.strip():
                args["lines"] = lines.strip()
        elif act == "download":
            args["url"] = _require(str(url or "").strip(), "url")
            if d or p:
                args["downloadDir"] = d or p
            if file_name.strip():
                args["fileName"] = file_name.strip()

        idempotent = act in {"allowed_dirs", "list", "info", "read", "web_read"}
        raw = await self.call_human_tool(
            tool_name,
            args,
            timeout_seconds=60.0 if idempotent else 115.0,
            retry_on_read_error=idempotent,
            target_device="" if is_server else target_device,
            lock_key="" if is_server else lock_key,
        )
        parsed = unwrap_tool_payload(raw)
        return parsed if isinstance(parsed, dict) else {"result": format_result_text(parsed)}

    async def computer_search(
        self,
        *,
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
        """在目标电脑（或 target_device='server'）搜索文件（Everything）或代码内容（ripgrep）。"""
        clean_q = str(query or "").strip()
        if not clean_q:
            raise VcpClientError("参数 query 不能为空。")
        m = str(mode or "code").strip().lower()
        is_server = str(target_device or "").strip().lower() == "server"
        limit = max(1, min(500, int(max_results or 50)))

        if m == "file":
            tool_name = "ServerSearchController" if is_server else "LocalSearchController"
            args: dict[str, Any] = {"command": "search", "query": clean_q, "maxResults": limit}
        elif m == "code":
            tool_name = "ServerCodeSearcher" if is_server else "CodeSearcher"
            args = {
                "query": clean_q,
                "is_regex": bool(is_regex),
                "case_sensitive": bool(case_sensitive),
                "whole_word": bool(whole_word),
                "context_lines": max(0, min(20, int(context_lines or 0))),
                "max_results": limit,
            }
            if search_path.strip():
                args["search_path"] = search_path.strip()
            if include.strip():
                args["include"] = include.strip()
        else:
            raise VcpClientError("mode 仅支持 'code' 或 'file'。")

        raw = await self.call_human_tool(
            tool_name,
            args,
            timeout_seconds=45.0,
            retry_on_read_error=True,
            target_device="" if is_server else target_device,
            lock_key="" if is_server else lock_key,
        )
        parsed = unwrap_tool_payload(raw)
        return parsed if isinstance(parsed, dict) else {"result": format_result_text(parsed)}

    async def computer_desktop(
        self,
        *,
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
        """控制目标 VCPChat 电脑桌面 GUI（ScreenPilot）或打开侧栏浏览器（LoomController）。"""
        act = str(action or "capture").strip().lower()
        if act == "open_browser":
            clean_url = str(url or "").strip()
            if not clean_url:
                raise VcpClientError("action='open_browser' 必须提供 url。")
            raw = await self.call_human_tool(
                "LoomController",
                {"command": "OpenVCPChatBrowser", "url": clean_url},
                timeout_seconds=45.0,
                target_device=target_device,
                lock_key=lock_key,
            )
            parsed = unwrap_tool_payload(raw)
            return parsed if isinstance(parsed, dict) else {"result": format_result_text(parsed)}

        cmd_map = {
            "capture": "ScreenCapture",
            "windows": "QueryWindows",
            "inspect": "InspectUI",
            "click_at": "ClickAt",
            "click_text": "ClickText",
            "type": "TypeText",
            "scroll": "ScrollAt",
            "ui_action": "UIAction",
            "interact": "Interact",
            "wait_for_text": "WaitForText",
            "wait_for_element": "WaitForElement",
        }
        vcp_cmd = cmd_map.get(act)
        if not vcp_cmd:
            raise VcpClientError(f"不支持的桌面动作 action='{act}'。可选：{', '.join([*cmd_map, 'open_browser'])}")

        args: dict[str, Any] = {"command": vcp_cmd}
        if window_title.strip():
            args["windowTitle"] = window_title.strip()
        if process_name.strip():
            args["processName"] = process_name.strip()
        if hwnd > 0:
            args["hwnd"] = int(hwnd)

        if act == "capture":
            args["format"] = image_format if image_format in {"jpeg", "jpg", "png"} else "jpeg"
            args["quality"] = max(20, min(100, int(quality or 75)))
            args["ocr"] = bool(ocr)
            if save:
                args["save"] = True
            if filename.strip():
                args["filename"] = filename.strip()
        elif act == "inspect":
            args["maxDepth"] = max(1, min(12, int(max_depth or 5)))
            args["maxItems"] = max(10, min(300, int(max_items or 80)))
            if name.strip():
                args["name"] = name.strip()
            if automation_id.strip():
                args["automationId"] = automation_id.strip()
            if control_type.strip():
                args["controlType"] = control_type.strip()
        elif act == "click_at":
            args["x"] = x
            args["y"] = y
            args["button"] = button if button in {"left", "right", "middle"} else "left"
            args["clicks"] = max(1, min(3, int(clicks or 1)))
            if background:
                args["background"] = True
            if relative_to_window:
                args["relativeToWindow"] = True
            if report_changes:
                args["reportChanges"] = True
        elif act == "click_text":
            if not text.strip():
                raise VcpClientError("action='click_text' 必须提供 text。")
            args["text"] = text.strip()
            args["matchMode"] = match_mode if match_mode in {"fuzzy", "contains", "exact", "startswith"} else "fuzzy"
            args["index"] = max(1, int(index or 1))
            args["button"] = button if button in {"left", "right", "middle"} else "left"
            args["clicks"] = max(1, min(3, int(clicks or 1)))
            if background:
                args["background"] = True
            if report_changes:
                args["reportChanges"] = True
        elif act == "type":
            if not text:
                raise VcpClientError("action='type' 必须提供 text。")
            args["text"] = text
            args["enter"] = bool(enter)
            if element_id.strip():
                args["elementId"] = element_id.strip()
            if report_changes:
                args["reportChanges"] = True
        elif act == "scroll":
            args["direction"] = "up" if str(direction).lower() == "up" else "down"
            args["amount"] = max(1, min(50, int(amount or 3)))
            if x or y:
                args["x"] = x
                args["y"] = y
            if report_changes:
                args["reportChanges"] = True
        elif act == "ui_action":
            if not ui_action.strip():
                raise VcpClientError("action='ui_action' 必须提供 ui_action。")
            args["action"] = ui_action.strip()
            if element_id.strip():
                args["elementId"] = element_id.strip()
            if name.strip():
                args["name"] = name.strip()
            if automation_id.strip():
                args["automationId"] = automation_id.strip()
            if control_type.strip():
                args["controlType"] = control_type.strip()
            if text:
                args["text"] = text
            if report_changes:
                args["reportChanges"] = True
        elif act == "interact":
            if description.strip():
                args["description"] = description.strip()
            if text:
                args["text"] = text
            if name.strip():
                args["name"] = name.strip()
            if automation_id.strip():
                args["automationId"] = automation_id.strip()
            if control_type.strip():
                args["controlType"] = control_type.strip()
            if verify_text.strip():
                args["verifyText"] = verify_text.strip()
            if report_changes:
                args["reportChanges"] = True
        elif act == "wait_for_text":
            if not text.strip():
                raise VcpClientError("action='wait_for_text' 必须提供 text。")
            args["text"] = text.strip()
            args["timeoutMs"] = max(500, min(60000, int(timeout_ms or 5000)))
        elif act == "wait_for_element":
            if not (name.strip() or automation_id.strip() or control_type.strip()):
                raise VcpClientError("action='wait_for_element' 至少提供 name/automation_id/control_type 之一。")
            if name.strip():
                args["name"] = name.strip()
            if automation_id.strip():
                args["automationId"] = automation_id.strip()
            if control_type.strip():
                args["controlType"] = control_type.strip()
            args["timeoutMs"] = max(500, min(60000, int(timeout_ms or 5000)))

        idempotent = act in {"capture", "windows", "inspect", "wait_for_text", "wait_for_element"}
        raw = await self.call_human_tool(
            "ScreenPilot",
            args,
            timeout_seconds=60.0,
            retry_on_read_error=idempotent,
            target_device=target_device,
            lock_key=lock_key,
        )
        parsed = unwrap_tool_payload(raw)
        if not isinstance(parsed, dict):
            return {"result": format_result_text(parsed)}
        # 防止超大 base64 截图（包括扁平字段与 MCP content[].image 块）直接撑爆网页/手机端 Gemini MCP 响应
        def _guard_large_images(node: Any, depth: int = 0) -> Any:
            if depth >= 4:
                return node
            if isinstance(node, list):
                return [_guard_large_images(item, depth + 1) for item in node]
            if not isinstance(node, dict):
                return node
            out: dict[str, Any] = {}
            is_img_block = str(node.get("type") or "").lower() == "image"
            for k, v in node.items():
                kl = str(k).lower()
                if (
                    (kl in {"image", "imagedata", "screenshotbase64", "base64"} or (is_img_block and kl == "data"))
                    and isinstance(v, str)
                    and len(v) > 24_000
                ):
                    approx_kb = max(1, (len(v) * 3) // 4 // 1024)
                    out[k] = f"[base64 image omitted · 约 {approx_kb} KB；如需在目标机查看请传 save=True 或启用 ocr=True]"
                    out["imageOmittedSizeBytes"] = (len(v) * 3) // 4
                else:
                    out[k] = _guard_large_images(v, depth + 1)
            return out

        return _guard_large_images(parsed)
