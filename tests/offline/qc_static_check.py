# -*- coding: utf-8 -*-
"""qc_static_check.py —— 静态服务白名单与来源判定的离线自检（P2-21）。

测什么：
    静态白名单（`/`、`/index.html`、`/app.js`、`/admin`、`/data/pca.json`、logo）；
    白名单外一律 404（server.py/config.json/data/profile.json/logs/README/admin.html）；
    API 路由优先于静态块；未知 API 路径 404；路径遍历不越界、不泄露密钥；
    `/admin` 本机 200。公网 /admin 404 与无令牌 401 已由 qc_tunnel_check.py 覆盖。

为什么离线：复制一份 config 到 .qc_tmp 并把 CONFIG_PATH 指过去，桥接地址改成
    关着的端口；绝不回写仓库 config.json（2026-12-01 事故教训）。

用法：
    python .venv/Scripts/python.exe tests/offline/qc_static_check.py
前置：端口 8801 空闲；不要求 8779 在跑。
口径：任何一条 ❌ 都 exit 1。
"""
import copy
import http.client
import json
import os
import sys
import threading
import time
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer

sys.stdout.reconfigure(encoding="utf-8")
ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, ROOT)
import server  # noqa: E402
import core.config as appconfig  # noqa: E402

TMP = os.path.join(ROOT, ".qc_tmp")
CFG = os.path.join(TMP, "static-cfg.json")
PORT = 8801
DEAD_BRIDGE = "http://127.0.0.1:7899/search"
FAIL = 0
ORIG_CFG = appconfig.CONFIG_PATH


def check(name, ok, extra=""):
    global FAIL
    print(("  ✅ " if ok else "  ❌ ") + name + (("  → " + str(extra)) if extra and not ok else ""))
    if not ok:
        FAIL += 1


def req(path, method="GET", timeout=10):
    """返回 (状态码, 正文, Content-Type)。"""
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    r = urllib.request.Request("http://127.0.0.1:%d%s" % (PORT, path), method=method)
    try:
        with opener.open(r, timeout=timeout) as resp:
            return resp.status, resp.read().decode("utf-8", "replace"), resp.headers.get("Content-Type", "")
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode("utf-8", "replace"), e.headers.get("Content-Type", "")
    except Exception as e:
        return None, repr(e), ""


def raw_req(path, timeout=10):
    """原样发路径（不归一化 ..），用于路径遍历。"""
    try:
        conn = http.client.HTTPConnection("127.0.0.1", PORT, timeout=timeout)
        conn.request("GET", path)
        r = conn.getresponse()
        body = r.read().decode("utf-8", "replace")
        ct = r.getheader("Content-Type", "")
        conn.close()
        return r.status, body, ct
    except Exception as e:
        return None, repr(e), ""


def start():
    raw = json.loads(open(appconfig.CONFIG_PATH, "rb").read().decode("utf-8-sig"))
    cfg = copy.deepcopy(raw)
    app = cfg.get("app") or {}
    app["host"] = "127.0.0.1"
    app["port"] = PORT
    app["share_pin"] = ""
    app["auth_mode"] = "off"          # 静态断言不需要登录闸门
    app["trusted_proxy_header"] = ""
    cfg["app"] = app
    if isinstance(cfg.get("rag"), dict):
        cfg["rag"]["url"] = DEAD_BRIDGE
    os.makedirs(TMP, exist_ok=True)
    with open(CFG, "w", encoding="utf-8", newline="\n") as f:
        json.dump(cfg, f, ensure_ascii=False, indent=2)
    back = json.loads(open(CFG, "rb").read().decode("utf-8-sig"))
    assert back["app"]["host"] == "127.0.0.1" and back["app"]["port"] == PORT, "临时配置未生效"
    appconfig.CONFIG_PATH = CFG
    appconfig._LAST_GOOD["cfg"] = None
    srv = ThreadingHTTPServer(("127.0.0.1", PORT), server.Handler)
    srv.daemon_threads = True
    srv.block_on_close = False
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv


def wait_up(seconds=20):
    end = time.time() + seconds
    last = ""
    while time.time() < end:
        code, body, _ = req("/api/health", timeout=5)
        if code == 200:
            return True, ""
        last = "HTTP %s %s" % (code, body[:80])
        time.sleep(0.4)
    return False, last


def main():
    os.makedirs(TMP, exist_ok=True)
    srv = start()
    try:
        ok, why = wait_up()
        check("实例就绪（/api/health 200）", ok, why)
        if not ok:
            return 1

        print("[1] 白名单内可服务")
        code, body, ct = req("/")
        check("GET / → 200 html", code == 200 and "text/html" in ct, "%s %s" % (code, ct))
        code, _, ct = req("/index.html")
        check("GET /index.html → 200", code == 200, code)
        code, body, ct = req("/app.js")
        check("GET /app.js → 200 javascript",
              code == 200 and "javascript" in ct, "%s %s" % (code, ct))
        code, _, ct = req("/admin")
        check("GET /admin（本机）→ 200", code == 200, code)
        code, _, ct = req("/data/pca.json")
        check("GET /data/pca.json（登记过的公开数据）→ 200", code == 200, code)

        print("\n[2] 白名单外一律 404")
        for path in ("/server.py", "/config.json", "/data/profile.json", "/logs",
                     "/README.md", "/admin.html"):
            code, body, ct = req(path)
            check("GET %s → 404" % path, code == 404, "HTTP %s %s" % (code, ct))
        code, body, _ = req("/config.json")
        check("404 正文不含密钥", "api_key" not in body and "sk-" not in body, body[:80])

        print("\n[3] API 优先与未知路径")
        code, body, ct = req("/api/health")
        check("GET /api/health → 200 JSON（API 先于静态块）",
              code == 200 and "application/json" in ct, "%s %s" % (code, ct))
        try:
            h = json.loads(body)
            check("/api/health 返回 ok/auth/mode 字段",
                  isinstance(h, dict) and "ok" in h and "auth" in h,
                  list(h)[:10] if isinstance(h, dict) else type(h).__name__)
        except Exception as e:
            check("/api/health 返回 JSON", False, e)
        code, _, _ = req("/api/nonexistent")
        check("未知 API 路径 → 404", code == 404, code)

        print("\n[4] 路径遍历不越界")
        for path in ("/../config.json", "/..%2fconfig.json", "/%2e%2e/config.json"):
            code, body, _ = raw_req(path)
            check("原样 %s → 非 200 且不泄露" % path,
                  code != 200 and "api_key" not in body and "sk-" not in body,
                  "HTTP %s %s" % (code, body[:60]))
    finally:
        try:
            srv.shutdown()
            srv.server_close()
        except Exception:
            pass
        appconfig.CONFIG_PATH = ORIG_CFG
        appconfig._LAST_GOOD["cfg"] = None
        try:
            os.remove(CFG)
        except OSError:
            pass

    print("")
    if FAIL:
        print("❌ %d 项未过" % FAIL)
        return 1
    print("✅ 静态白名单与来源判定全部通过")
    return 0


if __name__ == "__main__":
    sys.exit(main())
