# -*- coding: utf-8 -*-
"""share_info.py —— 服务启动后把「当前内网链接 + 口令」写到桌面。

用法：由 start_all.bat / restart_all.bat 在起应用时后台调用（/MIN 最小化，跑完自关）；
      也可手动：.venv\\Scripts\\python.exe share_info.py
逻辑：轮询本机 /api/health 直到应用就绪（最多 60 秒）→ 探测内网 IP → 读 config 的
      app.port / app.share_pin / app.host → 写 桌面\\启程-分享信息.txt。
      单人模式（share_pin 空或 host 不是 0.0.0.0）也照写，但标注「未开分享」。
      桌面文件每次启动重写，IP 变了自动更新，同事问链接时直接打开复制。
"""
import json
import os
import socket
import time
import urllib.request

ROOT = os.path.dirname(os.path.abspath(__file__))
CFG = os.path.join(ROOT, "config.json")
CFG_TPL = os.path.join(ROOT, "config.example.json")


def load_cfg():
    """读配置；config.json 不存在时退回模板（只取 port 等非敏感项）。"""
    path = CFG if os.path.exists(CFG) else CFG_TPL
    try:
        return json.load(open(path, encoding="utf-8"))
    except Exception:
        return {}


def lan_ip():
    """探出默认路由网卡的内网 IP（connect 不发包，只为让系统选一张网卡）。"""
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.settimeout(0.5)
            s.connect(("10.255.255.255", 1))
            return s.getsockname()[0]
    except OSError:
        return "127.0.0.1"


def desktop_dir():
    """桌面目录：优先 ~/Desktop，不存在就退回用户主目录（中文系统文件夹实际名仍是 Desktop）。"""
    d = os.path.join(os.path.expanduser("~"), "Desktop")
    return d if os.path.isdir(d) else os.path.expanduser("~")


def _opener():
    # 本机/内网探测必须绕过系统代理，否则会被 Clash 之类劫持
    return urllib.request.build_opener(urllib.request.ProxyHandler({}))


def wait_app(port, timeout=60):
    """等应用 /api/health 就绪；桥接加载慢不影响这里（只等应用本身）。"""
    op = _opener()
    end = time.time() + timeout
    while time.time() < end:
        try:
            with op.open("http://127.0.0.1:%d/api/health" % port, timeout=2) as r:
                if r.status == 200:
                    return True
        except Exception:
            pass
        time.sleep(2)
    return False


def bridge_ready(cfg):
    """单次探桥接 /health（不阻塞）：用来在文件里标注「资料就绪 / 加载中」。"""
    from urllib.parse import urlsplit
    rag = cfg.get("rag") or {}
    try:
        u = urlsplit(str(rag.get("url") or "http://127.0.0.1:7871/search"))
        url = "%s://%s/health" % (u.scheme or "http", u.netloc)
        with _opener().open(url, timeout=2) as r:
            return r.status == 200
    except Exception:
        return False


def main():
    cfg = load_cfg()
    app = cfg.get("app") or {}
    port = int(app.get("port") or 8777)
    pin = str(app.get("share_pin") or "").strip()
    host = str(app.get("host") or "127.0.0.1")
    ready = wait_app(port)
    bridge = bridge_ready(cfg) if ready else False
    ip = lan_ip()
    opened = (host == "0.0.0.0") and bool(pin)

    lines = [
        "启程 · 分享信息（%s 生成）" % time.strftime("%Y-%m-%d %H:%M:%S"),
        "=" * 52,
        "",
    ]
    if opened:
        lines += [
            "给同事的链接：http://%s:%d/" % (ip, port),
            "口令：%s" % pin,
            "同事登录：手机号 + 姓名 + 口令（首次自动建号，档案跟账号走）",
            "",
        ]
    else:
        lines += [
            "当前未开分享（host=%s，口令%s）。" % (host, "已设" if pin else "为空"),
            "要开分享：config.json 里 app.host 改 0.0.0.0、app.share_pin 填口令，",
            "再双击 restart_all.bat。",
            "",
        ]
    lines += [
        "你的管理台：http://127.0.0.1:%d/admin（只本机能开）" % port,
        "本机访问：http://127.0.0.1:%d/" % port,
        "服务状态：应用%s；检索桥接%s" % (
            "已就绪" if ready else "未就绪（等 60 秒仍未起，试试 restart_all.bat）",
            "就绪" if bridge else "加载中/未启动（20—80 秒；期间检索会用示例资料）"),
        "",
        "内网 IP 由 DHCP 分配，重启或换网后可能变；本文件每次启动自动重写。",
    ]

    out = os.path.join(desktop_dir(), "启程-分享信息.txt")
    try:
        # utf-8-sig 让记事本正确识别中文；txt 带 BOM 无害（JSON 才禁止 BOM）
        with open(out, "w", encoding="utf-8-sig", newline="\r\n") as f:
            f.write("\n".join(lines))
        print("[share_info] 已写 %s" % out)
    except OSError as exc:
        print("[share_info] 写桌面失败：%s" % exc)


if __name__ == "__main__":
    main()
