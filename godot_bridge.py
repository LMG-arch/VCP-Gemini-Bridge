"""Godot 引擎远程双模桥接模块（无头 CLI + 实时编辑器插件）。

融合两大开源 `godot-mcp` 最佳实践：
1. 参考 Coding-Solo/godot-mcp：将单一集中式 `godot_operations.gd` 部署到目标电脑私有缓存目录
   （`%LOCALAPPDATA%\\VCPGodotBridge\\`），无需打开编辑器即可通过 `--headless --script` 操作场景与 UID。
2. 参考 tomyud1/godot-mcp：当目标电脑开启 Godot 编辑器并启用 `vcp_godot_mcp` 插件（监听 `127.0.0.1:6505`）时，
   自动优先走实时编辑器接口（支持 Undo/Redo、运行/停止、视口截图）。

传输层优先复用 VCP 分布式 `PowerShellExecutor`（可在任意在线 VCPChat 节点运行），
可选在 `godotTransport="ssh"` 或 `auto` 降级时经本机 OpenSSH（UTF-16LE Base64 `-EncodedCommand`）直连目标机。
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
from pathlib import Path, PureWindowsPath
import re
import subprocess
from typing import Any, Awaitable, Callable

from vcp_client import VcpBridgeClient, VcpClientError, unwrap_tool_payload
from vcp_config import SAFE_SSH_HOST


JSON_START_MARK = "===VCP_GODOT_JSON_START==="
JSON_END_MARK = "===VCP_GODOT_JSON_END==="
SSH_EXE = Path(r"C:\Windows\System32\OpenSSH\ssh.exe")
ADDON_DIR = Path(__file__).resolve().parent / "godot_addon"
OPS_SCRIPT_PATH = ADDON_DIR / "godot_operations.gd"
PLUGIN_DIR = ADDON_DIR / "addons" / "vcp_godot_mcp"
ALLOWED_TEXT_EXTENSIONS = frozenset({
    ".gd", ".gdshader", ".tscn", ".tres", ".cfg", ".godot", ".txt", ".md", ".json", ".shader", ".csv",
})
LIVE_SUPPORTED_SCENE_ACTIONS = frozenset({
    "tree", "create_scene", "add_node", "update_node", "remove_node",
    "attach_script", "instantiate_scene", "load_sprite", "save_scene",
})
SCENE_ACTION_TO_CMD = {
    "tree": "get_scene_tree",
    "create_scene": "create_scene",
    "add_node": "add_node",
    "update_node": "update_node",
    "remove_node": "remove_node",
    "attach_script": "attach_script",
    "instantiate_scene": "instantiate_scene",
    "load_sprite": "load_sprite",
    "export_mesh_library": "export_mesh_library",
    "save_scene": "save_scene",
}
ANSI_RE = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")


def _ps_single_quote(value: str) -> str:
    """将任意文本安全转义为 PowerShell 单引号字面量。"""
    return "'" + str(value or "").replace("'", "''") + "'"


def _encode_ps_command(script: str) -> str:
    """把 PowerShell 脚本编码为 UTF-16LE Base64，规避跨端引号转义与中文乱码。"""
    wrapped = (
        "$ErrorActionPreference = 'Stop'\n"
        "[Console]::OutputEncoding = [System.Text.Encoding]::UTF8\n"
        "$OutputEncoding = [System.Text.Encoding]::UTF8\n"
        + script
    )
    return base64.b64encode(wrapped.encode("utf-16-le")).decode("ascii")


def _extract_marked_json(raw_text: str) -> dict[str, Any] | None:
    """从 stdout 中提取 START/END 标记包裹的 JSON 对象。"""
    text = ANSI_RE.sub("", str(raw_text or ""))
    start = text.rfind(JSON_START_MARK)
    if start < 0:
        return None
    end = text.find(JSON_END_MARK, start + len(JSON_START_MARK))
    if end < 0:
        return None
    snippet = text[start + len(JSON_START_MARK) : end].strip()
    if not snippet:
        return None
    try:
        parsed = json.loads(snippet)
    except ValueError:
        return None
    return parsed if isinstance(parsed, dict) else None


def _extract_vcp_ps_output(raw: Any) -> tuple[str, int | None]:
    """兼容 VCP PowerShellExecutor 返回字典、`content[0].text` 或嵌套文本，提取标准输出与可选退出码。"""
    unwrapped = unwrap_tool_payload(raw)
    if isinstance(unwrapped, dict):
        parts: list[str] = []
        for key in ("output", "stdout", "result", "message", "text"):
            val = unwrapped.get(key)
            if isinstance(val, str) and val.strip():
                parts.append(val)
        content_list = unwrapped.get("content")
        if isinstance(content_list, list):
            for item in content_list:
                if isinstance(item, dict) and item.get("type") == "text" and isinstance(item.get("text"), str):
                    if item["text"].strip():
                        parts.append(item["text"])
        err_val = unwrapped.get("stderr")
        if isinstance(err_val, str) and err_val.strip():
            parts.append(err_val)
        code = unwrapped.get("exitCode")
        if code is None:
            code = unwrapped.get("exit_code")
        combined = "\n".join(parts)
        if code is None:
            m = re.search(r"nativeExit=(\d+)", combined)
            if m:
                code = int(m.group(1))
        return combined, (int(code) if isinstance(code, int) else None)
    if isinstance(unwrapped, str):
        return unwrapped, None
    return json.dumps(unwrapped, ensure_ascii=False), None


def validate_relative_project_path(rel_path: str) -> str:
    """校验工程内相对路径，严禁 `..` 穿越或绝对盘符逃逸。"""
    raw = str(rel_path or "").strip()
    if raw.lower().startswith("res://"):
        raw = raw[6:]
    raw = raw.replace("\\", "/").lstrip("/")
    if not raw:
        raise VcpClientError("工程内相对路径不能为空。")
    if "\x00" in raw or ":" in raw:
        raise VcpClientError(f"非法工程内路径（禁止盘符或空字节）：{rel_path}")
    parts = [p for p in raw.split("/") if p]
    if not parts or any(p in (".", "..") for p in parts):
        raise VcpClientError(f"非法工程内路径（禁止目录穿越）：{rel_path}")
    return "/".join(parts)


def _normalize_windows_abs_path(path_text: str, label: str = "路径") -> str:
    raw = str(path_text or "").strip().strip('"')
    if not raw:
        raise VcpClientError(f"缺少{label}。")
    if any(ch in raw for ch in ("\x00", "\r", "\n")):
        raise VcpClientError(f"{label}包含非法控制字符。")
    win = PureWindowsPath(raw)
    if not win.is_absolute():
        raise VcpClientError(f"{label}必须是绝对路径：{raw}")
    if ".." in win.parts:
        raise VcpClientError(f"{label}禁止包含目录穿越 '..'：{raw}")
    return str(win)


def _run_ssh_encoded_sync(ssh_host: str, script: str, timeout_seconds: float) -> tuple[str, int]:
    """同步调用本机 OpenSSH 执行 Base64 编码的 PowerShell 脚本。"""
    if not SAFE_SSH_HOST.fullmatch(ssh_host):
        raise VcpClientError("godotSshHost 包含非法字符。")
    if not SSH_EXE.is_file():
        raise VcpClientError("未找到本机 OpenSSH 客户端（C:\\Windows\\System32\\OpenSSH\\ssh.exe）。")
    encoded = _encode_ps_command(script)
    cmd = [
        str(SSH_EXE),
        "-o", "BatchMode=yes",
        "-o", "PasswordAuthentication=no",
        "-o", "ConnectTimeout=8",
        ssh_host,
        f"powershell.exe -NoProfile -NonInteractive -ExecutionPolicy Bypass -EncodedCommand {encoded}",
    ]
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout_seconds,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except subprocess.TimeoutExpired:
        raise VcpClientError(f"SSH 执行超时（超过 {timeout_seconds:.0f} 秒）。") from None
    except OSError as exc:
        raise VcpClientError(f"启动 SSH 客户端失败：{exc}") from None
    combined = "\n".join(p for p in (proc.stdout, proc.stderr) if p and p.strip())
    return combined, int(proc.returncode)


def _parse_diagnostics(log_text: str) -> dict[str, list[str]]:
    """从 Godot 日志文本中提炼 ERROR / SCRIPT ERROR / WARNING 行。"""
    errors: list[str] = []
    warnings: list[str] = []
    for line in str(log_text or "").splitlines():
        s = line.strip()
        if not s:
            continue
        upper = s.upper()
        if "SCRIPT ERROR:" in upper or upper.startswith("ERROR:") or "PARSE ERROR:" in upper:
            if len(errors) < 40:
                errors.append(s[:320])
        elif upper.startswith("WARNING:"):
            if len(warnings) < 30:
                warnings.append(s[:260])
    return {"errors": errors, "warnings": warnings}


def _ps_detect_godot_snippet(configured_exe: str) -> str:
    """生成在目标电脑自动探测 Godot 可执行文件路径（优先 console 版）的 PowerShell 片段。"""
    return f"""
$godotCfg = {_ps_single_quote(configured_exe)}
$godotExe = ''
if ($godotCfg -and (Test-Path -LiteralPath $godotCfg -PathType Leaf)) {{
    $godotExe = (Resolve-Path -LiteralPath $godotCfg).Path
}} else {{
    $cmdFound = Get-Command godot_console.exe, godot.exe, godot4 -ErrorAction SilentlyContinue | Select-Object -First 1
    if ($cmdFound) {{ $godotExe = $cmdFound.Source }}
    if (-not $godotExe) {{
        $candidates = @(
            'D:\\app\\Godot\\godot_console.exe',
            'D:\\app\\Godot\\godot.exe',
            'C:\\Godot\\godot_console.exe',
            'C:\\Godot\\godot.exe',
            'C:\\Program Files\\Godot\\godot_console.exe',
            'C:\\Program Files\\Godot\\godot.exe'
        )
        foreach ($c in $candidates) {{
            if (Test-Path -LiteralPath $c -PathType Leaf) {{ $godotExe = $c; break }}
        }}
    }}
}}
"""


def _ps_emit_json_snippet(var_expr: str) -> str:
    return (
        f"Write-Output {_ps_single_quote(JSON_START_MARK)}\n"
        f"Write-Output (({var_expr}) | ConvertTo-Json -Depth 12 -Compress)\n"
        f"Write-Output {_ps_single_quote(JSON_END_MARK)}\n"
    )


class GodotBridge:
    """面向 Gemini MCP 的远程/本地 Godot 双模控制桥接器。"""

    def __init__(
        self,
        vcp_client: VcpBridgeClient,
        *,
        ssh_runner: Callable[[str, str, float], Awaitable[tuple[str, int]]] | None = None,
    ) -> None:
        self.vcp_client = vcp_client
        self._ssh_runner = ssh_runner or self._default_ssh_runner
        self._ops_hash_cache: dict[str, str] = {}

    async def _default_ssh_runner(self, ssh_host: str, script: str, timeout_seconds: float) -> tuple[str, int]:
        return await asyncio.to_thread(_run_ssh_encoded_sync, ssh_host, script, timeout_seconds)

    def _resolve_device_and_transport(
        self,
        *,
        target_device: str = "",
        lock_key: str = "default",
        transport: str = "",
    ) -> tuple[str, str]:
        """解析目标 VCP 设备名与传输策略（auto/vcp/ssh）。"""
        settings = self.vcp_client.settings
        chosen_dev = str(target_device or "").strip()
        if not chosen_dev:
            lock = self.vcp_client.get_session_lock(lock_key)
            if lock and str(lock.get("device") or "").strip():
                chosen_dev = str(lock["device"]).strip()
        if not chosen_dev:
            chosen_dev = str(settings.godot_target_device or settings.default_target_device or "").strip()

        raw_tr = str(transport or settings.godot_transport or "auto").strip().lower()
        if raw_tr not in {"auto", "vcp", "ssh"}:
            raw_tr = "auto"
        return chosen_dev, raw_tr

    def _resolve_project_path(self, project_path: str = "") -> str:
        raw = str(project_path or self.vcp_client.settings.godot_default_project or "").strip()
        if not raw:
            raise VcpClientError(
                "未指定 Godot 工程路径，请传入 project_path 或在桌面控制中心配置 godotDefaultProject。"
            )
        return _normalize_windows_abs_path(raw, "Godot 工程路径")

    def _resolve_projects_root(self, root_dir: str = "") -> str:
        raw = str(root_dir or self.vcp_client.settings.godot_projects_root or "").strip()
        if not raw:
            if self.vcp_client.settings.godot_default_project:
                return str(PureWindowsPath(self.vcp_client.settings.godot_default_project).parent)
            raise VcpClientError("未指定扫描根目录，请传入 root_dir 或配置 godotProjectsRoot。")
        return _normalize_windows_abs_path(raw, "工程扫描根目录")

    async def _run_ps(
        self,
        script: str,
        *,
        target_device: str = "",
        lock_key: str = "default",
        transport: str = "",
        timeout_seconds: float = 45.0,
    ) -> tuple[str, str]:
        """在目标电脑执行 PowerShell 脚本，返回 `(stdout_text, actual_transport)`。"""
        device, mode = self._resolve_device_and_transport(
            target_device=target_device, lock_key=lock_key, transport=transport
        )
        ssh_host = self.vcp_client.settings.godot_ssh_host.strip()
        encoded = _encode_ps_command(script)
        ps_call = f"powershell.exe -NoProfile -NonInteractive -ExecutionPolicy Bypass -EncodedCommand {encoded}"

        async def _via_vcp() -> str:
            # VCP PowerShellExecutor 原生通过 JSON UTF-8 传脚本正文，避免 Windows -EncodedCommand 超长被截断
            wrapped_script = (
                "$ErrorActionPreference = 'Stop'\n"
                "[Console]::OutputEncoding = [System.Text.Encoding]::UTF8\n"
                "$OutputEncoding = [System.Text.Encoding]::UTF8\n"
                + script
            )
            ps_payload = ps_call if len(ps_call) <= 6000 else wrapped_script
            raw = await self.vcp_client.call_human_tool(
                "PowerShellExecutor",
                {"command": "ExecutePowerShell", "powershell": ps_payload},
                timeout_seconds=timeout_seconds,
                target_device=device,
                lock_key=lock_key,
            )
            text, _code = _extract_vcp_ps_output(raw)
            return text

        async def _via_ssh() -> str:
            if not ssh_host:
                raise VcpClientError("未配置 godotSshHost，无法通过 SSH 通道连接目标电脑。")
            text, _code = await self._ssh_runner(ssh_host, script, timeout_seconds)
            return text

        if mode == "ssh":
            return await _via_ssh(), f"ssh:{ssh_host}"
        if mode == "vcp":
            return await _via_vcp(), f"vcp:{device or 'auto'}"

        # auto 模式：优先走 VCP 分布式节点；若失败且配置了 godotSshHost，自动平滑兜底 SSH
        try:
            return await _via_vcp(), f"vcp:{device or 'auto'}"
        except VcpClientError as vcp_exc:
            if not ssh_host:
                raise vcp_exc
            text = await _via_ssh()
            return text, f"ssh-fallback:{ssh_host}"

    async def _run_ps_json(
        self,
        script: str,
        *,
        target_device: str = "",
        lock_key: str = "default",
        transport: str = "",
        timeout_seconds: float = 45.0,
    ) -> tuple[dict[str, Any], str]:
        text, used_tr = await self._run_ps(
            script,
            target_device=target_device,
            lock_key=lock_key,
            transport=transport,
            timeout_seconds=timeout_seconds,
        )
        parsed = _extract_marked_json(text)
        if parsed is None:
            snippet = ANSI_RE.sub("", text).strip()[:600]
            raise VcpClientError(f"远程 Godot 脚本未返回有效 JSON（通道 {used_tr}）：{snippet or '(无输出)'}")
        return parsed, used_tr

    async def _ensure_ops_script(
        self,
        *,
        target_device: str = "",
        lock_key: str = "default",
        transport: str = "",
    ) -> str:
        """按 SHA256 校验将 `godot_operations.gd` 部署到目标电脑私有缓存目录，返回远端绝对路径。"""
        if not OPS_SCRIPT_PATH.is_file():
            raise VcpClientError("本地缺少 godot_addon/godot_operations.gd。")
        content_bytes = OPS_SCRIPT_PATH.read_bytes()
        sha256_hex = hashlib.sha256(content_bytes).hexdigest()
        b64_content = base64.b64encode(content_bytes).decode("ascii")
        dev, mode = self._resolve_device_and_transport(
            target_device=target_device, lock_key=lock_key, transport=transport
        )
        cache_key = f"{mode}:{dev}:{self.vcp_client.settings.godot_ssh_host}"
        if self._ops_hash_cache.get(cache_key) == sha256_hex:
            return "%LOCALAPPDATA%\\VCPGodotBridge\\godot_operations.gd"

        script = f"""
$bridgeDir = Join-Path $env:LOCALAPPDATA 'VCPGodotBridge'
if (-not (Test-Path -LiteralPath $bridgeDir)) {{ New-Item -ItemType Directory -Path $bridgeDir -Force | Out-Null }}
$opsPath = Join-Path $bridgeDir 'godot_operations.gd'
$expectedHash = {_ps_single_quote(sha256_hex)}
$needWrite = $true
if (Test-Path -LiteralPath $opsPath -PathType Leaf) {{
    $curHash = (Get-FileHash -Algorithm SHA256 -LiteralPath $opsPath).Hash.ToLower()
    if ($curHash -eq $expectedHash) {{ $needWrite = $false }}
}}
if ($needWrite) {{
    $bytes = [System.Convert]::FromBase64String({_ps_single_quote(b64_content)})
    [System.IO.File]::WriteAllBytes($opsPath, $bytes)
}}
{_ps_emit_json_snippet("@{ ok = $true; opsPath = $opsPath; updated = $needWrite }")}
"""
        data, _tr = await self._run_ps_json(
            script, target_device=target_device, lock_key=lock_key, transport=transport, timeout_seconds=30.0
        )
        self._ops_hash_cache[cache_key] = sha256_hex
        return str(data.get("opsPath") or "%LOCALAPPDATA%\\VCPGodotBridge\\godot_operations.gd")

    async def _try_live_rpc(
        self,
        command: str,
        params: dict[str, Any] | None = None,
        *,
        target_device: str = "",
        lock_key: str = "default",
        transport: str = "",
        timeout_seconds: float = 20.0,
    ) -> dict[str, Any] | None:
        """尝试调用目标电脑 127.0.0.1:<addonPort> 的实时编辑器插件；未在线返回 None。"""
        port = self.vcp_client.settings.godot_addon_port
        token = self.vcp_client.settings.godot_addon_token
        payload_b64 = base64.b64encode(
            json.dumps({"command": command, "params": params or {}}, ensure_ascii=False).encode("utf-8")
        ).decode("ascii")
        script = f"""
$url = 'http://127.0.0.1:{port}/rpc'
$headers = @{{ 'Content-Type' = 'application/json; charset=utf-8' }}
$tok = {_ps_single_quote(token)}
if ($tok) {{ $headers['X-VCP-Godot-Token'] = $tok }}
$bodyBytes = [System.Convert]::FromBase64String({_ps_single_quote(payload_b64)})
try {{
    $resp = Invoke-WebRequest -Uri $url -Method Post -Headers $headers -Body $bodyBytes -TimeoutSec 6 -UseBasicParsing -ErrorAction Stop
    $parsed = $resp.Content | ConvertFrom-Json
    $out = @{{ reachable = $true; response = $parsed }}
}} catch {{
    $msg = $_.Exception.Message
    if ($_.Exception.Response) {{
        try {{
            $sr = New-Object System.IO.StreamReader($_.Exception.Response.GetResponseStream())
            $errBody = $sr.ReadToEnd()
            $sr.Close()
            $errObj = $errBody | ConvertFrom-Json
            $out = @{{ reachable = $true; response = $errObj }}
        }} catch {{
            $out = @{{ reachable = $false; error = $msg }}
        }}
    }} else {{
        $out = @{{ reachable = $false; error = $msg }}
    }}
}}
{_ps_emit_json_snippet('$out')}
"""
        try:
            data, used_tr = await self._run_ps_json(
                script, target_device=target_device, lock_key=lock_key, transport=transport, timeout_seconds=timeout_seconds
            )
        except VcpClientError:
            return None
        if not data.get("reachable"):
            return None
        resp = data.get("response")
        if isinstance(resp, dict):
            resp.setdefault("transport", used_tr)
            return resp
        return None

    async def _run_headless_op(
        self,
        command: str,
        params: dict[str, Any] | None = None,
        *,
        project_path: str = "",
        target_device: str = "",
        lock_key: str = "default",
        transport: str = "",
        timeout_seconds: float = 60.0,
    ) -> dict[str, Any]:
        """在目标电脑上通过无头 Godot 运行 `godot_operations.gd` 并返回结构化结果。"""
        proj = self._resolve_project_path(project_path)
        await self._ensure_ops_script(target_device=target_device, lock_key=lock_key, transport=transport)
        payload_b64 = base64.b64encode(
            json.dumps({"command": command, "params": params or {}}, ensure_ascii=False).encode("utf-8")
        ).decode("ascii")
        script = f"""
{_ps_detect_godot_snippet(self.vcp_client.settings.godot_executable)}
if (-not $godotExe) {{
    {_ps_emit_json_snippet("@{ ok = $false; error = '未在目标电脑找到 Godot 可执行文件，请配置 godotExecutable。' }")}
    exit 0
}}
$proj = {_ps_single_quote(proj)}
if (-not (Test-Path -LiteralPath (Join-Path $proj 'project.godot') -PathType Leaf)) {{
    {_ps_emit_json_snippet("@{ ok = $false; error = ('目标目录不含 project.godot：' + $proj) }")}
    exit 0
}}
$bridgeDir = Join-Path $env:LOCALAPPDATA 'VCPGodotBridge'
$opsPath = Join-Path $bridgeDir 'godot_operations.gd'
$reqFile = Join-Path $bridgeDir ('req_' + [guid]::NewGuid().ToString('N') + '.json')
$bytes = [System.Convert]::FromBase64String({_ps_single_quote(payload_b64)})
[System.IO.File]::WriteAllBytes($reqFile, $bytes)
try {{
    $rawOut = & $godotExe --headless --path $proj --script $opsPath -- --params $reqFile 2>&1 | Out-String
    Write-Output $rawOut
}} finally {{
    Remove-Item -LiteralPath $reqFile -Force -ErrorAction SilentlyContinue
}}
"""
        text, used_tr = await self._run_ps(
            script, target_device=target_device, lock_key=lock_key, transport=transport, timeout_seconds=timeout_seconds
        )
        parsed = _extract_marked_json(text)
        if parsed is None:
            diag = _parse_diagnostics(text)
            raise VcpClientError(
                f"Godot 无头命令 {command} 未返回结果 JSON（通道 {used_tr}）："
                f"{'; '.join(diag['errors']) or ANSI_RE.sub('', text).strip()[:600]}"
            )
        parsed.setdefault("transport", used_tr)
        diag = _parse_diagnostics(text)
        if diag["errors"] or diag["warnings"]:
            parsed["diagnostics"] = diag
        return parsed

    async def get_status(
        self,
        *,
        target_device: str = "",
        project_path: str = "",
        lock_key: str = "default",
        transport: str = "",
    ) -> dict[str, Any]:
        """探测目标电脑上的 Godot 安装、版本、进程状态、实时编辑器插件与默认工程情况。"""
        proj = str(project_path or self.vcp_client.settings.godot_default_project or "").strip()
        port = self.vcp_client.settings.godot_addon_port
        script = f"""
{_ps_detect_godot_snippet(self.vcp_client.settings.godot_executable)}
$version = ''
if ($godotExe) {{
    try {{ $version = (& $godotExe --version 2>&1 | Select-Object -First 1 | Out-String).Trim() }} catch {{ $version = '' }}
}}
$procs = @(Get-Process -ErrorAction SilentlyContinue | Where-Object {{ $_.ProcessName -match 'godot' }} | ForEach-Object {{
    @{{ id = $_.Id; name = $_.ProcessName; title = $_.MainWindowTitle }}
}})
$liveOnline = $false
$liveInfo = $null
try {{
    $r = Invoke-WebRequest -Uri 'http://127.0.0.1:{port}/health' -Method Get -TimeoutSec 2 -UseBasicParsing -ErrorAction Stop
    $liveInfo = $r.Content | ConvertFrom-Json
    $liveOnline = [bool]($liveInfo -and $liveInfo.ok)
}} catch {{ $liveOnline = $false }}
$projPath = {_ps_single_quote(proj)}
$projInfo = $null
if ($projPath) {{
    $cfgPath = Join-Path $projPath 'project.godot'
    $exists = Test-Path -LiteralPath $cfgPath -PathType Leaf
    $addonInstalled = Test-Path -LiteralPath (Join-Path $projPath 'addons\\vcp_godot_mcp\\plugin.cfg') -PathType Leaf
    $projInfo = @{{ path = $projPath; exists = $exists; addonInstalled = $addonInstalled }}
}}
$runtimeFile = Join-Path $env:LOCALAPPDATA 'VCPGodotBridge\\runtime.json'
$managedRun = $null
if (Test-Path -LiteralPath $runtimeFile -PathType Leaf) {{
    try {{ $managedRun = Get-Content -Raw -Encoding UTF8 -LiteralPath $runtimeFile | ConvertFrom-Json }} catch {{ $managedRun = $null }}
}}
$result = @{{
    ok = $true
    godotFound = [bool]$godotExe
    godotExecutable = $godotExe
    godotVersion = $version
    runningProcesses = $procs
    liveAddonOnline = $liveOnline
    liveAddonPort = {port}
    liveAddonInfo = $liveInfo
    defaultProject = $projInfo
    managedRuntime = $managedRun
}}
{_ps_emit_json_snippet('$result')}
"""
        data, used_tr = await self._run_ps_json(
            script, target_device=target_device, lock_key=lock_key, transport=transport, timeout_seconds=30.0
        )
        device, _mode = self._resolve_device_and_transport(
            target_device=target_device, lock_key=lock_key, transport=transport
        )
        data["targetDevice"] = device or "auto"
        data["transport"] = used_tr
        return data

    async def project_action(
        self,
        action: str,
        *,
        project_path: str = "",
        root_dir: str = "",
        rel_path: str = "",
        content: str = "",
        backup: bool = True,
        extensions: list[str] | None = None,
        enable_addon: bool = False,
        target_device: str = "",
        lock_key: str = "default",
        transport: str = "",
    ) -> dict[str, Any]:
        """执行 Godot 项目级操作（列表、信息、文件读写、脚本检查、UID、安装实时插件）。"""
        act = str(action or "").strip().lower()
        if act == "list_projects":
            scan_root = self._resolve_projects_root(root_dir)
            script = f"""
$root = {_ps_single_quote(scan_root)}
if (-not (Test-Path -LiteralPath $root -PathType Container)) {{
    {_ps_emit_json_snippet("@{ ok = $false; error = ('扫描目录不存在：' + $root) }")}
    exit 0
}}
$found = @(Get-ChildItem -LiteralPath $root -Filter 'project.godot' -Recurse -Depth 4 -ErrorAction SilentlyContinue | ForEach-Object {{
    $dir = $_.Directory.FullName
    $name = ''
    $mainScene = ''
    $raw = Get-Content -LiteralPath $_.FullName -Encoding UTF8 -ErrorAction SilentlyContinue
    foreach ($line in $raw) {{
        if ($line -match '^config/name="(.+)"') {{ $name = $Matches[1] }}
        if ($line -match '^run/main_scene="(.+)"') {{ $mainScene = $Matches[1] }}
    }}
    @{{
        path = $dir
        name = $name
        mainScene = $mainScene
        addonInstalled = (Test-Path -LiteralPath (Join-Path $dir 'addons\\vcp_godot_mcp\\plugin.cfg') -PathType Leaf)
    }}
}})
{_ps_emit_json_snippet("@{ ok = $true; rootDir = $root; count = $found.Count; projects = $found }")}
"""
            data, used_tr = await self._run_ps_json(
                script, target_device=target_device, lock_key=lock_key, transport=transport
            )
            data["transport"] = used_tr
            return data

        proj = self._resolve_project_path(project_path)
        if act == "info":
            script = f"""
$proj = {_ps_single_quote(proj)}
$cfgFile = Join-Path $proj 'project.godot'
if (-not (Test-Path -LiteralPath $cfgFile -PathType Leaf)) {{
    {_ps_emit_json_snippet("@{ ok = $false; error = ('目标目录不含 project.godot：' + $proj) }")}
    exit 0
}}
$lines = Get-Content -LiteralPath $cfgFile -Encoding UTF8
$info = @{{ ok = $true; path = $proj; name = ''; mainScene = ''; features = ''; renderer = ''; autoload = @(); addonInstalled = (Test-Path -LiteralPath (Join-Path $proj 'addons\\vcp_godot_mcp\\plugin.cfg') -PathType Leaf) }}
$section = ''
foreach ($line in $lines) {{
    $t = $line.Trim()
    if ($t -match '^\\[(.+)\\]$') {{ $section = $Matches[1]; continue }}
    if ($t -match '^config/name="(.+)"') {{ $info.name = $Matches[1] }}
    elseif ($t -match '^run/main_scene="(.+)"') {{ $info.mainScene = $Matches[1] }}
    elseif ($t -match '^config/features=(.+)$') {{ $info.features = $Matches[1] }}
    elseif ($t -match '^renderer/rendering_method="(.+)"') {{ $info.renderer = $Matches[1] }}
    elseif ($section -eq 'autoload' -and $t -match '^([^=]+)=') {{ $info.autoload += $Matches[1].Trim() }}
}}
$allFiles = @(Get-ChildItem -LiteralPath $proj -Recurse -File -ErrorAction SilentlyContinue | Where-Object {{ $_.FullName -notmatch '\\\\\\.godot\\\\' }})
$counts = @{{
    total = $allFiles.Count
    scenes = @($allFiles | Where-Object {{ $_.Extension -eq '.tscn' }}).Count
    scripts = @($allFiles | Where-Object {{ $_.Extension -eq '.gd' }}).Count
    shaders = @($allFiles | Where-Object {{ $_.Extension -eq '.gdshader' }}).Count
    resources = @($allFiles | Where-Object {{ $_.Extension -in '.tres','.res' }}).Count
}}
$info.fileCounts = $counts
{_ps_emit_json_snippet('$info')}
"""
            data, used_tr = await self._run_ps_json(
                script, target_device=target_device, lock_key=lock_key, transport=transport
            )
            data["transport"] = used_tr
            return data

        if act == "list_files":
            exts = [
                (e if e.startswith(".") else f".{e}").lower()
                for e in (extensions or [".tscn", ".gd", ".gdshader", ".tres", ".res", ".cfg"])
                if str(e).strip()
            ]
            ext_ps = ",".join(_ps_single_quote(e) for e in exts[:20])
            script = f"""
$proj = {_ps_single_quote(proj)}
$exts = @({ext_ps})
$files = @(Get-ChildItem -LiteralPath $proj -Recurse -File -ErrorAction SilentlyContinue |
    Where-Object {{ $_.FullName -notmatch '\\\\\\.godot\\\\' -and $exts -contains $_.Extension.ToLower() }} |
    Sort-Object FullName | Select-Object -First 300 | ForEach-Object {{
        $rel = $_.FullName.Substring($proj.TrimEnd('\\').Length).TrimStart('\\') -replace '\\\\', '/'
        @{{ path = $rel; size = $_.Length; ext = $_.Extension.ToLower() }}
    }})
{_ps_emit_json_snippet("@{ ok = $true; projectPath = $proj; count = $files.Count; files = $files }")}
"""
            data, used_tr = await self._run_ps_json(
                script, target_device=target_device, lock_key=lock_key, transport=transport
            )
            data["transport"] = used_tr
            return data

        if act == "read_file":
            safe_rel = validate_relative_project_path(rel_path)
            script = f"""
$proj = (Resolve-Path -LiteralPath {_ps_single_quote(proj)}).Path
$target = Join-Path $proj ({_ps_single_quote(safe_rel)} -replace '/', '\\')
if (-not (Test-Path -LiteralPath $target -PathType Leaf)) {{
    {_ps_emit_json_snippet("@{ ok = $false; error = ('文件不存在：' + $target) }")}
    exit 0
}}
$resolved = (Resolve-Path -LiteralPath $target).Path
if (-not $resolved.StartsWith($proj, [System.StringComparison]::OrdinalIgnoreCase)) {{
    {_ps_emit_json_snippet("@{ ok = $false; error = '拒绝越界读取项目外文件。' }")}
    exit 0
}}
$text = [System.IO.File]::ReadAllText($resolved, [System.Text.Encoding]::UTF8)
if ($text.Length -gt 40000) {{ $text = $text.Substring(0, 40000) + "`n...（内容已按 40000 字符裁剪）" }}
{_ps_emit_json_snippet("@{ ok = $true; path = " + _ps_single_quote(safe_rel) + "; size = $text.Length; content = $text }")}
"""
            data, used_tr = await self._run_ps_json(
                script, target_device=target_device, lock_key=lock_key, transport=transport
            )
            data["transport"] = used_tr
            return data

        if act == "write_file":
            safe_rel = validate_relative_project_path(rel_path)
            ext = PureWindowsPath(safe_rel).suffix.lower()
            if ext not in ALLOWED_TEXT_EXTENSIONS:
                raise VcpClientError(f"出于安全考虑，write_file 仅允许写入常见 Godot 文本扩展名（当前：{ext or '无'}）。")
            b64_text = base64.b64encode(str(content or "").encode("utf-8")).decode("ascii")
            backup_flag = "$true" if backup else "$false"
            script = f"""
$proj = (Resolve-Path -LiteralPath {_ps_single_quote(proj)}).Path
$target = Join-Path $proj ({_ps_single_quote(safe_rel)} -replace '/', '\\')
$parent = Split-Path -Parent $target
if (-not (Test-Path -LiteralPath $parent)) {{ New-Item -ItemType Directory -Path $parent -Force | Out-Null }}
$resolvedParent = (Resolve-Path -LiteralPath $parent).Path
if (-not $resolvedParent.StartsWith($proj, [System.StringComparison]::OrdinalIgnoreCase)) {{
    {_ps_emit_json_snippet("@{ ok = $false; error = '拒绝越界写入项目外目录。' }")}
    exit 0
}}
$backupPath = ''
if ({backup_flag} -and (Test-Path -LiteralPath $target -PathType Leaf)) {{
    $backupPath = $target + '.bak'
    Copy-Item -LiteralPath $target -Destination $backupPath -Force
}}
$bytes = [System.Convert]::FromBase64String({_ps_single_quote(b64_text)})
[System.IO.File]::WriteAllBytes($target, $bytes)
{_ps_emit_json_snippet("@{ ok = $true; path = " + _ps_single_quote(safe_rel) + "; bytes = $bytes.Length; backup = $backupPath }")}
"""
            data, used_tr = await self._run_ps_json(
                script, target_device=target_device, lock_key=lock_key, transport=transport
            )
            data["transport"] = used_tr
            return data

        if act == "check_script":
            safe_rel = validate_relative_project_path(rel_path)
            res_path = f"res://{safe_rel}"
            script = f"""
{_ps_detect_godot_snippet(self.vcp_client.settings.godot_executable)}
if (-not $godotExe) {{
    {_ps_emit_json_snippet("@{ ok = $false; error = '未找到 Godot 可执行文件。' }")}
    exit 0
}}
$proj = {_ps_single_quote(proj)}
$out = & $godotExe --headless --path $proj --check-only --script {_ps_single_quote(res_path)} 2>&1 | Out-String
$code = $LASTEXITCODE
$result = @{{ ok = ($code -eq 0); exitCode = $code; scriptPath = {_ps_single_quote(res_path)}; output = $out.Trim() }}
{_ps_emit_json_snippet('$result')}
"""
            data, used_tr = await self._run_ps_json(
                script, target_device=target_device, lock_key=lock_key, transport=transport, timeout_seconds=45.0
            )
            diag = _parse_diagnostics(str(data.get("output") or ""))
            data["diagnostics"] = diag
            data["transport"] = used_tr
            return data

        if act == "get_uid":
            safe_rel = validate_relative_project_path(rel_path)
            return await self._run_headless_op(
                "get_uid",
                {"file_path": f"res://{safe_rel}"},
                project_path=proj,
                target_device=target_device,
                lock_key=lock_key,
                transport=transport,
            )

        if act == "update_uids":
            return await self._run_headless_op(
                "update_project_uids",
                {"directory": f"res://{validate_relative_project_path(rel_path)}" if rel_path.strip() else "res://"},
                project_path=proj,
                target_device=target_device,
                lock_key=lock_key,
                transport=transport,
                timeout_seconds=90.0,
            )

        if act == "install_addon":
            cfg_file = PLUGIN_DIR / "plugin.cfg"
            gd_file = PLUGIN_DIR / "vcp_godot_mcp.gd"
            if not (cfg_file.is_file() and gd_file.is_file()):
                raise VcpClientError("本地仓库缺少 godot_addon/addons/vcp_godot_mcp 插件源码。")
            cfg_b64 = base64.b64encode(cfg_file.read_bytes()).decode("ascii")
            gd_b64 = base64.b64encode(gd_file.read_bytes()).decode("ascii")
            en_flag = "$true" if enable_addon else "$false"
            script = f"""
$proj = (Resolve-Path -LiteralPath {_ps_single_quote(proj)}).Path
$addonDir = Join-Path $proj 'addons\\vcp_godot_mcp'
if (-not (Test-Path -LiteralPath $addonDir)) {{ New-Item -ItemType Directory -Path $addonDir -Force | Out-Null }}
[System.IO.File]::WriteAllBytes((Join-Path $addonDir 'plugin.cfg'), [System.Convert]::FromBase64String({_ps_single_quote(cfg_b64)}))
[System.IO.File]::WriteAllBytes((Join-Path $addonDir 'vcp_godot_mcp.gd'), [System.Convert]::FromBase64String({_ps_single_quote(gd_b64)}))
$enabledInProject = $false
if ({en_flag}) {{
    $pg = Join-Path $proj 'project.godot'
    $txt = [System.IO.File]::ReadAllText($pg, [System.Text.Encoding]::UTF8)
    $entry = '"res://addons/vcp_godot_mcp/plugin.cfg"'
    if ($txt -notmatch [regex]::Escape($entry)) {{
        if ($txt -match '(?m)^\\[editor_plugins\\]\\s*$') {{
            if ($txt -match '(?m)^enabled=PackedStringArray\\(([^)]*)\\)') {{
                $inner = $Matches[1].Trim()
                $newInner = if ($inner) {{ $inner + ', ' + $entry }} else {{ $entry }}
                $txt = $txt -replace '(?m)^enabled=PackedStringArray\\([^)]*\\)', ('enabled=PackedStringArray(' + $newInner + ')')
            }} else {{
                $txt = $txt -replace '(?m)^\\[editor_plugins\\]', "[editor_plugins]`nenabled=PackedStringArray($entry)"
            }}
        }} else {{
            $txt = $txt.TrimEnd() + "`n`n[editor_plugins]`n`nenabled=PackedStringArray($entry)`n"
        }}
        [System.IO.File]::WriteAllText($pg, $txt, [System.Text.UTF8Encoding]::new($false))
    }}
    $enabledInProject = $true
}}
{_ps_emit_json_snippet("@{ ok = $true; addonDir = $addonDir; enabledInProject = $enabledInProject }")}
"""
            data, used_tr = await self._run_ps_json(
                script, target_device=target_device, lock_key=lock_key, transport=transport
            )
            data["transport"] = used_tr
            return data

        raise VcpClientError(
            f"不支持的 project action：{action}（支持 list_projects/info/list_files/read_file/write_file/check_script/get_uid/update_uids/install_addon）。"
        )

    async def scene_action(
        self,
        action: str,
        *,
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
        properties: dict[str, Any] | None = None,
        max_depth: int = 8,
        include_properties: bool = False,
        prefer_live: bool = True,
        target_device: str = "",
        lock_key: str = "default",
        transport: str = "",
    ) -> dict[str, Any]:
        """操作 Godot 场景与节点；实时插件在线时优先走实时接口（支持 Undo/Redo），否则自动回退无头模式。"""
        act = str(action or "").strip().lower()
        cmd = SCENE_ACTION_TO_CMD.get(act)
        if not cmd:
            raise VcpClientError(
                f"不支持的 scene action：{action}（支持 {', '.join(SCENE_ACTION_TO_CMD)}）。"
            )
        params: dict[str, Any] = {}
        if scene_path:
            params["scene_path"] = f"res://{validate_relative_project_path(scene_path)}"
        if parent_path:
            params["parent_path"] = parent_path
        if node_path:
            params["node_path"] = node_path
        if node_type:
            params["node_type"] = node_type
        if node_name:
            params["node_name"] = node_name
        if act == "create_scene":
            params["root_type"] = root_type or "Node3D"
            if node_name:
                params["root_name"] = node_name
        if script_path:
            params["script_path"] = f"res://{validate_relative_project_path(script_path)}"
        if instance_path:
            params["instance_path"] = f"res://{validate_relative_project_path(instance_path)}"
        if texture_path:
            params["texture_path"] = f"res://{validate_relative_project_path(texture_path)}"
        if output_path:
            params["output_path"] = f"res://{validate_relative_project_path(output_path)}"
        if save_as:
            params["save_as"] = f"res://{validate_relative_project_path(save_as)}"
        if isinstance(properties, dict) and properties:
            params["properties"] = properties
        if act == "tree":
            params["max_depth"] = max(1, min(24, int(max_depth or 8)))
            params["include_properties"] = bool(include_properties)

        if prefer_live and act in LIVE_SUPPORTED_SCENE_ACTIONS:
            live_res = await self._try_live_rpc(
                cmd, params, target_device=target_device, lock_key=lock_key, transport=transport
            )
            if live_res is not None:
                return live_res

        return await self._run_headless_op(
            cmd,
            params,
            project_path=project_path,
            target_device=target_device,
            lock_key=lock_key,
            transport=transport,
        )

    async def runtime_action(
        self,
        action: str,
        *,
        project_path: str = "",
        scene_path: str = "",
        headless: bool = False,
        viewport: str = "3d",
        expression: str = "",
        wait_seconds: float = 0.0,
        tail_lines: int = 80,
        target_device: str = "",
        lock_key: str = "default",
        transport: str = "",
    ) -> dict[str, Any]:
        """控制目标电脑的 Godot 编辑器/游戏运行、停止、日志查看、视口截图与表达式求值。"""
        act = str(action or "").strip().lower()
        if act == "capture_screenshot":
            live_res = await self._try_live_rpc(
                "capture_screenshot",
                {"viewport": viewport or "3d"},
                target_device=target_device,
                lock_key=lock_key,
                transport=transport,
            )
            if live_res is not None:
                return live_res
            return {
                "ok": False,
                "error": "实时编辑器插件未在线，无法直接抓取视口截图。请先安装并启用 addons/vcp_godot_mcp 或改用 VCP ScreenPilot 截屏。",
            }

        if act == "eval_script":
            if not str(expression or "").strip():
                raise VcpClientError("eval_script 需要非空 expression 表达式。")
            live_res = await self._try_live_rpc(
                "eval_expression",
                {"expression": expression},
                target_device=target_device,
                lock_key=lock_key,
                transport=transport,
            )
            if live_res is not None:
                return live_res
            return await self._run_headless_op(
                "eval_script",
                {"expression": expression},
                project_path=project_path,
                target_device=target_device,
                lock_key=lock_key,
                transport=transport,
            )

        if act == "stop":
            # 先尝试停止实时编辑器里的播放态
            live_res = await self._try_live_rpc(
                "stop_scene", {}, target_device=target_device, lock_key=lock_key, transport=transport
            )
            script = f"""
$runtimeFile = Join-Path $env:LOCALAPPDATA 'VCPGodotBridge\\runtime.json'
$stoppedPid = $null
if (Test-Path -LiteralPath $runtimeFile -PathType Leaf) {{
    $meta = Get-Content -Raw -Encoding UTF8 -LiteralPath $runtimeFile | ConvertFrom-Json
    if ($meta -and $meta.pid) {{
        $p = Get-Process -Id ([int]$meta.pid) -ErrorAction SilentlyContinue
        if ($p -and $p.ProcessName -match 'godot') {{
            Stop-Process -Id $p.Id -Force -ErrorAction SilentlyContinue
            $stoppedPid = $p.Id
        }}
    }}
    Remove-Item -LiteralPath $runtimeFile -Force -ErrorAction SilentlyContinue
}}
{_ps_emit_json_snippet("@{ ok = $true; stoppedPid = $stoppedPid }")}
"""
            data, used_tr = await self._run_ps_json(
                script, target_device=target_device, lock_key=lock_key, transport=transport
            )
            if live_res is not None:
                data["liveEditorStopped"] = bool(live_res.get("ok"))
            data["transport"] = used_tr
            return data

        if act == "logs":
            lines_n = max(10, min(400, int(tail_lines or 80)))
            script = f"""
$bridgeDir = Join-Path $env:LOCALAPPDATA 'VCPGodotBridge'
$outLog = Join-Path $bridgeDir 'runtime_stdout.log'
$errLog = Join-Path $bridgeDir 'runtime_stderr.log'
$stdout = if (Test-Path -LiteralPath $outLog) {{ (Get-Content -LiteralPath $outLog -Tail {lines_n} -Encoding UTF8 -ErrorAction SilentlyContinue) -join "`n" }} else {{ '' }}
$stderr = if (Test-Path -LiteralPath $errLog) {{ (Get-Content -LiteralPath $errLog -Tail {lines_n} -Encoding UTF8 -ErrorAction SilentlyContinue) -join "`n" }} else {{ '' }}
$runtimeFile = Join-Path $bridgeDir 'runtime.json'
$running = $false
$pidVal = $null
if (Test-Path -LiteralPath $runtimeFile -PathType Leaf) {{
    $meta = Get-Content -Raw -Encoding UTF8 -LiteralPath $runtimeFile | ConvertFrom-Json
    if ($meta -and $meta.pid) {{
        $pidVal = [int]$meta.pid
        $running = [bool](Get-Process -Id $pidVal -ErrorAction SilentlyContinue)
    }}
}}
{_ps_emit_json_snippet("@{ ok = $true; running = $running; pid = $pidVal; stdout = $stdout; stderr = $stderr }")}
"""
            data, used_tr = await self._run_ps_json(
                script, target_device=target_device, lock_key=lock_key, transport=transport
            )
            combined = f"{data.get('stdout') or ''}\n{data.get('stderr') or ''}"
            data["diagnostics"] = _parse_diagnostics(combined)
            data["transport"] = used_tr
            return data

        proj = self._resolve_project_path(project_path)
        if act == "launch_editor":
            script = f"""
{_ps_detect_godot_snippet(self.vcp_client.settings.godot_executable)}
if (-not $godotExe) {{
    {_ps_emit_json_snippet("@{ ok = $false; error = '未找到 Godot 可执行文件。' }")}
    exit 0
}}
$guiExe = $godotExe -replace '_console\\.exe$', '.exe'
if (Test-Path -LiteralPath $guiExe -PathType Leaf) {{ $godotExe = $guiExe }}
$proj = {_ps_single_quote(proj)}
$p = Start-Process -FilePath $godotExe -ArgumentList @('--editor', '--path', $proj) -PassThru
{_ps_emit_json_snippet("@{ ok = $true; pid = $p.Id; executable = $godotExe; projectPath = $proj }")}
"""
            data, used_tr = await self._run_ps_json(
                script, target_device=target_device, lock_key=lock_key, transport=transport
            )
            data["transport"] = used_tr
            return data

        if act == "run_project":
            clean_scene = f"res://{validate_relative_project_path(scene_path)}" if scene_path.strip() else ""
            if not headless:
                live_res = await self._try_live_rpc(
                    "play_scene",
                    {"scene_path": clean_scene} if clean_scene else {},
                    target_device=target_device,
                    lock_key=lock_key,
                    transport=transport,
                )
                if live_res is not None:
                    return live_res
            wait_ms = int(max(0.0, min(15.0, float(wait_seconds or 0.0))) * 1000)
            headless_flag = "$true" if headless else "$false"
            script = f"""
{_ps_detect_godot_snippet(self.vcp_client.settings.godot_executable)}
if (-not $godotExe) {{
    {_ps_emit_json_snippet("@{ ok = $false; error = '未找到 Godot 可执行文件。' }")}
    exit 0
}}
$bridgeDir = Join-Path $env:LOCALAPPDATA 'VCPGodotBridge'
if (-not (Test-Path -LiteralPath $bridgeDir)) {{ New-Item -ItemType Directory -Path $bridgeDir -Force | Out-Null }}
$outLog = Join-Path $bridgeDir 'runtime_stdout.log'
$errLog = Join-Path $bridgeDir 'runtime_stderr.log'
'' | Set-Content -LiteralPath $outLog -Encoding UTF8
'' | Set-Content -LiteralPath $errLog -Encoding UTF8
$argsList = @('--path', {_ps_single_quote(proj)})
if ({headless_flag}) {{ $argsList += '--headless' }}
$sc = {_ps_single_quote(clean_scene)}
if ($sc) {{ $argsList += $sc }}
$p = Start-Process -FilePath $godotExe -ArgumentList $argsList -RedirectStandardOutput $outLog -RedirectStandardError $errLog -PassThru
$meta = @{{ pid = $p.Id; projectPath = {_ps_single_quote(proj)}; scene = $sc; headless = {headless_flag}; startedAt = (Get-Date -Format 'o') }}
[System.IO.File]::WriteAllText((Join-Path $bridgeDir 'runtime.json'), ($meta | ConvertTo-Json), [System.Text.UTF8Encoding]::new($false))
if ({wait_ms} -gt 0) {{ Start-Sleep -Milliseconds {wait_ms} }}
$alive = [bool](Get-Process -Id $p.Id -ErrorAction SilentlyContinue)
$stdout = (Get-Content -LiteralPath $outLog -Tail 40 -Encoding UTF8 -ErrorAction SilentlyContinue) -join "`n"
$stderr = (Get-Content -LiteralPath $errLog -Tail 40 -Encoding UTF8 -ErrorAction SilentlyContinue) -join "`n"
{_ps_emit_json_snippet("@{ ok = $true; pid = $p.Id; running = $alive; headless = " + headless_flag + "; stdout = $stdout; stderr = $stderr }")}
"""
            data, used_tr = await self._run_ps_json(
                script, target_device=target_device, lock_key=lock_key, transport=transport, timeout_seconds=45.0
            )
            combined = f"{data.get('stdout') or ''}\n{data.get('stderr') or ''}"
            data["diagnostics"] = _parse_diagnostics(combined)
            data["transport"] = used_tr
            return data

        raise VcpClientError(
            f"不支持的 runtime action：{action}（支持 launch_editor/run_project/stop/logs/capture_screenshot/eval_script）。"
        )

    async def exec_raw(
        self,
        command: str,
        params: dict[str, Any] | None = None,
        *,
        project_path: str = "",
        prefer_live: bool = True,
        target_device: str = "",
        lock_key: str = "default",
        transport: str = "",
    ) -> dict[str, Any]:
        """高级通用入口：按需将任意命令路由至实时插件或无头 `godot_operations.gd`。"""
        clean_cmd = str(command or "").strip()
        if not clean_cmd:
            raise VcpClientError("缺少 command 参数。")
        if prefer_live:
            live_res = await self._try_live_rpc(
                clean_cmd,
                params or {},
                target_device=target_device,
                lock_key=lock_key,
                transport=transport,
            )
            if live_res is not None:
                return live_res
        return await self._run_headless_op(
            clean_cmd,
            params or {},
            project_path=project_path,
            target_device=target_device,
            lock_key=lock_key,
            transport=transport,
        )
