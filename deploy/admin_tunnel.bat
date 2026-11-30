@echo off
rem Admin console SSH tunnel: local 127.0.0.1:18779 -> server 127.0.0.1:8779
rem /admin only answers on the server loopback, so the tunnel is the only remote way in.
rem Usage: double-click, keep the window minimized. Ctrl+C or close window to stop.
rem Copy to %LOCALAPPDATA%\qc-admin-tunnel\admin_tunnel.bat for the hidden Startup VBS.
set KEY=%USERPROFILE%\.ssh\qc_deploy
set HOST=ubuntu@152.136.116.58
:loop
netstat -an | findstr ":18779" | findstr "LISTENING" >nul 2>&1
if not errorlevel 1 (
  timeout /t 30 /nobreak >nul
  goto loop
)
ssh -N -o BatchMode=yes -o ExitOnForwardFailure=yes -o ServerAliveInterval=30 -o ServerAliveCountMax=3 -i "%KEY%" -L 18779:127.0.0.1:8779 %HOST%
timeout /t 5 /nobreak >nul
goto loop
