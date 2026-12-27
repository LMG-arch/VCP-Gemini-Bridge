"""VCP-Gemini-Bridge 配置加载、安全校验、Agent 注册表解析与插件扫描。"""

from __future__ import annotations

from dataclasses import dataclass, field
import json
import os
from pathlib import Path
import re
import secrets
import threading
import time
from typing import Any
from urllib.parse import urlparse


SECRET_NAME = "endpoint.key"
KEY_FORMAT = re.compile(r"[0-9a-f]{64}")
SAFE_NAME = re.compile(r"^[A-Za-z0-9._\-\u4e00-\u9fff]+$")
SAFE_SSH_HOST = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._@:\-]{0,127}$")
VALID_GODOT_TRANSPORTS = frozenset({"auto", "vcp", "ssh"})
VALID_LOG_LEVELS = frozenset({"minimal", "standard", "verbose", "debug"})
DEFAULT_STATE_DIR_NAME = "VCPGeminiBridge"
_CACHE_LOCK = threading.RLock()
_AGENTS_CACHE: dict[tuple[str, str, str, str], tuple[float, tuple[int, int, int], dict[str, Any]]] = {}
_PLUGINS_CACHE: dict[tuple[str, str], tuple[float, tuple[int, int], list[dict[str, Any]]]] = {}
_PERSONA_CACHE: dict[tuple[str, int, int], str] = {}
_CACHE_TTL_SECONDS = 30.0


def _stat_mtime_ns(path: Path | None) -> int:
    if path is None:
        return 0
    try:
        return path.stat().st_mtime_ns
    except OSError:
        return 0


def invalidate_config_caches() -> None:
    """清空角色注册表、插件目录与清洗人设的内存热缓存。"""
    with _CACHE_LOCK:
        _AGENTS_CACHE.clear()
        _PLUGINS_CACHE.clear()
        _PERSONA_CACHE.clear()

# 默认从 vcp-agent-studio 只读继承配置与 Agent 注册表（绝不写回或改动原插件目录）
DEFAULT_STUDIO_SECRETS = Path.home() / ".vcp" / "vcp-studio-secrets.json"
DEFAULT_STUDIO_ROOT = Path.home() / ".gemini" / "config" / "plugins" / "vcp-agent-studio"


class ConfigError(ValueError):
    """可安全返回给本地或远程调用者的配置异常。"""


def _safe_addon_port(raw: Any) -> int:
    try:
        port = int(raw)
        if 1024 <= port <= 65535:
            return port
    except (TypeError, ValueError):
        pass
    return 6505


def _safe_retry_count(raw: Any) -> int:
    try:
        val = int(raw)
        return max(0, min(5, val))
    except (TypeError, ValueError):
        return 2


def _safe_connect_timeout(raw: Any) -> float:
    try:
        val = float(raw)
        return max(1.0, min(30.0, val))
    except (TypeError, ValueError):
        return 5.0


def _safe_log_level(raw: Any) -> str:
    val = str(raw or "verbose").strip().lower()
    return val if val in VALID_LOG_LEVELS else "verbose"


def is_endpoint_allowed(url: str) -> bool:
    """校验后端端点 URL 是否为安全的 HTTPS 或本机回环 HTTP（防 SSRF）。"""
    try:
        parsed = urlparse(str(url or "").strip())
    except ValueError:
        return False
    if parsed.scheme == "https" and bool(parsed.netloc):
        return True
    if parsed.scheme != "http" or not parsed.hostname:
        return False
    host = parsed.hostname.lower()
    if host in {"localhost", "::1", "[::1]"}:
        return True
    return bool(re.fullmatch(r"127(?:\.\d{1,3}){3}", host))


def read_json_safe(path: Path, default: Any = None) -> Any:
    """安全读取 JSON 文件，不存在或损坏时返回默认值。"""
    try:
        if not path.is_file():
            return default
        return json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return default


def default_state_dir() -> Path:
    """返回项目私有状态目录：%LOCALAPPDATA%\\VCPGeminiBridge。"""
    local_app_data = os.environ.get("LOCALAPPDATA")
    if local_app_data:
        return Path(local_app_data) / DEFAULT_STATE_DIR_NAME
    return Path.home() / f".{DEFAULT_STATE_DIR_NAME.lower()}"


def ensure_private_dir(directory: Path) -> Path:
    """创建并校验私有状态目录，拒绝符号链接或重解析点。"""
    directory = directory.expanduser()
    directory.mkdir(parents=True, exist_ok=True)
    if directory.is_symlink():
        raise ConfigError("状态目录不能是符号链接。")
    resolved = directory.resolve(strict=True)
    if not resolved.is_dir():
        raise ConfigError("状态目录路径不是有效文件夹。")
    return resolved


def load_or_create_endpoint_key(state_dir: Path, name: str = SECRET_NAME, *, create: bool = True) -> bytes:
    """读取或首次生成 64 位十六进制端点凭证（bytes）。"""
    ensure_private_dir(state_dir)
    key_path = state_dir / name
    if key_path.exists():
        if key_path.is_symlink() or not key_path.is_file():
            raise ConfigError(f"密钥文件 {name} 状态异常。")
        raw = key_path.read_text(encoding="ascii").strip()
        if not KEY_FORMAT.fullmatch(raw):
            raise ConfigError(f"密钥文件 {name} 格式无效，请停止服务后删除该文件再重新生成。")
        return raw.encode("ascii")

    if not create:
        raise ConfigError(f"尚未生成密钥文件 {name}。")
    generated = secrets.token_hex(32)
    try:
        fd = os.open(str(key_path), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        raw = key_path.read_text(encoding="ascii").strip()
        if not KEY_FORMAT.fullmatch(raw):
            raise ConfigError(f"密钥文件 {name} 格式无效。") from None
        return raw.encode("ascii")
    with os.fdopen(fd, "w", encoding="ascii") as fh:
        fh.write(generated)
    return generated.encode("ascii")


def rotate_endpoint_key(state_dir: Path, name: str = SECRET_NAME) -> bytes:
    """原子轮换 64 位十六进制端点密钥并返回新密钥。"""
    resolved = ensure_private_dir(state_dir)
    target = resolved / name
    if target.exists() and target.is_symlink():
        raise ConfigError(f"密钥文件 {name} 状态异常，拒绝轮换。")
    generated = secrets.token_hex(32)
    tmp_path = resolved / f".{name}.{os.getpid()}.{secrets.token_hex(4)}.tmp"
    fd = os.open(str(tmp_path), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="ascii") as fh:
            fh.write(generated)
        os.replace(tmp_path, target)
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise
    return generated.encode("ascii")


def load_local_bridge_config(state_dir: Path | None = None) -> dict[str, Any]:
    """读取本地覆盖配置文件（脱敏，绝不返回明文 token）。"""
    resolved = state_dir or default_state_dir()
    cfg = read_json_safe(resolved / "config.json", {})
    if not isinstance(cfg, dict):
        cfg = {}
    raw_port = cfg.get("port", 8770)
    try:
        port = int(raw_port)
        if not 1 <= port <= 65535:
            port = 8770
    except (TypeError, ValueError):
        port = 8770
    mount_path = str(cfg.get("mountPath", "/vcp") or "/vcp").strip()
    if not mount_path.startswith("/"):
        mount_path = "/" + mount_path
    return {
        "port": port,
        "mountPath": mount_path,
        "vcpUrl": str(cfg.get("vcpUrl", "") or "").strip(),
        "humanToolUrl": str(cfg.get("humanToolUrl", "") or "").strip(),
        "vcpToolBoxRoot": str(cfg.get("vcpToolBoxRoot", "") or "").strip(),
        "vcpChatRoot": str(cfg.get("vcpChatRoot", "") or "").strip(),
        "studioRoot": str(cfg.get("studioRoot", "") or "").strip(),
        "secretsFile": str(cfg.get("secretsFile", "") or "").strip(),
        "defaultUserName": str(cfg.get("defaultUserName", "") or "").strip(),
        "defaultAgent": str(cfg.get("defaultAgent", "") or "").strip(),
        "defaultTargetDevice": str(cfg.get("defaultTargetDevice", "") or "").strip(),
        "strictDeviceLock": bool(cfg.get("strictDeviceLock", True)),
        "godotTargetDevice": str(cfg.get("godotTargetDevice", "") or "").strip(),
        "godotExecutable": str(cfg.get("godotExecutable", "") or "").strip(),
        "godotProjectsRoot": str(cfg.get("godotProjectsRoot", "") or "").strip(),
        "godotDefaultProject": str(cfg.get("godotDefaultProject", "") or "").strip(),
        "godotTransport": (
            str(cfg.get("godotTransport", "auto") or "auto").strip().lower()
            if str(cfg.get("godotTransport", "auto") or "auto").strip().lower() in VALID_GODOT_TRANSPORTS
            else "auto"
        ),
        "godotSshHost": str(cfg.get("godotSshHost", "") or "").strip(),
        "godotAddonPort": _safe_addon_port(cfg.get("godotAddonPort", 6505)),
        "hasLocalGodotAddonToken": bool(str(cfg.get("godotAddonToken", "") or "").strip()),
        "autoStartService": bool(cfg.get("autoStartService", True)),
        "autoKeepAlive": bool(cfg.get("autoKeepAlive", True)),
        "windowsStartup": bool(cfg.get("windowsStartup", False)),
        "logLevel": _safe_log_level(cfg.get("logLevel", "verbose")),
        "httpRetryCount": _safe_retry_count(cfg.get("httpRetryCount", 2)),
        "httpConnectTimeout": _safe_connect_timeout(cfg.get("httpConnectTimeout", 5.0)),
        "hasLocalMemoryToken": bool(str(cfg.get("memoryToken", "") or "").strip()),
        "hasLocalHumanToolToken": bool(str(cfg.get("humanToolToken", "") or "").strip()),
        "configPath": str(resolved / "config.json"),
    }


def save_local_bridge_config(patch: dict[str, Any], state_dir: Path | None = None) -> dict[str, Any]:
    """校验并原子保存本地覆盖配置到 `%LOCALAPPDATA%\\VCPGeminiBridge\\config.json`。"""
    if not isinstance(patch, dict):
        raise ConfigError("配置载荷必须为 JSON 对象。")
    resolved = ensure_private_dir(state_dir or default_state_dir())
    cfg_path = resolved / "config.json"
    existing = read_json_safe(cfg_path, {})
    next_cfg: dict[str, Any] = dict(existing) if isinstance(existing, dict) else {}

    if "port" in patch and patch["port"] is not None and str(patch["port"]).strip() != "":
        try:
            port = int(patch["port"])
        except (TypeError, ValueError) as exc:
            raise ConfigError("监听端口必须为整数。") from exc
        if not 1 <= port <= 65535:
            raise ConfigError("监听端口必须在 1 到 65535 之间。")
        next_cfg["port"] = port

    if "mountPath" in patch:
        raw_mount = str(patch["mountPath"] or "").strip()
        cleaned = "/" + raw_mount.strip("/")
        if cleaned != "/" and not re.fullmatch(r"(?:/[a-z0-9_-]{1,32})+", cleaned.lower()):
            raise ConfigError("挂载路径仅支持 /vcp 等字母数字路径，或设为 /。")
        next_cfg["mountPath"] = cleaned.lower()

    for url_key in ("vcpUrl", "humanToolUrl"):
        if url_key in patch:
            val = str(patch[url_key] or "").strip().rstrip("/")
            if val and not is_endpoint_allowed(val):
                raise ConfigError(f"{url_key} 仅支持本机回环 HTTP 或 HTTPS 地址。")
            if val:
                next_cfg[url_key] = val
            else:
                next_cfg.pop(url_key, None)

    for text_key in (
        "vcpToolBoxRoot",
        "vcpChatRoot",
        "studioRoot",
        "secretsFile",
        "defaultUserName",
        "godotExecutable",
        "godotProjectsRoot",
        "godotDefaultProject",
    ):
        if text_key in patch:
            val = str(patch[text_key] or "").strip()
            if val:
                next_cfg[text_key] = val
            else:
                next_cfg.pop(text_key, None)

    if "godotTargetDevice" in patch:
        raw_gdev = str(patch["godotTargetDevice"] or "").strip()
        if raw_gdev:
            next_cfg["godotTargetDevice"] = raw_gdev[:80]
        else:
            next_cfg.pop("godotTargetDevice", None)

    if "godotTransport" in patch:
        raw_tr = str(patch["godotTransport"] or "auto").strip().lower()
        if raw_tr not in VALID_GODOT_TRANSPORTS:
            raise ConfigError("godotTransport 仅支持 auto、vcp 或 ssh。")
        next_cfg["godotTransport"] = raw_tr

    if "godotSshHost" in patch:
        raw_ssh = str(patch["godotSshHost"] or "").strip()
        if raw_ssh:
            if not SAFE_SSH_HOST.fullmatch(raw_ssh):
                raise ConfigError("godotSshHost 格式无效（仅允许主机名、IP 或 user@host，禁止特殊符号）。")
            next_cfg["godotSshHost"] = raw_ssh
        else:
            next_cfg.pop("godotSshHost", None)

    if "godotAddonPort" in patch and patch["godotAddonPort"] is not None and str(patch["godotAddonPort"]).strip() != "":
        try:
            addon_port = int(patch["godotAddonPort"])
        except (TypeError, ValueError) as exc:
            raise ConfigError("Godot 实时插件端口必须为整数。") from exc
        if not 1024 <= addon_port <= 65535:
            raise ConfigError("Godot 实时插件端口必须在 1024 到 65535 之间。")
        next_cfg["godotAddonPort"] = addon_port

    if patch.get("clearGodotAddonToken") is True:
        next_cfg.pop("godotAddonToken", None)
    elif isinstance(patch.get("godotAddonToken"), str) and patch["godotAddonToken"].strip():
        next_cfg["godotAddonToken"] = patch["godotAddonToken"].strip()

    if "defaultAgent" in patch:
        raw_agent = str(patch["defaultAgent"] or "").strip()
        if raw_agent:
            next_cfg["defaultAgent"] = sanitize_agent_name(raw_agent)
        else:
            next_cfg.pop("defaultAgent", None)

    if "defaultTargetDevice" in patch:
        raw_dev = str(patch["defaultTargetDevice"] or "").strip()
        if raw_dev:
            next_cfg["defaultTargetDevice"] = raw_dev[:80]
        else:
            next_cfg.pop("defaultTargetDevice", None)

    for bool_key in ("strictDeviceLock", "autoStartService", "autoKeepAlive", "windowsStartup"):
        if bool_key in patch and patch[bool_key] is not None:
            next_cfg[bool_key] = bool(patch[bool_key])

    if "logLevel" in patch and patch["logLevel"] is not None:
        raw_lvl = str(patch["logLevel"] or "").strip().lower()
        if raw_lvl not in VALID_LOG_LEVELS:
            raise ConfigError("logLevel 仅支持 minimal、standard、verbose 或 debug。")
        next_cfg["logLevel"] = raw_lvl

    if "httpRetryCount" in patch and patch["httpRetryCount"] is not None and str(patch["httpRetryCount"]).strip() != "":
        try:
            rc = int(patch["httpRetryCount"])
        except (TypeError, ValueError) as exc:
            raise ConfigError("httpRetryCount 必须为整数。") from exc
        if not 0 <= rc <= 5:
            raise ConfigError("httpRetryCount 必须在 0 到 5 之间。")
        next_cfg["httpRetryCount"] = rc

    if "httpConnectTimeout" in patch and patch["httpConnectTimeout"] is not None and str(patch["httpConnectTimeout"]).strip() != "":
        try:
            ct = float(patch["httpConnectTimeout"])
        except (TypeError, ValueError) as exc:
            raise ConfigError("httpConnectTimeout 必须为数字（秒）。") from exc
        if not 1.0 <= ct <= 30.0:
            raise ConfigError("httpConnectTimeout 必须在 1 到 30 秒之间。")
        next_cfg["httpConnectTimeout"] = round(ct, 1)

    if patch.get("clearMemoryToken") is True:
        next_cfg.pop("memoryToken", None)
    elif isinstance(patch.get("memoryToken"), str) and patch["memoryToken"].strip():
        next_cfg["memoryToken"] = patch["memoryToken"].strip()

    if patch.get("clearHumanToolToken") is True:
        next_cfg.pop("humanToolToken", None)
    elif isinstance(patch.get("humanToolToken"), str) and patch["humanToolToken"].strip():
        next_cfg["humanToolToken"] = patch["humanToolToken"].strip()

    tmp_path = resolved / f".config.{os.getpid()}.{secrets.token_hex(4)}.tmp"
    payload = json.dumps(next_cfg, ensure_ascii=False, indent=2) + "\n"
    try:
        tmp_path.write_text(payload, encoding="utf-8")
        os.replace(tmp_path, cfg_path)
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise
    return load_local_bridge_config(resolved)


@dataclass(frozen=True)
class VcpSettings:
    """VCP-Gemini-Bridge 运行时配置快照（不含敏感输出字符串格式化）。"""

    vcp_url: str = "http://127.0.0.1:6005"
    human_tool_url: str = "http://127.0.0.1:6007"
    memory_token: str = ""
    human_tool_token: str = ""
    vcp_toolbox_root: Path | None = None
    vcp_chat_root: Path | None = None
    studio_root: Path | None = None
    default_user_name: str = "User"
    default_agent: str = ""
    default_target_device: str = ""
    strict_device_lock: bool = True
    godot_target_device: str = ""
    godot_executable: str = ""
    godot_projects_root: str = ""
    godot_default_project: str = ""
    godot_transport: str = "auto"
    godot_ssh_host: str = ""
    godot_addon_port: int = 6505
    godot_addon_token: str = ""
    log_level: str = "verbose"
    http_retry_count: int = 2
    http_connect_timeout: float = 5.0
    state_dir: Path | None = None
    config_sources: tuple[str, ...] = field(default_factory=tuple)

    def public_summary(self) -> dict[str, Any]:
        """返回脱敏后的安全配置摘要（绝不包含任何 token 明文）。"""
        return {
            "vcp_url": self.vcp_url,
            "human_tool_url": self.human_tool_url,
            "has_memory_token": bool(self.memory_token),
            "has_human_tool_token": bool(self.human_tool_token),
            "vcp_toolbox_root": str(self.vcp_toolbox_root) if self.vcp_toolbox_root else "",
            "vcp_chat_root": str(self.vcp_chat_root) if self.vcp_chat_root else "",
            "studio_root": str(self.studio_root) if self.studio_root else "",
            "default_user_name": self.default_user_name,
            "default_agent": self.default_agent,
            "default_target_device": self.default_target_device,
            "strict_device_lock": self.strict_device_lock,
            "godot_target_device": self.godot_target_device,
            "godot_executable": self.godot_executable,
            "godot_projects_root": self.godot_projects_root,
            "godot_default_project": self.godot_default_project,
            "godot_transport": self.godot_transport,
            "godot_ssh_host": self.godot_ssh_host,
            "godot_addon_port": self.godot_addon_port,
            "has_godot_addon_token": bool(self.godot_addon_token),
            "log_level": self.log_level,
            "http_retry_count": self.http_retry_count,
            "http_connect_timeout": self.http_connect_timeout,
            "config_sources": list(self.config_sources),
        }


def load_vcp_settings(
    *,
    state_dir: Path | None = None,
    secrets_file: Path | None = None,
    studio_root: Path | None = None,
) -> VcpSettings:
    """按优先级合并配置：环境变量 / 本地覆盖 config.json / vcp-studio-secrets.json。"""
    resolved_state = state_dir or default_state_dir()
    local_cfg_path = resolved_state / "config.json"
    local_cfg = read_json_safe(local_cfg_path, {}) or {}
    local_secrets_raw = str(local_cfg.get("secretsFile", "") or "").strip()
    local_studio_raw = str(local_cfg.get("studioRoot", "") or "").strip()

    studio_secrets_path = secrets_file or (
        Path(os.environ["VCP_STUDIO_SECRETS"])
        if os.environ.get("VCP_STUDIO_SECRETS")
        else (Path(local_secrets_raw) if local_secrets_raw else DEFAULT_STUDIO_SECRETS)
    )
    resolved_studio_root = studio_root or (
        Path(os.environ["VCP_STUDIO_ROOT"])
        if os.environ.get("VCP_STUDIO_ROOT")
        else (Path(local_studio_raw) if local_studio_raw else DEFAULT_STUDIO_ROOT)
    )

    studio_secrets = read_json_safe(studio_secrets_path, {}) or {}
    registry = read_json_safe(resolved_studio_root / "agents" / "registry.json", {}) or {}

    sources: list[str] = []
    if studio_secrets_path.is_file():
        sources.append(str(studio_secrets_path))
    if local_cfg_path.is_file():
        sources.append(str(local_cfg_path))
    if (resolved_studio_root / "agents" / "registry.json").is_file():
        sources.append(str(resolved_studio_root / "agents" / "registry.json"))

    def pick(env_key: str, local_key: str, studio_key: str, default: str = "") -> str:
        env_val = os.environ.get(env_key, "").strip()
        if env_val:
            return env_val
        local_val = str(local_cfg.get(local_key, "") or "").strip()
        if local_val:
            return local_val
        studio_val = str(studio_secrets.get(studio_key, "") or "").strip()
        if studio_val:
            return studio_val
        return default

    vcp_url = pick("VCP_URL", "vcpUrl", "vcpUrl", "http://127.0.0.1:6005").rstrip("/")
    human_tool_url = pick("VCP_HUMAN_TOOL_URL", "humanToolUrl", "humanToolUrl", "http://127.0.0.1:6007").rstrip("/")
    if not is_endpoint_allowed(vcp_url):
        raise ConfigError(f"不安全的 VCP 主服务地址：{vcp_url}")
    if not is_endpoint_allowed(human_tool_url):
        raise ConfigError(f"不安全的 HumanTool 服务地址：{human_tool_url}")

    memory_token = pick("VCP_MEMORY_TOKEN", "memoryToken", "memoryToken", "")
    human_tool_token = pick("VCP_HUMAN_TOOL_TOKEN", "humanToolToken", "humanToolToken", "")
    toolbox_raw = pick("VCP_TOOLBOX_ROOT", "vcpToolBoxRoot", "vcpToolBoxRoot", "")
    chat_raw = pick("VCP_CHAT_ROOT", "vcpChatRoot", "vcpChatRoot", "")
    default_user = (
        os.environ.get("VCP_DEFAULT_USER", "").strip()
        or str(local_cfg.get("defaultUserName", "") or "").strip()
        or str(registry.get("defaultUserName", "") or "").strip()
        or "User"
    )
    default_agent = (
        os.environ.get("VCP_DEFAULT_AGENT", "").strip()
        or str(local_cfg.get("defaultAgent", "") or "").strip()
    )
    default_target_device = (
        os.environ.get("VCP_DEFAULT_TARGET_DEVICE", "").strip()
        or str(local_cfg.get("defaultTargetDevice", "") or "").strip()
    )
    strict_env = os.environ.get("VCP_STRICT_DEVICE_LOCK", "").strip().lower()
    if strict_env in {"0", "false", "no", "off"}:
        strict_device_lock = False
    elif strict_env in {"1", "true", "yes", "on"}:
        strict_device_lock = True
    else:
        strict_device_lock = bool(local_cfg.get("strictDeviceLock", True))

    godot_target_device = (
        os.environ.get("VCP_GODOT_TARGET_DEVICE", "").strip()
        or str(local_cfg.get("godotTargetDevice", "") or "").strip()
    )
    godot_executable = (
        os.environ.get("VCP_GODOT_EXECUTABLE", "").strip()
        or str(local_cfg.get("godotExecutable", "") or "").strip()
    )
    godot_projects_root = (
        os.environ.get("VCP_GODOT_PROJECTS_ROOT", "").strip()
        or str(local_cfg.get("godotProjectsRoot", "") or "").strip()
    )
    godot_default_project = (
        os.environ.get("VCP_GODOT_DEFAULT_PROJECT", "").strip()
        or str(local_cfg.get("godotDefaultProject", "") or "").strip()
    )
    raw_g_transport = (
        os.environ.get("VCP_GODOT_TRANSPORT", "").strip().lower()
        or str(local_cfg.get("godotTransport", "auto") or "auto").strip().lower()
    )
    godot_transport = raw_g_transport if raw_g_transport in VALID_GODOT_TRANSPORTS else "auto"
    raw_g_ssh = (
        os.environ.get("VCP_GODOT_SSH_HOST", "").strip()
        or str(local_cfg.get("godotSshHost", "") or "").strip()
    )
    godot_ssh_host = raw_g_ssh if (raw_g_ssh and SAFE_SSH_HOST.fullmatch(raw_g_ssh)) else ""
    godot_addon_port = _safe_addon_port(
        os.environ.get("VCP_GODOT_ADDON_PORT", "").strip() or local_cfg.get("godotAddonPort", 6505)
    )
    godot_addon_token = (
        os.environ.get("VCP_GODOT_ADDON_TOKEN", "").strip()
        or str(local_cfg.get("godotAddonToken", "") or "").strip()
    )
    log_level = _safe_log_level(
        os.environ.get("VCP_LOG_LEVEL", "").strip() or local_cfg.get("logLevel", "verbose")
    )
    http_retry_count = _safe_retry_count(
        os.environ.get("VCP_HTTP_RETRY_COUNT", "").strip() or local_cfg.get("httpRetryCount", 2)
    )
    http_connect_timeout = _safe_connect_timeout(
        os.environ.get("VCP_HTTP_CONNECT_TIMEOUT", "").strip() or local_cfg.get("httpConnectTimeout", 5.0)
    )

    return VcpSettings(
        vcp_url=vcp_url,
        human_tool_url=human_tool_url,
        memory_token=memory_token,
        human_tool_token=human_tool_token,
        vcp_toolbox_root=Path(toolbox_raw) if toolbox_raw else None,
        vcp_chat_root=Path(chat_raw) if chat_raw else None,
        studio_root=resolved_studio_root if resolved_studio_root.is_dir() else None,
        default_user_name=default_user,
        default_agent=default_agent,
        default_target_device=default_target_device,
        strict_device_lock=strict_device_lock,
        godot_target_device=godot_target_device,
        godot_executable=godot_executable,
        godot_projects_root=godot_projects_root,
        godot_default_project=godot_default_project,
        godot_transport=godot_transport,
        godot_ssh_host=godot_ssh_host,
        godot_addon_port=godot_addon_port,
        godot_addon_token=godot_addon_token,
        log_level=log_level,
        http_retry_count=http_retry_count,
        http_connect_timeout=http_connect_timeout,
        state_dir=resolved_state,
        config_sources=tuple(sources),
    )


def sanitize_agent_name(raw: str) -> str:
    """校验并返回合法的 Agent 名称，防止路径穿越。"""
    name = str(raw or "").strip()
    if not name or ".." in name or "/" in name or "\\" in name or not SAFE_NAME.fullmatch(name):
        raise ConfigError("Agent 名称包含非法字符或为空。")
    return name


def clean_vcp_persona_text(agent_name: str, raw_text: str) -> str:
    """清洗 VCP Agent 原文中的占位符与 HTML 标签，生成适配网页端 Gemini 的 Markdown 人设。"""
    text = str(raw_text or "").lstrip("\ufeff")
    text = re.sub(r"<---VCP记忆思维区Start--->[\s\S]*?<---VCP记忆思维区End--->", "", text)
    text = re.sub(r"##\s*核心视觉交互协议[\s\S]*?(?=\n##\s|\n我是你的主人|\n————|$)", "", text)
    text = re.sub(r"————工具箱————[\s\S]*?(?=\n##\s*自主学习|\n##\s*运行原则|$)", "", text)
    text = re.sub(r"\{\{[^}]+\}\}", "", text)
    text = re.sub(r"\[\[[^\]]+\]\]", "", text)
    text = re.sub(r"《《[^》]+》》", "", text)
    text = re.sub(r"默认\s*archery\s*:\s*no_reply[。.]?", "", text, flags=re.IGNORECASE)
    text = re.sub(r"archery\s*:\s*(?:「始」)?no_reply(?:「末」)?,?", "", text, flags=re.IGNORECASE)
    text = re.sub(r"<span[^>]*>|</span>", "", text, flags=re.IGNORECASE)
    text = re.sub(r"\n{3,}", "\n\n", text).strip()
    header = (
        f"# {agent_name} — 网页端 Gemini VCP 协作人设\n\n"
        "> 已自动去除 VCP 专属占位符与 HTML 配色标签；请使用干净 Markdown 表达。\n"
        f"> 调用工具契约：主动召唤长期记忆与跨端流水优先调 `vcp_recall_memory(query=..., agent_name=\"{agent_name}\")` 或 `vcp_memory_search(agent_name=\"{agent_name}\", ...)`；"
        f"写/改日记调 `vcp_diary_write(agentName=\"{agent_name}\", ...)`；"
        f"跨端短期流水调 `vcp_onering_read` / `vcp_onering_sync(agentName=\"{agent_name}\", ...)`；"
        f"V工程同库施工调 `vcp_projectforge(agentName=\"{agent_name}\", ...)`；"
        "其他 VCP 工具先用 `vcp_list_tools` / `vcp_get_tool_detail` 查清参数再调 `vcp_call_tool`。\n"
        "> 本轮主动调用过 VCP 工具时，请在回复末尾附精简「> 🔧 VCP 调用实录」小节（工具·命令、状态、关键文件/记录号）。\n\n"
    )
    return header + text + "\n"


def list_available_diaries(settings: VcpSettings) -> list[str]:
    """扫描 VCPToolBox/dailynote 下可用的日记本目录名。"""
    if not settings.vcp_toolbox_root:
        return []
    diary_root = settings.vcp_toolbox_root / "dailynote"
    if not diary_root.is_dir():
        return []
    names = [
        entry.name
        for entry in diary_root.iterdir()
        if entry.is_dir() and not entry.name.startswith(".") and entry.name.strip() == entry.name
    ]
    return sorted(names)


def load_agents(settings: VcpSettings, *, use_cache: bool = True) -> dict[str, Any]:
    """加载已配置 Agent 与 VCPToolBox/Agent/*.txt 发现的未导入 Agent（带 mtime + TTL 热缓存）。"""
    cache_key = (
        str(settings.studio_root or ""),
        str(settings.vcp_toolbox_root or ""),
        settings.default_user_name,
        settings.default_agent,
    )
    reg_path = settings.studio_root / "agents" / "registry.json" if settings.studio_root else None
    agent_dir = settings.vcp_toolbox_root / "Agent" if settings.vcp_toolbox_root else None
    diary_dir = settings.vcp_toolbox_root / "dailynote" if settings.vcp_toolbox_root else None
    sig = (_stat_mtime_ns(reg_path), _stat_mtime_ns(agent_dir), _stat_mtime_ns(diary_dir))
    now = time.monotonic()

    if use_cache:
        with _CACHE_LOCK:
            cached = _AGENTS_CACHE.get(cache_key)
            if cached and cached[1] == sig and (now - cached[0]) < _CACHE_TTL_SECONDS:
                data = cached[2]
                return {
                    "activeAgent": data["activeAgent"],
                    "defaultUserName": data["defaultUserName"],
                    "agents": list(data["agents"]),
                    "agentsByName": dict(data["agentsByName"]),
                }

    registry: dict[str, Any] = {}
    if reg_path:
        registry = read_json_safe(reg_path, {}) or {}

    configured_raw = registry.get("agents") if isinstance(registry.get("agents"), list) else []
    agents_by_name: dict[str, dict[str, Any]] = {}
    for item in configured_raw:
        if isinstance(item, dict) and isinstance(item.get("name"), str) and item["name"].strip():
            name = item["name"].strip()
            agents_by_name[name] = {**item, "name": name, "configured": True}

    all_diaries = set(list_available_diaries(settings))
    if agent_dir and agent_dir.is_dir():
        for txt_file in sorted(agent_dir.glob("*.txt")):
            name = txt_file.stem
            if not name or name.startswith(("Dream", "Tag")) or name in agents_by_name:
                continue
            default_diaries = [
                d for d in (name, f"{name}的知识", "公共的知识", "公共的日常") if d in all_diaries
            ]
            agents_by_name[name] = {
                "id": name.lower(),
                "name": name,
                "title": "VCP Agent（来自 VCPToolBox/Agent）",
                "maid": name,
                "diaries": default_diaries,
                "oneRingEnabled": True,
                "autoOneRingSync": True,
                "passiveRecallEnabled": True,
                "passiveRecallK": 5,
                "autoDiaryEnabled": True,
                "oneRingReadLimit": 8,
                "defaultK": 5,
                "defaultAssociate": True,
                "nativeRagBridgeEnabled": False,
                "vcpSourceFile": str(txt_file),
                "configured": False,
            }

    active_agent = (
        settings.default_agent
        if settings.default_agent and settings.default_agent in agents_by_name
        else str(registry.get("activeAgent", "") or "").strip()
    )
    if not active_agent and settings.default_agent:
        active_agent = settings.default_agent
    default_user_name = (
        settings.default_user_name
        if settings.default_user_name and settings.default_user_name != "User"
        else str(registry.get("defaultUserName", "") or "").strip() or settings.default_user_name or "User"
    )
    result = {
        "activeAgent": active_agent,
        "defaultUserName": default_user_name,
        "agents": list(agents_by_name.values()),
        "agentsByName": agents_by_name,
    }
    if use_cache:
        with _CACHE_LOCK:
            if len(_AGENTS_CACHE) > 16:
                _AGENTS_CACHE.clear()
            _AGENTS_CACHE[cache_key] = (now, sig, result)
    return {
        "activeAgent": result["activeAgent"],
        "defaultUserName": result["defaultUserName"],
        "agents": list(result["agents"]),
        "agentsByName": dict(result["agentsByName"]),
    }


def read_agent_persona(settings: VcpSettings, agent_entry: dict[str, Any]) -> str:
    """优先读取 vcp-agent-studio 精修人设，不存在时回退读取并清洗 Agent/<name>.txt（带文件指纹缓存）。"""
    name = agent_entry["name"]
    if settings.studio_root and agent_entry.get("personaFile"):
        persona_path = settings.studio_root / "agents" / Path(str(agent_entry["personaFile"])).name
        if persona_path.is_file():
            try:
                st = persona_path.stat()
                pkey = (str(persona_path), st.st_mtime_ns, st.st_size)
                with _CACHE_LOCK:
                    if pkey in _PERSONA_CACHE:
                        return _PERSONA_CACHE[pkey]
                content = persona_path.read_text(encoding="utf-8").strip()
                if content:
                    with _CACHE_LOCK:
                        if len(_PERSONA_CACHE) >= 64:
                            _PERSONA_CACHE.clear()
                        _PERSONA_CACHE[pkey] = content
                    return content
            except OSError:
                pass

    candidates: list[Path] = []
    if agent_entry.get("vcpSourceFile"):
        candidates.append(Path(str(agent_entry["vcpSourceFile"])))
    if settings.vcp_toolbox_root:
        candidates.append(settings.vcp_toolbox_root / "Agent" / f"{name}.txt")

    for src in candidates:
        if src.is_file():
            try:
                st = src.stat()
                pkey = (f"{name}:{src}", st.st_mtime_ns, st.st_size)
                with _CACHE_LOCK:
                    if pkey in _PERSONA_CACHE:
                        return _PERSONA_CACHE[pkey]
                cleaned = clean_vcp_persona_text(name, src.read_text(encoding="utf-8")).strip()
                with _CACHE_LOCK:
                    if len(_PERSONA_CACHE) >= 64:
                        _PERSONA_CACHE.clear()
                    _PERSONA_CACHE[pkey] = cleaned
                return cleaned
            except OSError:
                continue
    return ""


def _parse_plugin_manifest(folder: Path, *, origin: str) -> dict[str, Any] | None:
    """解析单个 VCP 插件目录的 plugin-manifest.json。"""
    if not folder.is_dir() or folder.name.startswith(".") or folder.name.endswith(".block"):
        return None
    if (folder / ".block").exists():
        return None
    manifest_path = folder / "plugin-manifest.json"
    if not manifest_path.is_file():
        return None
    manifest = read_json_safe(manifest_path)
    if not isinstance(manifest, dict):
        return None
    name = str(manifest.get("name") or folder.name).strip()
    if not name:
        return None

    plugin_type = str(manifest.get("pluginType") or "").strip()
    capabilities = manifest.get("capabilities") if isinstance(manifest.get("capabilities"), dict) else {}
    invocations = capabilities.get("invocationCommands")
    commands: list[dict[str, Any]] = []
    if isinstance(invocations, list):
        for cmd in invocations:
            if not isinstance(cmd, dict):
                continue
            cmd_name = str(cmd.get("command") or cmd.get("commandIdentifier") or "").strip()
            commands.append({
                "command": cmd_name,
                "commandIdentifier": str(cmd.get("commandIdentifier") or cmd_name).strip(),
                "description": str(cmd.get("description") or "").strip(),
                "parameters": cmd.get("parameters") if isinstance(cmd.get("parameters"), list) else [],
                "example": str(cmd.get("example") or "").strip(),
            })

    return {
        "name": name,
        "folder": folder.name,
        "displayName": str(manifest.get("displayName") or name).strip(),
        "description": str(manifest.get("description") or "").strip(),
        "version": str(manifest.get("version") or "1.0.0").strip(),
        "pluginType": plugin_type,
        "origin": origin,
        "requiresVcpChat": origin == "distributed",
        "callable": bool(commands) and plugin_type in {"synchronous", "asynchronous", "hybridservice"},
        "commands": commands,
        "commandNames": [c["commandIdentifier"] or c["command"] for c in commands if (c["commandIdentifier"] or c["command"])],
        "hasJev": isinstance(manifest.get("jev"), dict),
    }


def scan_vcp_plugins(settings: VcpSettings, *, use_cache: bool = True) -> list[dict[str, Any]]:
    """合并扫描 VCPToolBox/Plugin 与 VCPChat/VCPDistributedServer/Plugin 下已启用的插件清单（带 TTL 缓存）。"""
    toolbox_plugin_dir = settings.vcp_toolbox_root / "Plugin" if settings.vcp_toolbox_root else None
    chat_plugin_dir = settings.vcp_chat_root / "VCPDistributedServer" / "Plugin" if settings.vcp_chat_root else None
    cache_key = (str(toolbox_plugin_dir or ""), str(chat_plugin_dir or ""))
    sig = (_stat_mtime_ns(toolbox_plugin_dir), _stat_mtime_ns(chat_plugin_dir))
    now = time.monotonic()

    if use_cache:
        with _CACHE_LOCK:
            cached = _PLUGINS_CACHE.get(cache_key)
            if cached and cached[1] == sig and (now - cached[0]) < _CACHE_TTL_SECONDS:
                return list(cached[2])

    roots: list[tuple[Path, str]] = []
    if toolbox_plugin_dir:
        roots.append((toolbox_plugin_dir, "toolbox"))
    if chat_plugin_dir:
        roots.append((chat_plugin_dir, "distributed"))

    plugins: list[dict[str, Any]] = []
    seen_names: set[str] = set()
    for plugin_root, origin in roots:
        if not plugin_root.is_dir():
            continue
        for folder in sorted(plugin_root.iterdir(), key=lambda p: p.name.lower()):
            entry = _parse_plugin_manifest(folder, origin=origin)
            if entry is None:
                continue
            key = entry["name"].lower()
            if key in seen_names:
                continue
            seen_names.add(key)
            plugins.append(entry)

    plugins.sort(key=lambda item: item["name"].lower())
    if use_cache:
        with _CACHE_LOCK:
            if len(_PLUGINS_CACHE) > 16:
                _PLUGINS_CACHE.clear()
            _PLUGINS_CACHE[cache_key] = (now, sig, plugins)
    return list(plugins)
