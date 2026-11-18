@echo off
chcp 936 >nul
cd /d "%~dp0"
set PYTHONUTF8=1
set PYTHONIOENCODING=gbk
echo ====================================================
echo   Qicheng - consult worktree (isolated space)
echo   Branch : feat/consult-agents
echo   URL    : http://127.0.0.1:8779/
echo ====================================================
if exist ".venv\Scripts\python.exe" (".venv\Scripts\python.exe" server.py 8779) else (python server.py 8779)
