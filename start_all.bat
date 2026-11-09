@echo off
chcp 936 >nul
cd /d "%~dp0"
set PYTHONUTF8=1
set PYTHONIOENCODING=gbk
echo 启动知识库桥接（新窗口，约 20-80 秒就绪）...
start "kotaemon Bridge" /D "..\rag\kotaemon" cmd /k start_rag.bat
timeout /t 3 >nul
echo 启动启程...
if exist ".venv\Scripts\python.exe" (".venv\Scripts\python.exe" server.py) else (python server.py)
