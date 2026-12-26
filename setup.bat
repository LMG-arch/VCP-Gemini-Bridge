@echo off
chcp 65001 >nul
setlocal
cd /d "%~dp0"

echo 正在启动 VCP-Gemini-Bridge 安装与自检向导...
echo （将自动创建 .venv、安装依赖、初始化 config.json 模板、创建桌面快捷方式并运行自检）
echo.
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0install.ps1" -CreateShortcut
set "CODE=%ERRORLEVEL%"
echo.
if "%CODE%"=="0" (
  echo [完成] 安装成功！按任意键关闭窗口...
) else (
  echo [提示] 安装未完全成功（退出码 %CODE%），请查看上方提示后重试。按任意键关闭窗口...
)
pause >nul
exit /b %CODE%
