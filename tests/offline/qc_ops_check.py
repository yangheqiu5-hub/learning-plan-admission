# -*- coding: utf-8 -*-
"""qc_ops_check.py —— 云端运维口径的离线自检（ADR-0037 / ADR-0041）。

测什么：
    core/opsview.py    内存/磁盘读数解析、阈值合并、告警判定、告警历史解析、日志占用统计、
                       管理台体检卡的 status 三态（红/黄/绿）；
    deploy/log_retention.py  按天清理的分类（删除 / 保留 / 保护）与 dry-run 不落地。

为什么离线：探针每 5 分钟在生产机上跑，判定错一次就是一次假警报或一次漏警报。
    这里用假的 /proc/meminfo、假读数、假 logs 目录把每条分支都过一遍，不碰真机。

用法：
    python .venv/Scripts/python.exe qc_ops_check.py        # Windows 本机
    python3 qc_ops_check.py                                # 服务器

口径：任何一条 ❌ 都 exit 1；目录用临时目录，跑完删掉。
"""
import json
import os
import shutil
import sys
import tempfile
import time
from datetime import date

sys.stdout.reconfigure(encoding="utf-8")

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, ROOT)

from core import opsview
from deploy import log_retention

FAIL = 0


def check(name, cond, detail=""):
    global FAIL
    if cond:
        print("  ✅ %s" % name)
    else:
        FAIL += 1
        print("  ❌ %s%s" % (name, ("：" + str(detail)) if detail else ""))


def write(path, text=""):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as fp:
        fp.write(text)


def fake_root():
    """造一个假的仓库根：config.json + logs（老日期、含警告、含杂项、今天、未来、rag 日志）。"""
    root = tempfile.mkdtemp(prefix="qc_ops_")
    write(os.path.join(root, "config.json"), json.dumps({
        "app": {"port": 8899},
        "ops": {"mem_available_mb": 200, "disk_free_pct": 10, "bridge_rss_mb": 1400,
                "cpu_load_1m": 4.0, "log_keep_days": 30},
    }, ensure_ascii=False))
    L = os.path.join(root, "logs")
    write(os.path.join(L, "20260101", "090000-a-旧问题.log"), "HH:MM:SS | INFO | ok\n回答全文｜\"x\"\n")
    write(os.path.join(L, "20260101", "090100-b-旧问题.log"), "HH:MM:SS | INFO | ok\n")
    write(os.path.join(L, "20260102", "090000-c-有警告.log"), "HH:MM:SS | WARNING | E-04 检索失败\n")
    write(os.path.join(L, "20260103", "090000-d-带杂项.log"), "HH:MM:SS | INFO | ok\n")
    write(os.path.join(L, "20260103", "手工备注.txt"), "我放的\n")
    write(os.path.join(L, "rag-20260101.log"), "bridge ok\n")
    write(os.path.join(L, "rag-20260102.log"), "Traceback (most recent call last):\n  boom\n")
    write(os.path.join(L, "20261201", "090000-e-今天.log"), "HH:MM:SS | INFO | ok\n")
    write(os.path.join(L, "20270101", "090000-f-未来.log"), "HH:MM:SS | INFO | ok\n")
    return root


TODAY = date(2026, 12, 1)


def main():
    print("[1] 读数解析")
    tmp = tempfile.mkdtemp(prefix="qc_ops_mem_")
    mem_path = os.path.join(tmp, "meminfo")
    write(mem_path, "MemTotal:       2000000 kB\nMemFree:  100000 kB\nMemAvailable:   600000 kB\n")
    info = opsview.meminfo(mem_path)
    check("MemTotal/MemAvailable 换算成 MB", info == {"total_mb": 1953, "available_mb": 585}, info)
    check("mem_available_mb 取可用值", opsview.mem_available_mb(mem_path) == 585)
    check("meminfo 文件不存在返回 None（Windows 本机）", opsview.meminfo(os.path.join(tmp, "nope")) is None)
    check("mem_available_mb 读不到返回 None", opsview.mem_available_mb(os.path.join(tmp, "nope")) is None)
    disk = opsview.disk_free_pct(tmp)
    check("磁盘剩余百分比在 0-100 之间", isinstance(disk, float) and 0 <= disk <= 100, disk)
    check("磁盘路径不存在返回 None", opsview.disk_free_pct(os.path.join(tmp, "nope")) is None)

    print("[2] 阈值合并")
    th = opsview.thresholds({"app": {"port": 8899}, "ops": {"mem_available_mb": 300}})
    check("ops 段覆盖默认值", th["mem_available_mb"] == 300, th["mem_available_mb"])
    check("未写的键回落默认值", th["bridge_rss_mb"] == 1400 and th["log_keep_days"] == 30)
    check("port 缺省取 app.port", th["port"] == 8899)
    check("ops.port 显式给出时优先", opsview.thresholds({"app": {"port": 8899}, "ops": {"port": 9999}})["port"] == 9999)
    check("空配置也能得出完整阈值", set(opsview.DEFAULTS) <= set(opsview.thresholds({})))
    check("None 值不覆盖默认", opsview.thresholds({"ops": {"mem_available_mb": None}})["mem_available_mb"] == 200)

    print("[3] 告警判定（纯函数）")
    th = opsview.thresholds({"ops": {"mem_available_mb": 200, "disk_free_pct": 10,
                                     "bridge_rss_mb": 1400, "cpu_load_1m": 4.0}})
    healthy = {"mem_available_mb": 646, "disk_free_pct": 68.5, "bridge_rss_mb": 878,
               "load_1m": 0.0, "health": {"ok": True, "why": "ok"}}
    check("全部健康 → 零告警", opsview.evaluate(healthy, th) == [])
    keys = lambda rd: [k for k, _ in opsview.evaluate(rd, th)]
    check("内存不足 → mem", keys(dict(healthy, mem_available_mb=100)) == ["mem"])
    check("磁盘将满 → disk", keys(dict(healthy, disk_free_pct=3.2)) == ["disk"])
    check("桥接内存超线 → bridge_rss", keys(dict(healthy, bridge_rss_mb=1600)) == ["bridge_rss"])
    check("负载超线 → load", keys(dict(healthy, load_1m=6.5)) == ["load"])
    check("health 不通 → health", keys(dict(healthy, health={"ok": False, "why": "health 请求失败：timeout"})) == ["health"])
    check("读数为 None 的项不算告警（Windows 本机）",
          keys({"mem_available_mb": None, "disk_free_pct": None, "bridge_rss_mb": None,
                "load_1m": None, "health": {"ok": True, "why": "ok"}}) == [])
    check("多路同时越线按固定顺序列出",
          keys(dict(healthy, mem_available_mb=10, disk_free_pct=1, load_1m=9)) == ["mem", "disk", "load"])
    check("告警文案带上阈值（方便直接照着改配置）",
          "200" in dict(opsview.evaluate(dict(healthy, mem_available_mb=10), th))["mem"])

    print("[4] 告警历史解析")
    root = fake_root()
    L = os.path.join(root, "logs")
    now = time.time()
    old = time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(now - 3600))
    older = time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(now - 3 * 86400))
    write(os.path.join(L, "alerts.log"),
          json.dumps({"ts": old, "alarms": ["可用内存 100 MB < 200 MB"]}, ensure_ascii=False) + "\n"
          + "{这不是合法 JSON\n"
          + "\n"
          + json.dumps({"ts": older, "alarms": ["磁盘剩余 3.0% < 10%"]}, ensure_ascii=False) + "\n"
          + json.dumps({"ts": old, "webhook_error": "连接被拒绝"}, ensure_ascii=False) + "\n")
    alerts = opsview.read_alerts(root)
    check("坏行/空行跳过，合法行全认", len(alerts) == 3, len(alerts))
    check("按时间戳新的在前", alerts[0]["alarms"] == ["可用内存 100 MB < 200 MB"], alerts[0])
    check("最老的一条排最后（与文件里写在末尾无关）",
          alerts[-1]["alarms"] == ["磁盘剩余 3.0% < 10%"], alerts[-1])
    check("webhook 失败行也能读出来", alerts[1]["webhook_error"] == "连接被拒绝", alerts[1])
    check("limit 生效", len(opsview.read_alerts(root, limit=2)) == 2)
    check("近 24 小时告警计数（1 小时前算、3 天前不算）", opsview.recent_alert_count(alerts, now_ts=now) == 2,
          opsview.recent_alert_count(alerts, now_ts=now))
    check("injected now_ts 可把历史整体推到窗口外", opsview.recent_alert_count(alerts, now_ts=now + 86400 * 5) == 0)
    check("alerts.log 不存在 → 空列表", opsview.read_alerts(tempfile.mkdtemp(prefix="qc_ops_nolog_")) == [])

    print("[5] 日志占用统计")
    stats = opsview.log_stats(root, 30, today=TODAY)
    check("日期目录计数", stats["days"] == 5, stats["days"])
    check("体积统计为正（KB 口径，几十 KB 不至于显示成 0 MB）", stats["size_kb"] > 0, stats)
    check("最早/最新日期", (stats["oldest"], stats["newest"]) == ("20260101", "20270101"), stats)
    check("超期未清的天列出来", stats["over_keep"] == ["20260101", "20260102", "20260103"], stats["over_keep"])
    check("保留天数回落非法值", opsview.log_stats(root, "bad", today=TODAY)["keep_days"] == 30)
    check("logs 目录不存在不崩", opsview.log_stats(tempfile.mkdtemp(prefix="qc_ops_empty_"))["days"] == 0)

    print("[6] 日志清理分类")
    keep, delete, protect, err = log_retention.plan(L, 30, today=TODAY)
    check("没有报错", err == "", err)
    check("干净的老日期进删除名单", "20260101" in delete, delete)
    check("老 rag 日志同样按天删", "rag-20260101.log" in delete, delete)
    check("含 WARNING 的整天保护", "20260102" in protect, protect)
    check("含杂项的整天保护", "20260103" in protect, protect)
    check("rag 日志含 Traceback 也保护", "rag-20260102.log" in protect, protect)
    check("今天与未来日期保留", "20261201" in keep and "20270101" in keep, keep)
    code, k2, d2, p2 = log_retention.run(L, 30, dry=True, today=TODAY)
    check("dry-run 不真删", os.path.isdir(os.path.join(L, "20260101")) and len(d2) >= 2, d2)
    code, k3, d3, p3 = log_retention.run(L, 30, dry=False, today=TODAY)
    check("真跑删掉老日期目录", not os.path.exists(os.path.join(L, "20260101")))
    check("真跑删掉老 rag 日志", not os.path.exists(os.path.join(L, "rag-20260101.log")))
    check("带警告的天仍在", os.path.isdir(os.path.join(L, "20260102")) and os.path.isdir(os.path.join(L, "20260103")))
    check("今天目录仍在", os.path.isdir(os.path.join(L, "20261201")))
    check("保留天数从 config 读（ops.log_keep_days=30）",
          log_retention.config_days(root) == 30, log_retention.config_days(root))
    check("config 缺失时兜底 30", log_retention.config_days(tempfile.mkdtemp(prefix="qc_ops_nocfg_")) == 30)

    print("[7] 管理台体检卡（snapshot 三态）")
    orig = opsview.readings
    try:
        def fake(rd):
            opsview.readings = lambda cfg, root, th=None: dict(rd)
            return opsview.snapshot({"app": {"port": 8899}, "ops": {"log_keep_days": 30}}, root, limit=5)
        snap_red = fake(dict(healthy, mem_available_mb=50))
        check("有当前告警 → red", snap_red["status"] == "red", snap_red["status"])
        check("red 时 alarms 里有条目", snap_red["alarms"] and snap_red["alarms"][0]["key"] == "mem", snap_red["alarms"])
        snap_yellow = fake(dict(healthy))
        check("无当前告警但近 24h 有历史 → yellow", snap_yellow["status"] == "yellow", snap_yellow["status"])
        check("历史告警一并返回（前端只展示 5 条）", len(snap_yellow["alerts"]) == 3, len(snap_yellow["alerts"]))
        check("读数与阈值都带上", snap_yellow["readings"]["mem_available_mb"] == 646
              and snap_yellow["thresholds"]["mem_available_mb"] == 200)
        # 第 6 段已真删掉 20260101，这里剩下 4 个日期目录
        check("日志占用随卡片带上", snap_yellow["logs"]["days"] == 4, snap_yellow["logs"])
        check("生成的读数时间可读", len(snap_yellow["generated_at"]) == 19, snap_yellow["generated_at"])
        os.remove(os.path.join(L, "alerts.log"))
        snap_green = fake(dict(healthy))
        check("无告警且无近期历史 → green", snap_green["status"] == "green", snap_green["status"])
        check("green 时 alerts 为空", snap_green["alerts"] == [] and snap_green["recent_alerts_24h"] == 0)
    finally:
        opsview.readings = orig
        shutil.rmtree(root, ignore_errors=True)
        shutil.rmtree(tmp, ignore_errors=True)

    print()
    if FAIL:
        print("❌ 有 %d 项未通过" % FAIL)
        return 1
    print("✅ 云端运维口径全部通过")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
