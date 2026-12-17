# -*- coding: utf-8 -*-
"""start_single.py —— 单终端启动：桥接 + 看门狗 + 分享信息 + 应用，全部在一个终端里。

用法：由 start_single.bat 调用，或手动 `.venv\\Scripts\\python.exe start_single.py`。
设计：桥接 / 看门狗 / 分享信息作为后台子进程（输出落到 logs/single/），
      应用（server.py）跑在前台、日志直接进终端；关终端或 Ctrl+C 时统一回收子进程，
      不留孤儿。桥接就绪前会轮询 /health（最多 ~120 秒）再起应用。
"""
import json
import os
import signal
import subprocess
import sys
import time
import urllib.request

ROOT = os.path.dirname(os.path.abspath(__file__))
BRIDGE_DIR = os.path.normpath(os.path.join(ROOT, "..", "rag", "kotaemon"))
LOG_DIR = os.path.join(ROOT, "logs", "single")
BRIDGE_PORT = 7871


def _env(base, **kw):
    env = dict(base)
    env.setdefault("PYTHONUTF8", "1")
    env.setdefault("PYTHONIOENCODING", "gbk")
    env.update(kw)
    return env


def _py(repo_venv, script, cwd, log_name, env_extra=None, background=True):
    """启动一个子进程，输出重定向到日志文件。"""
    py = os.path.join(repo_venv, "Scripts", "python.exe")
    if not os.path.exists(py):
        py = os.path.join(repo_venv, "Scripts", "python.exe")  # fallback 提示用
    log = os.path.join(LOG_DIR, log_name)
    env = _env(os.environ, **(env_extra or {}))
    fout = open(log, "ab")
    proc = subprocess.Popen(
        [py, script], cwd=cwd, env=env, stdout=fout, stderr=subprocess.STDOUT,
        # 新进程组，便于整组回收
        creationflags=subprocess.CREATE_NEW_PROCESS_GROUP if os.name == "nt" else 0,
    )
    return proc, log


def bridge_ready(timeout=120):
    """轮询桥接 /health，就绪返回 True。"""
    t0 = time.time()
    while time.time() - t0 < timeout:
        try:
            req = urllib.request.Request("http://127.0.0.1:%d/health" % BRIDGE_PORT)
            body = urllib.request.urlopen(req, timeout=3).read().decode("utf-8", "ignore")
            if '"ready"' in body and '"ready":true' in body.replace(" ", "").replace("\n", ""):
                return True
        except Exception:
            pass
        time.sleep(3)
    return False


def main():
    os.makedirs(LOG_DIR, exist_ok=True)
    base_env = dict(os.environ)
    # 桥接：独立 venv + 独立 cwd，THEFLOW_TEMP_PATH 防锁
    bridge_venv = os.path.join(BRIDGE_DIR, ".venv")
    if not os.path.exists(os.path.join(bridge_venv, "Scripts", "python.exe")):
        print("[错误] 找不到桥接 venv：%s" % bridge_venv)
        return 1
    theflow = os.path.join(BRIDGE_DIR, "ktem_app_data", "theflow-temp")
    os.makedirs(theflow, exist_ok=True)
    bridge_proc, bridge_log = _py(
        bridge_venv, "rag_bridge.py", BRIDGE_DIR, "bridge.log",
        env_extra={"THEFLOW_TEMP_PATH": theflow, "QC_LOG_DIR": os.path.join(ROOT, "logs")},
    )
    print("[1/4] 桥接已启动（后台，PID %d，日志 logs/single/bridge.log）" % bridge_proc.pid)

    # 看门狗
    app_venv = os.path.join(ROOT, ".venv")
    if os.path.exists(os.path.join(app_venv, "Scripts", "python.exe")):
        wd_proc, wd_log = _py(app_venv, "watchdog.py", ROOT, "watchdog.log")
        print("[2/4] 看门狗已启动（后台，PID %d，日志 logs/single/watchdog.log）" % wd_proc.pid)
    else:
        wd_proc = None
        print("[2/4] 看门狗跳过（未找到应用 venv）")

    # 分享信息（跑完自关）
    if wd_proc is not None:
        si_proc, si_log = _py(app_venv, "share_info.py", ROOT, "share_info.log")
        print("[3/4] 分享信息已启动（后台，PID %d，日志 logs/single/share_info.log）" % si_proc.pid)
    else:
        si_proc = None
        print("[3/4] 分享信息跳过（未找到应用 venv）")

    # 等桥接就绪
    print("[4/4] 等待桥接就绪（最多 120 秒）...")
    if bridge_ready():
        print("      桥接就绪，启动应用（前台，关闭本窗口即全部停止）\n")
    else:
        print("      [警告] 桥接 120 秒未就绪，仍继续启动应用；稍后可查 logs/single/bridge.log")

    children = [p for p in (bridge_proc, wd_proc, si_proc) if p]
    # 前台跑应用
    app_py = os.path.join(app_venv, "Scripts", "python.exe")
    if not os.path.exists(app_py):
        app_py = sys.executable
    try:
        subprocess.call([app_py, "server.py"], cwd=ROOT, env=_env(base_env))
    except KeyboardInterrupt:
        print("\n收到中断，正在回收后台子进程...")
    finally:
        for p in children:
            try:
                if os.name == "nt":
                    subprocess.call(["taskkill", "/F", "/T", "/PID", str(p.pid)],
                                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                else:
                    os.killpg(os.getpgid(p.pid), signal.SIGTERM)
            except Exception:
                pass
        print("后台子进程已回收，单终端启动结束。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
