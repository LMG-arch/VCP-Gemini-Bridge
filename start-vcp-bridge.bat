@echo off
chcp 65001 >nul
setlocal
cd /d "%~dp0"

set "PORT=8770"
set "MOUNT_PATH=/vcp"
set "TS=C:\Program Files\Tailscale\tailscale.exe"
if not exist "%TS%" set "TS=tailscale.exe"

if not exist ".venv\Scripts\python.exe" (
  echo [错误] 未检测到虚拟环境 .venv，请先双击运行 setup.bat 完成安装。
  pause >nul
  exit /b 1
)

for /f "usebackq delims=" %%H in (`powershell -NoProfile -Command "$ts='%TS%'; try { ((& $ts status --json) | ConvertFrom-Json).Self.DNSName.TrimEnd('.').ToLowerInvariant() } catch { '' }"`) do set "HOST=%%H"
if "%HOST%"=="" (
  echo [错误] 无法获取本机 Tailscale 主机名，请确认 Tailscale 已登录并开启 MagicDNS。
  pause >nul
  exit /b 1
)

echo [1/3] 正在复制连接地址到剪贴板...
".venv\Scripts\python.exe" server.py --port %PORT% --mount-path "%MOUNT_PATH%" --public-host "%HOST%" --copy-url
if errorlevel 1 (
  echo [错误] 复制连接地址失败。
  pause >nul
  exit /b 1
)

echo [2/3] 正在挂载 Tailscale Funnel (https://%HOST%%MOUNT_PATH% -> 127.0.0.1:%PORT%)...
echo       注：使用 --set-path=%MOUNT_PATH%，不会影响根路径 (/) 下的其他服务。
"%TS%" funnel --bg --https=443 --set-path=%MOUNT_PATH% http://127.0.0.1:%PORT%

echo [3/3] 正在启动 VCP-Gemini-Bridge MCP 服务（127.0.0.1:%PORT%）...
echo       可直接到 Gemini 网页「自定义应用」粘贴刚才已复制的连接地址。
".venv\Scripts\python.exe" server.py --port %PORT% --mount-path "%MOUNT_PATH%" --public-host "%HOST%"

echo.
echo 服务已退出。按任意键关闭窗口...
pause >nul
