# -*- coding: utf-8 -*-
"""qc_watchdog_check.py —— 看门狗探针与桥接自动重启的离线自检（ADR-0070，P2-19）。

测什么：
    watchdog.py 的节奏与门控：30s 一轮、连续 2 轮不通才重启、冷却 180s、
    每小时上限 3 次、总开关（RCAUTO_RESTART / config.watchdog.auto_restart）、
    桥接目录识别、只重启桥接不动应用。

为什么离线：看门狗在生产机上 30s 跑一轮，重启错一次要么掐断别人对话、要么
    无限重启。这里只调纯函数与门控分支，不弹窗、不真起进程、不碰网络。

用法：
    python .venv/Scripts/python.exe tests/offline/qc_watchdog_check.py
口径：任何一条 ❌ 都 exit 1。
"""
import os
import shutil
import sys
import tempfile

sys.stdout.reconfigure(encoding="utf-8")
ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, ROOT)

import watchdog as W  # noqa: E402

FAIL = 0


def check(name, cond, detail=""):
    global FAIL
    if cond:
        print("  ✅ %s" % name)
    else:
        FAIL += 1
        print("  ❌ %s%s" % (name, ("：" + str(detail)) if detail else ""))


def main():
    print("[1] 探针节奏与安全常量")
    check("探针 30s 一轮", W.INTERVAL == 30, W.INTERVAL)
    check("连续 2 轮不通才重启（躲抖动）", W.FAILS_TO_RESTART == 2, W.FAILS_TO_RESTART)
    check("重启冷却 180s", W.RESTART_COOLDOWN == 180, W.RESTART_COOLDOWN)
    check("每小时上限 3 次", W.RESTART_MAX_PER_HOUR == 3, W.RESTART_MAX_PER_HOUR)
    check("启动宽限 3 轮", W.WARMUP_ROUNDS == 3, W.WARMUP_ROUNDS)

    print("\n[2] 总开关 auto_restart_enabled")
    check("默认开", W.auto_restart_enabled({}, {}) is True)
    check("config.watchdog.auto_restart=false 关",
          W.auto_restart_enabled({"watchdog": {"auto_restart": False}}, {}) is False)
    check("config 显式开", W.auto_restart_enabled({"watchdog": {"auto_restart": True}}, {}) is True)
    old_env = os.environ.get("RCAUTO_RESTART")
    try:
        os.environ["RCAUTO_RESTART"] = "0"
        check("环境变量 RCAUTO_RESTART=0 关", W.auto_restart_enabled({}, {}) is False)
        os.environ["RCAUTO_RESTART"] = "1"
        check("环境变量优先于 config（=1 压过 config false）",
              W.auto_restart_enabled({"watchdog": {"auto_restart": False}}, {}) is True)
    finally:
        if old_env is None:
            os.environ.pop("RCAUTO_RESTART", None)
        else:
            os.environ["RCAUTO_RESTART"] = old_env

    print("\n[3] 重启门控 restart_bridge（不真起进程）")
    now = 1000000.0
    did, note = W.restart_bridge({}, {"cooldown_until": now + 100}, now=now)
    check("冷却期内不重启", did is False and "冷却中" in note, note)
    did, note = W.restart_bridge({}, {"restarts": [now - 10, now - 20, now - 30]}, now=now)
    check("近 1 小时已 3 次 → 达上限只告警", did is False and "上限" in note, note)
    old_cands = W._BRIDGE_CANDIDATES
    W._BRIDGE_CANDIDATES = ()
    try:
        did, note = W.restart_bridge(
            {}, {"restarts": [now - 3700, now - 3800, now - 3900]}, now=now)
        check("超 1 小时的旧计数被清掉（无桥接目录时安全返回）",
              did is False and "找不到桥接目录" in note, note)
    finally:
        W._BRIDGE_CANDIDATES = old_cands

    print("\n[4] 桥接目录识别 bridge_dir")
    good = tempfile.mkdtemp(prefix="qc_wd_good_")
    empty = tempfile.mkdtemp(prefix="qc_wd_empty_")
    try:
        open(os.path.join(good, "rag_bridge.py"), "w", encoding="utf-8").close()
        check("config.watchdog.bridge_dir 命中（含 rag_bridge.py）",
              W.bridge_dir({"watchdog": {"bridge_dir": good}}) == os.path.abspath(good))
        W._BRIDGE_CANDIDATES = ()
        try:
            check("空目录不认", W.bridge_dir({"watchdog": {"bridge_dir": empty}}) == "")
        finally:
            W._BRIDGE_CANDIDATES = old_cands
    finally:
        shutil.rmtree(good, ignore_errors=True)
        shutil.rmtree(empty, ignore_errors=True)

    print("\n[5] 只重启桥接、不动应用")
    src = open(os.path.join(ROOT, "watchdog.py"), encoding="utf-8").read()
    check("源码无 restart_app（应用不自动重启）", "restart_app" not in src)
    check("主循环只调 restart_bridge", "restart_bridge(cfg, state)" in src)
    check("阈值接线：fail_streak >= FAILS_TO_RESTART",
          'state["fail_streak"] >= FAILS_TO_RESTART' in src)
    check("宽限期后才动作（rounds > WARMUP_ROUNDS）", "rounds > WARMUP_ROUNDS" in src)

    print()
    if FAIL:
        print("❌ %d 项未过" % FAIL)
        return 1
    print("✅ 看门狗探针与桥接自动重启口径全部通过")
    return 0


if __name__ == "__main__":
    sys.exit(main())
