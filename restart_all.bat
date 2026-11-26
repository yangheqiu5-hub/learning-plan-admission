@echo off
chcp 936 >nul
cd /d "%~dp0"
set PYTHONUTF8=1
set PYTHONIOENCODING=gbk
echo ============================================
echo   QC one-click recovery - lan-share ticket 04
echo   Step 1/3: kill leftovers on 8777 / 8779 / 7871
echo ============================================
set "PIDFILE=%TEMP%\qc_restart_pids.txt"
for %%P in (8777 8779 7871) do (
    netstat -ano | findstr /c:":%%P " | findstr /c:"LISTENING" > "%PIDFILE%"
    for /f "usebackq tokens=5" %%A in ("%PIDFILE%") do (
        echo   port %%P : killing PID %%A
        taskkill /F /PID %%A >nul 2>&1
    )
    findstr /r "." "%PIDFILE%" >nul 2>&1 || echo   port %%P : no listener, skip
)
del "%PIDFILE%" >nul 2>&1
echo   kill step done, wait 3 s for ports to settle ...
timeout /t 3 >nul
echo Step 2/3: set THEFLOW_TEMP_PATH - belt and suspenders for stale locks
echo   note: start_rag.bat sets its own value and overrides this one
set "THEFLOW_TEMP_PATH=%TEMP%\qicheng_flow"
if not exist "%THEFLOW_TEMP_PATH%" mkdir "%THEFLOW_TEMP_PATH%"
echo   THEFLOW_TEMP_PATH=%THEFLOW_TEMP_PATH%
echo Step 3/3: restart bridge, watchdog, then app - same flow as start_all.bat
echo   bridge: new window, ready in 20-80 seconds ...
start "kotaemon Bridge" /D "..\rag\kotaemon" cmd /k start_rag.bat
timeout /t 3 >nul
echo   watchdog: new window, alerts if app or bridge dies ...
if exist ".venv\Scripts\python.exe" (start "QC Watchdog" cmd /k .venv\Scripts\python.exe watchdog.py) else (start "QC Watchdog" cmd /k python watchdog.py)
echo   app: starting in this window, port comes from config ...
if exist ".venv\Scripts\python.exe" (start "QC ShareInfo" /MIN cmd /c ".venv\Scripts\python.exe share_info.py") else (start "QC ShareInfo" /MIN cmd /c "python share_info.py")
if exist ".venv\Scripts\python.exe" (".venv\Scripts\python.exe" server.py) else (python server.py)
