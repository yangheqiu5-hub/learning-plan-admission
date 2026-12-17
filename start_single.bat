@echo off
chcp 936 >nul
cd /d "%~dp0"
set PYTHONUTF8=1
set PYTHONIOENCODING=gbk
echo ============================================
echo   启程 单终端启动（桥接 + 看门狗 + 分享 + 应用）
echo   关本窗口或 Ctrl+C 即全部停止
echo ============================================
if exist ".venv\Scripts\python.exe" (
    ".venv\Scripts\python.exe" start_single.py
) else (
    echo 没有找到 .venv，请先创建虚拟环境。
    pause
    exit /b 1
)
