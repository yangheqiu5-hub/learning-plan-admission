@echo off
chcp 936 >nul
cd /d "%~dp0"
set PYTHONUTF8=1
set PYTHONIOENCODING=gbk
echo 启动知识库桥接（新窗口，约 20-80 秒就绪）...
start "kotaemon Bridge" /D "..\rag\kotaemon" cmd /k start_rag.bat
timeout /t 3 >nul
if exist ".venv\Scripts\python.exe" (start "QC Watchdog" cmd /k .venv\Scripts\python.exe watchdog.py) else (start "QC Watchdog" cmd /k python watchdog.py)
echo 启动启程...
if exist ".venv\Scripts\python.exe" (start "QC ShareInfo" /MIN cmd /c ".venv\Scripts\python.exe share_info.py") else (start "QC ShareInfo" /MIN cmd /c "python share_info.py")
if exist ".venv\Scripts\python.exe" (".venv\Scripts\python.exe" server.py) else (python server.py)
