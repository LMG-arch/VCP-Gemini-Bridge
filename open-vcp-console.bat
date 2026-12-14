@echo off
chcp 65001 >nul
setlocal
cd /d "%~dp0"
start "" ".venv\Scripts\pythonw.exe" desktop_app.py
