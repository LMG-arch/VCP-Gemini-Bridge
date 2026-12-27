"""VCP-Gemini-Bridge 全链路单元与集成测试套件。"""

from __future__ import annotations

import hmac
import io
import json
from pathlib import Path
import struct
import sys
import tempfile
import unittest

import httpx


PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

import server as mcp_server  # noqa: E402
from vcp_client import VcpBridgeClient, VcpClientError, format_result_text, unwrap_tool_payload  # noqa: E402
from vcp_config import (  # noqa: E402
    ConfigError,
    VcpSettings,
    clean_vcp_persona_text,
    invalidate_config_caches,
    is_endpoint_allowed,
    load_agents,
    load_local_bridge_config,
    load_or_create_endpoint_key,
    load_vcp_settings,
    rotate_endpoint_key,
    save_local_bridge_config,
    scan_vcp_plugins,
)
from native import host as native_host  # noqa: E402
import desktop_server  # noqa: E402


class ConfigTests(unittest.TestCase):
    def test_endpoint_allowlist(self) -> None:
        self.assertTrue(is_endpoint_allowed("http://127.0.0.1:6005"))
        self.assertTrue(is_endpoint_allowed("http://localhost:6007"))
        self.assertTrue(is_endpoint_allowed("http://[::1]:6005"))
        self.assertTrue(is_endpoint_allowed("https://example.ts.net"))
        self.assertFalse(is_endpoint_allowed("http://192.168.1.20:6005"))
        self.assertFalse(is_endpoint_allowed("http://example.com"))
        self.assertFalse(is_endpoint_allowed("file:///etc/passwd"))

    def test_key_lifecycle_and_settings_redaction(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            state_dir = root / "state"
            key1 = load_or_create_endpoint_key(state_dir, create=True)
            key2 = load_or_create_endpoint_key(state_dir, create=False)
            self.assertEqual(key1, key2)
            self.assertEqual(len(key1), 64)

            secrets_file = root / "secrets.json"
            secrets_file.write_text(json.dumps({
                "vcpUrl": "http://127.0.0.1:6005",
                "humanToolUrl": "http://127.0.0.1:6007",
                "memoryToken": "mem-secret-xyz",
                "humanToolToken": "ht-secret-abc",
            }), encoding="utf-8")
            settings = load_vcp_settings(state_dir=state_dir, secrets_file=secrets_file, studio_root=root / "none")
            summary = json.dumps(settings.public_summary(), ensure_ascii=False)
            self.assertNotIn("mem-secret-xyz", summary)
            self.assertNotIn("ht-secret-abc", summary)
            self.assertTrue(settings.public_summary()["has_memory_token"])
            self.assertTrue(settings.public_summary()["has_human_tool_token"])

    def test_persona_cleaning_and_plugin_scan(self) -> None:
        raw = (
            "<---VCP记忆思维区Start--->\n[[Nova::Time]]\n<---VCP记忆思维区End--->\n"
            "<span style='color:red'>你好</span> {{VCPInfo}} archery:no_reply。\n正文保留。"
        )
        cleaned = clean_vcp_persona_text("Nova", raw)
        self.assertNotIn("VCP记忆思维区", cleaned)
        self.assertNotIn("{{VCPInfo}}", cleaned)
        self.assertNotIn("<span", cleaned)
        self.assertNotIn("archery:no_reply", cleaned)
        self.assertIn("正文保留。", cleaned)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "dailynote" / "Nova").mkdir(parents=True)
            (root / "Agent").mkdir(parents=True)
            (root / "Agent" / "Nova.txt").write_text("我是Nova。", encoding="utf-8")
            (root / "Agent" / "DreamTest.txt").write_text("ignored", encoding="utf-8")
            plugin_ok = root / "Plugin" / "Calc"
            plugin_ok.mkdir(parents=True)
            (plugin_ok / "plugin-manifest.json").write_text(json.dumps({
                "name": "Calc",
                "displayName": "计算器",
                "pluginType": "synchronous",
                "capabilities": {"invocationCommands": [{"command": "Eval", "description": "计算"}]},
            }), encoding="utf-8")
            plugin_blk = root / "Plugin" / "BlockedTool"
            plugin_blk.mkdir(parents=True)
            (plugin_blk / "plugin-manifest.json.block").write_text(json.dumps({
                "name": "BlockedTool",
                "pluginType": "synchronous",
            }), encoding="utf-8")

            chat_root = root / "chat"
            dist_pf = chat_root / "VCPDistributedServer" / "Plugin" / "ProjectForge"
            dist_pf.mkdir(parents=True)
            (dist_pf / "plugin-manifest.json").write_text(json.dumps({
                "name": "ProjectForge",
                "displayName": "V工程",
                "pluginType": "hybridservice",
                "capabilities": {"invocationCommands": [{"commandIdentifier": "ListWorkspaces", "description": "工作区"}]},
            }), encoding="utf-8")

            settings = VcpSettings(vcp_toolbox_root=root, vcp_chat_root=chat_root)
            agents = load_agents(settings)
            self.assertEqual([a["name"] for a in agents["agents"]], ["Nova"])
            plugins = scan_vcp_plugins(settings)
            self.assertEqual([p["name"] for p in plugins], ["Calc", "ProjectForge"])
            self.assertTrue(plugins[0]["callable"])
            self.assertEqual(plugins[0]["origin"], "toolbox")
            self.assertEqual(plugins[1]["origin"], "distributed")
            self.assertTrue(plugins[1]["requiresVcpChat"])


class ClientTests(unittest.IsolatedAsyncioTestCase):
    async def test_memory_native_fallback_and_scope_retry(self) -> None:
        calls: list[tuple[str, dict]] = []

        async def handler(request: httpx.Request) -> httpx.Response:
            body = json.loads(request.content.decode("utf-8"))
            calls.append((request.url.path, body))
            if request.url.path == "/v1/human/tool":
                # 模拟 AntigravityBridge 不可用，触发降级到 /v1/memory/search
                return httpx.Response(503, json={"error": "bridge down"})
            if request.url.path == "/v1/memory/search":
                if "metaThinking" in body:
                    return httpx.Response(403, json={"error": "pool out of scope"})
                return httpx.Response(200, json={"direct": [{"rank": 1, "diary": "VCP开发", "file": "a.txt", "text": "ok", "score": 0.9}]})
            return httpx.Response(404)

        with tempfile.TemporaryDirectory() as tmp:
            studio = Path(tmp) / "studio"
            (studio / "agents").mkdir(parents=True)
            (studio / "agents" / "registry.json").write_text(json.dumps({
                "activeAgent": "Nova",
                "defaultUserName": "DemoUser",
                "agents": [{
                    "name": "Nova",
                    "maid": "Nova",
                    "diaries": ["Nova", "公共的知识"],
                    "nativeRagBridgeEnabled": True,
                    "metaThinkingEnabled": True,
                    "autoDiaryEnabled": True,
                }],
            }), encoding="utf-8")
            settings = VcpSettings(
                memory_token="mem-token",
                human_tool_token="ht-token",
                studio_root=studio,
            )
            client = VcpBridgeClient(settings, transport=httpx.MockTransport(handler))
            res = await client.memory_search(query="最近聊了啥", agent_name="Nova")
            self.assertEqual(res["direct"][0]["diary"], "VCP开发")
            self.assertEqual([p for p, _ in calls], ["/v1/human/tool", "/v1/memory/search", "/v1/memory/search"])
            self.assertIn("metaThinking", calls[1][1])
            self.assertNotIn("metaThinking", calls[2][1])

    async def test_diary_onering_projectforge(self) -> None:
        captured: list[dict] = []

        async def handler(request: httpx.Request) -> httpx.Response:
            body = json.loads(request.content.decode("utf-8"))
            captured.append(body)
            name = body["name"]
            if name == "AntigravityBridge" and body["arguments"]["command"] == "read":
                return httpx.Response(200, json={"status": "success", "result": json.dumps({"messages": [{"id": 1, "content": "hi"}]})})
            return httpx.Response(200, json={"status": "success", "tool_call_record_id": "tcr-42"})

        with tempfile.TemporaryDirectory() as tmp:
            studio = Path(tmp) / "studio"
            (studio / "agents").mkdir(parents=True)
            (studio / "agents" / "registry.json").write_text(json.dumps({
                "activeAgent": "DeepSeekOfficial",
                "defaultUserName": "DemoUser",
                "agents": [{"name": "DeepSeekOfficial", "maid": "DeepSeek", "autoDiaryEnabled": True}],
            }), encoding="utf-8")
            settings = VcpSettings(human_tool_token="ht-token", studio_root=studio)
            client = VcpBridgeClient(settings, transport=httpx.MockTransport(handler))

            with self.assertRaises(VcpClientError):
                await client.diary_write(agent_name="DeepSeekOfficial", mode="update", target="too short", replace="x")

            await client.diary_write(
                agent_name="DeepSeekOfficial",
                content="完成 VCP-Gemini-Bridge 骨架",
                tags=["VCP", "Gemini"],
                title="搭建记录",
            )
            self.assertEqual(captured[-1]["name"], "DailyNote")
            self.assertEqual(captured[-1]["arguments"]["maid"], "DeepSeek")
            self.assertEqual(captured[-1]["arguments"]["folder"], "DeepSeek")
            self.assertRegex(captured[-1]["arguments"]["Content"], r"^\[\d{2}:\d{2}\]\n")

            read_res = await client.onering_read(agent_name="DeepSeekOfficial", limit=5)
            self.assertEqual(read_res["messages"][0]["content"], "hi")

            await client.onering_sync(agent_name="DeepSeekOfficial", user_text="测试", assistant_text="通过")
            self.assertEqual(captured[-1]["arguments"]["frontendSource"], "GeminiWeb")
            self.assertEqual(captured[-1]["arguments"]["senderName"], "DemoUser")

            await client.projectforge(command="ListProjects", agent_name="DeepSeekOfficial")
            self.assertEqual(captured[-1]["name"], "ProjectForge")
            self.assertEqual(captured[-1]["arguments"]["maid"], "DeepSeek")

            # bm25 未传 folder 时自动补全当前 activeAgent 的默认目录
            await client.diary_search(mode="bm25", query="桥接")
            self.assertEqual(captured[-1]["name"], "DailyNoteSearcher")
            self.assertEqual(captured[-1]["arguments"]["folder"], "DeepSeek")
            await client.aclose()

    async def test_read_error_semantics_retry_and_format_truncation(self) -> None:
        attempts = {"diary": 0, "mutating": 0}

        async def handler(request: httpx.Request) -> httpx.Response:
            body = json.loads(request.content.decode("utf-8"))
            if body["name"] == "DailyNoteSearcher":
                attempts["diary"] += 1
                if attempts["diary"] == 1:
                    raise httpx.ReadError("peer closed", request=request)
                return httpx.Response(200, json={"status": "success", "hits": []})
            if body["name"] == "SciCalculator":
                attempts["mutating"] += 1
                raise httpx.ReadError("peer restarted", request=request)
            raise httpx.ConnectError("connection refused", request=request)

        with tempfile.TemporaryDirectory() as tmp:
            studio = Path(tmp) / "studio"
            (studio / "agents").mkdir(parents=True)
            (studio / "agents" / "registry.json").write_text(json.dumps({
                "activeAgent": "Nova",
                "agents": [{"name": "Nova", "maid": "Nova", "diaries": ["Nova"]}],
            }), encoding="utf-8")
            client = VcpBridgeClient(
                VcpSettings(human_tool_token="ht-token", studio_root=studio),
                transport=httpx.MockTransport(handler),
            )
            # 只读接口 ReadError 自动重试一次并成功
            res = await client.diary_search(mode="bm25", query="测试")
            self.assertEqual(res["status"], "success")
            self.assertEqual(attempts["diary"], 2)

            # 通用 call_human_tool 默认不自动重试，且错误提示区分通信中断
            with self.assertRaises(VcpClientError) as ctx:
                await client.call_human_tool("SciCalculator", {"expression": "1+1"})
            self.assertEqual(attempts["mutating"], 1)
            self.assertIn("通信中断", str(ctx.exception))

            # ConnectError 语义区分
            with self.assertRaises(VcpClientError) as ctx2:
                await client.call_human_tool("OtherTool", {})
            self.assertIn("无法连接", str(ctx2.exception))
            await client.aclose()

        long_text = ("HEAD_" * 400) + ("MID_" * 1000) + ("_TAIL" * 300)
        trimmed = format_result_text(long_text, max_chars=2500)
        self.assertTrue(trimmed.startswith("HEAD_"))
        self.assertTrue(trimmed.endswith("_TAIL"))
        self.assertIn("中间已省略", trimmed)


class McpServerAsgiTests(unittest.IsolatedAsyncioTestCase):
    async def test_security_gates_dual_paths_and_13_tools(self) -> None:
        async def backend_handler(request: httpx.Request) -> httpx.Response:
            body = json.loads(request.content.decode("utf-8"))
            if request.url.path == "/v1/memory/search":
                return httpx.Response(400)
            if request.url.path == "/v1/human/tool":
                if body["name"] == "AntigravityBridge":
                    return httpx.Response(200, json={"status": "success", "result": json.dumps({"agents": ["Nova"]})})
                if body["name"] == "ProjectForge":
                    return httpx.Response(200, json={"status": "success", "workspaces": []})
                return httpx.Response(200, json={"status": "success", "echo": body})
            return httpx.Response(404)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "Plugin" / "SciCalculator").mkdir(parents=True)
            (root / "Plugin" / "SciCalculator" / "plugin-manifest.json").write_text(json.dumps({
                "name": "SciCalculator",
                "displayName": "科学计算器",
                "pluginType": "synchronous",
                "capabilities": {"invocationCommands": [{"commandIdentifier": "Eval", "description": "计算"}]},
            }), encoding="utf-8")
            (root / "Agent").mkdir(parents=True)
            (root / "Agent" / "Nova.txt").write_text("我是Nova。", encoding="utf-8")

            settings = VcpSettings(
                memory_token="mem-token",
                human_tool_token="ht-token",
                vcp_toolbox_root=root,
            )
            client = VcpBridgeClient(settings, transport=httpx.MockTransport(backend_handler))
            key = b"a" * 64
            shutdown_called = {"flag": False}
            state_dir = root / "state"
            asgi_app = mcp_server.build_app(
                client,
                key,
                "node.tail123.ts.net",
                8770,
                mount_path="/vcp",
                state_dir=state_dir,
                shutdown_cb=lambda: shutdown_called.__setitem__("flag", True),
            )

            transport = httpx.ASGITransport(app=asgi_app)
            async with asgi_app.app.router.lifespan_context(asgi_app.app):
                async with httpx.AsyncClient(transport=transport, base_url="https://node.tail123.ts.net") as http:
                    # 1. 安全闸门测试
                    bad_path = await http.post("/vcp/mcp/" + ("b" * 64), headers={"Host": "node.tail123.ts.net"})
                    self.assertEqual(bad_path.status_code, 404)

                    bad_query = await http.post(f"/vcp/mcp/{key.decode()}?x=1", headers={"Host": "node.tail123.ts.net"})
                    self.assertEqual(bad_query.status_code, 404)

                    bad_host = await http.post(f"/vcp/mcp/{key.decode()}", headers={"Host": "evil.com"})
                    self.assertEqual(bad_host.status_code, 421)

                    bad_origin = await http.post(
                        f"/vcp/mcp/{key.decode()}",
                        headers={"Host": "node.tail123.ts.net", "Origin": "https://evil.com"},
                    )
                    self.assertEqual(bad_origin.status_code, 403)

                    # 2. 双路径兼容（/mcp/<key> 与 /vcp/mcp/<key> 均应通过）
                    mcp_headers = {
                        "Host": "node.tail123.ts.net",
                        "Origin": "https://gemini.google.com",
                        "Accept": "application/json, text/event-stream",
                        "Content-Type": "application/json",
                    }
                    for path in (f"/mcp/{key.decode()}", f"/vcp/mcp/{key.decode()}"):
                        init_res = await http.post(
                            path,
                            headers=mcp_headers,
                            json={
                                "jsonrpc": "2.0",
                                "id": 1,
                                "method": "initialize",
                                "params": {
                                    "protocolVersion": "2025-03-26",
                                    "capabilities": {},
                                    "clientInfo": {"name": "test", "version": "1.0"},
                                },
                            },
                        )
                        self.assertEqual(init_res.status_code, 200)
                        self.assertEqual(init_res.headers.get("cache-control"), "no-store")
                        self.assertEqual(init_res.json()["result"]["serverInfo"]["name"], "VCP Gemini Bridge")

                    # 3. tools/list 校验 15 个工具且无 anyOf/oneOf
                    list_res = await http.post(
                        f"/mcp/{key.decode()}",
                        headers=mcp_headers,
                        json={"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
                    )
                    self.assertEqual(list_res.status_code, 200)
                    tools = list_res.json()["result"]["tools"]
                    self.assertEqual(len(tools), 26)
                    tool_names = {t["name"] for t in tools}
                    self.assertIn("vcp_recall_memory", tool_names)
                    self.assertIn("vcp_save_memory", tool_names)
                    self.assertIn("vcp_list_devices", tool_names)
                    self.assertIn("vcp_lock_device", tool_names)
                    self.assertIn("vcp_godot_status", tool_names)
                    self.assertIn("vcp_godot_project", tool_names)
                    self.assertIn("vcp_godot_scene", tool_names)
                    self.assertIn("vcp_godot_runtime", tool_names)
                    self.assertIn("vcp_godot_exec", tool_names)
                    self.assertIn("vcp_computer_exec", tool_names)
                    self.assertIn("vcp_computer_file", tool_names)
                    self.assertIn("vcp_computer_search", tool_names)
                    self.assertIn("vcp_computer_desktop", tool_names)
                    for tool in tools:
                        schema_text = json.dumps(tool["inputSchema"])
                        self.assertNotIn("anyOf", schema_text, f"{tool['name']} schema contains anyOf")
                        self.assertNotIn("oneOf", schema_text, f"{tool['name']} schema contains oneOf")
                        self.assertNotIn("oneOf", schema_text, f"{tool['name']} schema contains oneOf")

                    # 4. tools/call 端到端测试（包含敏感字段脱敏审计验证）
                    call_res = await http.post(
                        f"/mcp/{key.decode()}",
                        headers=mcp_headers,
                        json={
                            "jsonrpc": "2.0",
                            "id": 3,
                            "method": "tools/call",
                            "params": {
                                "name": "vcp_call_tool",
                                "arguments": {
                                    "tool_name": "SciCalculator",
                                    "arguments": {"expression": "1+1", "apiToken": "secret-should-redact"},
                                },
                            },
                        },
                    )
                    self.assertEqual(call_res.status_code, 200)
                    payload = call_res.json()["result"]
                    self.assertFalse(payload.get("isError", False))

                    call_log_file = state_dir / mcp_server.CALL_LOG_FILE_NAME
                    self.assertTrue(call_log_file.is_file())
                    log_text = call_log_file.read_text(encoding="utf-8")
                    self.assertIn("vcp_call_tool → SciCalculator", log_text)
                    self.assertIn("[REDACTED]", log_text)
                    self.assertNotIn("secret-should-redact", log_text)

                # 5. 本地签名控制通道测试
                async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:8770") as local_http:
                    unauth = await local_http.get("/local/status", headers={"Host": "127.0.0.1:8770"})
                    self.assertEqual(unauth.status_code, 404)

                    status_sig = mcp_server.proof(key, b"GET /local/status")
                    status_res = await local_http.get(
                        "/local/status",
                        headers={"Host": "127.0.0.1:8770", "X-Bridge-Proof": status_sig},
                    )
                    self.assertEqual(status_res.status_code, 200)
                    self.assertTrue(status_res.json()["health"]["humanTool"])
                    expected_reply_sig = mcp_server.proof(key, b"GET /local/status\n" + status_res.content)
                    self.assertTrue(hmac.compare_digest(status_res.headers["x-bridge-proof"], expected_reply_sig))

                    stop_sig = mcp_server.proof(key, b"POST /local/shutdown")
                    stop_res = await local_http.post(
                        "/local/shutdown",
                        headers={"Host": "127.0.0.1:8770", "X-Bridge-Proof": stop_sig},
                    )
                    self.assertEqual(stop_res.status_code, 200)
                    self.assertTrue(shutdown_called["flag"])


class NativeHostTests(unittest.TestCase):
    def test_tailscale_coexistence_with_root_8765(self) -> None:
        cfg = {
            "TCP": {"443": {"HTTPS": True}},
            "Web": {
                "demo-node.tail000000.ts.net:443": {
                    "Handlers": {
                        "/": {"Proxy": "http://127.0.0.1:8765"},
                    }
                }
            },
            "AllowFunnel": {"demo-node.tail000000.ts.net:443": True},
        }
        # '/' 已被 8765 占用时，'/vcp' 应判定为 'off'（可共存，无冲突），而 '/' 判定为 'conflict'
        self.assertEqual(native_host.handler_state_for_mount(cfg, "demo-node.tail000000.ts.net:443", "/vcp"), "off")
        self.assertEqual(native_host.handler_state_for_mount(cfg, "demo-node.tail000000.ts.net:443", ""), "conflict")

        # 添加 '/vcp' 后判定为 'on'
        cfg["Web"]["demo-node.tail000000.ts.net:443"]["Handlers"]["/vcp"] = {"Proxy": "http://127.0.0.1:18770"}
        self.assertEqual(native_host.handler_state_for_mount(cfg, "demo-node.tail000000.ts.net:443", "/vcp"), "on")

    def test_native_frame_validation(self) -> None:
        raw = json.dumps({"action": "start", "mount_path": "/vcp"}).encode("utf-8")
        stream = io.BytesIO(struct.pack("<I", len(raw)) + raw)
        parsed = native_host.read_request(stream)
        self.assertEqual(parsed, {"action": "start", "mount_path": "/vcp"})

        ensure_raw = json.dumps({"action": "ensure_online", "mount_path": "/vcp"}).encode("utf-8")
        ensure_stream = io.BytesIO(struct.pack("<I", len(ensure_raw)) + ensure_raw)
        ensure_parsed = native_host.read_request(ensure_stream)
        self.assertEqual(ensure_parsed, {"action": "ensure_online", "mount_path": "/vcp"})

        recall_raw = json.dumps({
            "action": "recall_memory",
            "query": "昨天做了啥",
            "agent_name": "DeepSeekOfficial",
            "conversation": [{"role": "user", "content": "hi"}],
        }).encode("utf-8")
        recall_stream = io.BytesIO(struct.pack("<I", len(recall_raw)) + recall_raw)
        recall_parsed = native_host.read_request(recall_stream)
        self.assertEqual(recall_parsed["action"], "recall_memory")

        rec_or_raw = json.dumps({
            "action": "record_onering",
            "agent_name": "DeepSeekOfficial",
            "user_text": "u",
            "assistant_text": "a",
        }).encode("utf-8")
        rec_or_stream = io.BytesIO(struct.pack("<I", len(rec_or_raw)) + rec_or_raw)
        rec_or_parsed = native_host.read_request(rec_or_stream)
        self.assertEqual(rec_or_parsed["action"], "record_onering")

        bad_raw = b'{"action":"status","action":"stop"}'
        bad_stream = io.BytesIO(struct.pack("<I", len(bad_raw)) + bad_raw)
        with self.assertRaises(native_host.HostError):
            native_host.read_request(bad_stream)

        self.assertEqual(unwrap_tool_payload({"result": '{"a": 1}'}), {"a": 1})


class DesktopConsoleTests(unittest.IsolatedAsyncioTestCase):
    async def test_desktop_api_security_config_and_workbench(self) -> None:
        async def backend_handler(request: httpx.Request) -> httpx.Response:
            body = json.loads(request.content.decode("utf-8"))
            if request.url.path == "/v1/memory/search":
                return httpx.Response(400)
            if request.url.path == "/v1/human/tool":
                if body["name"] == "AntigravityBridge" and body["arguments"].get("command") == "read":
                    return httpx.Response(200, json={"status": "success", "result": json.dumps({"messages": [{"id": 9, "content": "桌面测试流水", "frontendSource": "VCPChat"}]})})
                if body["name"] == "AntigravityBridge":
                    return httpx.Response(200, json={"status": "success", "result": json.dumps({"agents": ["Nova"]})})
                if body["name"] == "ProjectForge":
                    return httpx.Response(200, json={"status": "success", "workspaces": []})
                if body["name"] == "ToolCallRecordQuery":
                    if body["arguments"].get("id") == "tcr-999-test":
                        return httpx.Response(200, json={
                            "content": [{
                                "type": "text",
                                "text": json.dumps({
                                    "status": "success",
                                    "record": {
                                        "id": "tcr-999-test",
                                        "toolName": "SciCalculator",
                                        "callerSignature": "DeepSeek",
                                        "sourceNode": "human/tool",
                                        "startedAt": "2026-12-14T21:20:00.000+08:00",
                                        "durationMs": 12,
                                        "status": "success",
                                        "success": True,
                                        "callContent": {"tool_name": "SciCalculator", "arguments": {"expression": "19"}},
                                        "returnContent": {"answer": 19, "detail": "full"},
                                    },
                                }),
                            }]
                        })
                    return httpx.Response(200, json={
                        "content": [{
                            "type": "text",
                            "text": json.dumps({
                                "status": "success",
                                "total": 1,
                                "records": [{
                                    "id": "tcr-999-test",
                                    "toolName": "SciCalculator",
                                    "callerSignature": "DeepSeek",
                                    "sourceNode": "human/tool",
                                    "startedAt": "2026-12-14T21:20:00.000+08:00",
                                    "durationMs": 12,
                                    "status": "success",
                                    "success": True,
                                    "callContent": {"tool_name": "SciCalculator", "arguments": {"expression": "19"}},
                                    "returnContent": {"answer": 19},
                                }],
                            }),
                        }]
                    })
                return httpx.Response(200, json={"status": "success", "answer": 19})
            return httpx.Response(404)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            state_dir = root / "state"
            toolbox = root / "toolbox"
            (toolbox / "Plugin" / "SciCalculator").mkdir(parents=True)
            (toolbox / "Plugin" / "SciCalculator" / "plugin-manifest.json").write_text(json.dumps({
                "name": "SciCalculator",
                "displayName": "科学计算器",
                "pluginType": "synchronous",
                "capabilities": {"invocationCommands": [{"commandIdentifier": "Eval", "description": "数学计算"}]},
            }), encoding="utf-8")
            (toolbox / "Agent").mkdir(parents=True)
            (toolbox / "Agent" / "Nova.txt").write_text("我是Nova。", encoding="utf-8")
            (toolbox / "dailynote" / "Nova").mkdir(parents=True)

            # 1. 本地配置保存与密钥轮换测试
            saved = save_local_bridge_config({
                "port": 8775,
                "mountPath": "/vcp",
                "vcpUrl": "http://127.0.0.1:6005",
                "humanToolUrl": "http://127.0.0.1:6007",
                "vcpToolBoxRoot": str(toolbox),
                "studioRoot": str(root / "empty-studio"),
                "memoryToken": "mem-override-1",
                "humanToolToken": "ht-override-1",
            }, state_dir=state_dir)
            self.assertEqual(saved["port"], 8775)
            self.assertTrue(saved["hasLocalMemoryToken"])
            self.assertNotIn("mem-override-1", json.dumps(saved))

            with self.assertRaises(ConfigError):
                save_local_bridge_config({"vcpUrl": "http://evil.example.com:6005"}, state_dir=state_dir)

            k1 = load_or_create_endpoint_key(state_dir, create=True)
            k2 = rotate_endpoint_key(state_dir)
            self.assertNotEqual(k1, k2)
            self.assertEqual(load_or_create_endpoint_key(state_dir, create=False), k2)

            # 2. 桌面后端 ASGI 端到端测试
            exited = {"flag": False}
            manager = desktop_server.DesktopBridgeManager(
                state_dir=state_dir,
                transport=httpx.MockTransport(backend_handler),
                manage_startup_registry=False,
            )
            app, token = desktop_server.build_desktop_app(
                manager,
                ui_port=18771,
                session_token="test-desktop-token",
                shutdown_cb=lambda: exited.__setitem__("flag", True),
            )
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:18771") as http:
                # 首页注入 token 且拦截非法 Host
                bad_host = await http.get("/", headers={"Host": "evil.com"})
                self.assertEqual(bad_host.status_code, 421)

                page = await http.get("/", headers={"Host": "127.0.0.1:18771"})
                self.assertEqual(page.status_code, 200)
                self.assertIn(token, page.text)

                # 静态资源
                js_res = await http.get("/assets/app.js", headers={"Host": "127.0.0.1:18771"})
                self.assertEqual(js_res.status_code, 200)

                # API 鉴权拦截
                unauth = await http.get("/api/state", headers={"Host": "127.0.0.1:18771"})
                self.assertEqual(unauth.status_code, 401)
                bad_origin = await http.get(
                    "/api/state",
                    headers={"Host": "127.0.0.1:18771", "X-Desktop-Token": token, "Origin": "https://evil.com"},
                )
                self.assertEqual(bad_origin.status_code, 403)

                auth_headers = {"Host": "127.0.0.1:18771", "X-Desktop-Token": token, "Origin": "http://127.0.0.1:18771"}
                state_res = await http.get("/api/state", headers=auth_headers)
                self.assertEqual(state_res.status_code, 200)
                state_data = state_res.json()
                self.assertTrue(state_data["ok"])
                self.assertEqual(state_data["service"]["port"], 8775)
                self.assertTrue(state_data["vcp"]["health"]["humanTool"])

                # 角色与预览
                agents_res = await http.get("/api/agents", headers=auth_headers)
                self.assertEqual(agents_res.status_code, 200)
                preview_res = await http.post("/api/agents/preview", headers=auth_headers, json={"agentName": "Nova"})
                self.assertEqual(preview_res.status_code, 200)
                self.assertIn("我是Nova", preview_res.json()["persona"])

                # 工具列表、详情与在线测试
                tools_res = await http.get("/api/tools?keyword=calc", headers=auth_headers)
                self.assertEqual(tools_res.status_code, 200)
                self.assertEqual(tools_res.json()["tools"][0]["name"], "SciCalculator")

                detail_res = await http.get("/api/tools/SciCalculator", headers=auth_headers)
                self.assertEqual(detail_res.status_code, 200)
                self.assertEqual(detail_res.json()["displayName"], "科学计算器")

                test_res = await http.post(
                    "/api/tools/test",
                    headers=auth_headers,
                    json={"toolName": "SciCalculator", "arguments": {"expression": "19"}},
                )
                self.assertEqual(test_res.status_code, 200)
                self.assertEqual(test_res.json()["result"]["answer"], 19)

                # 全量调用日志聚合（MCP + TCR + 控制台）
                mcp_server.append_mcp_call_log(state_dir, {
                    "id": "mcp-1",
                    "ts": "2026-12-14T21:21:00.000+08:00",
                    "time": "21:21:00",
                    "source": "mcp",
                    "sourceLabel": "Gemini MCP",
                    "level": "success",
                    "status": "success",
                    "toolName": "vcp_activate_agent",
                    "caller": "DeepSeekOfficial",
                    "durationMs": 18,
                    "recordId": "",
                    "summary": "Agent=DeepSeekOfficial 执行完成",
                    "arguments": {"agent_name": "DeepSeekOfficial"},
                    "result": {"ok": True},
                    "error": None,
                })
                all_logs_res = await http.get("/api/call-logs?source=all&limit=50", headers=auth_headers)
                self.assertEqual(all_logs_res.status_code, 200)
                all_logs_data = all_logs_res.json()
                sources = {item["source"] for item in all_logs_data["logs"]}
                self.assertEqual(sources, {"mcp", "tcr", "console"})
                self.assertEqual(all_logs_data["counts"]["tcrTotal"], 1)

                tcr_only_res = await http.get("/api/call-logs?source=tcr&search=tcr-999-test", headers=auth_headers)
                self.assertEqual(tcr_only_res.status_code, 200)
                self.assertEqual(len(tcr_only_res.json()["logs"]), 1)
                self.assertEqual(tcr_only_res.json()["logs"][0]["toolName"], "SciCalculator")
                self.assertFalse(tcr_only_res.json()["logs"][0]["detailLoaded"])

                # 按需拉取单条 TCR 完整详情
                tcr_detail_res = await http.get("/api/tcr/tcr-999-test", headers=auth_headers)
                self.assertEqual(tcr_detail_res.status_code, 200)
                self.assertTrue(tcr_detail_res.json()["item"]["detailLoaded"])
                self.assertEqual(tcr_detail_res.json()["item"]["result"]["detail"], "full")

                # 清除本地 token 覆写并验证自启守护字段持久化
                cfg_res = await http.post(
                    "/api/config",
                    headers=auth_headers,
                    json={
                        "clearMemoryToken": True,
                        "mountPath": "/vcp",
                        "autoStartService": True,
                        "autoKeepAlive": False,
                    },
                )
                self.assertEqual(cfg_res.status_code, 200)
                reloaded_cfg = load_local_bridge_config(state_dir)
                self.assertFalse(reloaded_cfg["hasLocalMemoryToken"])
                self.assertTrue(reloaded_cfg["autoStartService"])
                self.assertFalse(reloaded_cfg["autoKeepAlive"])

                # 控制中心安全退出接口
                exit_res = await http.post("/api/console/exit", headers=auth_headers, json={"stopService": False})
                self.assertEqual(exit_res.status_code, 200)
                self.assertTrue(exited["flag"])

            # 3. Funnel 共存路由与 18770 扩展端口识别检测
            ts_cfg = {
                "TCP": {"443": {"HTTPS": True}},
                "Web": {
                    "node.ts.net:443": {
                        "Handlers": {
                            "/": {"Proxy": "http://127.0.0.1:8765"},
                            "/vcp": {"Proxy": "http://127.0.0.1:18770"},
                        }
                    }
                },
                "AllowFunnel": {"node.ts.net:443": True},
            }
            inspected = desktop_server.inspect_funnel_handler(ts_cfg, "node.ts.net:443", "/vcp", "http://127.0.0.1:8770")
            self.assertEqual(inspected["state"], "conflict")
            self.assertEqual(inspected["proxy"], "http://127.0.0.1:18770")
            self.assertEqual(inspected["otherHandlers"], {"/": "http://127.0.0.1:8765"})

    async def test_config_cache_and_concurrent_activation(self) -> None:
        invalidate_config_caches()
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            toolbox = root / "toolbox"
            (toolbox / "Plugin" / "ToolA").mkdir(parents=True)
            (toolbox / "Plugin" / "ToolA" / "plugin-manifest.json").write_text(json.dumps({
                "name": "ToolA",
                "displayName": "ToolA",
                "pluginType": "synchronous",
                "capabilities": {"invocationCommands": [{"commandIdentifier": "Run"}]},
            }), encoding="utf-8")
            (toolbox / "Agent").mkdir(parents=True)
            (toolbox / "Agent" / "Nova.txt").write_text("我是Nova。", encoding="utf-8")
            (toolbox / "dailynote" / "Nova").mkdir(parents=True)

            settings = VcpSettings(
                vcp_url="http://127.0.0.1:6005",
                human_tool_url="http://127.0.0.1:6007",
                memory_token="mem-tk",
                human_tool_token="ht-tk",
                vcp_toolbox_root=toolbox,
            )
            first_plugins = scan_vcp_plugins(settings)
            self.assertEqual([p["name"] for p in first_plugins], ["ToolA"])

            # 未改变根目录 mtime 时命中热缓存；新增目录后清理缓存可见新插件
            (toolbox / "Plugin" / "ToolB").mkdir(parents=True)
            (toolbox / "Plugin" / "ToolB" / "plugin-manifest.json").write_text(json.dumps({
                "name": "ToolB",
                "displayName": "ToolB",
                "pluginType": "synchronous",
                "capabilities": {"invocationCommands": [{"commandIdentifier": "Run"}]},
            }), encoding="utf-8")
            invalidate_config_caches()
            refreshed = scan_vcp_plugins(settings)
            self.assertEqual([p["name"] for p in refreshed], ["ToolA", "ToolB"])

            async def handler(request: httpx.Request) -> httpx.Response:
                if request.url.path == "/v1/memory/search":
                    return httpx.Response(200, json={"results": [{"text": "记忆命中"}], "mode": "api"})
                if request.url.path == "/v1/human/tool":
                    return httpx.Response(200, json={"status": "success", "result": json.dumps({"messages": [{"id": 1, "content": "流水"}]})})
                return httpx.Response(404)

            client = VcpBridgeClient(settings, transport=httpx.MockTransport(handler))
            try:
                await client.warmup()
                act = await client.activate_agent(include_onering=True, query="记忆测试")
                self.assertEqual(act["agent"]["name"], "Nova")
                self.assertEqual(act["oneRing"]["messages"][0]["content"], "流水")
                self.assertEqual(act["memoryRecall"]["results"][0]["text"], "记忆命中")

                rec = await client.recall_memory(query="记忆测试")
                self.assertEqual(rec["agentName"], "Nova")
                self.assertIn("[VCP 主动记忆召回 · Nova]", rec["summaryText"])
                self.assertIn("记忆命中", rec["summaryText"])
                self.assertIn("流水", rec["summaryText"])
            finally:
                await client.aclose()

    async def test_native_rag_expanded_text_and_meta_formula_recall(self) -> None:
        captured_recall: list[dict] = []

        async def rag_handler(request: httpx.Request) -> httpx.Response:
            body = json.loads(request.content.decode("utf-8"))
            if request.url.path == "/v1/human/tool" and body["name"] == "AntigravityBridge":
                cmd = body["arguments"].get("command")
                if cmd == "recall":
                    captured_recall.append(body["arguments"])
                    return httpx.Response(200, json={
                        "status": "success",
                        "result": json.dumps({
                            "agentName": "Nova",
                            "source": "vcp-native-rag",
                            "expandedText": "时间线：2026-12-14 完成 VCPChat 同步记忆对接。",
                            "metaFormula": "$$势陷[同步记忆->RiverMemo]$$",
                        }),
                    })
                if cmd == "read":
                    return httpx.Response(200, json={"status": "success", "result": json.dumps({"messages": [{"id": 7, "content": "跨端对话流水"}]})})
            return httpx.Response(404)

        with tempfile.TemporaryDirectory() as tmp:
            studio = Path(tmp) / "studio"
            (studio / "agents").mkdir(parents=True)
            (studio / "agents" / "registry.json").write_text(json.dumps({
                "activeAgent": "Nova",
                "agents": [{
                    "name": "Nova",
                    "maid": "Nova",
                    "diaries": ["Nova"],
                    "nativeRagBridgeEnabled": True,
                    "nativeRagIncludeMetaV3": True,
                    "nativeRagIncludeTdb": True,
                    "nativeRagIncludeMetaV2": True,
                    "nativeRagIncludeTimeline": True,
                }],
            }), encoding="utf-8")
            settings = VcpSettings(memory_token="m", human_tool_token="h", studio_root=studio)
            client = VcpBridgeClient(settings, transport=httpx.MockTransport(rag_handler))
            try:
                res = await client.recall_memory(
                    query="继续昨天",
                    include_persona=False,
                    conversation=[{"role": "user", "content": "前一句"}, {"role": "assistant", "content": "收到"}],
                )
                self.assertEqual(len(captured_recall), 1)
                self.assertTrue(captured_recall[0]["includeTimeline"])
                self.assertEqual(len(captured_recall[0]["conversation"]), 3)
                self.assertIn("$$势陷[同步记忆->RiverMemo]$$", res["summaryText"])
                self.assertIn("时间线：2026-12-14", res["summaryText"])
                self.assertIn("跨端对话流水", res["summaryText"])
            finally:
                await client.aclose()

    async def test_deep_recall_lightmemo_and_one_call_save_memory(self) -> None:
        recorded_tools: list[tuple[str, dict]] = []

        async def handler(request: httpx.Request) -> httpx.Response:
            body = json.loads(request.content.decode("utf-8"))
            if request.url.path == "/v1/memory/search":
                return httpx.Response(200, json={"direct": [{"diary": "VCP开发", "file": "m.txt", "text": "向量命中", "score": 0.88}]})
            if request.url.path == "/v1/human/tool":
                recorded_tools.append((body["name"], body["arguments"]))
                if body["name"] == "LightMemo":
                    return httpx.Response(200, json={"status": "success", "markdown": "时间线：因果链还原成功"})
                if body["name"] == "AntigravityBridge" and body["arguments"].get("command") == "read":
                    return httpx.Response(200, json={"status": "success", "result": json.dumps({"messages": [{"id": 1, "content": "手机前情"}]})})
                return httpx.Response(200, json={"status": "success", "tool_call_record_id": "tcr-save-1"})
            return httpx.Response(404)

        with tempfile.TemporaryDirectory() as tmp:
            studio = Path(tmp) / "studio"
            (studio / "agents").mkdir(parents=True)
            (studio / "agents" / "registry.json").write_text(json.dumps({
                "activeAgent": "DeepSeekOfficial",
                "agents": [{
                    "name": "DeepSeekOfficial",
                    "maid": "DeepSeek",
                    "diaries": ["VCP开发", "公共的知识"],
                    "autoDiaryEnabled": True,
                }],
            }), encoding="utf-8")
            settings = VcpSettings(memory_token="m", human_tool_token="h", studio_root=studio)
            client = VcpBridgeClient(settings, transport=httpx.MockTransport(handler))
            try:
                rec = await client.recall_memory(
                    query="端口问题",
                    conversation_context="刚才聊过手机连 MCP",
                    deep=True,
                )
                self.assertIn("LightMemo 深度因果调查", rec["summaryText"])
                self.assertIn("因果链还原成功", rec["summaryText"])
                self.assertTrue(any(name == "LightMemo" and args["command"] == "investigate" for name, args in recorded_tools))

                saved = await client.save_memory(
                    title="手机MCP验证",
                    content="完成移动端一键记忆写回",
                    user_summary="测试手机保存",
                    assistant_summary="已同步日记与OneRing",
                )
                self.assertEqual(saved["agentName"], "DeepSeekOfficial")
                self.assertIsNone(saved["errors"])
                self.assertTrue(any(name == "DailyNote" and args["command"] == "create" for name, args in recorded_tools))
                self.assertTrue(any(name == "AntigravityBridge" and args["command"] == "record" for name, args in recorded_tools))
            finally:
                await client.aclose()

    def test_desktop_app_pythonw_stdio_and_uvicorn_config(self) -> None:
        import desktop_app
        import uvicorn

        with tempfile.TemporaryDirectory() as tmp:
            state_dir = Path(tmp) / "state"
            orig_out, orig_err = sys.stdout, sys.stderr
            try:
                sys.stdout = None
                sys.stderr = None
                desktop_app._ensure_stdio_streams(state_dir)
                self.assertIsNotNone(sys.stdout)
                self.assertIsNotNone(sys.stderr)
                self.assertTrue((state_dir / "logs" / "desktop-app.log").is_file())
                cfg = uvicorn.Config(
                    lambda scope, receive, send: None,
                    host="127.0.0.1",
                    port=18779,
                    log_config=None,
                    use_colors=False,
                )
                cfg.load()
            finally:
                for stream in (sys.stdout, sys.stderr):
                    if stream not in (orig_out, orig_err, None):
                        try:
                            stream.close()
                        except OSError:
                            pass
                sys.stdout, sys.stderr = orig_out, orig_err

    async def test_multi_device_lock_routing_and_strict_offline_block(self) -> None:
        captured: list[tuple[str, dict]] = []

        async def handler(request: httpx.Request) -> httpx.Response:
            body = json.loads(request.content.decode("utf-8"))
            if request.url.path == "/v1/human/tool":
                name = body["name"]
                args = body["arguments"]
                captured.append((name, args))
                if name == "ShadowDistributedRouter" and args.get("command") == "list_devices":
                    return httpx.Response(200, json={
                        "status": "success",
                        "result": json.dumps({
                            "onlineCount": 2,
                            "totalCount": 3,
                            "devices": [
                                {"serverName": "home-pc", "serverId": "dist-h", "friendlyNames": ["home-pc", "家里主机"], "enabled": True, "online": True, "toolCount": 12, "tools": ["FileOperator", "PowerShellExecutor"]},
                                {"serverName": "office-pc", "serverId": "dist-o", "friendlyNames": ["office-pc", "办公电脑"], "enabled": True, "online": True, "toolCount": 10, "tools": ["FileOperator"]},
                                {"serverName": "sleep-pc", "serverId": "dist-s", "friendlyNames": ["sleep-pc", "卧室本"], "enabled": True, "online": False, "toolCount": 0, "tools": []},
                            ],
                        }),
                    })
                return httpx.Response(200, json={"status": "success", "ok": True})
            return httpx.Response(404)

        with tempfile.TemporaryDirectory() as tmp:
            state_dir = Path(tmp) / "state"
            settings = VcpSettings(memory_token="m", human_tool_token="h", strict_device_lock=True, state_dir=state_dir)
            client = VcpBridgeClient(settings, transport=httpx.MockTransport(handler))
            try:
                # 锁定离线电脑应严格报错拦截
                with self.assertRaises(VcpClientError):
                    await client.lock_device_for_session("卧室本", lock_key="chat-a")

                # 两个对话分别锁定不同电脑互不串台
                res_a = await client.lock_device_for_session("家里主机", lock_key="chat-a")
                res_b = await client.lock_device_for_session("办公电脑", lock_key="chat-b")
                self.assertTrue(res_a["locked"])
                self.assertTrue(res_b["locked"])

                captured.clear()
                await client.call_human_tool("FileOperator", {"command": "ListDirectory"}, lock_key="chat-a")
                await client.call_human_tool("FileOperator", {"command": "ListDirectory"}, lock_key="chat-b")
                # 单次显式覆盖
                await client.call_human_tool("FileOperator", {"command": "ListDirectory"}, lock_key="chat-a", target_device="办公电脑")
                # 公共记忆与 Server* 工具永不注入 _target_device
                await client.call_human_tool("DailyNote", {"command": "create"}, lock_key="chat-a")
                await client.call_human_tool("ServerFileOperator", {"command": "ListDirectory"}, lock_key="chat-b")

                self.assertEqual(captured[0][1].get("_target_device"), "家里主机")
                self.assertEqual(captured[1][1].get("_target_device"), "办公电脑")
                self.assertEqual(captured[2][1].get("_target_device"), "办公电脑")
                self.assertNotIn("_target_device", captured[3][1])
                self.assertNotIn("_target_device", captured[4][1])

                # 持久化重读验证
                client2 = VcpBridgeClient(settings, transport=httpx.MockTransport(handler))
                self.assertEqual(client2.get_session_lock("chat-a")["device"], "家里主机")
                self.assertEqual(client2.get_session_lock("chat-b")["device"], "办公电脑")
                await client2.aclose()
            finally:
                await client.aclose()


class GodotBridgeTests(unittest.IsolatedAsyncioTestCase):
    def test_godot_config_validation_and_redaction(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state_dir = Path(tmp) / "state"
            saved = save_local_bridge_config({
                "godotTargetDevice": "home-pc",
                "godotExecutable": r"C:\Godot\godot_console.exe",
                "godotProjectsRoot": r"D:\game",
                "godotDefaultProject": r"D:\game\DemoProject",
                "godotTransport": "auto",
                "godotSshHost": "remote-pc",
                "godotAddonPort": 6506,
                "godotAddonToken": "godot-secret-tok",
            }, state_dir=state_dir)
            self.assertEqual(saved["godotTargetDevice"], "home-pc")
            self.assertEqual(saved["godotAddonPort"], 6506)
            self.assertTrue(saved["hasLocalGodotAddonToken"])
            self.assertNotIn("godot-secret-tok", json.dumps(saved, ensure_ascii=False))

            with self.assertRaises(ConfigError):
                save_local_bridge_config({"godotSshHost": "bad host; whoami"}, state_dir=state_dir)
            with self.assertRaises(ConfigError):
                save_local_bridge_config({"godotAddonPort": 80}, state_dir=state_dir)
            with self.assertRaises(ConfigError):
                save_local_bridge_config({"godotTransport": "telnet"}, state_dir=state_dir)

            cleared = save_local_bridge_config({"clearGodotAddonToken": True}, state_dir=state_dir)
            self.assertFalse(cleared["hasLocalGodotAddonToken"])

    def test_godot_path_traversal_and_addon_files(self) -> None:
        from godot_bridge import OPS_SCRIPT_PATH, PLUGIN_DIR, JSON_END_MARK, JSON_START_MARK, validate_relative_project_path

        self.assertEqual(validate_relative_project_path("res://scenes/main.tscn"), "scenes/main.tscn")
        self.assertEqual(validate_relative_project_path(r"scripts\player.gd"), "scripts/player.gd")
        for bad in ("../secret.gd", "scenes/../../etc/passwd", r"C:\Windows\win.ini", "", "a/./b.gd"):
            with self.assertRaises(VcpClientError):
                validate_relative_project_path(bad)

        self.assertTrue(OPS_SCRIPT_PATH.is_file())
        ops_txt = OPS_SCRIPT_PATH.read_text(encoding="utf-8")
        self.assertIn(JSON_START_MARK, ops_txt)
        self.assertIn(JSON_END_MARK, ops_txt)
        self.assertTrue((PLUGIN_DIR / "plugin.cfg").is_file())
        self.assertTrue((PLUGIN_DIR / "vcp_godot_mcp.gd").is_file())
        live_txt = (PLUGIN_DIR / "vcp_godot_mcp.gd").read_text(encoding="utf-8")
        self.assertIn("extends EditorPlugin", live_txt)
        self.assertIn("127.0.0.1", live_txt)

    async def test_godot_live_priority_headless_fallback_and_ssh_auto_fallback(self) -> None:
        from godot_bridge import GodotBridge, JSON_END_MARK, JSON_START_MARK

        calls: list[str] = []
        vcp_fail = {"flag": False}
        live_online = {"flag": True}

        async def handler(request: httpx.Request) -> httpx.Response:
            body = json.loads(request.content.decode("utf-8"))
            if request.url.path == "/v1/human/tool":
                calls.append(f"vcp:{body['arguments'].get('_target_device', '')}")
                if vcp_fail["flag"]:
                    return httpx.Response(503, json={"error": "node offline"})
                if live_online["flag"]:
                    payload = {"reachable": True, "response": {"ok": True, "mode": "live_editor", "tree": {"name": "Root"}}}
                else:
                    # 区分 _try_live_rpc / _ensure_ops_script / _run_headless_op（兼容直传脚本与 -EncodedCommand）
                    ps = str(body["arguments"].get("powershell") or "")
                    import base64
                    if "-EncodedCommand " in ps:
                        enc = ps.split("-EncodedCommand ", 1)[1].strip()
                        decoded = base64.b64decode(enc).decode("utf-16-le")
                    else:
                        decoded = ps
                    if "/rpc" in decoded:
                        payload = {"reachable": False, "error": "connection refused"}
                    elif "godot_operations.gd" in decoded and "Get-FileHash" in decoded:
                        payload = {"ok": True, "opsPath": r"C:\Temp\godot_operations.gd", "updated": True}
                    else:
                        payload = {"ok": True, "mode": "headless", "tree": {"name": "HeadlessRoot"}}
                txt = f"{JSON_START_MARK}\n{json.dumps(payload, ensure_ascii=False)}\n{JSON_END_MARK}"
                return httpx.Response(200, json={"status": "success", "output": txt})
            return httpx.Response(404)

        ssh_calls: list[str] = []

        async def mock_ssh(host: str, script: str, timeout: float) -> tuple[str, int]:
            ssh_calls.append(host)
            payload = {"ok": True, "godotFound": True, "godotVersion": "4.8.stable", "liveAddonOnline": False}
            return f"{JSON_START_MARK}\n{json.dumps(payload)}\n{JSON_END_MARK}", 0

        with tempfile.TemporaryDirectory() as tmp:
            settings = VcpSettings(
                human_tool_token="ht-tok",
                godot_target_device="home-pc",
                godot_default_project=r"D:\game\Demo",
                godot_transport="auto",
                godot_ssh_host="remote-pc",
                state_dir=Path(tmp) / "state",
            )
            client = VcpBridgeClient(settings, transport=httpx.MockTransport(handler))
            bridge = GodotBridge(client, ssh_runner=mock_ssh)
            try:
                # 1. 实时插件在线优先走 live_editor
                r1 = await bridge.scene_action("tree", scene_path="scenes/main.tscn")
                self.assertEqual(r1["mode"], "live_editor")
                self.assertEqual(r1["tree"]["name"], "Root")

                # 2. 实时插件离线自动回退无头 godot_operations.gd
                live_online["flag"] = False
                r2 = await bridge.scene_action("tree", scene_path="scenes/main.tscn")
                self.assertEqual(r2["mode"], "headless")
                self.assertEqual(r2["tree"]["name"], "HeadlessRoot")

                # 3. VCP 通道异常时 auto 模式自动降级到 SSH
                vcp_fail["flag"] = True
                r3 = await bridge.get_status()
                self.assertTrue(r3["godotFound"])
                self.assertEqual(r3["transport"], "ssh-fallback:remote-pc")
                self.assertEqual(ssh_calls, ["remote-pc"])
            finally:
                await client.aclose()

    def test_extract_vcp_ps_content_block(self) -> None:
        from godot_bridge import _extract_marked_json, _extract_vcp_ps_output, JSON_END_MARK, JSON_START_MARK

        raw = {
            "content": [{
                "type": "text",
                "text": (
                    "终端 t1\n```powershell\n[execution=completed; nativeExit=0; durationMs=15]\n"
                    f"{JSON_START_MARK}\n{{\"ok\":true,\"godotVersion\":\"4.8.stable\"}}\n{JSON_END_MARK}\n```"
                ),
            }]
        }
        text, code = _extract_vcp_ps_output(raw)
        self.assertEqual(code, 0)
        parsed = _extract_marked_json(text)
        self.assertEqual(parsed["godotVersion"], "4.8.stable")


class ComputerControlAndLoggingTests(unittest.IsolatedAsyncioTestCase):
    def test_logging_config_and_redaction(self) -> None:
        from bridge_logging import redact_value

        with tempfile.TemporaryDirectory() as tmp:
            state_dir = Path(tmp) / "state"
            saved = save_local_bridge_config({
                "logLevel": "debug",
                "httpRetryCount": 3,
                "httpConnectTimeout": 4.5,
            }, state_dir=state_dir)
            self.assertEqual(saved["logLevel"], "debug")
            self.assertEqual(saved["httpRetryCount"], 3)
            self.assertEqual(saved["httpConnectTimeout"], 4.5)

            with self.assertRaises(ConfigError):
                save_local_bridge_config({"logLevel": "ultra"}, state_dir=state_dir)
            with self.assertRaises(ConfigError):
                save_local_bridge_config({"httpRetryCount": 9}, state_dir=state_dir)
            with self.assertRaises(ConfigError):
                save_local_bridge_config({"httpConnectTimeout": 0.2}, state_dir=state_dir)

        fake_img = "data:image/jpeg;base64," + ("A" * 1600)
        redacted = redact_value({
            "authorization": "Bearer super-secret-token-12345",
            "note": f"url=https://demo.ts.net/vcp/mcp/{'a' * 64} Bearer another-secret-999",
            "image": fake_img,
            "godotAddonToken": "g-tok",
        })
        self.assertEqual(redacted["authorization"], "[REDACTED]")
        self.assertEqual(redacted["godotAddonToken"], "[REDACTED]")
        self.assertNotIn("a" * 64, redacted["note"])
        self.assertNotIn("another-secret-999", redacted["note"])
        self.assertIn("base64", redacted["image"])

    async def test_computer_tools_mapping_retry_trace_and_image_guard(self) -> None:
        from bridge_logging import finish_trace, start_trace

        calls: list[tuple[str, dict]] = []
        flaky = {"count": 0}

        async def handler(request: httpx.Request) -> httpx.Response:
            body = json.loads(request.content.decode("utf-8"))
            name = body["name"]
            args = body["arguments"]
            calls.append((name, args))
            if name == "FileOperator" and args.get("command") == "ReadFile" and flaky["count"] < 1:
                flaky["count"] += 1
                return httpx.Response(503, json={"error": "temporary busy"})
            if name == "ScreenPilot" and args.get("command") == "ScreenCapture":
                if args.get("format") == "png":
                    return httpx.Response(200, json={
                        "content": [
                            {"type": "image", "mimeType": "image/png", "data": "C" * 32_000},
                            {"type": "text", "text": "captured"},
                        ]
                    })
                return httpx.Response(200, json={"ok": True, "image": "B" * 30_000, "width": 1920, "height": 1080})
            return httpx.Response(200, json={"ok": True, "tool": name, "cmd": args.get("command")})

        with tempfile.TemporaryDirectory() as tmp:
            settings = VcpSettings(
                human_tool_token="ht-tok",
                http_retry_count=2,
                http_connect_timeout=2.0,
                log_level="verbose",
                state_dir=Path(tmp) / "state",
            )
            client = VcpBridgeClient(settings, transport=httpx.MockTransport(handler))
            tok_id, tok_ctx, trace_ctx = start_trace()
            try:
                # 1. PowerShellExecutor（含 working_directory）与 server 切换
                await client.computer_exec(action="run", script="Get-Date", working_directory=r"D:\work", target_device="work-pc")
                self.assertEqual(calls[-1][0], "PowerShellExecutor")
                self.assertEqual(calls[-1][1]["command"], "ExecutePowerShell")
                self.assertIn("Set-Location -LiteralPath 'D:\\work'", calls[-1][1]["powershell"])
                self.assertEqual(calls[-1][1]["_target_device"], "work-pc")

                await client.computer_exec(action="run", script="hostname", target_device="server")
                self.assertEqual(calls[-1][0], "ServerPowerShellExecutor")
                self.assertEqual(calls[-1][1]["command"], "hostname")

                # 2. FileOperator 503 幂等退避重试 + diff/server 映射
                r_read = await client.computer_file(action="read", path=r"D:\a.txt", lines="head:20", target_device="work-pc")
                self.assertTrue(r_read["ok"])
                self.assertEqual(flaky["count"], 1)
                self.assertGreaterEqual(trace_ctx["retryCount"], 1)

                await client.computer_file(action="diff", path=r"D:\a.txt", target="old", replace="new", target_device="server")
                self.assertEqual(calls[-1][0], "ServerFileOperator")
                self.assertEqual(calls[-1][1]["command"], "ApplyDiff")
                self.assertNotIn("_target_device", calls[-1][1])

                # 3. Search 双模映射
                await client.computer_search(query="foo", mode="file", max_results=15, target_device="work-pc")
                self.assertEqual(calls[-1][0], "LocalSearchController")
                await client.computer_search(query="def bar", mode="code", include="*.py", target_device="server")
                self.assertEqual(calls[-1][0], "ServerCodeSearcher")

                # 4. Desktop 截图大图折叠（扁平字段 + 嵌套 MCP content[].image）& open_browser
                cap = await client.computer_desktop(action="capture", ocr=True, target_device="work-pc")
                self.assertIn("base64 image omitted", cap["image"])
                self.assertGreater(cap["imageOmittedSizeBytes"], 20_000)

                cap_nested = await client.computer_desktop(action="capture", image_format="png", target_device="work-pc")
                self.assertIn("base64 image omitted", cap_nested["content"][0]["data"])
                self.assertEqual(cap_nested["content"][1]["text"], "captured")

                await client.computer_desktop(action="open_browser", url="https://example.com", target_device="work-pc")
                self.assertEqual(calls[-1][0], "LoomController")
                self.assertEqual(calls[-1][1]["command"], "OpenVCPChatBrowser")

                # 5. Metrics 快照校验
                metrics = client.get_metrics()
                self.assertGreaterEqual(metrics["totalRequests"], 7)
                self.assertGreaterEqual(metrics["retryCount"], 1)
                self.assertIn("humanTool", metrics["byService"])
            finally:
                finish_trace(tok_id, tok_ctx)
                await client.aclose()

    async def test_desktop_logs_event_filter_and_export(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state_dir = Path(tmp) / "state"
            manager = desktop_server.DesktopBridgeManager(state_dir=state_dir, manage_startup_registry=False)
            manager.log("warn", "测试告警事件：连接短暂抖动", module="watchdog", detail={"retry": 1})
            manager.log("info", "测试普通日志", module="console")
            app, token = desktop_server.build_desktop_app(manager, ui_port=18779)
            headers = {"Host": "127.0.0.1:18779", "X-Desktop-Token": token}
            try:
                async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1:18779") as ac:
                    res = await ac.get("/api/call-logs?source=event&level=warn&includeTcr=false", headers=headers)
                    self.assertEqual(res.status_code, 200)
                    data = res.json()
                    self.assertTrue(data["ok"])
                    self.assertGreaterEqual(data["counts"]["event"], 1)
                    self.assertTrue(all(item["level"] == "warn" for item in data["logs"]))

                    exp = await ac.get("/api/logs/export?source=event&level=warn", headers=headers)
                    self.assertEqual(exp.status_code, 200)
                    self.assertIn("application/x-ndjson", exp.headers.get("content-type", ""))
                    self.assertIn("测试告警事件", exp.text)
            finally:
                await manager.aclose()


if __name__ == "__main__":
    unittest.main(verbosity=2)
