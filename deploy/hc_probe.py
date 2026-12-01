# -*- coding: utf-8 -*-
"""hc_probe.py —— 云端健康探针：每 5 分钟由 systemd timer 跑一轮，越线留痕。

定位：只提醒，不自愈（lan-share SPEC 决策 8、看门狗 04 票）。app 由 systemd
      Restart=always 兜底，探针不重启任何东西。

读数与判定都在 core/opsview.py（管理台 /api/admin/ops 用的是同一份），
本文件只负责三件探针特有的事：
    1. 去抖：同一类告警 30 分钟内只发一次（状态存 logs/.probe_state.json）；
    2. 落痕：logs/alerts.log 追加一行 JSON + journald（logger -t qicheng-probe）；
    3. 外发：config.json → ops.webhook_url 非空时 POST 一条纯文本（5 秒超时，
       失败只记日志不重试）。

用法：
    python3 deploy/hc_probe.py                 # 服务器上由 systemd timer 每 5 分钟跑
    python3 deploy/hc_probe.py --verbose       # 打印每项读数
    python3 deploy/hc_probe.py --test-alarm    # 手工制造一条告警（验证通道可用）
"""
import argparse
import json
import os
import subprocess
import sys
import time
import urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)  # 兜底：被别处 import 或从别的 cwd 调用时也找得到 core

from core import opsview

STATE_NAME = ".probe_state.json"
DEDUP_SECONDS = 30 * 60


def load_cfg(root=ROOT):
    """只读 config.json 的 ops 段；文件缺失或损坏时回落默认值（探针不能因配置死掉）。"""
    cfg = {}
    try:
        with open(os.path.join(root, "config.json"), encoding="utf-8-sig") as fp:
            cfg = json.load(fp)
    except Exception:
        cfg = {}
    return opsview.thresholds(cfg)


def check(cfg, root=ROOT):
    """返回告警列表 [(key, 文案)]。口径同管理台体检卡。"""
    return opsview.check(cfg, root)


def _state_path(root):
    return os.path.join(root, "logs", STATE_NAME)


def _load_state(root):
    try:
        with open(_state_path(root), encoding="utf-8") as fp:
            return json.load(fp) or {}
    except Exception:
        return {}


def _save_state(root, state):
    path = _state_path(root)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fp:
        json.dump(state, fp, ensure_ascii=False)
    os.replace(tmp, path)


def send(alarms, cfg, root=ROOT):
    """去抖后落 alerts.log + journald + 可选 webhook。返回实际发出的告警条数。"""
    now = time.time()
    state = _load_state(root)
    fresh = []
    for key, text in alarms:
        if now - float(state.get(key) or 0) >= DEDUP_SECONDS:
            fresh.append((key, text))
            state[key] = now
    current = dict(alarms)
    for key in list(state.keys()):
        if key not in current and now - float(state[key]) > DEDUP_SECONDS:
            state.pop(key, None)
    _save_state(root, state)
    if not fresh:
        return 0
    line = {"ts": time.strftime("%Y-%m-%dT%H:%M:%S"), "alarms": [t for _, t in fresh]}
    alerts = os.path.join(root, "logs", "alerts.log")
    os.makedirs(os.path.dirname(alerts), exist_ok=True)
    with open(alerts, "a", encoding="utf-8") as fp:
        fp.write(json.dumps(line, ensure_ascii=False) + "\n")
    msg = "启程探针告警：" + "；".join(t for _, t in fresh)
    try:
        subprocess.run(["logger", "-t", "qicheng-probe", msg], timeout=5, capture_output=True)
    except Exception:
        pass
    url = (cfg.get("webhook_url") or "").strip()
    if url:
        try:
            req = urllib.request.Request(url, data=msg.encode("utf-8"),
                                         headers={"Content-Type": "text/plain; charset=utf-8"})
            opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
            opener.open(req, timeout=5).read()
        except Exception as exc:
            with open(alerts, "a", encoding="utf-8") as fp:
                fp.write(json.dumps({"ts": line["ts"], "webhook_error": str(exc)},
                                    ensure_ascii=False) + "\n")
    return len(fresh)


def main(argv=None):
    ap = argparse.ArgumentParser(description="云端健康探针（只提醒不自愈）")
    ap.add_argument("--root", default=ROOT, help="仓库根（config.json 与 logs 所在）")
    ap.add_argument("--verbose", action="store_true", help="打印每项读数")
    ap.add_argument("--test-alarm", action="store_true", help="跳过阈值检查，直接发一条测试告警")
    args = ap.parse_args(argv)
    root = os.path.abspath(args.root)
    cfg = load_cfg(root)
    if args.test_alarm:
        n = send([("test", "这是一条测试告警（hc_probe --test-alarm）")], cfg, root)
        print("测试告警已处理：%d 条（去抖期内会被抑制）" % n)
        return 0
    alarms = check(cfg, root)
    if args.verbose:
        rd = opsview.readings(cfg, root)
        print("mem=%s disk=%s bridge_rss=%s load=%s health=%s" % (
            rd["mem_available_mb"], rd["disk_free_pct"], rd["bridge_rss_mb"],
            rd["load_1m"], rd["health"]["why"]))
        print("告警：%s" % ("、".join(t for _, t in alarms) or "无"))
    n = send(alarms, cfg, root)
    if n:
        print("已发送 %d 条告警（同类 30 分钟内去抖）" % n)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
