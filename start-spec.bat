@echo off
chcp 936 >nul
cd /d "%~dp0"
set PYTHONUTF8=1
set PYTHONIOENCODING=gbk
"..\qicheng-consult\.venv\Scripts\python.exe" server.py 8780
