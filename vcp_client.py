"""VCPToolBox 异步桥接客户端：封装 HumanTool、RiverMemo、OneRing、DailyNote 与插件调用。"""

from __future__ import annotations

import asyncio
from datetime import datetime
import json
import re
from typing import Any

import httpx

from vcp_config import (
    ConfigError,
    VcpSettings,
    is_endpoint_allowed,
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


class VcpBridgeClient:
    """面向网页端 Gemini MCP 服务的 VCP 异步客户端。"""

    def __init__(self, settings: VcpSettings, transport: httpx.AsyncBaseTransport | None = None) -> None:
        self.settings = settings
        self._transport = transport
        self._http_client: httpx.AsyncClient | None = None
        self._http_loop: asyncio.AbstractEventLoop | None = None

    def _get_http_client(self) -> httpx.AsyncClient:
        """获取与当前事件循环绑定的复用 HTTP 连接池。"""
        loop = asyncio.get_running_loop()
        if self._http_client is None or self._http_client.is_closed or self._http_loop is not loop:
            self._http_client = httpx.AsyncClient(
                limits=httpx.Limits(max_connections=32, max_keepalive_connections=16, keepalive_expiry=60.0),
                follow_redirects=False,
                transport=self._transport,
            )
            self._http_loop = loop
        return self._http_client

    async def warmup(self) -> None:
        """预热 Agent 注册表、插件清单与底层 HTTP 连接池，消除冷启动第一跳延迟。"""
        self._get_http_client()
        await asyncio.to_thread(load_agents, self.settings)
        await asyncio.to_thread(scan_vcp_plugins, self.settings)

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
        retry_on_read_error: bool = False,
    ) -> httpx.Response:
        """发送 JSON POST 请求；区分连不通/通信中断/超时语义，并仅对显式幂等调用做瞬断短重试。"""
        attempts = 2 if retry_on_read_error else 1
        for attempt in range(attempts):
            client = self._get_http_client()
            try:
                return await client.post(
                    url,
                    headers=headers,
                    json=payload,
                    timeout=httpx.Timeout(timeout_seconds),
                )
            except httpx.TimeoutException:
                raise VcpClientError(f"{service_label}调用超时（超过 {timeout_seconds:.0f} 秒）。") from None
            except httpx.ConnectError:
                raise VcpClientError(f"无法连接{service_label}（服务可能未启动或端口不可达）。") from None
            except (httpx.ReadError, httpx.RemoteProtocolError) as exc:
                if attempt + 1 < attempts:
                    await asyncio.sleep(0.3)
                    continue
                raise VcpClientError(
                    f"与{service_label}通信中断（{type(exc).__name__}，后端可能正在重启）。"
                ) from None
            except httpx.HTTPError as exc:
                raise VcpClientError(f"请求{service_label}失败（{type(exc).__name__}）。") from None
        raise VcpClientError(f"请求{service_label}失败。")

    async def call_human_tool(
        self,
        tool_name: str,
        arguments: dict[str, Any] | None = None,
        *,
        timeout_seconds: float = 115.0,
        retry_on_read_error: bool = False,
    ) -> Any:
        """通过 VCPToolBox HumanTool (`POST /v1/human/tool`) 调用指定插件。"""
        clean_name = str(tool_name or "").strip()
        if not clean_name:
            raise VcpClientError("缺少工具名称 toolName。")
        if not self.settings.human_tool_token:
            raise VcpClientError("未配置 HumanTool Token（请检查 ~/.vcp/vcp-studio-secrets.json 或本地 config.json）。")
        if not is_endpoint_allowed(self.settings.human_tool_url):
            raise VcpClientError("HumanTool 地址不符合安全回环或 HTTPS 约束。")

        url = f"{self.settings.human_tool_url}/v1/human/tool"
        payload = {"name": clean_name, "arguments": arguments if isinstance(arguments, dict) else {}}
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

    async def probe_health(self) -> dict[str, Any]:
        """并发探测 VCP 各核心通道健康状况与资源规模。"""
        health: dict[str, Any] = {
            "memoryApi": False,
            "humanTool": False,
            "antigravityBridge": False,
            "projectForge": False,
        }

        async def _probe_memory() -> bool:
            if not (self.settings.memory_token and is_endpoint_allowed(self.settings.vcp_url)):
                return False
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
                return res.status_code in (200, 400)
            except httpx.HTTPError:
                return False

        async def _probe_bridge() -> tuple[bool, bool]:
            if not self.settings.human_tool_token:
                return False, False
            try:
                res = await self.call_human_tool(
                    "AntigravityBridge",
                    {"command": "list"},
                    timeout_seconds=4.0,
                    retry_on_read_error=True,
                )
                return True, bool(isinstance(res, dict) and (res.get("status") == "success" or res.get("result")))
            except VcpClientError as exc:
                return ("HTTP 4" in str(exc) or "HTTP 5" in str(exc)), False

        async def _probe_pf() -> tuple[bool, bool]:
            if not self.settings.human_tool_token:
                return False, False
            try:
                pf = await self.call_human_tool(
                    "ProjectForge",
                    {"command": "ListWorkspaces"},
                    timeout_seconds=5.0,
                    retry_on_read_error=True,
                )
                return True, not (isinstance(pf, dict) and pf.get("status") == "error")
            except VcpClientError as exc:
                return ("HTTP 4" in str(exc) or "HTTP 5" in str(exc)), False

        mem_ok, (ht_bridge, bridge_ok), (ht_pf, pf_ok) = await asyncio.gather(
            _probe_memory(),
            _probe_bridge(),
            _probe_pf(),
        )
        health["memoryApi"] = mem_ok
        health["humanTool"] = bool(ht_bridge or ht_pf)
        health["antigravityBridge"] = bridge_ok
        health["projectForge"] = pf_ok if health["humanTool"] else False

        agents_state = load_agents(self.settings)
        plugins = scan_vcp_plugins(self.settings)
        callable_plugins = [p for p in plugins if p["callable"]]
        return {
            "health": health,
            "activeAgent": agents_state.get("activeAgent") or "",
            "agentCount": len(agents_state.get("agents") or []),
            "pluginCount": len(plugins),
            "callablePluginCount": len(callable_plugins),
            "config": self.settings.public_summary(),
        }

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
        agent_name: str,
        *,
        include_onering: bool = True,
        onering_limit: int = 8,
        query: str = "",
    ) -> dict[str, Any]:
        """加载指定 Agent 的清洗人设、OneRing 短期流水以及可选的记忆召回。"""
        clean_name = sanitize_agent_name(agent_name)
        state = load_agents(self.settings)
        agent = _resolve_agent_record(state, clean_name)
        if not agent:
            available = ", ".join(a["name"] for a in state["agents"][:20])
            raise VcpClientError(f"未找到名为「{clean_name}」的 VCP Agent。可用：{available or '无'}")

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
                        "includeMetaV2": agent.get("nativeRagIncludeMetaV2", False) is True,
                        "includeTimeline": agent.get("nativeRagIncludeTimeline", False) is True,
                        "maxChars": max(1000, min(16000, int(max_chars))),
                    },
                    timeout_seconds=12.0,
                    retry_on_read_error=True,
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
        elif agent and agent.get("metaThinkingEnabled"):
            mt: dict[str, Any] = {}
            pool = str(agent.get("metaThinkingPool") or "").strip()
            if pool:
                mt["pool"] = pool[:200]
            if agent.get("metaThinkingGroup"):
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
