# -*- coding: utf-8 -*-
"""隧道来源判定回归（ADR-0038）。

隧道（cloudflared）与后端同机，请求对端永远是 127.0.0.1。若只按 socket 判定，
每个经隧道进来的家长都会被当成「本机主人」：/admin、/api/admin/* 和免登录全线敞开。
这里验证 _client_ip / _local_admin 的新口径：

  A 隧道态：host=127.0.0.1 + share_pin 开 + app.trusted_proxy_header=cf-connecting-ip
  B 防伪造：host=0.0.0.0 时配了同一个头，但直连者带的头必须被忽略

安全做法：不再改仓库里的 config.json。复制一份到仓库内 .qc_tmp/tunnel-cfg.json，
把 server.CONFIG_PATH 指过去；桥接地址改成一个关着的端口（探测失败只影响 health 的 rag 字段）。
配置写坏时 load_config 会沿用上一次成功的配置——上一版脚本就因此把测试配置回写进
真实 config.json，抹掉了 host/share_pin（2026-12-01 事故），所以这里隔离到底。

用法：python qc_tunnel_check.py         （约 5 秒）
前置：无（不要求 8779 在跑；端口 8795/8796 需空闲）
"""
import copy
import json
import os
import socket
import sys
import threading
import time
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer

sys.stdout.reconfigure(encoding="utf-8")
ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, ROOT)
import server
import core.config as appconfig  # load_config 读的是 core.config.CONFIG_PATH，不是 server.CONFIG_PATH

TMP = os.path.join(ROOT, ".qc_tmp")
CFG = os.path.join(TMP, "tunnel-cfg.json")
PORT_A = 8796
PORT_B = 8795
PIN = "测试口令-请勿外传"
DEAD_BRIDGE = "http://127.0.0.1:7899/search"
FAIL = 0
ORIG_CFG = appconfig.CONFIG_PATH


def login_token(port, client_ip):
    """真走一次 /api/auth/login 拿令牌（测试手机号，每次不同，不污染正式账号口径）。"""
    body = json.dumps({"phone": "1990%07d" % (int(time.time()) % 10000000), "name": "隧道测试", "pin": PIN}).encode("utf-8")
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    r = urllib.request.Request("http://127.0.0.1:%d/api/auth/login" % port, data=body,
                               headers={"Content-Type": "application/json", "CF-Connecting-IP": client_ip}, method="POST")
    try:
        with opener.open(r, timeout=20) as resp:
            return (json.loads(resp.read().decode("utf-8", "replace")) or {}).get("token")
    except Exception as e:
        return "登录失败 %r" % e


def check(name, ok, extra=""):
    global FAIL
    print(("  \u2705 " if ok else "  \u274c ") + name + (("  → " + str(extra)) if extra and not ok else ""))
    if not ok:
        FAIL += 1


def req(port, path, headers=None, timeout=10, method="GET"):
    """返回 (状态码, 文本)。连不上返回 (None, 异常文本)。"""
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    r = urllib.request.Request("http://127.0.0.1:%d%s" % (port, path), headers=headers or {}, method=method)
    try:
        with opener.open(r, timeout=timeout) as resp:
            return resp.status, resp.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode("utf-8", "replace")
    except Exception as e:
        return None, repr(e)


def base_cfg():
    """以仓库 config.json 为底（保留模型密钥等），但绝不回写它。"""
    raw = json.loads(open(appconfig.CONFIG_PATH, "rb").read().decode("utf-8-sig"))
    return raw


def start(port, host, proxy_header):
    cfg = copy.deepcopy(base_cfg())
    app = cfg.get("app") or {}
    app["host"] = host
    app["share_pin"] = PIN
    # 现场 config 可能是 auth_mode=off（2026-12-10 本机运行免登录）；off 下账号闸门整体
    # 关闭，「无令牌 401」等断言会失义。本脚本验的是 pin 口径的来源判定，钉死 pin。
    app["auth_mode"] = "pin"
    app["trusted_proxy_header"] = proxy_header
    app["port"] = port
    cfg["app"] = app
    if isinstance(cfg.get("rag"), dict):
        cfg["rag"]["url"] = DEAD_BRIDGE
    os.makedirs(TMP, exist_ok=True)
    with open(CFG, "w", encoding="utf-8", newline="\n") as f:
        json.dump(cfg, f, ensure_ascii=False, indent=2)
    # 入口自检：配置没落到这里就等于测试无效（2026-12-01 那版写坏过真实 config.json）
    back = json.loads(open(CFG, "rb").read().decode("utf-8-sig"))
    assert back["app"]["trusted_proxy_header"] == proxy_header and back["app"]["host"] == host, "临时配置未生效"
    appconfig.CONFIG_PATH = CFG
    appconfig._LAST_GOOD["cfg"] = None  # 丢掉上一个场景读到的配置，避免回退到别的 host/share_pin
    srv = ThreadingHTTPServer(("127.0.0.1", port), server.Handler)
    # 本进程只是测试宿主：HTTP/1.1 保活连接的工作线程会卡住解释器退出，全部设成守护线程。
    srv.daemon_threads = True
    srv.block_on_close = False
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv


def stop(srv):
    try:
        srv.shutdown()
        srv.server_close()
    except Exception:
        pass


def wait_up(port, seconds=20):
    end = time.time() + seconds
    last = ""
    while time.time() < end:
        code, body = req(port, "/api/health", timeout=15)
        if code == 200:
            return True, ""
        last = "HTTP %s %s" % (code, body[:80])
        time.sleep(0.4)
    return False, last


def local_of(port, headers=None):
    """从 /api/health 读服务端判定的 local 字段（代理头解析结果的可观测出口）。"""
    code, body = req(port, "/api/health", headers, timeout=20)
    if code != 200:
        return None, "HTTP %s" % code
    try:
        return bool(json.loads(body).get("local")), ""
    except Exception as e:
        return None, repr(e)


def scenario_a():
    print("[A] 隧道态：host=127.0.0.1 + share_pin + trusted_proxy_header=cf-connecting-ip")
    srv = start(PORT_A, "127.0.0.1", "cf-connecting-ip")
    try:
        ok, why = wait_up(PORT_A)
        check("A 实例就绪", ok, why)
        if not ok:
            return
        local, err = local_of(PORT_A)
        check("A1 无代理头（本机直连）判本机", local is True, err or local)
        local, err = local_of(PORT_A, {"CF-Connecting-IP": "203.0.113.9"})
        check("A2 带真实代理头（公网家长）判外部", local is False, err or local)
        local, err = local_of(PORT_A, {"cf-connecting-ip": " 198.51.100.7 , 127.0.0.1"})
        check("A3 大小写无关 + 逗号串取第一段", local is False, err or local)
        local, err = local_of(PORT_A, {"CF-Connecting-IP": "not-an-ip"})
        check("A4 非法 IP 退回 socket 判定", local is True, err or local)
        local, err = local_of(PORT_A, {"CF-Connecting-IP": "127.0.0.1"})
        check("A5 代理头自称回环仍判本机（本机自己也经隧道）", local is True, err or local)
        # 口令非空时鉴权先于管理台判定：要先拿到合法令牌，才轮得到测管理台是否对公网开放。
        tok = login_token(PORT_A, "203.0.113.9")
        check("A6 公网家长经隧道能登录拿到令牌", bool(tok), tok)
        pub = {"CF-Connecting-IP": "203.0.113.9", "X-QC-Token": tok or ""}
        code, _ = req(PORT_A, "/api/admin/summary", pub)
        check("A7 已登录的公网家长打管理台 → 404（不是 200）", code == 404, "HTTP %s" % code)
        code, _ = req(PORT_A, "/admin", pub)
        check("A8 已登录的公网家长打开 /admin → 404", code == 404, "HTTP %s" % code)
        code, _ = req(PORT_A, "/api/admin/metrics", pub)
        check("A9 指标看板同样 404", code == 404, "HTTP %s" % code)
        code, _ = req(PORT_A, "/api/admin/log?day=%s" % time.strftime("%Y%m%d"), pub)
        check("A10 日志接口同样 404", code == 404, "HTTP %s" % code)
        code, _ = req(PORT_A, "/api/profile", {"CF-Connecting-IP": "203.0.113.9"})
        check("A11 公网家长无令牌 /api/profile → 401（本机免登录已收回）", code == 401, "HTTP %s" % code)
        code, _ = req(PORT_A, "/api/profile", {"CF-Connecting-IP": "203.0.113.9", "X-QC-Token": "bogus"})
        check("A12 伪造令牌 → 401", code == 401, "HTTP %s" % code)
        code, _ = req(PORT_A, "/api/admin/summary")
        check("A13 本机（无头）打管理台 → 200", code == 200, "HTTP %s" % code)
        code, _ = req(PORT_A, "/admin")
        check("A14 本机（无头）打开 /admin 页面 → 200（收口只针对隧道来客）", code == 200, "HTTP %s" % code)
    finally:
        stop(srv)


def scenario_b():
    print("[B] 防伪造：host=0.0.0.0 时配了同一个头，直连者带的头必须被忽略")
    srv = start(PORT_B, "0.0.0.0", "cf-connecting-ip")
    try:
        ok, why = wait_up(PORT_B)
        check("B 实例就绪", ok, why)
        if not ok:
            return
        local, err = local_of(PORT_B)
        check("B1 无头（本机直连）判本机", local is True, err or local)
        local, err = local_of(PORT_B, {"CF-Connecting-IP": "203.0.113.9"})
        check("B2 直连者伪造公网头 → 仍按 socket 判本机（头被忽略）", local is True, err or local)
        local, err = local_of(PORT_B, {"CF-Connecting-IP": "10.0.0.5"})
        check("B3 伪造内网头同样忽略", local is True, err or local)
        code, _ = req(PORT_B, "/api/admin/summary", {"CF-Connecting-IP": "203.0.113.9"})
        check("B4 非隧道绑定时管理台接口仍只认回环（本机 200）", code == 200, "HTTP %s" % code)
        code, _ = req(PORT_B, "/admin")
        check("B5 本机打开 /admin 页面照旧 200（收口只针对公网）", code == 200, "HTTP %s" % code)
    finally:
        stop(srv)


def main():
    os.makedirs(TMP, exist_ok=True)
    try:
        scenario_a()
        scenario_b()
    finally:
        appconfig.CONFIG_PATH = ORIG_CFG
        appconfig._LAST_GOOD["cfg"] = None
        for name in ("tunnel-cfg.json",):
            try:
                os.remove(os.path.join(TMP, name))
            except OSError:
                pass
        try:
            os.rmdir(TMP)
        except OSError:
            pass
    print("");
    print(("❌ %d 项未过" % FAIL) if FAIL else "✅ 隧道来源判定全部通过")
    return 1 if FAIL else 0


if __name__ == "__main__":
    sys.exit(main())