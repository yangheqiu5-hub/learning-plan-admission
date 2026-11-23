# -*- coding: utf-8 -*-
"""watchdog.py —— 看门狗（lan-share 票 04）：盯应用与检索桥接两处心跳。

为什么要单独盯桥接：桥接死是最阴险的故障——页面正常、回答正常，但资料已
静默降级成假弹药开始胡编，同事无感。所以除应用探活外，桥接单独探（含向量
可用标志）。任一不通就弹窗+响铃，恢复后自动消警；不做自动重启（SPEC 决策
8：只提醒不自愈，恢复靠双击 restart_all.bat）。

用法：随 start_all.bat 一起起，或手动 .venv\\Scripts\\python.exe watchdog.py。
纯标准库；与被盯的服务完全独立（另一个进程），探活失败不影响服务本身。

每 30 秒一轮：
  1. 探应用 http://127.0.0.1:<app.port>/api/health，HTTP 200 即活；
  2. 探桥接：从 config rag.url 推导 scheme://netloc/health（与 server.py 的
     bridge_status 同口径），检查返回 JSON 的 ok 与 vector_ok；
  3. config 每轮热读（core.config.load_config），改配置不用重启看门狗。

任一不通 → Windows 弹窗（ctypes windll.user32.MessageBoxW，在独立线程弹出，
不阻塞主循环；标题固定「启程看门狗」）+ winsound 循环提示音（告警活跃期间
每 3 秒一声）；恢复后自动关弹窗（FindWindowW 按对话框窗口类 #32770 + 标题
找到窗口，PostMessageW 发 WM_CLOSE）+ 停声。应用挂与桥接挂分两种文案，
两者同时挂时合并一条列出两条原因。
"""
import ctypes
import json
import os
import sys
import threading
import time
import urllib.request
import winsound
from urllib.parse import urlparse

_ROOT = os.path.dirname(os.path.abspath(__file__))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)  # 兜底：被别的脚本 import 时也找得到 core.config

from core.config import load_config

INTERVAL = 30          # 轮询间隔（秒）
SOUND_EVERY = 3         # 告警活跃期间提示音间隔（秒）
WARMUP_ROUNDS = 3       # 启动宽限轮数：应用要几秒拉起、桥接加载要 20-80 秒，前几轮只记日志不弹窗
ALERT_TITLE = "启程看门狗"   # 弹窗固定标题，消警时靠它 FindWindowW
WM_CLOSE = 0x0010

APP_DOWN_TEXT = "启程服务掉了：同事打不开页面。双击 restart_all.bat 恢复"
BRIDGE_DOWN_TEXT = "检索桥接掉了：回答已降级为通用建议，建议暂停同事测试。双击 restart_all.bat 恢复"
BOTH_DOWN_TEXT = ("启程服务掉了：同事打不开页面；检索桥接掉了：回答已降级为通用建议，"
                 "建议暂停同事测试。双击 restart_all.bat 恢复")

# 绕开系统代理（qc 脚本惯例）：127.0.0.1 上的探活不该走代理
_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


# ---- 纯函数：健康判定（自测只碰这一段，不弹真弹窗） ------------------------


def probe_app(cfg, timeout=3):
    """探应用 /api/health：HTTP 200 即活。返回结构化状态，绝不抛异常。"""
    app = cfg.get("app") or {}
    try:
        port = int(app.get("port") or 8777)
    except (TypeError, ValueError):
        port = 8777
    url = "http://127.0.0.1:%d/api/health" % port
    st = {"alive": False, "url": url, "http": None, "error": None}
    try:
        with _OPENER.open(url, timeout=timeout) as r:
            st["http"] = r.status
    except Exception as exc:
        st["error"] = type(exc).__name__
        return st
    if st["http"] == 200:
        st["alive"] = True
    else:
        st["error"] = "HTTP %s" % st["http"]
    return st


def probe_bridge(cfg, timeout=3):
    """探桥接 /health（与 server.py 的 bridge_status 同口径）。

    rag.url → scheme://netloc/health。「活」要同时满足：探得到 + HTTP 200 +
    JSON 可解析 + ok 为真 + vector_ok 不为 False（False = 向量支路空手，
    检索已降级为字面匹配，回答拿不到真资料）。rag 未启用/未配 url 时返回
    alive=None——单人本地模式没有桥接，不参与告警。
    """
    rag = cfg.get("rag") or {}
    if not rag.get("enabled") or not rag.get("url"):
        return {"alive": None, "url": None, "ok": None, "vector_ok": None,
                "docs": None, "detail": "未启用检索，跳过"}
    u = urlparse(rag["url"])
    url = "%s://%s/health" % (u.scheme or "http", u.netloc)
    st = {"alive": False, "url": url, "ok": None, "vector_ok": None,
          "docs": None, "detail": None}
    try:
        with _OPENER.open(url, timeout=timeout) as r:
            code = r.status
            data = json.loads(r.read().decode("utf-8", "ignore"))
    except Exception as exc:
        st["detail"] = "探不到（%s）" % type(exc).__name__
        return st
    if code != 200 or not isinstance(data, dict):
        st["detail"] = "返回异常（HTTP %s）" % code
        return st
    st["ok"] = bool(data.get("ok"))
    st["vector_ok"] = data.get("vector_ok")
    st["docs"] = data.get("docs")
    if not st["ok"]:
        st["detail"] = "未就绪/加载中"
    elif st["vector_ok"] is False:
        st["detail"] = "向量检索异常（检索降级为字面匹配）"
    else:
        st["alive"] = True
        st["detail"] = "就绪（%d 个文件）" % (st["docs"] or 0)
    return st


def alert_text(app_down, bridge_down):
    """由挂掉的服务拼告警文案：两种故障分开报；同时挂时合并一条列出两条原因。"""
    if app_down and bridge_down:
        return BOTH_DOWN_TEXT
    if app_down:
        return APP_DOWN_TEXT
    if bridge_down:
        return BRIDGE_DOWN_TEXT
    return ""


def fmt_status(app_st, br_st):
    """控制台每轮一行的状态摘要（时间戳由调用方拼）。"""
    if app_st["alive"]:
        a = "活"
    else:
        a = "挂（%s）" % (app_st["error"] or "未知")
    if br_st["alive"] is None:
        b = br_st["detail"] or "跳过"
    elif br_st["alive"]:
        b = br_st["detail"] or "活"
    else:
        b = "挂（%s）" % (br_st["detail"] or "未知")
    return "应用：%s · 桥接：%s" % (a, b)


# ---- 告警面：弹窗与提示音（main 专用；纯函数自测不进这一段） ------------------

_alert_lock = threading.Lock()
_alert = {"msg": None, "sound_stop": None}


def _popup(msg):
    """独立线程里弹系统消息框：阻塞的只是这个弹窗线程，主循环照常轮询。"""
    try:
        ctypes.windll.user32.MessageBoxW(None, msg, ALERT_TITLE, 0x40)  # 0x40 = 警示图标
    except Exception:
        pass  # 弹窗失败不影响提示音与后续轮次


def _close_popup():
    """消警：按对话框窗口类 #32770 + 固定标题找到弹窗，发 WM_CLOSE 关掉。"""
    try:
        hwnd = ctypes.windll.user32.FindWindowW("#32770", ALERT_TITLE)
        if hwnd:
            ctypes.windll.user32.PostMessageW(hwnd, WM_CLOSE, 0, 0)
    except Exception:
        pass


def _sound_loop(stop_evt):
    """循环提示音：告警活跃期间每 3 秒一声；停声事件置位后立即退出。"""
    while not stop_evt.is_set():
        try:
            winsound.Beep(988, 300)
        except Exception:
            pass
        stop_evt.wait(SOUND_EVERY)


def fire_alert(msg):
    """进入/更新告警。文案没变维持现状；变了（如单挂升级双挂）换弹窗，铃声不断。"""
    with _alert_lock:
        if _alert["msg"] == msg:
            return
        if _alert["msg"] is not None:
            _close_popup()  # 旧弹窗换新文案（WM_CLOSE），不惊动提示音线程
        _alert["msg"] = msg
        threading.Thread(target=_popup, args=(msg,), daemon=True).start()
        if _alert["sound_stop"] is None:
            stop = threading.Event()
            _alert["sound_stop"] = stop
            threading.Thread(target=_sound_loop, args=(stop,), daemon=True).start()


def clear_alert():
    """恢复消警：关弹窗 + 停声。没在告警时是空操作。"""
    with _alert_lock:
        if _alert["msg"] is None:
            return
        _close_popup()
        _alert["msg"] = None
        if _alert["sound_stop"] is not None:
            _alert["sound_stop"].set()
            _alert["sound_stop"] = None


# ---- 主循环 -------------------------------------------------------------------


def main():
    print("=" * 52)
    print("  启程看门狗：每 %d 秒探一次应用与桥接" % INTERVAL)
    print("  应用：/api/health（HTTP 200 即活）")
    print("  桥接：rag.url 推导 /health（含 vector_ok）")
    print("  告警=弹窗+提示音，恢复自动消警；不做自动重启")
    print("  前 %d 轮为启动宽限（应用拉起、桥接加载 20-80 秒），只记不报" % WARMUP_ROUNDS)
    print("=" * 52)
    rounds = 0
    while True:
        try:
            cfg = load_config()  # 每轮热读：改配置不用重启看门狗
            app_st = probe_app(cfg)
            br_st = probe_bridge(cfg)
        except Exception as exc:
            # config 被改坏之类的意外：探活循环不因此停摆
            print("[%s] 本轮异常：%r" % (time.strftime("%H:%M:%S"), exc))
            time.sleep(INTERVAL)
            continue
        msg = alert_text(app_st["alive"] is False, br_st["alive"] is False)
        print("[%s] %s" % (time.strftime("%H:%M:%S"), fmt_status(app_st, br_st)))
        rounds += 1
        if rounds <= WARMUP_ROUNDS:
            # 启动宽限：看门狗随 start_all 先于应用拉起、桥接加载要 20-80 秒，
            # 前几轮只记日志不弹窗，避免每次正常启动都必误报。
            time.sleep(INTERVAL)
            continue
        if msg:
            fire_alert(msg)
        else:
            clear_alert()
        time.sleep(INTERVAL)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print("看门狗退出。")
