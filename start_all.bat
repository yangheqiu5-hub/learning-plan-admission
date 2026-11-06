@echo off
chcp 65001 >nul
cd /d "%~dp0"
echo 启动知识库桥接（新窗口，约 20-80 秒就绪）...
start "kotaemon Retrieval Bridge" cmd /c "..\rag\kotaemon\start_rag.bat"
timeout /t 2 >nul
echo 启动启程...
if exist ".venv\Scripts\python.exe" (".venv\Scripts\python.exe" server.py) else (python server.py)
