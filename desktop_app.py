"""VCP-Gemini-Bridge 桌面端控制设置中心启动器（Edge/Chrome 原生独立应用窗口模式）。"""

from __future__ import annotations

import argparse
import os
from pathlib import Path
import socket
import subprocess
import sys
import threading
import time
import webbrowser

import uvicorn

from desktop_server import DEFAULT_UI_PORT, DesktopBridgeManager, PROJECT_ROOT, build_desktop_app
from vcp_config import default_state_dir


DESKTOP_PROFILE_DIR = PROJECT_ROOT / ".desktop-profile"


def _find_chromium_app_browser() -> Path | None:
    """优先查找本机 Microsoft Edge 或 Google Chrome 用于无地址栏独立桌面窗口。"""
    candidates = [
        Path(os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)")) / "Microsoft" / "Edge" / "Application" / "msedge.exe",
        Path(os.environ.get("ProgramFiles", r"C:\Program Files")) / "Microsoft" / "Edge" / "Application" / "msedge.exe",
        Path(os.environ.get("ProgramFiles", r"C:\Program Files")) / "Google" / "Chrome" / "Application" / "chrome.exe",
        Path(os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)")) / "Google" / "Chrome" / "Application" / "chrome.exe",
        Path(os.environ.get("LOCALAPPDATA", "")) / "Google" / "Chrome" / "Application" / "chrome.exe",
    ]
    for path in candidates:
        if path.is_file():
            return path
    return None


def _is_port_listening(port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.settimeout(0.4)
        return sock.connect_ex(("127.0.0.1", port)) == 0


def _ensure_stdio_streams(state_dir: Path) -> None:
    """在 pythonw.exe 无控制台环境下补全标准输出/错误流，避免 uvicorn 等组件访问 None 崩溃。"""
    if sys.stdout is not None and sys.stderr is not None:
        return
    try:
        logs_dir = state_dir / "logs"
        logs_dir.mkdir(parents=True, exist_ok=True)
        log_file = logs_dir / "desktop-app.log"
        if log_file.is_file() and log_file.stat().st_size > 2 * 1024 * 1024:
            backup = logs_dir / "desktop-app.log.bak"
            if backup.is_file():
                backup.unlink()
            log_file.replace(backup)
        stream = open(log_file, "a", encoding="utf-8", buffering=1)
    except OSError:
        stream = open(os.devnull, "w", encoding="utf-8")
    if sys.stdout is None:
        sys.stdout = stream
    if sys.stderr is None:
        sys.stderr = stream


def open_desktop_window(url: str) -> None:
    """以独立无地址栏桌面窗体打开控制中心；找不到 Edge/Chrome 时回退默认浏览器。"""
    browser = _find_chromium_app_browser()
    if browser:
        DESKTOP_PROFILE_DIR.mkdir(parents=True, exist_ok=True)
        flags = getattr(subprocess, "DETACHED_PROCESS", 0) | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
        subprocess.Popen(
            [
                str(browser),
                f"--app={url}",
                "--window-size=1160,780",
                f"--user-data-dir={DESKTOP_PROFILE_DIR}",
                "--no-first-run",
                "--no-default-browser-check",
            ],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            close_fds=True,
            creationflags=flags,
        )
        return
    webbrowser.open(url)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="VCP-Gemini-Bridge 桌面端控制设置中心")
    parser.add_argument("--ui-port", type=int, default=DEFAULT_UI_PORT, help=f"控制中心本地端口（默认 {DEFAULT_UI_PORT}）")
    parser.add_argument("--state-dir", type=Path, help="覆盖状态目录（默认 %%LOCALAPPDATA%%\\VCPGeminiBridge）")
    parser.add_argument("--no-window", action="store_true", help="仅运行本地控制后端，不自动弹出桌面窗口")
    args = parser.parse_args(argv)

    state_dir = args.state_dir or default_state_dir()
    _ensure_stdio_streams(state_dir)

    url = f"http://127.0.0.1:{args.ui_port}/"
    if _is_port_listening(args.ui_port):
        if not args.no_window:
            open_desktop_window(url)
        return 0

    manager = DesktopBridgeManager(state_dir=state_dir)
    server_ref: dict[str, uvicorn.Server] = {}

    def request_shutdown() -> None:
        instance = server_ref.get("server")
        if instance is not None:
            instance.should_exit = True

    app, _ = build_desktop_app(
        manager,
        ui_port=args.ui_port,
        shutdown_cb=request_shutdown,
        enable_watchdog=True,
    )

    config = uvicorn.Config(
        app,
        host="127.0.0.1",
        port=args.ui_port,
        access_log=False,
        log_config=None,
        log_level="warning",
        use_colors=False,
        proxy_headers=False,
        ws="none",
    )
    server = uvicorn.Server(config)
    server_ref["server"] = server

    if not args.no_window:
        def _launch_when_ready() -> None:
            deadline = time.monotonic() + 8.0
            while time.monotonic() < deadline:
                if _is_port_listening(args.ui_port):
                    open_desktop_window(url)
                    return
                time.sleep(0.15)

        threading.Thread(target=_launch_when_ready, daemon=True).start()

    server.run()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
