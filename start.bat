@echo off
chcp 936 >nul
cd /d "%~dp0"
set PYTHONUTF8=1
set PYTHONIOENCODING=gbk
echo ============================================
echo   启程 · 学业规划助手（本地体验版）
echo ============================================
if exist ".venv\Scripts\python.exe" goto use_venv
where python >nul 2>nul
if errorlevel 1 goto no_python
echo 提示：未找到 .venv，使用系统 Python
python server.py
goto end

:use_venv
".venv\Scripts\python.exe" server.py
goto end

:no_python
echo 没有找到 Python。请先安装 Python 3，安装时勾选 Add to PATH。
pause
exit /b

:end
echo.
echo 服务已退出。
pause
