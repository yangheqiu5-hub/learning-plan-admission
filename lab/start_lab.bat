@echo off
chcp 936 >nul
cd /d "%~dp0\.."
set PYTHONUTF8=1
set PYTHONIOENCODING=gbk
echo ============================================
echo   Qicheng Consult Lab  (port 8778)
echo   browser opens automatically when ready
echo ============================================
if exist ".venv\Scripts\python.exe" goto use_venv
where python >nul 2>nul
if errorlevel 1 goto no_python
python lab\consult_lab.py
goto end

:use_venv
".venv\Scripts\python.exe" lab\consult_lab.py
goto end

:no_python
echo Python not found. Please install Python 3 and check "Add to PATH".
pause
exit /b 1

:end
echo.
echo Lab exited.
pause
