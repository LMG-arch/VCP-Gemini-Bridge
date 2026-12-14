@echo off
chcp 65001 >nul
setlocal
cd /d "%~dp0"

set "PORT=8770"
set "MOUNT_PATH=/vcp"
set "TS=C:\Program Files\Tailscale\tailscale.exe"
if not exist "%TS%" set "TS=tailscale.exe"

echo [1/2] 正在关闭 Tailscale Funnel (%MOUNT_PATH% 挂载路径)...
"%TS%" funnel --bg --https=443 --set-path=%MOUNT_PATH% off

echo [2/2] 正在停止端口 %PORT% 的 VCP-Gemini-Bridge 进程...
powershell -NoProfile -Command ^
  "$conns = Get-NetTCPConnection -LocalPort %PORT% -State Listen -ErrorAction SilentlyContinue; " ^
  "foreach ($c in $conns) { " ^
  "  $p = Get-CimInstance Win32_Process -Filter ('ProcessId=' + $c.OwningProcess) -ErrorAction SilentlyContinue; " ^
  "  if ($p -and $p.CommandLine -like '*VCP-Gemini-Bridge*server.py*') { " ^
  "    Stop-Process -Id $p.ProcessId -Force; Write-Host ('已停止 PID ' + $p.ProcessId) " ^
  "  } " ^
  "}"

echo 完成（根路径 / 下的其他 Funnel 服务未受任何影响）。
timeout /t 2 >nul
