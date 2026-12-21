# -*- coding: utf-8 -*-
"""qc_accounts_check.py —— 分享模式账号与令牌的离线自检（P2-20）。

测什么：
    core/accounts.py 的模式判定（pin/open/off）、登录口令校验、令牌落盘持久、
    账号档案隔离、单用户模式回落、坏输入拒绝。
    隧道态/0.0.0.0 互斥与 /api/prepare 401 由 qc_tunnel_check.py 覆盖。

为什么离线：把 DATA/ACCOUNTS_PATH/TOKENS_PATH/ACC_DIR 指到临时目录，不碰仓库
    data/，也不起服务；登录只走纯函数。

用法：
    python .venv/Scripts/python.exe tests/offline/qc_accounts_check.py
口径：任何一条 ❌ 都 exit 1。
"""
import json
import os
import shutil
import sys
import tempfile

sys.stdout.reconfigure(encoding="utf-8")
ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, ROOT)

from core import accounts as A  # noqa: E402

FAIL = 0


def check(name, cond, detail=""):
    global FAIL
    if cond:
        print("  ✅ %s" % name)
    else:
        FAIL += 1
        print("  ❌ %s%s" % (name, ("：" + str(detail)) if detail else ""))


def main():
    tmp = tempfile.mkdtemp(prefix="qc_acc_")
    old = {k: getattr(A, k) for k in ("DATA", "ACCOUNTS_PATH", "TOKENS_PATH", "ACC_DIR")}
    A.DATA = tmp
    A.ACCOUNTS_PATH = os.path.join(tmp, "accounts.json")
    A.TOKENS_PATH = os.path.join(tmp, "tokens.json")
    A.ACC_DIR = os.path.join(tmp, "accounts")
    try:
        print("[1] 模式判定 auth_mode / auth_enabled")
        check("无 share_pin → pin 模式但账号系统关",
              A.auth_mode({}) == "pin" and A.auth_enabled({}) is False)
        check("有 share_pin → pin 模式启用",
              A.auth_enabled({"app": {"share_pin": "1234"}}) is True)
        check("auth_mode=open 无 pin 也启用",
              A.auth_mode({"app": {"auth_mode": "open"}}) == "open"
              and A.auth_enabled({"app": {"auth_mode": "open"}}) is True)
        check("auth_mode=off 即使有 pin 也关",
              A.auth_mode({"app": {"auth_mode": "off", "share_pin": "1"}}) == "off"
              and A.auth_enabled({"app": {"auth_mode": "off", "share_pin": "1"}}) is False)

        print("\n[2] 登录与口令")
        ok, p = A.login("13800000001", "甲家长", "1234", {"app": {"share_pin": "1234"}})
        check("pin 正确 → 登录成功并发 token", ok and p.get("token"), p)
        tok = p.get("token")
        ok2, p2 = A.login("13800000001", "甲家长", "wrong", {"app": {"share_pin": "1234"}})
        check("pin 错误 → 403 拒绝", ok2 is False and p2.get("code") == 403, p2)
        A._PIN_FAILS = 0                     # 清掉口令失败计数，避免后续延迟
        ok3, p3 = A.login("13800000001", "甲家长", "", {"app": {"auth_mode": "open"}})
        check("open 模式不校验口令", ok3 is True, p3)
        ok4, p4 = A.login("13800000001", "甲家长", "1234",
                          {"app": {"auth_mode": "off", "share_pin": "1234"}})
        check("off 模式拒绝登录", ok4 is False and p4.get("code") == 400, p4)
        ok5, p5 = A.login("abc", "甲家长", "1234", {"app": {"share_pin": "1234"}})
        check("手机号格式错 → 400", ok5 is False and p5.get("code") == 400, p5)
        A._PIN_FAILS = 0

        print("\n[3] token 落盘持久")
        toks = json.load(open(A.TOKENS_PATH, encoding="utf-8"))
        check("token 写入 tokens.json", tok in toks and toks[tok].get("phone") == "13800000001", toks)
        check("check_token 命中", A.check_token(tok) == "13800000001")
        check("空 token → None", A.check_token("") is None)
        check("伪造 token → None", A.check_token("deadbeef") is None)

        print("\n[4] 账号档案隔离")
        A.login("13800000002", "乙家长", "1234", {"app": {"share_pin": "1234"}})
        A.write_profile("13800000001", {"activeId": "a", "children": [{"name": "甲"}]})
        A.write_profile("13800000002", {"activeId": "b", "children": [{"name": "乙"}]})
        check("两账号档案路径不同",
              A.profile_path("13800000001") != A.profile_path("13800000002"))
        check("甲读回甲",
              (A.read_profile("13800000001").get("children") or [{}])[0].get("name") == "甲")
        check("乙读回乙",
              (A.read_profile("13800000002").get("children") or [{}])[0].get("name") == "乙")
        check("未登录账号读默认空档", A.read_profile("13900000000").get("children") == [])

        print("\n[5] 单用户模式回落")
        check("无 pin 时 auth_enabled=False（服务器写共享 profile.json）",
              A.auth_enabled({}) is False)
        src = open(os.path.join(ROOT, "server.py"), encoding="utf-8").read()
        check("server 用 auth_enabled 分流档案路径",
              "auth_enabled" in src and "profile.json" in src)
    finally:
        for k, v in old.items():
            setattr(A, k, v)
        A._PIN_FAILS = 0
        shutil.rmtree(tmp, ignore_errors=True)

    print()
    if FAIL:
        print("❌ %d 项未过" % FAIL)
        return 1
    print("✅ 分享模式账号与令牌口径全部通过")
    return 0


if __name__ == "__main__":
    sys.exit(main())
