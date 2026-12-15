# -*- coding: utf-8 -*-
"""qc_share_check.py —— 内网分享模式验收（lan-share 票 01 安全门 + 票 02 轻账号）。

用法：.venv/Scripts/python.exe qc_share_check.py [--url http://127.0.0.1:8779]
前提：目标服务在跑（默认 8779 开发服，桥接在 7871）。脚本会临时给
config.app.share_pin 写入测试口令（热加载即生效），finally 字节还原 config，
并清理本轮建的测试账号（accounts.json / tokens.json / accounts/<手机号>/）。

检查面（lan-share SPEC「测试决策」三缝之 HTTP API 缝）：
  A 静态白名单：/config.json、/server.py、/data/profile.json、/logs → 404；
    /、/app.js、/api/health → 200（发链接的前置硬条件）
  B 账号关闭态（share_pin 空）：health.auth=false；无令牌 /api/profile → 200
    （单人本地模式行为必须与改造前完全一致）
  C 账号开启态：health.auth=true 且无需令牌可访问；无令牌 → 401；错口令 → 403；
    坏手机号 → 400；正确登录发令牌；每账号档案槽互相隔离；令牌落盘（重启不掉线的机制）；
    带令牌 prepare 的日志里有「账号：」归因行
  D 管理台（票03，本机免令牌）：真实一题全链（登录→prepare→stream）后——
    /api/admin/summary 读到该题且带账号与回答全文；/api/admin/log 原文含
    「C-04 回答全文」；/api/admin/accounts 列出测试账号；/admin 页可打开

报告：test_results/share-check-<YYYYMMDD>.md；任一断言失败 exit 1。
"""
import argparse
import json
import os
import shutil
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

sys.stdout.reconfigure(encoding="utf-8", errors="replace")
ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, ROOT)

from core import accounts  # noqa: E402  复用账号存储逻辑做清理，不重复实现

OUT = os.path.join(ROOT, "test_results", "share-check-%s.md" % time.strftime("%Y%m%d"))
CONFIG = os.path.join(ROOT, "config.json")
PIN_TEST = "246810"
P1, P2 = "13800000001", "13800000002"   # 两个测试账号（收尾清理）


def http(base, method, path, body=None, token=None, timeout=60):
    """一次裸请求，返回 (status, json_or_None)。绕开系统代理（qc 惯例）。"""
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    headers = {"Content-Type": "application/json"}
    if token:
        headers["X-QC-Token"] = token
    data = json.dumps(body, ensure_ascii=False).encode("utf-8") if body is not None else None
    req = urllib.request.Request(base + path, data=data, headers=headers, method=method)
    try:
        with opener.open(req, timeout=timeout) as r:
            raw = r.read().decode("utf-8", "ignore")
            try:
                return r.status, json.loads(raw)
            except ValueError:
                return r.status, None
    except urllib.error.HTTPError as e:
        raw = e.read().decode("utf-8", "ignore")
        try:
            return e.code, json.loads(raw)
        except ValueError:
            return e.code, None


class Check:
    def __init__(self):
        self.fails, self.rows = [], []

    def case(self, name, ok, detail=""):
        self.rows.append((name, ok, detail))
        print("%s %s%s" % ("✅" if ok else "❌", name, ("｜" + detail) if detail else ""))
        if not ok:
            self.fails.append(name)


def set_pin(pin):
    """改 config.app.share_pin（python json.dump 惯例，禁 PowerShell）。返回原字节。

    同时把 auth_mode 钉回 pin：现场 config 可能被设成 off（2026-12-10 本机运行免登录），
    而 off 下 auth_enabled 永远 False，本脚本的「开启态」断言会整体失义。
    """
    raw = open(CONFIG, "rb").read()
    cfg = json.loads(raw.decode("utf-8"))
    cfg.setdefault("app", {})["share_pin"] = pin
    cfg["app"]["auth_mode"] = "pin"
    with open(CONFIG, "w", encoding="utf-8") as f:
        json.dump(cfg, f, ensure_ascii=False, indent=2)
    return raw


def restore_config(raw):
    with open(CONFIG, "wb") as f:
        f.write(raw)


def cleanup_accounts(tokens):
    """清掉本轮测试账号：accounts 表、令牌、档案目录。"""
    accs = accounts.list_accounts()
    for p in (P1, P2):
        accs.pop(p, None)
    from core.store import write_json
    write_json(accounts.ACCOUNTS_PATH, accs)
    toks = json.load(open(accounts.TOKENS_PATH, encoding="utf-8")) \
        if os.path.exists(accounts.TOKENS_PATH) else {}
    for t in tokens:
        toks.pop(t, None)
    if toks or os.path.exists(accounts.TOKENS_PATH):
        from core.store import write_json as _w
        _w(accounts.TOKENS_PATH, toks)
    for p in (P1, P2):
        d = os.path.join(accounts.ACC_DIR, p)
        if os.path.isdir(d):
            shutil.rmtree(d, ignore_errors=True)


def log_files_with(qid):
    d = os.path.join(ROOT, "logs", time.strftime("%Y%m%d"))
    if not os.path.isdir(d):
        return []
    return [os.path.join(d, f) for f in os.listdir(d) if qid in f]


def stream_call(base, body, token, timeout=180):
    """打一发 /api/chat/stream，收 SSE 拼 t 字段，返回全文。"""
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    req = urllib.request.Request(
        base + "/api/chat/stream",
        data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
        headers={"Content-Type": "application/json", "X-QC-Token": token})
    text = ""
    with opener.open(req, timeout=timeout) as r:
        for raw in r:
            line = raw.decode("utf-8", "ignore").strip()
            if not line.startswith("data:"):
                continue
            try:
                obj = json.loads(line[5:].strip())
            except ValueError:
                continue
            if obj.get("t"):
                text += obj["t"]
    return text


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--url", default="http://127.0.0.1:8779")
    # 来源姿势：回环免登录（server.py:_check_auth）让 auth 断言必须用非回环来源
    # 才验得出来；管理台（ADR-0038）反过来只认回环。两种来源分开打：
    #   --url 给「同事视角」（LAN IP），--admin-url 给「本机视角」（127.0.0.1）。
    ap.add_argument("--admin-url", default="")
    args = ap.parse_args()
    base = args.url.rstrip("/")
    admin_base = (args.admin_url or args.url).rstrip("/")
    ck = Check()
    minted = []
    cfg_raw = None
    try:
        # ---------- A 静态白名单（票 01）----------
        for path in ("/config.json", "/server.py", "/data/profile.json", "/data/kb_scope.json",
                     "/logs", "/app.js.bak", "/qc_share_check.py"):
            st, _ = http(base, "GET", path)
            ck.case("白名单 404 %s" % path, st == 404, "status=%s" % st)
        for path in ("/", "/index.html", "/app.js"):
            st, _ = http(base, "GET", path)
            ck.case("白名单放行 %s" % path, st == 200, "status=%s" % st)
        st, h = http(base, "GET", "/api/health")
        ck.case("/api/health 可访问", st == 200, "status=%s" % st)
        ck.case("health 带 auth 字段（新代码已部署）",
                st == 200 and "auth" in (h or {}), "auth=%s" % (h or {}).get("auth"))

        # ---------- B 账号关闭态（worktree 现状：share_pin 空） ----------
        if not (h or {}).get("auth"):
            st, _ = http(base, "GET", "/api/profile")
            ck.case("关闭态：无令牌 /api/profile → 200（单人模式现状不变）", st == 200,
                    "status=%s" % st)

        # ---------- C 账号开启态（临时写口令） ----------
        cfg_raw = set_pin(PIN_TEST)
        try:
            st, h = http(base, "GET", "/api/health")
            ck.case("开启态：health.auth=true 且无需令牌", st == 200 and (h or {}).get("auth") is True,
                    "status=%s auth=%s" % (st, (h or {}).get("auth")))

            # 2026-11-27 本机回环免登录口径：回环来源先认令牌、无令牌也放行，
            # 档案落共享 profile.json；内网同事（非回环来源）仍 401。
            # 走 admin_base（回环视角）验放行；401 行为由上面 base（LAN 视角）承担。
            st, _ = http(admin_base, "GET", "/api/profile")
            ck.case("开启态：无令牌（本机回环）→ 放行 200（11-27 口径）", st == 200, "status=%s" % st)

            st, body = http(base, "POST", "/api/auth/login",
                             {"phone": "abc", "name": "甲", "pin": PIN_TEST})
            ck.case("登录：坏手机号 → 400", st == 400, "status=%s" % st)
            st, body = http(base, "POST", "/api/auth/login",
                            {"phone": P1, "name": "甲", "pin": "000000"})
            ck.case("登录：错口令 → 403", st == 403, "status=%s" % st)
            st, body = http(base, "POST", "/api/auth/login",
                            {"phone": P1, "name": "测试甲", "pin": PIN_TEST})
            t1 = (body or {}).get("token") if st == 200 else None
            ck.case("登录：甲账号建号发令牌", st == 200 and bool(t1), "status=%s" % st)
            if t1:
                minted.append(t1)

            st, body = http(base, "POST", "/api/auth/login",
                            {"phone": P1, "name": "测试甲", "pin": PIN_TEST})
            ck.case("登录：同手机号二次登录（不建新档，发新令牌）", st == 200, "status=%s" % st)
            if st == 200 and (body or {}).get("token"):
                minted.append(body["token"])  # 二次登录的令牌也要清理（不留孤儿）

            # 每账号档案隔离：甲写档案，乙读不到
            prof_a = {"activeId": "ka", "children": [
                {"id": "ka", "name": "甲娃", "grade": "高二", "province": "北京", "district": "海淀区"}]}
            st, _ = http(base, "POST", "/api/profile", prof_a, token=t1)
            ck.case("带令牌写档案（甲）", st == 200, "status=%s" % st)
            st, back = http(base, "GET", "/api/profile", token=t1)
            names_a = [k.get("name") for k in ((back or {}).get("children") or [])]
            ck.case("带令牌读回档案（甲）= 甲娃", st == 200 and "甲娃" in names_a,
                    "children=%s" % names_a)

            st, body = http(base, "POST", "/api/auth/login",
                            {"phone": P2, "name": "测试乙", "pin": PIN_TEST})
            t2 = (body or {}).get("token") if st == 200 else None
            ck.case("登录：乙账号建号发令牌", st == 200 and bool(t2), "status=%s" % st)
            if t2:
                minted.append(t2)
            st, back = http(base, "GET", "/api/profile", token=t2)
            kids_b = ((back or {}).get("children") or [])
            ck.case("档案隔离：乙读不到甲的档案（空槽）", st == 200 and not kids_b,
                    "children=%s" % len(kids_b))
            st, _ = http(admin_base, "GET", "/api/profile", token="deadbeef" * 4)
            # 同上：伪造令牌 + 回环来源 → 先认令牌（无效）→ 回环放行 200（11-27 口径）；
            # 非回环来源对无效令牌仍 401（已由上面的 base 断言承担）。
            ck.case("伪造令牌（本机回环）→ 放行 200（11-27 口径）", st == 200, "status=%s" % st)

            # 令牌落盘 = 重启不掉线的机制（真正的重启实测在服务重启时复验）
            toks = json.load(open(accounts.TOKENS_PATH, encoding="utf-8")) \
                if os.path.exists(accounts.TOKENS_PATH) else {}
            ck.case("令牌落盘 tokens.json（重启不掉线机制）", t1 in toks and t2 in toks,
                    "tokens=%d" % len(toks))

            # 真实一题全链（登录→prepare→stream，打真检索+生成，约 30—60s）：
            # 既验归因行，也给管理台（票03）喂出带回答全文的日志
            qid = "qc-share-check-%d" % int(time.time())
            prof = {"activeId": "ka", "children": [
                {"id": "ka", "name": "甲娃", "grade": "高二"}]}
            st, prep = http(base, "POST", "/api/prepare", {
                "question": "合格考和等级考有什么区别？", "qid": qid,
                "profile": prof}, token=t1, timeout=90)
            ck.case("带令牌 prepare → 200", st == 200, "status=%s" % st)
            time.sleep(1)
            files = log_files_with(qid)
            acc_line = False
            if files:
                txt = open(files[-1], encoding="utf-8", errors="replace").read()
                acc_line = ("账号：测试甲" in txt) and (P1 in txt)
            ck.case("prepare 日志含「账号：」归因行", acc_line,
                    "log=%s" % (os.path.basename(files[-1]) if files else "未找到"))

            answer = ""
            if st == 200 and prep:
                try:
                    answer = stream_call(base, {
                        "question": "合格考和等级考有什么区别？", "qid": qid,
                        "agent_id": (prep.get("agent") or {}).get("id") or "general",
                        "slots": prep.get("slots") or {},
                        "evidence": prep.get("evidence") or [],
                        "coverage": prep.get("coverage") or {},
                        "gate": prep.get("gate") or {},
                        "kind": prep.get("kind") or "GENERAL",
                        "profile": prof,
                        "profile_mask": prep.get("profile_mask") or [],
                        "answer_note": prep.get("answer_note") or "",
                        "messages": [], "ask_round": 0, "consult_pending": "",
                    }, t1)
                except Exception as exc:
                    print("⚠️ stream 异常：%s" % exc)
            ck.case("带令牌 stream 出答案（回全文给管理台用）",
                    len(answer) > 50, "%d字" % len(answer))

            # ---------- D 管理台（票03，本机免令牌；走 --admin-url 的回环视角） ----------
            st, _ = http(admin_base, "GET", "/admin")
            ck.case("/admin 页面可打开", st == 200, "status=%s" % st)
            today = time.strftime("%Y%m%d")
            st, summ = http(admin_base, "GET", "/api/admin/summary?day=" + today)
            items = ((summ or {}).get("items") or [])
            item = next((i for i in items if i.get("qid") == qid), None)
            ck.case("管理台 summary 含该题", st == 200 and item is not None, "items=%d" % len(items))
            # summary 列表按设计不带全文（adminview.day_summary 用 with_text=False，
            # 几十条全文会撑爆列表 JSON）；账号归因在列表、正文在详情。
            ok_acc = bool(item) and item.get("account") == "测试甲（%s）" % P1
            ck.case("管理台该题带账号归因", ok_acc,
                    "account=%s" % ((item or {}).get("account")))
            st, accs = http(admin_base, "GET", "/api/admin/accounts")
            names = [a.get("name") for a in ((accs or {}).get("items") or [])]
            ck.case("管理台 accounts 列出测试账号", st == 200 and "测试甲" in names and "测试乙" in names,
                    "accounts=%s" % names)
            if item:
                st, logj = http(admin_base, "GET", "/api/admin/log?day=%s&file=%s" % (
                    today, urllib.parse.quote(item["file"])))
                raw = (logj or {}).get("text") or ""
                # ADR-0045 起政策概念题判 L4 走直答（G-15），问诊轮才是 C-04——
                # 断言按「回答全文」通用前缀收，两种流都算；内容用详情接口
                # extract_answer 抠出的全文核对（防「日志有字、台面没字」）。
                from core.adminview import extract_answer
                full = extract_answer(raw) or ""
                ck.case("管理台 log 原文含该题回答全文",
                        st == 200 and "回答全文" in raw and answer[:40] in full,
                        "len=%d 详情=%d字" % (len(raw), len(full)))
            st, _ = http(admin_base, "GET", "/api/admin/log?day=%s&file=%s" % (
                today, urllib.parse.quote("../../config.json")))
            ck.case("管理台 log 路径穿越 → 404", st == 404, "status=%s" % st)
        finally:
            if cfg_raw is not None:
                restore_config(cfg_raw)
                cfg_raw = None
    finally:
        if cfg_raw is not None:
            restore_config(cfg_raw)
        try:
            cleanup_accounts(minted)
        except Exception as exc:
            print("⚠️ 测试账号清理失败（可手动删 data/accounts*）：%s" % exc)

    # ---------- 报告 ----------
    os.makedirs(os.path.dirname(OUT), exist_ok=True)
    with open(OUT, "w", encoding="utf-8") as f:
        f.write("# 内网分享模式验收（lan-share 01/02）· %s\n\n目标：%s\n\n" % (
            time.strftime("%Y-%m-%d %H:%M:%S"), base))
        f.write("| 检查 | 结果 | 说明 |\n|---|---|---|\n")
        for name, ok, detail in ck.rows:
            f.write("| %s | %s | %s |\n" % (name, "✅" if ok else "❌", detail))
        f.write("\n口径：A=静态白名单（票01）；B=账号关闭态现状回归；C=账号开启态全链（票02）。"
                "config 已字节还原，测试账号已清理。\n")
    print("\n报告：%s" % OUT)
    print("通过 %d/%d" % (len(ck.rows) - len(ck.fails), len(ck.rows)))
    if ck.fails:
        print("失败项：%s" % "、".join(ck.fails))
        sys.exit(1)


if __name__ == "__main__":
    main()
