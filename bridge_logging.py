"""VCP-Gemini-Bridge 统一结构化日志、增强脱敏、全链路追踪与连接指标模块。"""

from __future__ import annotations

from collections import deque
from contextvars import ContextVar
from datetime import datetime
import json
from pathlib import Path
import re
import secrets
import threading
import time
from typing import Any


CALL_LOG_FILE_NAME = "mcp-call-logs.jsonl"
EVENT_LOG_FILE_NAME = "bridge-events.jsonl"
CALL_LOG_MAX_BYTES = 4 * 1024 * 1024
CALL_LOG_KEEP_LINES = 1500
EVENT_LOG_MAX_BYTES = 2 * 1024 * 1024
EVENT_LOG_KEEP_LINES = 1200
VALID_LOG_LEVELS = frozenset({"minimal", "standard", "verbose", "debug"})

SENSITIVE_KEY_RE = re.compile(
    r"(token|secret|password|passwd|api_?key|authorization|cookie|set-cookie|endpoint\.?key|private_?key|addon_?token)",
    re.I,
)
BEARER_RE = re.compile(r"(Bearer\s+)[A-Za-z0-9._\-+/=]{8,}", re.I)
DATA_IMAGE_RE = re.compile(r"^data:image/([A-Za-z0-9.+-]+);base64,([A-Za-z0-9+/=\r\n]{200,})$", re.I)
LONG_BASE64_RE = re.compile(r"^[A-Za-z0-9+/=]{1200,}$")
HEX_KEY_64_RE = re.compile(r"(/mcp/)[0-9a-f]{64}\b", re.I)

_LOG_PROFILES: dict[str, dict[str, int]] = {
    "minimal": {"arg_str": 240, "res_str": 360, "depth": 3, "max_keys": 16, "max_items": 10},
    "standard": {"arg_str": 800, "res_str": 1600, "depth": 4, "max_keys": 32, "max_items": 20},
    "verbose": {"arg_str": 2000, "res_str": 4800, "depth": 6, "max_keys": 60, "max_items": 40},
    "debug": {"arg_str": 4000, "res_str": 9600, "depth": 7, "max_keys": 100, "max_items": 80},
}

_LEVEL_RANK = {"debug": 10, "info": 20, "success": 20, "warn": 30, "error": 40}

_TRACE_ID_VAR: ContextVar[str] = ContextVar("vcp_trace_id", default="")
_TRACE_CONTEXT_VAR: ContextVar[dict[str, Any] | None] = ContextVar("vcp_trace_context", default=None)

_WRITE_LOCK = threading.Lock()
_WRITE_COUNTERS: dict[str, int] = {}
_CHECK_ROTATE_EVERY = 32


def normalize_log_level(raw: Any, default: str = "verbose") -> str:
    """规范化日志详细级别（minimal/standard/verbose/debug）。"""
    val = str(raw or "").strip().lower()
    if val in VALID_LOG_LEVELS:
        return val
    return default if default in VALID_LOG_LEVELS else "verbose"


def get_log_profile(level: str = "verbose") -> dict[str, int]:
    """返回指定日志级别对应的截断与展开预算。"""
    return _LOG_PROFILES[normalize_log_level(level)]


def should_emit_event(configured_level: str, event_level: str) -> bool:
    """判断指定级别的运行事件在当前配置下是否需要落盘。"""
    cfg = normalize_log_level(configured_level)
    evt = str(event_level or "info").strip().lower()
    if evt == "debug":
        return cfg == "debug"
    if cfg == "minimal":
        return _LEVEL_RANK.get(evt, 20) >= 30
    return True


def new_trace_id(prefix: str = "tr") -> str:
    """生成轻量短追踪 ID，串联单次 MCP 调用与全部下游 HTTP/重试/设备路由事件。"""
    ts = int(time.time() * 1000) % 10_000_000
    return f"{prefix}-{ts:07d}-{secrets.token_hex(3)}"


def get_current_trace_id() -> str:
    return _TRACE_ID_VAR.get()


def start_trace(trace_id: str | None = None) -> tuple[Any, Any, dict[str, Any]]:
    """开启当前异步任务的全链路追踪上下文，返回重置 token 与上下文引用。"""
    tid = trace_id or new_trace_id("tr")
    ctx: dict[str, Any] = {
        "traceId": tid,
        "startedAt": time.perf_counter(),
        "attempts": [],
        "timings": {},
        "targetDevice": "",
        "deviceSource": "",
        "transport": "",
        "retryCount": 0,
    }
    tok_id = _TRACE_ID_VAR.set(tid)
    tok_ctx = _TRACE_CONTEXT_VAR.set(ctx)
    return tok_id, tok_ctx, ctx


def finish_trace(tok_id: Any, tok_ctx: Any) -> None:
    _TRACE_CONTEXT_VAR.reset(tok_ctx)
    _TRACE_ID_VAR.reset(tok_id)


def get_trace_context() -> dict[str, Any] | None:
    return _TRACE_CONTEXT_VAR.get()


def record_trace_attempt(
    *,
    service: str,
    target_url: str = "",
    attempt: int = 1,
    duration_ms: int = 0,
    status_code: int | None = None,
    ok: bool = True,
    error: str = "",
    retry_reason: str = "",
    target_device: str = "",
    device_source: str = "",
    transport: str = "",
) -> None:
    """向当前 trace 上下文追加一条下游调用尝试轨迹（脱敏、限制条数）。"""
    ctx = _TRACE_CONTEXT_VAR.get()
    if ctx is None:
        return
    if target_device and not ctx.get("targetDevice"):
        ctx["targetDevice"] = target_device
    if device_source and not ctx.get("deviceSource"):
        ctx["deviceSource"] = device_source
    if transport:
        ctx["transport"] = transport
    if attempt > 1:
        ctx["retryCount"] = int(ctx.get("retryCount") or 0) + 1
    attempts = ctx.get("attempts")
    if isinstance(attempts, list) and len(attempts) < 20:
        safe_url = HEX_KEY_64_RE.sub(r"\1[REDACTED]", str(target_url or ""))
        item: dict[str, Any] = {
            "service": service,
            "attempt": attempt,
            "durationMs": duration_ms,
            "ok": ok,
        }
        if safe_url:
            item["url"] = safe_url[:180]
        if status_code is not None:
            item["httpStatus"] = status_code
        if target_device:
            item["targetDevice"] = target_device
        if device_source:
            item["deviceSource"] = device_source
        if transport:
            item["transport"] = transport
        if retry_reason:
            item["retryReason"] = retry_reason[:160]
        if error:
            item["error"] = redact_string(error, max_str=260)
        attempts.append(item)


def record_trace_timing(phase: str, elapsed_ms: int) -> None:
    """记录单个执行阶段耗时（ms），同名阶段累加。"""
    ctx = _TRACE_CONTEXT_VAR.get()
    if ctx is None:
        return
    timings = ctx.get("timings")
    if isinstance(timings, dict):
        timings[phase] = int(timings.get(phase) or 0) + max(0, int(elapsed_ms))


def redact_string(text: str, *, max_str: int = 1600) -> str:
    """脱敏字符串中的 Bearer Token、端点密钥与超大 base64 图像载荷。"""
    s = str(text or "")
    m_img = DATA_IMAGE_RE.match(s.strip())
    if m_img:
        approx_kb = max(1, (len(m_img.group(2)) * 3) // 4 // 1024)
        return f"[base64 image/{m_img.group(1)} · 约 {approx_kb} KB]"
    if len(s) >= 1200 and LONG_BASE64_RE.match(s.strip()):
        approx_kb = max(1, (len(s.strip()) * 3) // 4 // 1024)
        return f"[base64 binary · 约 {approx_kb} KB]"
    s = BEARER_RE.sub(r"\1[REDACTED]", s)
    s = HEX_KEY_64_RE.sub(r"\1[REDACTED]", s)
    if len(s) <= max_str:
        return s
    return f"{s[:max_str]}…(共{len(s)}字)"


def redact_value(
    value: Any,
    *,
    max_str: int = 1600,
    max_depth: int = 5,
    max_keys: int = 40,
    max_items: int = 25,
    _depth: int = 0,
) -> Any:
    """递归脱敏入参/返回值中的密钥字段，折叠大体积 base64 图像并限制单值长度。"""
    if _depth >= max_depth:
        return "…"
    if isinstance(value, dict):
        cleaned: dict[str, Any] = {}
        for idx, (k, v) in enumerate(value.items()):
            if idx >= max_keys:
                cleaned["__truncated__"] = f"共 {len(value)} 项"
                break
            key_str = str(k)
            if SENSITIVE_KEY_RE.search(key_str):
                cleaned[key_str] = "[REDACTED]"
            elif key_str.lower() in {"image", "imagedata", "screenshotbase64", "base64", "data"} and isinstance(v, str) and len(v) > 512:
                approx_kb = max(1, (len(v) * 3) // 4 // 1024)
                cleaned[key_str] = f"[base64 payload · 约 {approx_kb} KB]"
            else:
                cleaned[key_str] = redact_value(
                    v,
                    max_str=max_str,
                    max_depth=max_depth,
                    max_keys=max_keys,
                    max_items=max_items,
                    _depth=_depth + 1,
                )
        return cleaned
    if isinstance(value, list):
        items = [
            redact_value(
                item,
                max_str=max_str,
                max_depth=max_depth,
                max_keys=max_keys,
                max_items=max_items,
                _depth=_depth + 1,
            )
            for item in value[:max_items]
        ]
        if len(value) > max_items:
            items.append(f"... 共 {len(value)} 项")
        return items
    if isinstance(value, str):
        return redact_string(value, max_str=max_str)
    if isinstance(value, (bytes, bytearray)):
        return f"[bytes · {len(value)} B]"
    return value


def estimate_json_bytes(value: Any) -> int:
    """估算任意对象的序列化 UTF-8 字节大小（用于诊断大载荷延迟）。"""
    if value is None:
        return 0
    if isinstance(value, str):
        return len(value.encode("utf-8", errors="ignore"))
    if isinstance(value, (bytes, bytearray)):
        return len(value)
    try:
        return len(json.dumps(value, ensure_ascii=False).encode("utf-8", errors="ignore"))
    except (TypeError, ValueError):
        return 0


def append_jsonl_record(
    state_dir: Path,
    file_name: str,
    entry: dict[str, Any],
    *,
    max_bytes: int,
    keep_lines: int,
) -> None:
    """线程安全地追加 JSONL 记录，按写入计数延迟检查滚动以降低磁盘 stat 开销。"""
    log_path = state_dir / file_name
    line = json.dumps(entry, ensure_ascii=False) + "\n"
    key = str(log_path)
    try:
        with _WRITE_LOCK:
            state_dir.mkdir(parents=True, exist_ok=True)
            cnt = _WRITE_COUNTERS.get(key, 0) + 1
            _WRITE_COUNTERS[key] = cnt
            if cnt == 1 or cnt % _CHECK_ROTATE_EVERY == 0:
                if log_path.exists() and not log_path.is_symlink() and log_path.stat().st_size > max_bytes:
                    tail_lines = log_path.read_text(encoding="utf-8", errors="replace").splitlines()[-keep_lines:]
                    log_path.write_text("\n".join(tail_lines) + ("\n" if tail_lines else ""), encoding="utf-8")
            if not log_path.is_symlink():
                with log_path.open("a", encoding="utf-8") as fh:
                    fh.write(line)
    except OSError:
        pass


def append_bridge_event(
    state_dir: Path | None,
    *,
    level: str,
    module: str,
    message: str,
    trace_id: str = "",
    detail: dict[str, Any] | None = None,
    configured_level: str = "verbose",
) -> dict[str, Any] | None:
    """记录一条结构化运行事件到 `bridge-events.jsonl`（自动脱敏与级别过滤）。"""
    if not should_emit_event(configured_level, level):
        return None
    now_dt = datetime.now().astimezone()
    tid = trace_id or get_current_trace_id()
    profile = get_log_profile(configured_level)
    entry: dict[str, Any] = {
        "id": f"evt-{int(now_dt.timestamp() * 1000)}-{secrets.token_hex(3)}",
        "ts": now_dt.isoformat(timespec="milliseconds"),
        "time": now_dt.strftime("%H:%M:%S"),
        "source": "event",
        "sourceLabel": f"事件·{module}",
        "module": str(module or "bridge"),
        "level": str(level or "info").lower(),
        "status": "failure" if level == "error" else ("success" if level == "success" else ("warn" if level == "warn" else "info")),
        "traceId": tid,
        "summary": redact_string(message, max_str=500),
    }
    if detail:
        entry["detail"] = redact_value(
            detail,
            max_str=profile["arg_str"],
            max_depth=profile["depth"],
            max_keys=profile["max_keys"],
            max_items=profile["max_items"],
        )
    if state_dir is not None:
        append_jsonl_record(
            state_dir,
            EVENT_LOG_FILE_NAME,
            entry,
            max_bytes=EVENT_LOG_MAX_BYTES,
            keep_lines=EVENT_LOG_KEEP_LINES,
        )
    return entry


def read_jsonl_tail(log_path: Path, *, max_read: int = 400) -> list[dict[str, Any]]:
    """安全读取 JSONL 文件末尾若干条有效对象记录。"""
    try:
        if not log_path.is_file() or log_path.is_symlink():
            return []
        lines = log_path.read_text(encoding="utf-8", errors="replace").splitlines()[-max_read:]
    except OSError:
        return []
    entries: list[dict[str, Any]] = []
    for line in lines:
        line = line.strip()
        if not line:
            continue
        try:
            item = json.loads(line)
        except ValueError:
            continue
        if isinstance(item, dict):
            entries.append(item)
    return entries


def count_jsonl_lines(log_path: Path) -> int:
    """快速字节扫描统计 JSONL 文件行数。"""
    try:
        if not log_path.is_file() or log_path.is_symlink():
            return 0
        with log_path.open("rb") as fh:
            return sum(chunk.count(b"\n") for chunk in iter(lambda: fh.read(65536), b""))
    except OSError:
        return 0


class BridgeMetrics:
    """线程安全连接与延迟指标聚合器（用于总览健康条、慢请求诊断与稳定性观测）。"""

    def __init__(self, *, sample_window: int = 200) -> None:
        self._lock = threading.Lock()
        self._started_at = time.monotonic()
        self._samples: deque[int] = deque(maxlen=sample_window)
        self._total = 0
        self._success = 0
        self._failure = 0
        self._retries = 0
        self._last_ms = 0
        self._last_error = ""
        self._last_error_at = ""
        self._by_service: dict[str, dict[str, Any]] = {}

    def record(
        self,
        service: str,
        duration_ms: int,
        *,
        ok: bool,
        retries: int = 0,
        error: str = "",
    ) -> None:
        dur = max(0, int(duration_ms))
        now_str = datetime.now().astimezone().strftime("%m-%d %H:%M:%S")
        err_safe = redact_string(error, max_str=220) if error else ""
        with self._lock:
            self._total += 1
            self._last_ms = dur
            self._samples.append(dur)
            self._retries += max(0, int(retries))
            if ok:
                self._success += 1
            else:
                self._failure += 1
                self._last_error = err_safe
                self._last_error_at = now_str

            bucket = self._by_service.get(service)
            if bucket is None:
                bucket = {
                    "total": 0,
                    "success": 0,
                    "failure": 0,
                    "retries": 0,
                    "lastMs": 0,
                    "totalMs": 0,
                    "maxMs": 0,
                }
                self._by_service[service] = bucket
            bucket["total"] += 1
            bucket["lastMs"] = dur
            bucket["totalMs"] += dur
            bucket["maxMs"] = max(bucket["maxMs"], dur)
            bucket["retries"] += max(0, int(retries))
            if ok:
                bucket["success"] += 1
            else:
                bucket["failure"] += 1

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            samples = sorted(self._samples)
            avg_ms = int(sum(samples) / len(samples)) if samples else 0
            p95_ms = samples[min(len(samples) - 1, int(len(samples) * 0.95))] if samples else 0
            rate = round((self._success / self._total) * 100.0, 1) if self._total else 100.0
            services_out: dict[str, Any] = {}
            for svc, b in self._by_service.items():
                services_out[svc] = {
                    "total": b["total"],
                    "success": b["success"],
                    "failure": b["failure"],
                    "retries": b["retries"],
                    "lastMs": b["lastMs"],
                    "avgMs": int(b["totalMs"] / b["total"]) if b["total"] else 0,
                    "maxMs": b["maxMs"],
                }
            return {
                "uptimeSeconds": int(time.monotonic() - self._started_at),
                "totalRequests": self._total,
                "successCount": self._success,
                "failureCount": self._failure,
                "retryCount": self._retries,
                "successRate": rate,
                "lastMs": self._last_ms,
                "avgMs": avg_ms,
                "p95Ms": p95_ms,
                "lastError": self._last_error or None,
                "lastErrorAt": self._last_error_at or None,
                "byService": services_out,
            }
